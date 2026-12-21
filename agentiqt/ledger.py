"""Durable evidence for alert delivery (REV004 audit P0-2). Read/record only: nothing here sends.

The observed-activity alert ledger used to keep three words (sending / delivered /
delivery_unknown_no_auto_retry) and one timestamp taken BEFORE the send. The Discord message id
and the reason a send failed were thrown away, so a delivery could not be proven or diagnosed
afterwards. This module adds the missing columns and fills them; it never replays an alert.
"""
import hashlib, json, os, time, uuid
from datetime import timedelta
from .core import now, iso, parse
from .providers import ProviderError

ROUTE_OBSERVED_ACTIVITY="discord:observed_activity"   # a route NAME; the webhook URL/token is never stored
ALERT_COLUMNS=(("route","TEXT"),("event_id","TEXT"),("receipt_id","TEXT"),("requested_at","TEXT"),
               ("resolved_at","TEXT"),("failure_category","TEXT"),("http_status","INTEGER"))
ALERT_FIELDS=("k","state","at","route","event_id","receipt_id","requested_at","resolved_at","failure_category","http_status")

def alert_event_id(route,key):
    """Stable correlation id for one logical alert (route + day:contract)."""
    return hashlib.sha256((route+"|"+key).encode()).hexdigest()[:32]

def provider_category(error):
    """(category, http_status) of a provider failure as fixed words: never a URL, token or body."""
    status=getattr(error,"http_status",None)
    kind=getattr(error,"kind",None)
    text=str(error)
    if status is None and text.startswith("provider_http_") and text[14:].isdigit():status=int(text[14:])
    if status is not None:
        if status in (401,403):return "auth_rejected",status
        if status==404:return "not_found",status
        if status==429:return "rate_limited",status
        if 500<=status<=599:return "provider_unavailable",status
        return "request_rejected",status
    if kind=="timeout":return "timeout",None
    if kind=="malformed_body":return "malformed_body",None
    if kind=="transport":return "transport_error",None
    if text in ("discord_test_production_overlap","discord_shared_enabled_routes","discord_route_environment_invalid"):return "route_configuration_conflict",None
    if text.endswith("_not_configured") or text=="discord_not_configured_or_invalid":return "not_configured",None
    if text=="provider_response_too_large":return "malformed_body",None
    return "transport_or_malformed_body",None
def failure(error):
    """provider_category() in the words of the alert ledger."""
    category,status=provider_category(error)
    return {"not_found":"webhook_not_found","not_configured":"route_not_configured"}.get(category,category),status
def scan_error_category(error):
    """Why one ticker (or the whole cycle) failed, for the per-cycle accounting."""
    if isinstance(error,ProviderError):
        if str(error).endswith("_pagination_cap"):return "pagination_cap"   # coverage was cut short, not a transport fault
        return provider_category(error)[0]
    if type(error).__name__=="Gate":return "stale_quote" if "stale" in str(error) else "gate"
    return "invalid_provider_payload"

CYCLE_FIELDS=("id","state","started_at","progress_at","ended_at","duration_ms","configured","scanned","failed","skipped",
              "contracts","qualified","rejections","provider","errors","error","next_due_at","coverage")
CYCLE_JSON=("rejections","provider","errors","coverage")
def config_version(watch,limits):
    """Identity of the universe + limits one cycle ran with."""
    return hashlib.sha256(json.dumps([list(watch),dict(sorted(limits.items()))],allow_nan=False).encode()).hexdigest()[:16]
class Cycle:
    """In-memory counters of ONE scan cycle; Ledger persists them."""
    def __init__(self,cycle_id,configured,started_mono):
        self.id=cycle_id;self.configured=configured;self.started_mono=started_mono
        self.scanned=0;self.failed=0;self.contracts=0;self.qualified=0;self.closed=False
        self.rejections={};self.error_categories={};self.ticker_ms={};self.errors=[];self.coverage={}
    def ticker_ok(self,ticker,ideas,ms):
        self.scanned+=1;self.ticker_ms[ticker]=ms
        if not ideas:self.rejections["no_shortlisted_contract"]=self.rejections.get("no_shortlisted_contract",0)+1
        for i in ideas:
            self.contracts+=1
            if i.get("qualified"):self.qualified+=1
            for reason in i.get("reasons") or []:self.rejections[reason]=self.rejections.get(reason,0)+1
    def ticker_failed(self,ticker,error,ms):
        category=scan_error_category(error)
        self.failed+=1;self.ticker_ms[ticker]=ms
        self.error_categories[category]=self.error_categories.get(category,0)+1
        return category
    def provider(self,duration_ms,interval_s):
        ms=sorted(self.ticker_ms.values())
        slowest=max(self.ticker_ms,key=self.ticker_ms.get) if self.ticker_ms else None
        latency="timeout" if self.error_categories.get("timeout") else "slower_than_interval" if duration_ms>interval_s*1000 else "normal"
        return {"latency_category":latency,"rate_limited":self.error_categories.get("rate_limited",0),"errors_by_category":dict(sorted(self.error_categories.items())),
                "ticker_ms_max":ms[-1] if ms else None,"ticker_ms_median":ms[len(ms)//2] if ms else None,"slowest_ticker":slowest}

class Ledger:
    def init_ledger(self):
        with self.conn() as c:
            have={r[1] for r in c.execute("PRAGMA table_info(alerts)")}
            for name,kind in ALERT_COLUMNS:
                if name not in have:c.execute(f"ALTER TABLE alerts ADD COLUMN {name} {kind}")
            # Rows written before this migration: `at` was the moment the send was requested.
            c.execute("UPDATE alerts SET requested_at=at WHERE requested_at IS NULL")
            c.execute("UPDATE alerts SET route=? WHERE route IS NULL",(ROUTE_OBSERVED_ACTIVITY,))
            # A row still 'sending' belongs to a process that died mid-send. Whether Discord got the
            # message is unknowable from here, so it becomes delivery_unknown and is NEVER re-sent:
            # the primary key (day:contract) keeps publish_alerts from inserting it again.
            c.execute("UPDATE alerts SET state='delivery_unknown',resolved_at=?,failure_category='interrupted_before_receipt' WHERE state='sending'",(iso(now()),))
            c.execute("""CREATE TABLE IF NOT EXISTS scan_cycles(id TEXT PRIMARY KEY,state TEXT NOT NULL,started_at TEXT NOT NULL,progress_at TEXT NOT NULL,
                ended_at TEXT,duration_ms INTEGER,configured INTEGER NOT NULL,scanned INTEGER NOT NULL DEFAULT 0,failed INTEGER NOT NULL DEFAULT 0,
                skipped INTEGER NOT NULL DEFAULT 0,contracts INTEGER NOT NULL DEFAULT 0,qualified INTEGER NOT NULL DEFAULT 0,rejections TEXT,provider TEXT,
                errors TEXT,error TEXT,next_due_at TEXT)""")
            if "coverage" not in {r[1] for r in c.execute("PRAGMA table_info(scan_cycles)")}:c.execute("ALTER TABLE scan_cycles ADD COLUMN coverage TEXT")
            # A cycle still 'running' at startup belongs to a process that is gone.
            c.execute("UPDATE scan_cycles SET state='interrupted',ended_at=?,error='process_restarted',skipped=configured-scanned-failed WHERE state='running'",(iso(now()),))
    # ---- scan cycle accounting (REV004 audit, P0 scanner reliability) ----
    mono=staticmethod(time.monotonic)        # durations; timestamps use now()
    @staticmethod
    def scan_interval():return max(60,int(os.getenv("SCAN_INTERVAL_SECONDS","90")))
    @staticmethod
    def scan_enabled():return os.getenv("SCAN_ENABLED","true").lower()=="true"
    def cycle_begin(self,configured,coverage=None):
        cycle=Cycle(str(uuid.uuid4()),configured,self.mono());t=iso(now());cycle.coverage=dict(coverage or {})
        with self.conn() as c:c.execute("INSERT INTO scan_cycles(id,state,started_at,progress_at,configured,coverage) VALUES(?,?,?,?,?,?)",(cycle.id,"running",t,t,configured,json.dumps(cycle.coverage)))
        return cycle
    @staticmethod
    def scan_budget():
        """Seconds one cycle may spend on tickers; 0 disables. Default 300: an idea is only actionable for 120 s."""
        try:v=int(os.getenv("SCAN_BUDGET_SECONDS","300"))
        except ValueError:v=300
        return v if v==0 or 30<=v<=3600 else 300
    @staticmethod
    def scan_chunk():
        """Symbols per cycle in rotating coverage; 0 = the whole universe every cycle."""
        try:v=int(os.getenv("SCAN_CHUNK_SIZE","0"))
        except ValueError:v=0
        return v if 0<=v<=100 else 0
    def scan_targets(self,watch,version):
        """(symbols of this cycle, coverage record). Rotating mode walks the universe with a durable cursor."""
        chunk=self.scan_chunk()
        if not chunk or chunk>=len(watch):return list(watch),{"mode":"full","universe":len(watch),"config_version":version,"budget_seconds":self.scan_budget()}
        cursor=self.get("scan_cursor") or {}
        start=cursor.get("index",0) if cursor.get("version")==version else 0
        start=start%len(watch)
        targets=[watch[(start+i)%len(watch)] for i in range(chunk)]
        return targets,{"mode":"rotating","universe":len(watch),"chunk_size":chunk,"cursor_start":start,"config_version":version,"budget_seconds":self.scan_budget()}
    def scan_advance(self,watch,version,coverage,attempted):
        if coverage["mode"]!="rotating":return
        nxt=coverage["cursor_start"]+attempted
        # Cursor crossing is attempted coverage, not a verified complete scan. Preserve the existing
        # timestamp for diagnostics, and expose the stronger full-scan marker separately.
        if nxt>=len(watch):self.set("last_full_rotation_at",iso(now()))
        self.set("scan_cursor",{"version":version,"index":nxt%len(watch)})
    def cycle_progress(self,cycle):
        """After every ticker: lets health tell a scan that is moving from one that is stuck."""
        with self.conn() as c:c.execute("UPDATE scan_cycles SET progress_at=?,scanned=?,failed=?,contracts=?,qualified=? WHERE id=?",
                                        (iso(now()),cycle.scanned,cycle.failed,cycle.contracts,cycle.qualified,cycle.id))
    def cycle_end(self,cycle,state,error=None):
        if cycle.closed:return
        cycle.closed=True
        ended=now();duration=max(0,int(round((self.mono()-cycle.started_mono)*1000)))
        due=iso(ended+timedelta(seconds=self.scan_interval())) if self.scan_enabled() else None
        skipped=max(0,cycle.configured-cycle.scanned-cycle.failed)
        with self.conn() as c:
            c.execute("UPDATE scan_cycles SET state=?,progress_at=?,ended_at=?,duration_ms=?,scanned=?,failed=?,skipped=?,contracts=?,qualified=?,rejections=?,provider=?,errors=?,error=?,next_due_at=?,coverage=? WHERE id=?",
                      (state,iso(ended),iso(ended),duration,cycle.scanned,cycle.failed,skipped,cycle.contracts,cycle.qualified,
                       json.dumps(dict(sorted(cycle.rejections.items()))),json.dumps(cycle.provider(duration,self.scan_interval())),
                       json.dumps(cycle.errors),str(error)[:120] if error else None,due,json.dumps(cycle.coverage),cycle.id))
        # Only a cycle that covered the WHOLE universe counts as a complete scan; a clean rotating chunk does not.
        if state=="complete" and cycle.coverage.get("mode","full")=="full":self.set("last_complete_scan",iso(ended))
    def scan_cycles(self,limit=50):
        with self.conn() as c:rows=[dict(zip(CYCLE_FIELDS,r)) for r in c.execute("SELECT "+",".join(CYCLE_FIELDS)+" FROM scan_cycles ORDER BY started_at DESC,rowid DESC LIMIT ?",(max(1,min(200,int(limit))),))]
        for r in rows:
            for k in CYCLE_JSON:r[k]=json.loads(r[k]) if r[k] else ({} if k!="errors" else [])
        return rows
    def scanner_state(self):
        """Four different facts that one 'heartbeat' used to blur: is the worker alive, is a scan
        running, is that scan stuck, and when did a scan last succeed completely."""
        t=now();interval=self.scan_interval();enabled=self.scan_enabled();budget=max(3*interval,600)
        age=lambda stamp:None if not stamp else max(0,(t-parse(stamp)).total_seconds())
        cycles=self.scan_cycles(20)
        current=next((c for c in cycles if c["state"]=="running"),None)
        last=next((c for c in cycles if c["state"]!="running"),None)
        beat=age(self.get("scan_heartbeat"))
        in_progress=current is not None
        stalled=in_progress and age(current["progress_at"])>budget
        due=last["next_due_at"] if last else None
        overdue=enabled and not in_progress and due is not None and (t-parse(due)).total_seconds()>budget
        alive=enabled and not stalled and not overdue and (in_progress or (beat is not None and beat<=budget))
        good=self.get("last_complete_scan")
        state=("disabled" if not enabled else "stalled" if stalled else "running" if in_progress else "overdue" if overdue
               else "not_started" if last is None and beat is None else "idle")
        return {"state":state,"worker_alive":alive,"scan_in_progress":in_progress,"scan_stalled":stalled,"stall_after_seconds":budget,
                "current_cycle":current and {k:current[k] for k in ("id","started_at","progress_at","configured","scanned","failed")},
                "last_cycle":last,"last_successful_scan":good,"last_successful_scan_age_seconds":age(good),"next_due_at":due if enabled else None}
    def alert_exists(self,key):
        with self.conn() as c:return c.execute("SELECT 1 FROM alerts WHERE k=?",(key,)).fetchone() is not None
    def alert_begin(self,key,route=ROUTE_OBSERVED_ACTIVITY):
        """Reserve the one logical alert for this key. False = already recorded (any state): do not send."""
        t=iso(now())
        with self.conn() as c:
            cur=c.execute("INSERT OR IGNORE INTO alerts(k,state,at,route,event_id,requested_at) VALUES(?,?,?,?,?,?)",
                          (key,"sending",t,route,alert_event_id(route,key),t))
            return cur.rowcount==1
    def alert_resolve(self,key,receipt=None,error=None):
        """Final state of a send. `at` stays the first attempt; resolved_at is the final timestamp."""
        receipt_id=None;category=None;status=None
        if error is not None:
            state="delivery_unknown_no_auto_retry";category,status=failure(error)
        else:
            rid=receipt.get("id") if isinstance(receipt,dict) else None
            if rid:state="delivered";receipt_id=str(rid)[:64];status=200
            else:state="delivery_unknown_no_auto_retry";category="missing_receipt_id";status=200
        with self.conn() as c:
            c.execute("UPDATE alerts SET state=?,receipt_id=?,resolved_at=?,failure_category=?,http_status=? WHERE k=?",
                      (state,receipt_id,iso(now()),category,status,key))
        return state,category
    def alert_ledger(self,limit=100):
        with self.conn() as c:
            return [dict(zip(ALERT_FIELDS,r)) for r in c.execute("SELECT "+",".join(ALERT_FIELDS)+" FROM alerts ORDER BY requested_at DESC,k LIMIT ?",(int(limit),))]
