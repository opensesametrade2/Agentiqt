#!/bin/sh
# Guard for the production docker-run env file: every key production depends on
# must be present, so a container recreate can never again silently drop a
# feature flag. (26 Dec 2026: a recreate lost FLOW_SIGNALS_ENABLED / OW_API_KEY /
# OW_API_URL and the market-wide option flow panel went blank for hours.)
#
# Usage: scripts/check_env.sh <envfile>
# Exit 0 = complete. Exit 1 = gaps, each listed on stdout as "ENVCHECK: ...".
set -u
f="${1:?usage: check_env.sh <envfile>}"
[ -r "$f" ] || { echo "ENVCHECK: cannot read $f"; exit 1; }
REQUIRED="ADMIN_PASSWORD ADMIN_TOKEN ADMIN_USERNAME ADVISORY_DELIVERY_ENABLED ADVISORY_SCAN_ENABLED AI_MAX_TOKENS ALERT_ROUTE_ENVIRONMENT ALLOW_LEGACY_ADMIN_TOKEN ALPACA_BROKER_KEY ALPACA_BROKER_SECRET ALPACA_DATA_KEY ALPACA_DATA_SECRET BROKER_MODE DB_FILE DISCORD_ENABLED ENABLE_LIVE_MANUAL ENABLE_PAPER_AUTOPILOT EXPECTED_BROKER_ACCOUNT_ID FLOW_DELIVERY_ENABLED FLOW_SIGNALS_ENABLED FMP_API_KEY MAX_ACCOUNT_OPTION_DEBIT_PCT MAX_CONTRACTS MAX_DAILY_DEBIT MAX_DAILY_EQUITY_LOSS_PCT MAX_ORDER_DEBIT OBSERVATION_ONLY OPENAI_API_KEY OPENAI_BASE_URL OPENAI_EXTRA_BODY OPENAI_MODEL OW_API_KEY OW_API_URL REV004_LIVE_APPROVED SCAN_CHUNK_SIZE SCAN_ENABLED SCAN_INTERVAL_SECONDS SESSION_TTL_SECONDS STOCK_FEED WATCHLIST WEB_CONCURRENCY"
rc=0
for k in $REQUIRED; do
  grep -q "^$k=" "$f" || { echo "ENVCHECK: missing $k"; rc=1; }
done
flow=$(sed -n 's/^FLOW_SIGNALS_ENABLED=//p' "$f" | tail -1 | tr '[:upper:]' '[:lower:]')
if [ "$flow" = "true" ]; then
  for k in OW_API_KEY OW_API_URL; do
    v=$(sed -n "s/^$k=//p" "$f" | tail -1)
    [ -n "$v" ] || { echo "ENVCHECK: FLOW_SIGNALS_ENABLED=true but $k is empty"; rc=1; }
  done
fi
[ "$rc" -eq 0 ] && echo "ENVCHECK: OK ($(grep -c '^[A-Z_]*=' "$f") vars)"
exit $rc
