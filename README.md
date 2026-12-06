# galene-compose

Deployment configuration and recording post-processor for running
[Galene](https://galene.org/) with [galene-meet](https://github.com/foss-for-all/galene-meet),
Caddy, Coturn, and Keycloak OIDC authentication.

## Components

- `recordings-merge.py`: detects finished Galene recording sessions, separates
  camera and screen-share streams, composes a 1080p grid/speaker MP4 with
  participant labels and mixed audio via `ffmpeg`, and uploads via `rclone`.
- `galene-merge.service`, `galene-merge.timer`: systemd units to run
  `recordings-merge.py` every five minutes.
- `jwks-sync.sh`: syncs RS256 signing keys from a Keycloak OIDC realm into the
  Galene group file (`groups/meet.json`).
- `data/config.json`, `groups/meet.json`, `galene-meet.env`: Galene and
  `galene-meet` configuration templates.
- `meet.caddy`: Caddy reverse proxy configuration.
- `turn/compose.yaml`, `turn/turnserver.conf`: Coturn TURN relay stack.

## Requirements

- Python 3.11+, `ffmpeg`, `ffprobe`, `rclone` (for `recordings-merge.py`)
- `curl`, `jq` (for `jwks-sync.sh`)
- Caddy, Docker Compose (for Coturn), and a built `galene-meet` bundle

## Usage

1. Adjust domain names, Keycloak realm URL, and server IPs in `data/config.json`,
   `galene-meet.env`, `jwks-sync.sh`, `meet.caddy`, and `turn/turnserver.conf`.
2. Start Coturn from `turn/`:

```sh
docker compose -f turn/compose.yaml up -d
```

3. Sync Keycloak JWKS keys into the Galene group file:

```sh
./jwks-sync.sh /opt/galene/groups/meet.json
```

4. Install `recordings-merge.py` to `/usr/local/bin/galene-recordings-merge` and
   enable `galene-merge.timer`, or test locally without uploading:

```sh
SRC=./recordings WORK=./work UPLOAD=0 ./recordings-merge.py
```

Key environment variables for `recordings-merge.py`: `SRC`, `WORK`, `CONF`,
`REMOTE`, `IDLE_MIN`, `FILE_TZ`, `OUT_TZ`, `FONT`, `THREADS`, `CRF`, `PRESET`,
`UPLOAD`.
