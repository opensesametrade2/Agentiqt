#!/usr/bin/env bash
set -euo pipefail
base=${1:-http://127.0.0.1:8088}
expected=${2:?Usage: bash scripts/smoke.sh BASE_URL EXPECTED_SHA}
actual=$(curl --fail --silent --show-error --max-time 10 "$base/healthz" | python -c 'import json,sys;r=json.load(sys.stdin);assert r["process"]=="ready" and r["revision"]=="REV005";print(r["build_sha"])')
test "$actual" = "$expected" || { echo "Build SHA mismatch" >&2; exit 1; }
test "$(curl --silent --max-time 10 -o /dev/null -w '%{http_code}' "$base/api/status")" = 401
echo "Process, build SHA, unauthenticated API gate verified. External providers and trading NOT verified."
