#!/usr/bin/env bash
# Run from the trusted target checkout. No host ports, external network or persistent Caddy writes.
set -euo pipefail
stage=$(realpath "${1:?staged project required}")
vpn_image=${2:?prepared VPN image required}
caddy_image=${3:?prepared Caddy image required}
script=$(realpath "$(dirname "$0")/migration_preview.py")
umask 077
scratch=$(mktemp -d)
container=""
cleanup() {
    if [[ -n "$container" ]]; then docker rm -f "$container" >/dev/null 2>&1 || true; fi
    rm -rf -- "$scratch"
}
trap cleanup EXIT
mkdir "$scratch/data"
cp -a "$stage/data/caddy/." "$scratch/data/"
container=$(docker run -d --network none --read-only --tmpfs /tmp --tmpfs /config \
    --cap-drop ALL --cap-add NET_BIND_SERVICE --security-opt no-new-privileges --log-driver none \
    --env-file "$stage/.env" -v "$scratch/data:/data" -v "$stage/Caddyfile:/etc/caddy/Caddyfile:ro" \
    -v "$stage/site:/srv/site:ro" "$caddy_image")
docker run --rm --network "container:$container" --read-only --tmpfs /tmp --cap-drop ALL \
    --security-opt no-new-privileges --env-file "$stage/.env" -e DATA_DIR=/data \
    -v "$stage/data:/data:ro" -v "$stage/data/certs:/certs:ro" -v "$script:/srv/scripts/migration_preview.py:ro" \
    "$vpn_image" python /srv/scripts/migration_preview.py --tls
