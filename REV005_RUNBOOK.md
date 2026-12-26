# AgentIQT REV005 — production completion, IT-controlled release

## Combined review of December 25, 2026

Apply the consolidated review diff once to `20b80c47abaf13a18821e828ed13fa9936280f43`.
It incorporates PR #2 at `c3b3d58763db76b05a32b361a9cdf10ae2c7d911` and keeps the Strategy Draft form.
Do not layer PR #2 or the earlier patch on top. The public health check on December 25 returned
REV004 and the short build identifier `20b80c4`. Recheck the deployed revision independently.

Flow delivery checks the session again after quote refresh and reservation, including any earlier close
given by the market clock. A cutoff during reservation leaves a suppressed record for the day without
a network attempt. The advisory worker limits each batch to enabled routes. Pending rows on a disabled
route retain their existing expiration and backfill policy. The deployment verifier requests the
`--locked` initial rollout profile. Run the standalone audit without that flag for later diagnostics.
A diagnostic pass by itself cannot certify initial lock settings.

## Implemented changes
- Full-universe scan completeness is distinct from rotating chunks. A clean rotating chunk becomes
  `rotating_complete`, and cannot send full-universe flow alerts or become actionable for a new buy.
  Existing ideas remain visible for research; rotation cursor timestamps mean attempted coverage, not success.
  The last-ticker budget overrun is partial and cannot publish. Existing market-data gates unchanged.
- Review the ranked list until up to two NEW, eligible, fresh candidates have been attempted per complete
  scan. Deduped, stale and unsuitable rows are skipped; one attempt per ET day per contract, including
  ambiguous/failed attempts. No new daily cap. No change to ranking formula, liquidity, delta, DTE, OI,
  spread or session limits. This intentionally changes the former "first two only" policy.
- Publication records separate attempted, delivered (with receipt), unknown and suppressed;
  legacy `sent` now equals confirmed delivery, never number attempted. Same for advisory batches.
  Existing legacy delivery records without message IDs remain unverified, not retroactively certified.
- Separate production and test webhook variables; no fallback to production in test mode, cross-environment
  webhook ID collision rejected; if both production routes enabled they must not share one webhook ID.
  Single production flow legacy fallback preserved. A distinct webhook ID is not proof of distinct Discord
  channel: IT must verify channel IDs privately. Dedicated test receivers for Android/AlertHubPro/OrderIQT
  are NOT implemented; test environment denies those relays, production signed contracts unchanged.
- DB delivery environment pinned, schema revision 5, prior data preserved. Test requires a new isolated DB,
  not the existing production DB. Test mode unconditionally locks broker adapter. Observation-only remains
  default; no new execution enablement. Manual stock advisory scan only queues; authorised worker sends.
- Operations UI shows attempts/receipts and failure reason; split Discord provider visibility, full-universe
  denominator, explicit observation-only lock, REV005/full build SHA. Deployment smoke verifies full SHA.
- Read-only deployment evidence collector and offline backup integrity verification included.

## 0 — Apply only on a reviewed branch at the pinned base
Do not reinstall REV003/004 packages. Create an IT review branch at the pinned commit, use the supplied
unified Git patch, run tests and CI. If main advanced, stop and reconcile via reviewed rebase; never force
apply or overwrite production. Open PR, confirm no secrets, no environment/default lock changes.

## 1 — Stage first, fully isolated
- Back up production DB using original `scripts/backup_db.sh` (operator approved, restricted storage).
  Record source SHA, running image digest, and backup SHA-256. Verify offline copy using
  `python scripts/verify_backup_copy.py /secure/backup.sqlite3`. An integrity check is not a restore drill.
- Run fixture tests, then CI image smoke. Start staging with separate volumes, separate host/port,
  no production broker/market/AI keys and all delivery disabled. If test Discord acceptance is later
  explicitly approved, use isolated test DB and unique secure TEST webhook connected to an actual
  private test channel, not merely a new webhook ID on a production channel.
- Review migration against offline copy of production DB in a *production-mode but isolated/no-egress*
  fixture container. Do not use test-mode on a production DB copy. Check counts/tickets/receipts before
  and after; prior unknown or sending rows stay unknown; no replay. Never restore over a live broker state.

## 2 — Production deployment (IT authorization required; not done by this patch)
Before any deployment: confirm dedicated paper account and no unresolved/open orders via read-only broker
reconciliation; keep existing emergency broker-side controls. Lock configuration:
```
BROKER_MODE=paper
OBSERVATION_ONLY=true
ENABLE_LIVE_MANUAL=NO
REV004_LIVE_APPROVED=NO
ENABLE_PAPER_AUTOPILOT=NO
ALLOW_LEGACY_ADMIN_TOKEN=NO
WEB_CONCURRENCY=1
ALERT_ROUTE_ENVIRONMENT=production
SCAN_ENABLED=true
SCAN_CHUNK_SIZE=0
STOCK_FEED=sip
DISCORD_ENABLED=false
ADVISORY_DELIVERY_ENABLED=false
```
Use protected .env and a strong password hash; never copy example over existing secrets. Configure dedicated
Alpaca data SIP/OPRA entitlements separately from paper broker, pin account ID, validate FMP/model/receivers
without exposing tokens. Enable existing delivery routes only after the owner approves each channel; no
forced alert merely to prove delivery. Scan may produce zero candidates legitimately.

After PR merge and CI success, IT records **full merged SHA** and separately approved rollout:
`export BUILD_SHA=$(git rev-parse HEAD)`; `docker compose build`; review resulting image ID;
`docker compose up -d`. These commands are a runbook, not executed or triggered by this patch.
Verify from the authorised VPS:
```bash
bash scripts/verify_rev005_deployment.sh "$(git rev-parse HEAD)" https://agentiqt.com
```
It prints the container image ID. Compare it independently with the approved image digest.
The verifier checks tracked source, local and public health, full SHA, private API denial,
flags and read-only SQLite counts. A failure is a stop condition; never change flags just to pass.
A successful run does not prove authenticated login, data freshness or delivery.
If public SHA is old but local is correct, IT checks reverse-proxy upstream/container and DNS/LB routing;
do not mark deployment verified merely because GitHub live branch or tag points to the new commit.

## 3 — First eligible session acceptance
Use the next eligible regular session confirmed by the exchange calendar and broker clock.
Check signed-in GET /api/status, /api/scan-cycles, /api/alerts, /api/operations, /api/advisories.
Do not POST scans, test signals, orders, cancels or enable execution as part of this read-only audit.
Verify:
1. Successful approved-user login, observer role denies state changes, logout works; TLS/firewall/rate
   limits and correct trusted proxy; no secrets exposed. CI fixture is not a real account login.
2. Scanner alive and complete, coverage matches universe, source quote age and current session bar,
   406/429/timeout/errors and rejection histogram. Clean rotating chunks are research-only.
   If no candidate qualified, record this truthfully (not a delivery failure).
3. For a natural eligible alert in an already approved enabled route, match local event key,
   receipt ID and resolved timestamp to actual message/channel. A successful HTTP response without
   matching ID is unknown, not delivered; failed/ambiguous attempts are never replayed blindly.
4. SIP stock and OPRA option data entitlement evidence, fresh timestamp and full pages; current option
   daily bar and VWAP; FMP source timestamp/provider plan; approved OpenAI response logs and cost caps.
5. Real Android receiver acceptance and separate handset receipt; AlertHubPro/OrderIQT validate exact-body
   HMAC, timestamp, event ID, idempotency, non-executable advisory. IBKR is read-only relay, not native TWS;
   verify fresh redacted existing snapshot. Keep disabled unless independently accepted.
6. Recovery lock, pinned paper identity and full broker inventory; reconcile unknown tickets and reconcile
   before any future trading drill. No actual order or cancellation authorized.
7. On isolated backup copy test restore and restart (locked), document emergency broker-side controls,
   preserve unresolved IDs and append-only history. Review security/SLA, strategy backtest calibration
   and all G01–G20 evidence in RELEASE_GATES.md. Owner sign-off required for any execution.

## 4 — Rollback
If release verification fails, stop and investigate. Keep execution locked and check broker directly.
Record the old image digest and source revision. Revert the reviewed PR if needed; deploy previous **reviewed**
image only with IT authorization. Schema changes additive but don't run old schema code on active REV005 data
without a reviewed migration/restore plan. Never discard broker lifecycle records by restoring stale data.
Restore only after reconciling post-backup external activity; verify health, private API denial, recovery,
inventory and no replay. No automatic rollback or deploy script supplied.

## Open gates
All 20 external gates remain open; CI/fixtures test implementation only. No real API calls, messages,
deployments or executions were performed in building this patch. A staging/production owner must supply
redacted evidence and separate approval for live order routing.
