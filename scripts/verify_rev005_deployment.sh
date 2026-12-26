#!/usr/bin/env bash
# READ ONLY. Run on authorised VPS from the reviewed AgentIQT git checkout.
# No deploy, no restart, no broker request, no webhook, no auth attempts.
set -euo pipefail
expected=${1:?Usage: bash scripts/verify_rev005_deployment.sh FULL_DEPLOYED_COMMIT_SHA [PUBLIC_BASE_URL]}
public=${2:-https://agentiqt.com}
[[ "$expected" =~ ^[0-9a-f]{40}$ ]] || { echo "Full 40-character commit SHA required" >&2; exit 2; }
test "$(git rev-parse HEAD)" = "$expected" || { echo "Checkout SHA mismatch" >&2; exit 2; }
test -z "$(git status --porcelain --untracked-files=no)" || { echo "Tracked worktree changes; provenance unverified" >&2; exit 2; }
cid=$(docker compose ps -q agentiqt)
test -n "$cid" || { echo "AgentIQT container missing" >&2; exit 2; }
docker inspect --format 'Image={{.Image}} Status={{.State.Status}} StartedAt={{.State.StartedAt}}' "$cid"
bash scripts/smoke.sh http://127.0.0.1:8088 "$expected"
bash scripts/smoke.sh "$public" "$expected"
docker compose exec -T agentiqt python - --locked < scripts/rev005_runtime_audit.py
echo "Read-only preflight passed. This does NOT close external release gates or authorize execution."
