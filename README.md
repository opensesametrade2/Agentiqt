# REV005 production completion

See [REV005_RUNBOOK.md](REV005_RUNBOOK.md) for the current controlled release and live acceptance. REV003/REV004 notes below are historical; preserve existing integrations and execution locks.

# AgentIQT REV004 — current revision

REV004 is the deployed revision. Sign-in is by **email and password** (`ADMIN_USERNAME` + `ADMIN_PASSWORD_HASH`,
made with `scripts/hash_password.py`); the REV003 access-token sign-in described further down is off unless
`ALLOW_LEGACY_ADMIN_TOKEN=YES`. Operations, flags and the audit corrective actions are in
[REV004_RUNBOOK.md](REV004_RUNBOOK.md); release gates are in [RELEASE_GATES.md](RELEASE_GATES.md).

Defaults that matter (all in `.env.example`):
- `OBSERVATION_ONLY=true` — no order, cancel or arm path works, at the broker adapter itself.
- `ADVISORY_DELIVERY_ENABLED=false` — advisory signals are scanned and queued but not sent.
- `BROKER_MODE=paper`, `ENABLE_LIVE_MANUAL=NO`, `REV004_LIVE_APPROVED=NO`, `ENABLE_PAPER_AUTOPILOT=NO`.
- Optional read-only observer account: `OBSERVER_USERNAME` + `OBSERVER_PASSWORD_HASH`.

Local tests: `python -m pytest tests -q` (Python 3.12, `requirements.txt` + `requirements-dev.txt`) and
`node --test tests/web/errors.test.mjs`. Every provider response in the tests is a fixture.

The text below is the original REV003 description, kept for scope and history.

---

# AgentIQT REV003 — integration pilot for IT deployment

This is a server-backed implementation, not a hosted demo and not a verified production trading system. It does not contain provider credentials or synthetic trade recommendations. No external API calls, real trades, Docker deployment, or live Discord delivery have been performed in the build environment. The previous AgentIQT Sites registration has no published version; this package is an independent VPS deployment candidate.

## Included
- FastAPI/SQLite single-owner web dashboard with authenticated API, live connection and scan status, option contract table, AI research, broker views, and audit.
- Alpaca stock SIP (or intentionally selected IEX) and explicit OPRA option snapshots, contract metadata, daily historical option bars. No automatic fallback to indicative options data. It polls REST and is not streaming tick-by-tick. A bounded default watchlist is scanned; up to three calls and three puts per ticker are shortlisted by absolute delta near 0.50. It is not a full-market sweep/block/tape classifier.
- Option contract current session volume compared against median of up to 20 prior *observed full sessions*, with at least 10 observed sessions. No imputation of missing bars. Gross estimated traded notional = aggregate volume × VWAP × 100. It is NOT directional net premium, opening order detection, or institutional identity. Provider daily bar availability/current session behavior needs live validation.
- Deterministic liquidity, DTE, volume/OI, premium, delta, quote freshness, standard multiplier/size, and quote spread gates. Partial scan errors invalidate all candidates. An idea marked stale after 120 seconds cannot be routed; execution revalidates a new quote, account, RTH and exposure.
- FMP headlines (timestamp and source URL) plus Alpaca daily close context, separate SCOUT/FLOW/ATLAS/GUARD model calls through OpenAI Responses, evidence-bound Ask AI. AI output is informational and **never** order authority. Agents run on demand to control cost; no model-consensus buy/sell strategy is implemented.
- Discord webhook optionally sends **observed activity** alerts, not BTO signals. Persistent dedupe by date/contract; ambiguous delivery is never automatically retried.
- Real Alpaca paper broker adapter and opt-in manual live route for standard long single-leg options only. Per-order and daily debit caps, 1% max-loss ceiling, account ID pin, owned-position check, market clock, preview expiry, explicit submit confirmation, durable client order IDs, broker acknowledgement not treated as fill, reconcile ambiguous submissions. This is no substitute for broker-level risk and aggregate portfolio controls.
- Optional **paper-only** autopilot pilot on a dedicated account: max 1 contract/session; entries use a fresh qualified scan, exits use confirmed entry fill price and illustrative 20% stop / 40% target / 60-minute timer or near-expiry guard. Exits are limit orders; there is NO guarantee of execution. Pending or uncertain orders block additional orders. Operator must reconcile pending/partial fills, and monitor broker directly at all times. Auto mode hard-blocks live routing. Kill switch engages on every startup, blocks all app orders (including exits), and does NOT cancel existing orders/liquidate positions. Manual routing through the app is disabled while paper autopilot is configured.
- Broker API positions, order status, and account balances are shown as returned by the broker; no simulated fills are presented as actual.

## Install on an authorized VPS (IT)
1. Use a clean directory; install current Docker Engine & Compose. Copy .env.example to .env and restrict permission (chmod 600 .env). Set ADMIN_TOKEN to a random secret (32+ characters). Generate with Python secrets.token_urlsafe(48). Provision data and brokerage credentials separately using the host's secret management; do not paste secrets into a chat, repository, website source, or browser URL.
2. Select a paid Alpaca data entitlement with OPRA and SIP if available. Use a **dedicated paper** brokerage account with options permission. Set ALPACA_DATA_KEY/SECRET and ALPACA_BROKER_KEY/SECRET separately, EXPECTED_BROKER_ACCOUNT_ID to the actual paper account ID. Configure optional FMP_API_KEY, OPENAI_API_KEY, OPENAI_MODEL, DISCORD_WEBHOOK_URL. Leave DISCORD_ENABLED=false until you have an independent test channel. Leave BROKER_MODE=paper, ENABLE_LIVE_MANUAL=NO, ENABLE_PAPER_AUTOPILOT=NO for initial testing.
3. From package root: docker compose build && docker compose up -d. The service binds host loopback 127.0.0.1:8088. Verify docker compose ps and curl http://127.0.0.1:8088/healthz. Review docker compose logs. The process runs one worker, with a persistent volume. Do not scale multiple workers or replicas with this SQLite coordinator.
4. Configure a TLS reverse proxy on your authorized domain (e.g. your own AgentIQT subdomain), rate limiting, strong access controls, backups, alerts, and firewall. Do not directly expose the internal port. Before internet publication conduct security review; current app is single-admin bearer-token access, not a subscriber SaaS. Use a secret manager/access proxy for production.
5. Open the authorized HTTPS URL and authenticate with the server access token, which is held in browser memory only. Verify status, data-provider tiers, and test the actual data during RTH. Read the broker account in the UI, verify account ID, option trading level, and buying power. Production order routing starts locked and stays locked if checks fail.
6. Follow RELEASE_GATES.md. Never set ENABLE_LIVE_MANUAL until explicit owner sign-off after paper acceptance; the app is not validated for live operation. Do not enable paper autopilot until manual paper fills, rejects, cancellations, partial fills, stale data, restart, and paper exit test cases are verified. Use a dedicated paper account for autopilot; its state must match broker positions exactly.
7. For local tests, use Python 3.12, install requirements.txt plus httpx, then python -m unittest discover -s tests -v. All provider test responses are fixtures, not live credentials. Node syntax check: node --check web/app.js.

## Scope boundaries and production gaps
- No GitHub AgentIQT repository was found in the connected installations at build time. No code was pushed or deployed to a VPS. There is no live URL for this package yet.
- One provider and limited underlyings, one single-leg long options adapter, no equities order route, no live autonomous routing, no IBKR/SnapTrade/Schwab integration, and no OrderIQT/AlertHubPro adapter without their authenticated interface contract. The existing REV002 design is retained separately; REV003 uses an operational dashboard without fixture quotes.
- No websocket capture, signed-aggressor flow classification, completed-trade attribution, strategy backtest, regulated subscriber entitlement, billing, full multi-user separation, chart pattern classifier, portfolio Greeks, multi-leg support, exchange corrections replay, or high-availability orchestration. There is no claimed profitability.
- Release blocks: risk budget and alerts need backtesting/review, provider availability/permissions verified end-to-end, total portfolio exposure and fee/slippage handling, broker-authoritative cancellation/partial execution/expiration reconciliation, independent live monitoring, loss limits, recovery drill, and documented operator sign-off. Current thresholds and exit assumptions are illustrative engineering defaults, not investment recommendations.
- API/UI tests include mocked order paths; no browser or Docker integration test was run. No broker order was sent. No production secrets were accessed. Running the package is not the same as approving live trading.

## Official API interfaces consulted
- https://docs.alpaca.markets/us/reference/optionchain
- https://docs.alpaca.markets/us/reference/optionsnapshots
- https://docs.alpaca.markets/us/reference/optionbars
- https://docs.alpaca.markets/us/reference/get-option-contract-symbol_or_id
- https://docs.alpaca.markets/us/reference/get-options-contracts
- https://docs.alpaca.markets/us/reference/stocklatestquotes-1
- https://docs.alpaca.markets/us/reference/stockbars
- https://docs.alpaca.markets/us/reference/getclock
- https://docs.alpaca.markets/us/reference/postorder
- https://docs.alpaca.markets/us/docs/options-orders
- https://site.financialmodelingprep.com/developer/docs/stable/stock-news
- https://developers.openai.com/api/reference/resources/responses/methods/create

## REV004 upgrade
See [REV004_RUNBOOK.md](REV004_RUNBOOK.md) for the current controlled migration, security, operational safety, new advisory/relay and backtesting scope. This supersedes the old login and startup guidance above. All external release gates remain open pending evidence.
