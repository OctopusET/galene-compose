#!/usr/bin/env python3
"""Merge each finished Galene recording session into one grid video and upload it.

Galene writes one file per stream and starts a new file whenever a stream is
replaced or its resolution changes (diskwriter.go), so a meeting becomes many
short files. This lays them out on their timeline, one tile per person (and per
concurrent stream of that person), mixes all audio, uploads a single MP4 to the
OpenCloud file drop and deletes the originals. If the merge fails, the originals
are uploaded instead, as before, and deleted after a successful upload.
"""
import fcntl
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SRC = Path(os.environ.get("SRC", "/opt/galene/recordings/meet"))
WORK = Path(os.environ.get("WORK", "/opt/galene/recordings-work"))
CONF = os.environ.get("CONF", "/opt/galene/rclone.conf")
REMOTE = os.environ.get("REMOTE", "galene-rec:")
LOCK = os.environ.get("LOCK", "/run/lock/galene-rec.lock")
# A session ends when its room has had no new recording data for this long.
IDLE = int(os.environ.get("IDLE_MIN", "10")) * 60
# Galene names files in its own time zone (UTC in our container); uploads are named in local time.
FILE_TZ = ZoneInfo(os.environ.get("FILE_TZ", "UTC"))
OUT_TZ = ZoneInfo(os.environ.get("OUT_TZ", "Asia/Seoul"))
FONT = os.environ.get("FONT", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
THREADS = os.environ.get("THREADS", "2")
# Without upload the merged file stays in WORK and the originals are kept, for testing.
UPLOAD = os.environ.get("UPLOAD", "1") == "1"

W, H, FPS = 1920, 1080, 30
# x264 settings of the final video; a slower preset gives the same quality in fewer bytes.
CRF = os.environ.get("CRF", "18")
PRESET = os.environ.get("PRESET", "slow")
# Seconds a layout must last before the screen changes.
MIN_SPAN = 2
NAME = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3})(?:-(.*))?\.(webm|mkv)$")


def log(msg):
    print(msg, flush=True)


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {r.stderr.strip()[-800:]}")
    return r.stdout


class Seg:
    def __init__(self, path, start, user):
        self.path, self.start, self.user = path, start, user
        self.video = self.audio = False
        self.width = self.height = 0
        self.dur = 0.0

    @property
    def end(self):
        return self.start + self.dur


def probe(seg):
    """Galene's files often lack a duration header, so read packet times instead."""
    out = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height",
               "-of", "csv=p=0", f"file:{seg.path}"])
    for line in out.split():
        kind, *size = line.split(",")
        if kind == "video":
            seg.video = True
            seg.width, seg.height = (int(x) for x in size) if all(x.isdigit() for x in size) else (0, 0)
        elif kind == "audio":
            seg.audio = True
    out = run(["ffprobe", "-v", "error", "-show_entries", "packet=pts_time,duration_time",
               "-of", "csv=p=0", f"file:{seg.path}"])
    first, last = None, 0.0
    for line in out.splitlines():
        p = line.split(",")
        try:
            t = float(p[0])
        except (ValueError, IndexError):
            continue
        d = float(p[1]) if len(p) > 1 and p[1] not in ("", "N/A") else 0.0
        first = t if first is None else min(first, t)
        last = max(last, t + d)
    seg.dur = max(0.0, last - (first or 0.0))


def sessions(segs):
    out = []
    for s in sorted(segs, key=lambda s: s.start):
        if out and s.start <= max(x.end for x in out[-1]) + IDLE:
            out[-1].append(s)
        else:
            out.append([s])
    return out


CAMERA = (4 / 3, 16 / 9, 3 / 4, 9 / 16)


def classify(session):
    """Galene's file names carry no stream label, so guess which videos are screen shares.

    Of two videos one person sends at once, the silent one is the share, else the later one: the
    camera comes with joining. A video in no camera aspect ratio is a share on its own.
    """
    for s in session:
        s.share = s.video and s.height > 0 and min(abs(s.width / s.height - r) for r in CAMERA) > 0.02
    for a in session:
        for b in session:
            # A replaced stream overlaps its successor by a second or so.
            if a is b or a.user != b.user or not (a.video and b.video) or min(a.end, b.end) - max(a.start, b.start) < 10:
                continue
            if a.audio != b.audio:
                (b if a.audio else a).share = True
            else:
                (a if a.start > b.start else b).share = True


def lanes(session):
    """One lane per person and kind; a person's overlapping streams of one kind get extra lanes."""
    classify(session)
    result = []
    for s in sorted(session, key=lambda s: s.start):
        for lane in result:
            if (lane["user"], lane["share"]) == (s.user, s.share) and lane["segs"][-1].end <= s.start + 0.5:
                lane["segs"].append(s)
                break
        else:
            result.append({"user": s.user, "share": s.share, "segs": [s]})
    seen = {}
    for lane in result:
        key = (lane["user"], lane["share"])
        seen[key] = seen.get(key, 0) + 1
        lane["label"] = lane["user"] if seen[key] == 1 else f"{lane['user']} ({seen[key]})"
    return result


def label(text, work, name, size, pos):
    if not os.path.exists(FONT):
        return ""
    f = work / f"{name}.txt"
    f.write_text(text)
    return f",drawtext=fontfile='{FONT}':textfile='{f}':fontsize={size}:{pos}"


def avatar(lane, i, tw, th, work):
    """The tile of a person without video: their initial in a circle, as galene-meet shows it."""
    out = work / f"avatar{i}.png"
    r = th * 0.17
    circle = lambda on, off: f"if(lte(hypot(X-W/2,Y-H/2),{r:.1f}),{on},{off})"
    f = (f"format=rgb24,geq=r='{circle(143, 35)}':g='{circle(185, 38)}':b='{circle(255, 46)}'"
         + label(lane["user"][:1].upper(), work, f"initial{i}", int(r),
                 "fontcolor=0x111318:x=(w-tw)/2:y=(h-th)/2"))
    run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=black:s={tw}x{th}",
         "-vf", f, "-frames:v", "1", f"file:{out}"])
    return out


def render_lane(lane, i, t0, total, work):
    """Every piece is placed at its absolute time on the person's tile, so short pieces never drift."""
    segs = lane["segs"]
    tw, th = (W, H) if lane["share"] else (W // 2, H // 2)
    cmd = ["ffmpeg", "-v", "error", "-y", "-threads", THREADS]
    for s in segs:
        # Galene's names contain ':', which ffmpeg would take for a protocol.
        cmd += ["-i", f"file:{s.path}"]
    cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{total:.3f}",
            "-i", f"file:{avatar(lane, i, tw, th, work)}"]
    f = [f"[{len(segs)}:v]setsar=1[bg0]",
         f"anullsrc=r=48000:cl=stereo,atrim=duration={total:.3f}[sil]"]
    v, audio = "bg0", ["[sil]"]
    for k, s in enumerate(segs):
        off = s.start - t0
        if s.video:
            f.append(f"[{k}:v]fps={FPS},scale={tw}:{th}:force_original_aspect_ratio=decrease,"
                     f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,"
                     f"setpts=PTS-STARTPTS+{off:.3f}/TB[v{k}]")
            f.append(f"[{v}][v{k}]overlay=eof_action=pass:enable='between(t,{off:.3f},{off + s.dur:.3f})'[bg{k + 1}]")
            v = f"bg{k + 1}"
        if s.audio:
            ms = int(off * 1000)
            f.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo,"
                     f"adelay={ms}|{ms}[a{k}]")
            audio.append(f"[a{k}]")
    f.append(f"[{v}]null[vout]")
    f.append(f"{''.join(audio)}amix=inputs={len(audio)}:normalize=0:duration=first[aout]")
    out = work / f"lane{i}.mkv"
    cmd += ["-filter_complex", ";".join(f), "-map", "[vout]", "-map", "[aout]",
            "-t", f"{total:.3f}", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
            "-c:a", "pcm_s16le", f"file:{out}"]
    run(cmd)
    return out


GAP = 12


def grid(ids, x, y, w, h, cols=None):
    """16:9 tiles in rows, the last row centred, like galene-meet's grid."""
    n = len(ids)
    if not n:
        return []
    cols = cols or math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    cw, ch = w / cols, h / rows
    tw = min(cw - GAP, (ch - GAP) * 16 / 9)
    th = tw * 9 / 16
    sw, sh = tw + GAP, th + GAP
    top = y + (h - rows * sh + GAP) / 2
    out = []
    for k, i in enumerate(ids):
        r, c = divmod(k, cols)
        left = x + (w - min(cols, n - r * cols) * sw + GAP) / 2
        out.append((i, int(left + c * sw) & ~1, int(top + r * sh) & ~1, int(tw) & ~1, int(th) & ~1))
    return out


def layout(ids, ls):
    """A screen share takes the stage with cameras in a column beside it, as in galene-meet's speaker view."""
    shares = [i for i in ids if ls[i]["share"]]
    cams = [i for i in ids if not ls[i]["share"]]
    if not shares or not cams:
        return grid(shares or cams, 0, 0, W, H)
    side = W // 4
    return grid(shares, 0, 0, W - side, H) + grid(cams, W - side, 0, side, H, cols=1)


def spans(ls, t0, frames):
    """Frame ranges with a fixed set of people on screen. Ranges under MIN_SPAN keep the layout before
    them, so a reconnect or a quick camera toggle does not reshuffle the screen."""
    cuts = {0, frames}
    for l in ls:
        for s in l["segs"]:
            cuts |= {min(frames, max(0, round((t - t0) * FPS))) for t in (s.start, s.end)}
    cuts = sorted(cuts)
    out = []
    for a, b in zip(cuts, cuts[1:]):
        mid = t0 + (a + b) / 2 / FPS
        key = tuple(i for i, l in enumerate(ls) if any(s.start <= mid < s.end for s in l["segs"]))
        out.append([a, b, key])

    def squash(xs):
        res = []
        for x in xs:
            if res and res[-1][2] == x[2]:
                res[-1][1] = x[1]
            else:
                res.append(x)
        return res

    out = squash(out)
    for j, x in enumerate(out):
        if x[1] - x[0] < MIN_SPAN * FPS and len(out) > 1:
            x[2] = out[j - 1][2] if j else out[1][2]
    return squash(out)


def render_span(files, tiles, ls, a, n, out, work):
    cmd = ["ffmpeg", "-v", "error", "-y", "-threads", THREADS]
    for i, *_ in tiles:
        cmd += ["-ss", f"{a / FPS:.4f}", "-i", f"file:{files[i]}"]
    f = [f"color=c=0x111318:s={W}x{H}:r={FPS}[b0]"]
    for j, (_, x, y, w, h) in enumerate(tiles):
        f.append(f"[{j}:v]scale={w}:{h},setsar=1[t{j}]")
        # Names go on after scaling, so every tile's name has the same size, as in galene-meet.
        tag = label(ls[tiles[j][0]]["label"], work, f"label{tiles[j][0]}", H // 40,
                    f"fontcolor=white:box=1:boxcolor=black@0.55:boxborderw=6:x={x + 10}:y={y + h}-th-16")
        f.append(f"[b{j}][t{j}]overlay={x}:{y}:eof_action=repeat{tag}[b{j + 1}]")
    cmd += ["-filter_complex", ";".join(f), "-map", f"[b{len(tiles)}]", "-frames:v", str(n), "-an",
            "-c:v", "libx264", "-preset", PRESET, "-crf", CRF, "-pix_fmt", "yuv420p",
            f"file:{out}"]
    run(cmd)


def merge(session, room, work):
    t0 = min(s.start for s in session)
    total = max(s.end for s in session) - t0
    ls = lanes(session)
    files = [render_lane(l, i, t0, total, work) for i, l in enumerate(ls)]
    parts = spans(ls, t0, round(total * FPS))
    with open(work / "parts.txt", "w") as lst:
        for k, (a, b, key) in enumerate(parts):
            p = work / f"part{k}.mkv"
            render_span(files, layout(key, ls), ls, a, b - a, p, work)
            lst.write(f"file '{p}'\n")
    cmd = ["ffmpeg", "-v", "error", "-y", "-threads", THREADS, "-f", "concat", "-safe", "0",
           "-i", f"file:{work / 'parts.txt'}"]
    for p in files:
        cmd += ["-i", f"file:{p}"]
    n = len(files)
    ain = "".join(f"[{i + 1}:a]" for i in range(n))
    cmd += ["-filter_complex", f"{ain}amix=inputs={n}:normalize=0,alimiter=limit=0.95[a]",
            "-map", "0:v", "-map", "[a]", "-t", f"{total:.3f}", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
    start = datetime.fromtimestamp(t0, timezone.utc).astimezone(OUT_TZ)
    out = work / f"{start:%Y-%m-%d %H.%M}.mp4"
    run(cmd + [f"file:{out}"])
    log(f"{room}: merged {len(session)} files, {n} tiles, {len(parts)} layouts, "
        f"{total / 60:.1f} min -> {out.name}")
    return out


def rclone(*args):
    run(["rclone", "--config", CONF, "--retries", "1", "--low-level-retries", "1", *args])


def remove(session):
    for s in session:
        s.path.unlink(missing_ok=True)


def fallback(session, room):
    """Upload the originals one by one, as the old scripts did; rclone move deletes each after its check."""
    for s in session:
        rclone("moveto", str(s.path), f"{REMOTE}{room}/{s.path.name}")
    log(f"{room}: uploaded {len(session)} original files instead")


def room_ready(files):
    newest = max(p.stat().st_mtime for p in files)
    return time.time() - newest > IDLE


def handle(room_dir):
    files = [p for p in room_dir.iterdir() if p.is_file() and NAME.match(p.name)]
    if not files or not room_ready(files):
        return
    segs = []
    for p in files:
        m = NAME.match(p.name)
        assert m
        start = datetime.strptime(m[1], "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=FILE_TZ).timestamp()
        s = Seg(p, start, m[2] or "?")
        try:
            probe(s)
        except RuntimeError as e:
            # Empty files come from streams that never sent data; other unreadable ones go up as they are.
            if p.stat().st_size == 0:
                p.unlink()
            elif UPLOAD:
                rclone("moveto", f"{p}", f"{REMOTE}{room_dir.name}/{p.name}")
            log(f"{room_dir.name}: cannot read {p.name}: {str(e)[:200]}")
            continue
        segs.append(s)
    room = room_dir.name
    for session in sessions(segs):
        usable = [s for s in session if s.dur > 0 and (s.video or s.audio)]
        if not usable:
            remove(session)
            log(f"{room}: dropped {len(session)} empty files")
            continue
        with tempfile.TemporaryDirectory(dir=WORK) as tmp:
            try:
                out = merge(usable, room, Path(tmp))
            except Exception as e:
                log(f"{room}: merge failed: {e}")
                if UPLOAD:
                    fallback(session, room)
                continue
            if not UPLOAD:
                shutil.move(str(out), WORK / f"{room} {out.name}")
                continue
            # A failed upload raises and keeps the originals for the next run.
            rclone("copyto", str(out), f"{REMOTE}{room}/{out.name}")
            remove(session)


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if SRC.is_dir():
            for room_dir in sorted(SRC.iterdir()):
                if room_dir.is_dir():
                    try:
                        handle(room_dir)
                    except Exception as e:
                        log(f"{room_dir.name}: {e}")


if __name__ == "__main__":
    sys.exit(main())
