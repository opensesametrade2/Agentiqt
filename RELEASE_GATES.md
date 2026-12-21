# Release gate — mandatory IT acceptance

Status at delivery: local fixture tests only; all external checks OPEN.
Do not enable live manual routing before owner approval; live autopilot is not implemented.

| ID | Acceptance evidence | Status |
|---|---|---|
| G01 | Source checksum, deployed commit and build reproducibility | OPEN |
| G02 | HTTPS, firewall, authentication, secret rotation and access audit | OPEN |
| G03 | Dedicated Alpaca market-data entitlement OPRA and SIP, current quote timestamps, no fallback | OPEN |
| G04 | Daily option bar current-session updates, timestamps, VWAP and contract metadata verified | OPEN |
| G05 | Market holiday/early close, normal 09:30–15:00 ET entry window, rate-limit behavior | OPEN |
| G06 | Scanner complete and partial states, compare candidate output against provider raw observations | OPEN |
| G07 | Backtest/calibrate UOA thresholds and baseline; no directional inference from gross premium | OPEN |
| G08 | FMP headlines, timestamps, links, provider plan and licensing | OPEN |
| G09 | OpenAI four-role analysis and Ask AI response; missing inputs fail explicitly | OPEN |
| G10 | Discord separate test channel, webhook receipt, dedupe, error handling | OPEN |
| G11 | Paper account pinned, permission checks and read-only reconciliation | OPEN |
| G12 | Manual paper preview, reject expired or altered preview; broker accepted vs filled states | OPEN |
| G13 | Actual paper order fill, position and ledger exact reconciliation | OPEN |
| G14 | Partial-fill, reject, cancel, market halt, timeout, HTTP 429 and restart drills | OPEN |
| G15 | Stale/invalid quote, invalid multiplier, insufficient buying power, kill-switch fail-closed | OPEN |
| G16 | Paper-only autopilot entry & sell limit exit, pending order recovery, expiry handling | OPEN |
| G17 | Emergency broker-side cancel/close procedure; verify no risk implied by kill toggle | OPEN |
| G18 | Aggregate account risk/fees, daily-loss and exposure controls, security review and operations SLA | OPEN |
| G19 | Verify authorized domain, monitor and alert, rollback, DB backup and restore | OPEN |
| G20 | Written owner sign-off for manual live release, after paper evidence | OPEN |

### Required evidence packet
Record provider tier, API HTTP status (redacted), source timestamps, representative raw request/response IDs, candidate gate outcomes, broker order status and client ID, confirmed filled quantity, paper order close reconciliation, Discord test message ID and timestamp, CI logs and deployment SHA. Do not include secrets. Keep a separate test vs production channel and account. Do not label fixture outputs production.

## REV004 additional controls
Keep G01–G20 OPEN pending external evidence. Verify expiring/revocable sessions and migration (G02); scanner heartbeat and concurrent scans (G06); closed-bar advisory/outbox, separate Discord and Android receipts (G10); aggregate exposure and loss gates (G18); owned paper cancellation, restart/recovery/reconciliation (G14–G17); provider/relay contracts, CI SHA and backup/restore (G01/G19). Closed local fixture checks are not live acceptance.

## REV005 evidence addendum
All G01–G20 remain OPEN unless an authorised operator supplies the evidence. REV005 fixes coverage, receipt accounting, route isolation, candidate starvation and verifies full deployment SHA; see REV005_RUNBOOK.md. No fixtures are production receipts.
