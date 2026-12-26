#!/usr/bin/env python3
"""Read-only runtime evidence. Run inside the existing AgentIQT container.
No HTTP/provider calls, credentials values, orders, webhook messages, DB writes or configuration changes.
Exit 2 on hard lock/config issues, not on missing operational evidence (reported separately).
"""
import argparse, json, os, pathlib, re, sqlite3, sys

def run(*,locked=False):
    from agentiqt.providers import discord_routes, provider_states, observation_only, route_environment
    out={"scope":"read-only local runtime","revision":"REV005","build_sha":os.getenv("BUILD_SHA","unknown"),
         "flags":{"broker_mode":os.getenv("BROKER_MODE","paper"),"observation_only":observation_only(),
                  "live_manual_default_off":os.getenv("ENABLE_LIVE_MANUAL","NO")=="NO",
                  "live_approval_off":os.getenv("REV004_LIVE_APPROVED","NO")=="NO",
                  "paper_auto_off":os.getenv("ENABLE_PAPER_AUTOPILOT","NO")=="NO",
                  "scan_enabled":os.getenv("SCAN_ENABLED","true").lower()=="true",
                  "stock_feed":os.getenv("STOCK_FEED","sip"),
                  "flow_enabled":os.getenv("DISCORD_ENABLED","false").lower()=="true",
                  "advisory_scan_enabled":os.getenv("ADVISORY_SCAN_ENABLED","false").lower()=="true",
                  "advisory_delivery_enabled":os.getenv("ADVISORY_DELIVERY_ENABLED","false").lower()=="true",
                  "route_environment":route_environment(),"worker":os.getenv("WEB_CONCURRENCY","1")},
         "routes":discord_routes(),"providers_config_only":{k:{"config":v["config"],"missing":v["missing"]} for k,v in provider_states().items()},
         "pending_evidence":[],"hard_blockers":[]}
    f=out["flags"];block=out["hard_blockers"];pending=out["pending_evidence"]
    for name,passed in {"observation_only":f["observation_only"],"paper_mode":f["broker_mode"]=="paper",
         "live_manual_off":f["live_manual_default_off"],"live_approval_off":f["live_approval_off"],"paper_auto_off":f["paper_auto_off"],
         "single_worker":f["worker"]=="1","production_route_environment":f["route_environment"]=="production"}.items():
        if not passed:block.append(name)
    out["profile"]="locked_rollout" if locked else "diagnostic"
    if locked:
        # Enforce the initial rollout checklist separately from post-approval diagnostics.
        checks={"flow_must_be_off":not f["flow_enabled"],
                "advisory_delivery_must_be_off":not f["advisory_delivery_enabled"],
                "scanner_must_be_on":f["scan_enabled"],
                "full_scan_required":os.getenv("SCAN_CHUNK_SIZE","0").strip()=="0",
                "sip_required":f["stock_feed"]=="sip",
                "legacy_admin_must_be_off":os.getenv("ALLOW_LEGACY_ADMIN_TOKEN","NO")=="NO",
                "full_build_sha_required":bool(re.fullmatch("[a-f0-9]{40}",out["build_sha"]))}
        block.extend(name for name,passed in checks.items() if not passed)
    if any(r["environment_overlap"] for r in out["routes"].values()):block.append("test_production_webhook_overlap")
    if f["flow_enabled"] and out["routes"]["flow"]["state"]!="configured":block.append("flow_route_not_configured")
    adv_enabled=os.getenv("DISCORD_ADVISORY_ENABLED","false").lower()=="true" and f["advisory_delivery_enabled"]
    if adv_enabled and out["routes"]["advisory"]["state"]!="configured":block.append("advisory_route_not_configured")
    if f["flow_enabled"] and adv_enabled and out["routes"]["flow"]["shared_with_other_route"]:block.append("shared_enabled_discord_routes")
    if f["stock_feed"]!="sip":pending.append("SIP_not_selected")
    if not f["scan_enabled"]:pending.append("scanner_disabled")
    if not f["flow_enabled"]:pending.append("flow_delivery_disabled")
    db=pathlib.Path(os.getenv("DB_FILE","/data/agentiqt.sqlite3")).resolve()
    try:
        with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=5) as c:
            c.execute("PRAGMA query_only=ON")
            ver=c.execute("PRAGMA user_version").fetchone()[0]
            def get(k):
                r=c.execute("SELECT v FROM kv WHERE k=?",(k,)).fetchone()
                return json.loads(r[0]) if r else None
            # No raw account IDs, messages, contract identifiers, credentials or order contents.
            snap={"schema_version":ver,"kill":get("kill"),"recovery":get("recovery_mode"),
                  "alert_environment":get("alert_environment"),"scan_state":get("scan_state"),
                  "scan_heartbeat":get("scan_heartbeat"),"last_complete_scan":get("last_complete_scan"),
                  "last_publish":get("last_publish"),"advisory_heartbeat":get("advisory_heartbeat"),
                  "advisory_delivery_heartbeat":get("advisory_delivery_heartbeat")}
            if ver!=5:block.append("schema_revision_mismatch")
            if snap["kill"] is not True or snap["recovery"] is not True:block.append("runtime_kill_or_recovery_not_locked")
            if snap["alert_environment"]!=f["route_environment"]:block.append("database_environment_mismatch")
            snap["alert_counts"]=[dict(zip(("state","count","with_receipt","latest_resolved"),r)) for r in c.execute(
                "SELECT state,COUNT(*),SUM(CASE WHEN receipt_id IS NOT NULL AND receipt_id!='' THEN 1 ELSE 0 END),MAX(resolved_at) FROM alerts GROUP BY state")]
            snap["advisory_counts"]=[dict(zip(("channel","state","count","with_receipt","device_receipts","latest_resolved"),r)) for r in c.execute(
                "SELECT channel,state,COUNT(*),SUM(CASE WHEN receipt IS NOT NULL AND receipt!='' THEN 1 ELSE 0 END),SUM(CASE WHEN device_receipt IS NOT NULL AND device_receipt!='' THEN 1 ELSE 0 END),MAX(resolved_at) FROM outbox GROUP BY channel,state")]
            snap["latest_cycles"]=[dict(zip(("state","ended_at","configured","scanned","failed","skipped","qualified","duration_ms","coverage"),r)) for r in c.execute(
                "SELECT state,ended_at,configured,scanned,failed,skipped,qualified,duration_ms,coverage FROM scan_cycles ORDER BY started_at DESC LIMIT 5")]
            snap["ticket_counts"]=dict(c.execute("SELECT state,COUNT(*) FROM tickets GROUP BY state"))
            if snap["ticket_counts"].get("unknown",0) or snap["ticket_counts"].get("submitting",0):block.append("unresolved_tickets")
            if not snap["last_complete_scan"]:pending.append("no_complete_scan_record")
            if not any(r["state"]=="delivered" and r["with_receipt"] for r in snap["alert_counts"]):pending.append("no_receipt_confirmed_flow_record")
            out["database"]=snap
    except (sqlite3.Error,ValueError,KeyError,TypeError):
        block.append("database_read_or_schema_failed")
    pending.extend(["independently_match_existing_receipts_to_discord","verify_fresh_SIP_OPRA_entitlements_and_broker_identity",
                    "verify_authorized_login_and_receiver_device_receipts","verify_backup_restore_and_owner_signoff"])
    return out
if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--locked",action="store_true",help="Require the initial production rollout settings.")
    r=run(locked=parser.parse_args().locked)
    print(json.dumps(r,indent=2,sort_keys=True))
    sys.exit(2 if r["hard_blockers"] else 0)
