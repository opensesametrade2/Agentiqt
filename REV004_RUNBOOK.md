# AgentIQT REV004 — institutional hardening / controlled integration
Base: 5c54841 (REV003). Single-owner operations and paper pilot remain the supported scope.
No production action is implied by merging this change. No secrets are committed.

## Changes
* Opaque expiring server-side sessions, revocable logout, bounded login attempts and optional PBKDF2 password hashes. Existing raw bearer token is explicitly opt-in only; rotate it. Password hash takes precedence over legacy plaintext environment variable. Reverse proxy rate limits and TLS remain mandatory.
* Scheduler resilience, heartbeat status, restart recovery, persistent 1–100-symbol universe (standard letter-only symbols), rescan gate. Existing OPRA contract qualification, data credentials and strategy-independent order path retained. Stock SIP/OPRA entitlements still require live validation.
* Recovery on every startup; exiting recovery checks pinned broker identity and unresolved/open orders but does not arm routing. Paper order cancellation checks ownership and returns a request acknowledgement, not a terminal status. Check broker directly for emergencies or any existing live position; app kill/recovery do not liquidate or guarantee cancellation. No live autopilot. Manual live routing needs existing opt-in AND REV004_LIVE_APPROVED=YES; do not enable before all relevant gates and written approval.
* Additional daily equity loss and aggregate option exposure gates. Uses broker last_equity and greater of cost basis/market value for dedicated long-options positions; fails closed for unknown/mixed exposure. No claim of complete margin or portfolio Greeks risk model.
* Closed daily stock SMA crossover advisory scan; distinct from observed unusual options activity and from existing paper autopilot. No options buy/sell recommendation, no automatic external execution. Stock-only backtest uses next observed open, estimated fees/slippage via bps, no future bar execution; historical data quality and performance require independent validation.
* Durable advisory event/delivery outbox; one event per strategy/ticker/closed bar/side/period; TTL, explicit receipt, ambiguity suppresses blind retries. Discord observed flow remains separate. Android/AlertHubPro/OrderIQT adapters require receiver implementation; disabled by default. IBKR relay read-only; no direct broker order adapter.
* CI fixture tests and Docker smoke workflow; backup and deployment SHA smoke scripts. No automatic deployment to live.

## Upgrade steps
1. Merge only after code review and CI on the PR. Confirm source SHA. Use staging isolated from production and a dedicated paper account. Do not inherit a live broker mode. Secure existing .env and preserve database backup (script below).
2. Generate strong ADMIN_TOKEN and password; use `python scripts/hash_password.py` to create ADMIN_PASSWORD_HASH in secret manager. Keep ADMIN_PASSWORD empty when hash is set. Configure a TLS reverse proxy, restrict source network, enforce HTTPS, rate limits, admin access rules and secure backup storage. Confirm proxy forwards only trusted client identity (app uses ASGI remote address, not arbitrary request headers). Set ALLOW_LEGACY_ADMIN_TOKEN=NO.
3. Configure independent Alpaca data and paper credentials, expected account ID, SIP entitlement and OPRA entitlement. Set BROKER_MODE=paper, ENABLE_LIVE_MANUAL=NO, ENABLE_PAPER_AUTOPILOT=NO, REV004_LIVE_APPROVED=NO, all advisory relays disabled. Keep SQLite single-worker.
4. Before upgrade use `bash scripts/backup_db.sh /secure/backup/agent-before-rev004.sqlite3` on the host; verify backup privately. Record pinned previous SHA and image digest. Use reviewed checkout, `export BUILD_SHA=$(git rev-parse HEAD)`, `docker compose build && docker compose up -d`. Verify `bash scripts/smoke.sh http://127.0.0.1:8088 "$BUILD_SHA"`. Health proves process, not working market data.
5. Login; verify operations/recovery and broker identity. During market hours verify scan timestamp/quote freshness and raw provider data. Compare each candidate with source. Test missing key, 429, stale data, competing scan, restart and alert dedupe. Keep routing locked.
6. Conduct paper fill/exit/reject/partial fill/cancel/recovery drills, verify broker records; only then permit separate operator paper arming. Review existing 20 release gates. Do not mark open items closed without evidence.
7. For rollback: engage recovery (or broker-side controls if app unavailable), stop container, reconcile positions and open orders directly at broker; restore previously reviewed image/checkout and the prior database backup only after accounting for any post-backup broker activity (never discard unresolved order IDs). Verify integrity, SHA, credential settings, start locked; run smoke and reconcile. Do not automatically roll back an active trading process. Track backups and test restores offline.

## Relay contract (new; requires receiver acceptance)
HTTPS fixed server-side URLs, no credentials in browser. Android endpoint targets Android only; downstream service is responsible for FCM/device enrollment. AlertHubPro and OrderIQT must treat these as non-executable advisory observations.
* POST UTF-8 JSON: {"schema":"agentiqt.advisory.v1","event":{"id":"sha256","symbol":"SPY","side":"BUY","bar_date":"YYYY-MM-DD","strategy":"daily_sma_cross","confirmed_closed_bar":true,"execution_authority":false,...},"target":"android|alerthubpro|orderiqt","execution_authority":false}; Android includes platform="android".
* Headers: X-AgentIQT-Signature = sha256=HMAC-SHA256(secret, exact raw JSON body), Idempotency-Key = event.id. Receiver validates signature, freshness, deduplicates, never routes orders, returns {"accepted":true,"event_id":"same id","receipt_id":"receiver id"}. Unknown/no receipt is not retried automatically. Configure only after test receipt and explicit authorization.
* IBKR_READONLY_RELAY_URL: HTTPS GET with bearer secret; approved relay returns {"schema":"agentiqt.ibkr.readonly.v1","as_of":"ISO UTC","currency":"USD","equity":123,"cash":45,"positions":[{"symbol":"AAPL","quantity":1,"market_value":78}]}. Reject stale (>60s) data. No native TWS connection or orders in AgentIQT.

## Acceptance status
Local fixture/HTTP tests and syntax checks are evidence for code only. Docker workflow, production credentials, deployed SHA, provider entitlements, Android delivery, receiver integration, paper fills, risk calibration, security review, and actual backup/restore remain unverified. No live route or trade authorized by this patch.

## Audit corrective actions (register of 2026-12-20)
Built and tested with fixtures only. Nothing here sends an alert, places an order or changes a strategy threshold.

### New settings and their defaults
| Setting | Default | Effect |
|---|---|---|
| `OBSERVATION_ONLY` | `true` | Every submit / cancel / arm path refuses (HTTP 409) and the Alpaca adapter builds no order or cancel request. Only the exact value `false` restores paper routing; that needs owner sign-off first. |
| `DISCORD_WEBHOOK_URL_FLOW`, `DISCORD_WEBHOOK_URL_ADVISORY` | empty | One webhook per purpose. Empty = fall back to `DISCORD_WEBHOOK_URL` (both routes then report `shared_with_other_route: true`). |
| `ALERT_ROUTE_ENVIRONMENT` | `production` | `test` prefixes every Discord message with `[TEST]`. Any other word refuses to send. |
| `ADVISORY_DELIVERY_ENABLED` | `false` | Advisory delivery authorisation, separate from `ADVISORY_SCAN_ENABLED` and from the manual scan button. |
| `ADVISORY_DELIVERY_INTERVAL_SECONDS` / `_BATCH` / `ADVISORY_TTL_SECONDS` | 30 / 20 / 300 | Delivery worker cadence, rows per pass, signal lifetime. |
| `SCAN_BUDGET_SECONDS` | `300` | A cycle that runs longer stops, names the symbols it did not reach, is `partial` and publishes nothing. `0` disables. |
| `SCAN_CHUNK_SIZE` | `0` | `0` = whole universe every cycle. `N` = N symbols per cycle in rotation; a chunk is never recorded as a complete scan. |
| `OBSERVER_USERNAME`, `OBSERVER_PASSWORD_HASH` | empty | Read-only account: every POST except logout answers 403. |
| `TRUSTED_PROXY_IPS` | empty | Socket IPs of our own reverse proxy; only then is `X-Forwarded-For` used for the login throttle. |
| `WEB_CONCURRENCY` | `1` | Any other value refuses to start (sessions and locks are in-process). |
| `PROVIDER_READ_RETRIES` | `1` | Extra attempts for plain GET reads after 429 / 5xx / timeout. Writes are attempted once. |
| `AI_DAILY_CALL_LIMIT` | `200` | Paid model calls per ET day. |
| `NEWS_STALE_HOURS` | `72` | Age after which a news item is labelled stale. |

### Alert routing policy (unchanged, now recorded)
- Observed option activity: after a complete scan, the two best-ranked ideas of that scan are the only candidates;
  a contract is announced at most once per ET day. This is **not** a cap of two alerts per day, and two contracts that
  were already announced keep the next-ranked ones from being considered in that scan. `/api/status.last_publish`
  shows, per scan, how many candidates were sent and why each other one was not (`already_alerted_today`,
  `stale_quote_at_publish`, `spread_at_publish`, `quote_unavailable_at_publish`, `idea_aged_out`, `not_actionable`).
  Changing the candidate rule or adding a daily cap is an owner decision and was not made here.
- Advisory signals: any symbol that cannot be evaluated suppresses every signal of that pass (`advisory_status.policy`).
  An outbox row is created for each enabled route, including a route enabled later while the signal is still inside its
  TTL. A row past the TTL is `expired` with a reason (`ttl_expired`, `delivery_not_authorised`, `route_disabled`); it is
  never replayed. One send attempt per row: anything short of a matching receipt is `delivery_unknown`, not retried.

### Relay contract additions (`agentiqt.advisory.v1`, additive)
- The signed body now carries `sent_at` (ISO-8601 UTC). A receiver should reject a body older than its tolerance.
- A receiver may add `device_receipt_id` to its answer (Android only). It is stored in `outbox.device_receipt`,
  apart from the acceptance `receipt`; acceptance is never shown as device delivery.
- `tests/receiver_contract.py` is a reference receiver for IT to compare a real receiver against.

### Live checks after deploy (read-only)
1. `GET /healthz` shows the new `build_sha`.
2. Signed in: `GET /api/status` shows `observation_only: true`, `routes`, `providers`, `auth`, `coverage`, `last_publish`.
3. `GET /api/operations` shows `advisory.delivery_authorised: false` and both advisory heartbeats.
4. `POST /api/kill {"enabled":false}` after exiting recovery answers 409 `observation-only mode` (no broker call is made).

