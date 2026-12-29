"""REV004 operational extensions. Extends existing Service, no new live execution channel."""
import os,json,re
from datetime import timedelta
from .core import now, iso, parse, number, rth, stock_session, market_24h, ET
from .providers import ProviderError, route_environment
from .strategy import completed_bars,cross_signals,backtest
from .operations import CHANNELS,relay,event_id
from .ledger import failure
OUTBOX_COLUMNS=(("route","TEXT"),("requested_at","TEXT"),("resolved_at","TEXT"),("failure_category","TEXT"),("http_status","INTEGER"),("device_receipt","TEXT"))
OUTBOX_FIELDS=("event_id","channel","state","receipt","at","route","requested_at","resolved_at","failure_category","http_status","device_receipt")

class Institutional:
    def init_institutional(self):
        with self.conn() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS advisory_events(id TEXT PRIMARY KEY,data TEXT NOT NULL,at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS outbox(event_id TEXT NOT NULL,channel TEXT NOT NULL,state TEXT NOT NULL,receipt TEXT,at TEXT NOT NULL,PRIMARY KEY(event_id,channel));
            CREATE TABLE IF NOT EXISTS broker_reconciliation(ticket_id TEXT PRIMARY KEY,data TEXT NOT NULL,at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS broker_order_history(id INTEGER PRIMARY KEY,ticket_id TEXT NOT NULL,data TEXT NOT NULL,at TEXT NOT NULL);
            -- Schema marker is set by Service only after the environment is validated.
            """)
            have={r[1] for r in c.execute("PRAGMA table_info(outbox)")}
            for name,kind in OUTBOX_COLUMNS:
                if name not in have:c.execute(f"ALTER TABLE outbox ADD COLUMN {name} {kind}")
            c.execute("UPDATE outbox SET requested_at=at WHERE requested_at IS NULL")
            c.execute("UPDATE outbox SET route='advisory:'||channel WHERE route IS NULL")
            # Died mid-send: unknowable from here, never re-sent (the row keeps its primary key).
            c.execute("UPDATE outbox SET state='delivery_unknown',resolved_at=?,failure_category='interrupted_before_receipt' WHERE state='sending'",(iso(),))
        self.set("advisory_heartbeat",None);self.set("advisory_delivery_heartbeat",None)
        self.set("scan_state","not_started")
        self.set("scan_heartbeat",None)
        self.set("auto_heartbeat",None)
        self.set("recovery_mode",True)
        config=self.get("scanner_config",{})
        if config:
            self.watch=self.validate_watchlist(config["watchlist"])
    def validate_watchlist(self,items):
        from .service import Gate
        if not isinstance(items,list) or not all(isinstance(x,str) for x in items): raise Gate("invalid watchlist")
        result=list(dict.fromkeys(x.strip().upper() for x in items))
        if not 1<=len(result)<=100 or any(not re.fullmatch(r"[A-Z]{1,6}",x) for x in result):raise Gate("watchlist must contain 1–100 unique standard symbols")
        return result
    def configure(self,items):
        from .service import Gate
        result=self.validate_watchlist(items)
        if not self.scan_lock.acquire(False):raise Gate("scan in progress; retry configuration later")
        try:
            self.watch=result
            self.set("scanner_config",{"watchlist":result})
            self.set("scan_state","not_started")
            self.event("scanner_configuration",f"{len(result)} symbols; rescan required")
        finally:self.scan_lock.release()
        return self.status()
    def health(self):
        scan_enabled=os.getenv("SCAN_ENABLED","true").lower()=="true"
        age=None
        heartbeat=self.get("scan_heartbeat")
        if heartbeat:age=max(0,(now()-parse(heartbeat)).total_seconds())
        interval=max(60,int(os.getenv("SCAN_INTERVAL_SECONDS","90")))
        return {"revision":"REV005","build_sha":os.getenv("BUILD_SHA","unknown"),"scan_enabled":scan_enabled,"scan_heartbeat":heartbeat,"scan_heartbeat_age_seconds":age,
            "scan_loop_stale":scan_enabled and (age is None or age>max(3*interval,600)),
            "auto_heartbeat":self.get("auto_heartbeat"),"recovery_mode":self.get("recovery_mode",True),
            "last_scan":self.get("last_scan"),"scan_state":self.get("scan_state","not_started"),"scanner":self.scanner_state(),
            "advisory":{"scan_enabled":os.getenv("ADVISORY_SCAN_ENABLED","false").lower()=="true","scan_heartbeat":self.get("advisory_heartbeat"),
                        "delivery_authorised":self.delivery_authorised(),"delivery_heartbeat":self.get("advisory_delivery_heartbeat"),
                        "status":self.get("advisory_status",{"state":"not_started"}),"ttl_seconds":self.advisory_ttl(),"counts":self.outbox_counts()}}
    def set_recovery(self,enabled):
        from .service import Gate
        with self.lock:
            if enabled:
                self.set("kill",True);self.set("recovery_mode",True)
            else:
                # Exit recovery requires broker identity, no open/uncertain orders; does not arm.
                account=self.api.account()
                if not account.get("id") or account["id"]!=os.getenv("EXPECTED_BROKER_ACCOUNT_ID"):
                    raise Gate("broker account not pinned")
                if self.api.orders("open"):raise Gate("open broker orders must be resolved first")
                with self.conn() as c:
                    if c.execute("SELECT COUNT(*) FROM tickets WHERE state IN ('unknown','submitting')").fetchone()[0]:raise Gate("unresolved tickets")
                self.set("kill",True);self.set("recovery_mode",False)
            self.event("recovery_mode",str(enabled))
        return self.status()
    def risk_check(self,account,positions,debit):
        from .service import Gate
        equity=number(account.get("equity"))
        prior=number(account.get("last_equity"))
        if not equity or not prior or equity<=0 or prior<=0:raise Gate("daily equity baseline unavailable")
        loss_limit=float(os.getenv("MAX_DAILY_EQUITY_LOSS_PCT","2"))
        exp_limit=float(os.getenv("MAX_ACCOUNT_OPTION_DEBIT_PCT","3"))
        if not 0<loss_limit<=5 or not 0<exp_limit<=10:raise Gate("invalid aggregate risk limits")
        if (prior-equity)/prior*100>=loss_limit:raise Gate("daily equity loss limit")
        exposure=0.
        for p in positions:
            # Dedicated account: include conservative greater of remaining cost basis / market value.
            qty=number(p.get("qty"));basis=number(p.get("cost_basis"));mv=number(p.get("market_value"))
            if p.get("asset_class")!="us_option" or p.get("side")!="long" or qty is None or qty<=0 or basis is None or mv is None or basis<0 or mv<0:
                raise Gate("unverified or non-option account exposure")
            exposure+=max(basis,mv)
        if exposure+debit>equity*exp_limit/100:raise Gate("aggregate account option exposure limit")
    def cancel_owned_order(self,order_id,confirmation):
        from .service import Gate
        self.execution_gate()
        if confirmation!="CANCEL PAPER ORDER" or self.api.mode!="paper":raise Gate("paper-only explicit cancellation")
        with self.lock:
            account=self.api.account()
            if not account.get("id") or account["id"]!=os.getenv("EXPECTED_BROKER_ACCOUNT_ID"):raise Gate("account not pinned")
            order=next((x for x in self.api.orders("open") if x.get("id")==order_id),None)
            if not order:raise Gate("order not currently open")
            cid=order.get("client_order_id","")
            with self.conn() as c:ticket=c.execute("SELECT data FROM tickets WHERE id=?",(cid,)).fetchone()
            if not ticket:raise Gate("order not managed by AgentIQT")
            data=json.loads(ticket[0])
            if data["account_id"]!=account["id"] or data["symbol"]!=order.get("symbol") or data["side"]!=order.get("side") or data["mode"]!="paper":raise Gate("order identity mismatch")
            self.set("kill",True);self.set("recovery_mode",True)
            try:self.api.cancel(order_id)
            except ProviderError:
                self.event("cancel_unknown",cid);raise Gate("cancellation uncertain; check broker directly, do not retry blindly")
            self.event("cancel_requested",cid)
            return {"state":"cancel_requested","client_order_id":cid,"terminal":False}
    def record_reconciliation(self,cid,order):
        sanitized={k:order.get(k) for k in ("id","client_order_id","status","symbol","side","qty","filled_qty","filled_avg_price","filled_at")}
        raw=json.dumps(sanitized)
        with self.conn() as c:
            # Append-only lifecycle: every DISTINCT broker snapshot is kept; the upsert below is only the latest view.
            last=c.execute("SELECT data FROM broker_order_history WHERE ticket_id=? ORDER BY id DESC LIMIT 1",(cid,)).fetchone()
            if not last or last[0]!=raw:c.execute("INSERT INTO broker_order_history(ticket_id,data,at) VALUES(?,?,?)",(cid,raw,iso()))
            c.execute("INSERT INTO broker_reconciliation VALUES(?,?,?) ON CONFLICT(ticket_id) DO UPDATE SET data=excluded.data,at=excluded.at",(cid,raw,iso()))
    def reconciliation(self):
        with self.conn() as c:
            history={}
            for tid,data,at in c.execute("SELECT ticket_id,data,at FROM broker_order_history ORDER BY id"):history.setdefault(tid,[]).append({"broker":json.loads(data),"at":at})
            return [{"ticket_id":r[0],"broker":json.loads(r[1]),"at":r[2],"history":history.get(r[0],[])} for r in c.execute("SELECT ticket_id,data,at FROM broker_reconciliation ORDER BY at DESC LIMIT 100")]
    def strategy_bars(self,symbol,days=120):
        from .service import Gate
        if symbol not in self.watch:raise Gate("symbol must be in configured universe")
        return completed_bars(self.api.stock_bars(symbol,iso(now()-timedelta(days=days)),iso()),now())
    def backtest_symbol(self,symbol,period,cost):
        from .service import Gate
        try:return backtest(self.strategy_bars(symbol,120),period,cost)
        except ValueError as e:raise Gate(str(e))
    def last_completed_session(self):
        """Date of the most recent completed exchange session from the broker calendar (holidays and
        long weekends included). None when the provider has no calendar: the caller keeps the old day-gap rule."""
        from .service import Gate
        calendar=getattr(self.api,"calendar",None)
        if calendar is None:return None
        today=now().astimezone(ET).date()
        try:
            rows=calendar(str(today-timedelta(days=14)),str(today))
            dates=sorted(str(r["date"]) for r in rows if str(r["date"])<str(today))
        except (ProviderError,KeyError,TypeError):dates=[]
        if not dates:
            self.set("advisory_status",{"state":"error","errors":[{"symbol":"*","reason":"exchange_calendar_unavailable"}],"at":iso()})
            raise Gate("exchange calendar unavailable")
        return dates[-1]
    def advisory_window(self):
        """Advisories are daily STOCK signals: publish/deliver inside the stock session (23x5).
        AGENTIQT_MARKET_24H off -> the old rth() window, with no extra provider call."""
        clock=self.api.clock();t=now()
        if not market_24h():return rth(clock,t)
        if stock_session(clock,t):return True
        if clock.get("is_open") is True or getattr(self.api,"calendar",None) is None:return False
        today=t.astimezone(ET).date()
        try:done=any(str(r["date"])==str(today) for r in self.api.calendar(str(today),str(today)))
        except (ProviderError,KeyError,TypeError):return False
        return stock_session(clock,t,str(today) if done else None)
    def scan_advisory(self):
        """Only most recently completed session signals; one event per strategy/symbol/bar/side."""
        from .service import Gate
        if not self.advisory_window():raise Gate("advisory publish window closed")
        # strategy scan deliberately separate from the existing options scan; no mixed results.
        period=int(os.getenv("ADVISORY_SMA_PERIOD","20"))
        if not 2<=period<=50:raise Gate("invalid advisory period")
        expected=self.last_completed_session()
        events=[];errors=[]
        for symbol in list(self.watch):
            try:
                bars=self.strategy_bars(symbol)
                if len(bars)<period+1:raise ValueError("insufficient completed daily bars")
                # Weekend/holiday gaps allowed, but old feed data cannot be promoted as current.
                if expected:
                    # Exchange-session aware: the newest completed bar must BE the last completed session.
                    if bars[-1]["date"]!=expected:raise ValueError("stale completed daily bar")
                else:
                    age=(now().astimezone(ET).date()-parse(bars[-1]["date"]).date()).days
                    if not 1<=age<=4:raise ValueError("stale completed daily bar")
                ss=cross_signals(bars,period)
                if not ss or ss[-1]["index"]!=len(bars)-1:continue
                s=ss[-1]
                e={**s,"id":event_id(symbol,s["side"],s["bar_date"],period),"symbol":symbol,"strategy":"daily_sma_cross","period":period,
                   "confirmed_closed_bar":True,"execution_authority":False,"observed_at":iso(),"asset_class":"stock"}
                events.append(e)
            except (ProviderError,ValueError,TypeError,KeyError,Gate) as e:
                errors.append({"symbol":symbol,"reason":str(e) if isinstance(e,(ProviderError,Gate)) else "invalid_or_incomplete_bars"})
        if errors:
            # Explicit policy: one symbol that cannot be evaluated suppresses EVERY signal of this pass.
            self.set("advisory_status",{"state":"partial","errors":errors,"at":iso(),"suppressed_signals":len(events),
                                        "policy":"any_symbol_error_suppresses_all_signals"})
            return {"state":"partial","events":[],"errors":errors,"suppressed_signals":len(events)}
        with self.conn() as c:
            for e in events:c.execute("INSERT OR IGNORE INTO advisory_events VALUES(?,?,?)",(e["id"],json.dumps(e),iso()))
        queued=self.outbox_backfill()
        self.set("advisory_status",{"state":"complete","at":iso(),"count":len(events),"queued":queued,
                                    "policy":"any_symbol_error_suppresses_all_signals"})
        return {"state":"complete","events":events,"errors":[]}
    # ---- advisory delivery: its own worker, its own authorisation (REV004 audit P0-4) ----
    @staticmethod
    def channel_enabled(ch):return ch in CHANNELS and os.getenv(ch.upper()+"_ADVISORY_ENABLED","false").lower()=="true"
    @staticmethod
    def delivery_authorised():
        # Separate from ADVISORY_SCAN_ENABLED: scanning (or a manual scan) never implies permission to send.
        return os.getenv("ADVISORY_DELIVERY_ENABLED","false").lower()=="true"
    @staticmethod
    def advisory_ttl():
        try:v=int(os.getenv("ADVISORY_TTL_SECONDS","300"))
        except ValueError:v=300
        return v if 60<=v<=3600 else 300
    @staticmethod
    def advisory_batch():
        try:v=int(os.getenv("ADVISORY_DELIVERY_BATCH","20"))
        except ValueError:v=20
        return v if 1<=v<=200 else 20
    def outbox_backfill(self):
        """Queue a row for every enabled route of every event still inside the TTL. This also covers a
        route switched on AFTER the event was stored. Events past the TTL are never queued: no replay."""
        t=now();ttl=self.advisory_ttl();queued=0
        with self.conn() as c:
            for eid,raw in c.execute("SELECT id,data FROM advisory_events ORDER BY at DESC LIMIT 500").fetchall():
                try:age=(t-parse(json.loads(raw)["observed_at"])).total_seconds()
                except (KeyError,ValueError,TypeError):continue
                if age>ttl:continue
                for ch in CHANNELS:
                    if self.channel_enabled(ch):
                        queued+=c.execute("INSERT OR IGNORE INTO outbox(event_id,channel,state,receipt,at,route,requested_at) VALUES(?,?,?,?,?,?,?)",
                                          (eid,ch,"pending",None,iso(t),"advisory:"+ch,iso(t))).rowcount
        return queued
    def outbox_expire(self):
        """Every overdue pending row gets an explicit final state and reason, whatever the batch size."""
        t=now();ttl=self.advisory_ttl();authorised=self.delivery_authorised();expired=0
        with self.conn() as c:
            for eid,ch,raw in c.execute("SELECT o.event_id,o.channel,e.data FROM outbox o JOIN advisory_events e ON e.id=o.event_id WHERE o.state='pending'").fetchall():
                if (t-parse(json.loads(raw)["observed_at"])).total_seconds()<=ttl:continue
                why="delivery_not_authorised" if not authorised else "route_disabled" if not self.channel_enabled(ch) else "ttl_expired"
                expired+=c.execute("UPDATE outbox SET state='expired',at=?,resolved_at=?,failure_category=? WHERE event_id=? AND channel=? AND state='pending'",(iso(t),iso(t),why,eid,ch)).rowcount
        return expired
    def deliver_advisories(self):
        if self.get("alert_environment")!=route_environment():return {"state":"environment_mismatch","sent":0}
        self.outbox_backfill();self.outbox_expire()
        if not self.delivery_authorised():return {"state":"not_authorised","sent":0}
        # After a route change, disabled rows stay pending until expiry. They must
        # never occupy the limited batch intended for currently enabled channels.
        enabled=tuple(ch for ch in CHANNELS if self.channel_enabled(ch))
        if not enabled:return {"state":"idle","sent":0}
        marks=",".join("?" for _ in enabled)
        with self.conn() as c:
            rows=c.execute(f"""SELECT o.event_id,o.channel,e.data FROM outbox o
                               JOIN advisory_events e ON e.id=o.event_id
                               WHERE o.state='pending' AND o.channel IN ({marks})
                               ORDER BY o.at,o.rowid LIMIT ?""",(*enabled,self.advisory_batch())).fetchall()
        if not rows:return {"state":"idle","sent":0}
        if not self.advisory_window():return {"state":"outside_session","sent":0}
        sent=attempted=unknown=0
        for eid,ch,raw in rows:
            if not self.advisory_window():break
            if not self.channel_enabled(ch):continue
            e=json.loads(raw)
            with self.conn() as c:
                if (now()-parse(e["observed_at"])).total_seconds()>self.advisory_ttl():
                    c.execute("UPDATE outbox SET state='expired',at=?,resolved_at=?,failure_category='ttl_expired' WHERE event_id=? AND channel=? AND state='pending'",(iso(),iso(),eid,ch));continue
                if c.execute("UPDATE outbox SET state='sending',at=? WHERE event_id=? AND channel=? AND state='pending'",(iso(),eid,ch)).rowcount!=1:continue
            attempted+=1
            receipt=None;category=None;status=None
            # One attempt. Anything short of a matching receipt is delivery_unknown and is NOT retried:
            # the receiver may have accepted it, and only receiver-side dedupe plus an operator can tell.
            try:receipt=relay(ch,e);state="delivered";status=200
            except ProviderError as x:state="delivery_unknown";category,status=failure(x)
            except (ValueError,TypeError,KeyError):state="delivery_unknown";category="invalid_receiver_response"
            with self.conn() as c:c.execute("UPDATE outbox SET state=?,receipt=?,at=?,resolved_at=?,failure_category=?,http_status=?,device_receipt=? WHERE event_id=? AND channel=?",
                                            (state,None if receipt is None else str(receipt),iso(),iso(),category,status,getattr(receipt,"device",None),eid,ch))
            if state=="delivered":sent+=1
            else:unknown+=1
            self.event("advisory_delivery",f"{eid[:12]} {ch} {state}"+(" "+category if category else ""))
        return {"state":"processed_batch","sent":sent,"delivered":sent,"attempted":attempted,"unknown":unknown}
    def outbox_counts(self):
        counts={ch:{} for ch in CHANNELS}
        with self.conn() as c:
            for ch,state,n,latest in c.execute("SELECT channel,state,COUNT(*),MAX(resolved_at) FROM outbox GROUP BY channel,state"):
                counts.setdefault(ch,{})[state]=n
                if state=="delivered":counts[ch]["last_receipt_at"]=latest
        return counts
    def advisories(self):
        with self.conn() as c:
            events=[json.loads(r[0]) for r in c.execute("SELECT data FROM advisory_events ORDER BY at DESC LIMIT 100")]
            deliveries=[dict(zip(OUTBOX_FIELDS,r)) for r in c.execute("SELECT "+",".join(OUTBOX_FIELDS)+" FROM outbox ORDER BY at DESC LIMIT 100")]
        return {"status":self.get("advisory_status",{"state":"not_started"}),"events":events,"deliveries":deliveries,
                "counts":self.outbox_counts(),"delivery_authorised":self.delivery_authorised(),"ttl_seconds":self.advisory_ttl()}
