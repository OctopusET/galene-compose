#!/bin/bash
# Copy the Keycloak realm RS256 signing keys into authKeys of the Galene group file.
set -euo pipefail

CERTS=https://sso.fossforall.org/realms/fossforall/protocol/openid-connect/certs
GROUP=${1:-/opt/galene/groups/meet.json}

# Galene reads the file as its owner. A copy written by another user locks it out.
if [ ! -O "$GROUP" ]; then
	echo "run as the owner of $GROUP" >&2
	exit 1
fi

keys=$(curl -fsS --max-time 30 "$CERTS" | jq -ce '
	[.keys[] | select(.use == "sig" and .alg == "RS256") | {kty, alg, use, kid, n, e}]
	| sort_by(.kid)
	| if length == 0 then error("no RS256 signing key in realm certs") else . end')

tmp=$(mktemp "$(dirname "$GROUP")/.meet.json.XXXXXX")
trap 'rm -f "$tmp"' EXIT
jq --argjson k "$keys" '.authKeys = $k' "$GROUP" >"$tmp"

if cmp -s "$tmp" "$GROUP"; then
	exit 0
fi
# rename is atomic, so Galene never reads a half-written file.
mv -f "$tmp" "$GROUP"
echo "authKeys: $(jq -r '[.[].kid] | join(" ")' <<<"$keys")"
