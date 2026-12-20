#!/usr/bin/env bash
# Builds the production image and starts it with FIXTURE settings only (no provider key, scanner off).
# Checks: non-root user, one worker, health + build sha, UI assets, private API closed, fixture login works,
# observation-only lock is on. Used by CI and runnable locally: bash scripts/image_smoke.sh
set -euo pipefail
sha=$(git rev-parse --short HEAD 2>/dev/null || echo fixture)
tag=agentiqt-smoke:$sha; name=agentiqt-smoke-$$; port=${SMOKE_PORT:-18488}
docker build -q --build-arg BUILD_SHA="$sha" -t "$tag" . >/dev/null
cleanup(){ docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run -d --name "$name" --read-only --tmpfs /tmp --tmpfs /data:uid=999,gid=999 --cap-drop ALL --security-opt no-new-privileges:true \
  -p 127.0.0.1:$port:8000 -e ADMIN_TOKEN=fixture-token-0123456789-0123456789-0123456789 -e ADMIN_USERNAME=fixture@example.test \
  -e ADMIN_PASSWORD=fixture-password-not-a-secret -e SCAN_ENABLED=false -e ADVISORY_SCAN_ENABLED=false -e DISCORD_ENABLED=false \
  -e BROKER_MODE=paper "$tag" >/dev/null </dev/null
base=http://127.0.0.1:$port
for i in $(seq 1 40); do curl -fsS --max-time 2 "$base/healthz" >/dev/null 2>&1 && break; sleep 0.5; done
health=$(curl -fsS --max-time 5 "$base/healthz")
echo "healthz: $health"
echo "$health" | python3 -c 'import json,sys;r=json.load(sys.stdin);assert r["process"]=="ready" and r["revision"]=="REV004" and r["build_sha"]==sys.argv[1],r' "$sha"
user=$(docker exec "$name" id -u </dev/null); test "$user" != 0 || { echo "container runs as root" >&2; exit 1; }
cmd=$(docker inspect --format '{{json .Config.Cmd}}' "$name"); echo "$cmd" | grep -q '"--workers","1"' || { echo "not a single worker: $cmd" >&2; exit 1; }
for asset in / /app.js /errors.js /style.css; do test "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$base$asset")" = 200 || { echo "asset $asset missing" >&2; exit 1; }; done
test "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$base/api/status")" = 401
token=$(curl -fsS --max-time 10 -H 'Content-Type: application/json' -d '{"username":"fixture@example.test","password":"fixture-password-not-a-secret"}' "$base/api/login" | python3 -c 'import json,sys;print(json.load(sys.stdin)["token"])')
curl -fsS --max-time 10 -H "Authorization: Bearer $token" "$base/api/status" | python3 -c 'import json,sys;r=json.load(sys.stdin);assert r["observation_only"] is True and r["kill"] is True and r["mode"]=="paper",r;print("status: observation_only",r["observation_only"],"kill",r["kill"],"mode",r["mode"])'
echo "image smoke ok: uid=$user single worker, sha=$sha, assets served, private API closed, fixture login works. No provider was called."
