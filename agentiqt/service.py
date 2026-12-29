import os, json, sqlite3, threading, uuid, time
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from .core import *
from .providers import (Alpaca, ProviderError, ExecutionDisabled, observation_only, news, analysis, discord, discord_routes,
                        provider_states, route_environment, flow_enabled, flow_last_trading_day, flow_signals, FLOW_CATEGORIES,
                        register_webhook_store, _parse_discord_url, DISCORD_ROUTES)
class Gate(RuntimeError): pass
from .institutional import Institutional
from .ledger import Ledger, scan_error_category, config_version
class Service(Institutional,Ledger):
    def __init__(self,provider=None,db=None):
        self.api=provider or Alpaca()
        self.db=db or os.getenv("DB_FILE","/data/agentiqt.sqlite3")
        # Reject use of an existing DB from another delivery environment BEFORE any migrations or reset.
        env=route_environment()
        if env=="invalid":raise Gate("invalid alert route environment")
        if os.path.isfile(self.db):
            from pathlib import Path
            with sqlite3.connect(Path(self.db).resolve().as_uri()+"?mode=ro",uri=True,timeout=5) as prior:
                tables={r[0] for r in prior.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                row=prior.execute("SELECT v FROM kv WHERE k='alert_environment'").fetchone() if "kv" in tables else None
                if row and json.loads(row[0])!=env:raise Gate("alert environment mismatch; use a separate database")
                if env=="test" and tables and not row:raise Gate("test environment requires a new isolated database")
        self.lock=threading.RLock();self.scan_lock=threading.Lock()
        self.limits=default_limits()
        self.watch=list(dict.fromkeys(x.strip().upper() for x in os.getenv("WATCHLIST","SPY,QQQ,AAPL,MSFT,NVDA,TSLA,AMZN,META,GOOGL").split(",") if x.strip()))
        if not self.watch or len(self.watch)>100 or any(not re.fullmatch(r"[A-Z]{1,6}",x) for x in self.watch):raise Gate("invalid watchlist")
        with self.conn() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS ideas(symbol TEXT PRIMARY KEY,data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY,v TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,at TEXT NOT NULL,kind TEXT NOT NULL,detail TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS alerts(k TEXT PRIMARY KEY,state TEXT NOT NULL,at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tickets(id TEXT PRIMARY KEY,state TEXT NOT NULL,data TEXT NOT NULL,at TEXT NOT NULL);
            """)
        self.set("kill",True) # deliberate fail-closed restart
        self.init_institutional()
        self.init_ledger()
        # REV006: webhooks pasted in the admin UI resolve without a restart. Env vars still override (providers).
        register_webhook_store(lambda environment,route:self.get(f"webhook:{environment}:{route}"))
        # Pin delivery environment per DB: a test deployment cannot consume production dedupe keys.
        env=route_environment()
        if env=="invalid":raise Gate("invalid alert route environment")
        with self.conn() as c:
            saved=c.execute("SELECT v FROM kv WHERE k='alert_environment'").fetchone()
            if saved is not None and json.loads(saved[0])!=env:raise Gate("alert environment mismatch; use a separate database")
            if saved is None:
                if env=="test" and any(c.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in ("alerts","advisory_events","outbox","tickets")):
                    raise Gate("test environment requires a new isolated database")
                c.execute("INSERT INTO kv VALUES('alert_environment',?)",(json.dumps(env),))
            c.execute("PRAGMA user_version=5")
    def conn(self):
        c=sqlite3.connect(self.db,timeout=20);c.execute("PRAGMA journal_mode=WAL");return c
    def get(self,k,default=None):
        with self.conn() as c:r=c.execute("select v from kv where k=?",(k,)).fetchone()
        return json.loads(r[0]) if r else default
    def set(self,k,v):
        with self.conn() as c:c.execute("insert into kv values(?,?) on conflict(k) do update set v=excluded.v",(k,json.dumps(v,allow_nan=False)))
    def event(self,kind,detail):
        with self.conn() as c:c.execute("insert into events(at,kind,detail) values(?,?,?)",(iso(),kind,str(detail)[:300]))
    def events(self):
        with self.conn() as c:return [dict(zip(("at","kind","detail"),r)) for r in c.execute("select at,kind,detail from events order by id desc limit 100")]
    def list(self):
        with self.conn() as c:result=[json.loads(r[0]) for r in c.execute("select data from ideas")]
        state=self.get("scan_state")
        latest=self.last_coverage()
        version=config_version(self.watch,self.limits)
        for i in result:
            age=(now()-parse(i["observed_at"])).total_seconds()
            i["stale"]=age>120 or age<0
            # Rotating chunks can inform the dashboard, never qualify an execution or a full-universe alert.
            i["actionable"]=bool(i["qualified"] and not i["stale"] and state=="complete" and latest
                                 and latest.get("mode")=="full" and latest["state"]=="complete"
                                 and i.get("cycle_id")==latest["cycle"] and i.get("config_version")==version)
        return sorted(result,key=lambda i:(i["actionable"],(i["flow"] or {}).get("relative_volume",0)),reverse=True)
    def find(self,s):
        return next((x for x in self.list() if x["symbol"]==s),None)
    def scan(self):
        if not self.scan_lock.acquire(blocking=False):raise Gate("scan already running")
        cycle=None
        try:
            self.set("scan_heartbeat",iso());self.set("scan_state","running")
            # One immutable view of universe and limits for the whole cycle (configure() is locked out meanwhile).
            watch=tuple(self.watch);limits=dict(self.limits);version=config_version(watch,limits)
            targets,coverage=self.scan_targets(watch,version)
            cycle=self.cycle_begin(len(targets),coverage)
            if not options_session(self.api.clock(),now()):
                # Errors shown in status always belong to the latest cycle; older ones stay in scan_cycles.
                self.set("scan_errors",[]);self.set("scan_state","outside_session");self.cycle_end(cycle,"outside_session");self.set("last_publish",self.publish_summary(cycle.id,"outside_session"));return
            results=[];errors=[];attempted=[];budget=coverage["budget_seconds"];over_budget=False
            for ticker in targets:
                started=self.mono()
                if budget and started-cycle.started_mono>budget:over_budget=True;break
                attempted.append(ticker)
                try:
                    found=self.scan_one(ticker,limits)
                    for i in found:i["cycle_id"]=cycle.id;i["config_version"]=version
                    results.extend(found)
                    finished=self.mono()
                    cycle.ticker_ok(ticker,found,int(round((finished-started)*1000)))
                except (ProviderError,ValueError,KeyError,TypeError,Gate) as e:
                    finished=self.mono()
                    category=cycle.ticker_failed(ticker,e,int(round((finished-started)*1000)))
                    errors.append({"ticker":ticker,"error":str(e) if isinstance(e,(ProviderError,Gate)) else "invalid_provider_payload","category":category})
                self.cycle_progress(cycle)
                # Check after the final ticker too; a slow final call must not become a complete scan.
                if budget and finished-cycle.started_mono>budget:
                    over_budget=True;break
            if over_budget:
                # Never report coverage that did not happen: the symbols not reached are named, the cycle is partial.
                skipped=[t for t in targets if t not in attempted]
                errors.append({"ticker":"*","error":"scan_budget_exceeded","category":"budget_exceeded","skipped":skipped})
            cycle.coverage.update({"attempted":len(attempted),"budget_exceeded":over_budget,
                                   "symbols":list(targets) if coverage["mode"]=="rotating" else None})
            cycle.errors=errors
            with self.conn() as c:
                if coverage["mode"]=="full" and not over_budget:c.execute("DELETE FROM ideas")
                else:
                    # Partial coverage: replace only what this cycle looked at (and drop symbols no longer configured).
                    for symbol,raw in c.execute("SELECT symbol,data FROM ideas").fetchall():
                        ticker=json.loads(raw).get("ticker")
                        if ticker in attempted or ticker not in watch:c.execute("DELETE FROM ideas WHERE symbol=?",(symbol,))
                c.executemany("INSERT OR REPLACE INTO ideas VALUES(?,?)",[(i["symbol"],json.dumps(i,allow_nan=False)) for i in results])
            self.scan_advance(watch,version,coverage,len(attempted))
            self.set("scan_errors",errors);self.set("last_scan",iso())
            state="partial" if errors else "rotating_complete" if coverage["mode"]=="rotating" else "complete"
            self.cycle_end(cycle,state)
            self.set("scan_state",state)
            self.event("scan",f"{len(results)} contracts evaluated; {len(errors)} ticker errors; {state}")
            if state=="complete":
                self.publish_alerts(cycle.id)
            else:self.set("last_publish",self.publish_summary(cycle.id,state))
        except (ProviderError,Gate,ValueError,KeyError,TypeError) as e:
            detail=str(e) if isinstance(e,(ProviderError,Gate)) else "invalid_provider_payload"
            self.set("scan_state","error");self.event("scan_error",detail)
            if cycle and not cycle.closed:
                # The failure belongs to THIS cycle: replace whatever the previous cycle left in status.
                stamp=[{"ticker":"*","error":detail,"category":scan_error_category(e),"cycle":cycle.id}]
                cycle.errors=cycle.errors+stamp;self.set("scan_errors",stamp);self.cycle_end(cycle,"error",detail)
        finally:
            try:
                if cycle and not cycle.closed:
                    # An exception type nobody expected: never leave the cycle (or the state) 'running'.
                    stamp=[{"ticker":"*","error":"unexpected_error","category":"unexpected_error","cycle":cycle.id}]
                    cycle.errors=cycle.errors+stamp;self.set("scan_errors",stamp);self.set("scan_state","error");self.cycle_end(cycle,"error","unexpected_error")
            finally:
                try:self.set("scan_heartbeat",iso())
                finally:self.scan_lock.release()
    def scan_one(self,ticker,limits=None):
        limits=limits or self.limits
        t=now();q=self.api.stock_quote(ticker)
        if not fresh_quote(q,now()):raise Gate("stale underlying quote")
        spot=(float(q["ap"])+float(q["bp"]))/2
        day=t.astimezone(ET).date()
        chain=self.api.chain(ticker,spot,day+timedelta(days=limits["dte_min"]),day+timedelta(days=limits["dte_max"]))
        ranked=[]
        for symbol,s in chain.items():
            try:root,expiry,cp,k=contract_parts(symbol)
            except ValueError:continue
            if root!=ticker:continue
            d=number((s.get("greeks") or {}).get("delta"))
            if d is not None and limits["delta_min"]<=abs(d)<=limits["delta_max"]:
                ranked.append((abs(abs(d)-.5),symbol,cp))
        # bounded chain shortlist, not full-market coverage
        selected=[]
        for cp in ("C","P"):selected.extend([s for _,s,_cp in sorted(ranked) if cp==_cp][:3])
        if not selected:return []
        bars=self.api.bars(selected,iso(t-timedelta(days=40)),iso(now()))
        out=[]
        for s in selected:
            meta=self.api.contract(s);uq=self.api.stock_quote(ticker);snap=self.api.quote(s)
            at=now()
            if not fresh_quote(uq,at):raise Gate("stale underlying quote during validation")
            stock=(float(uq["ap"])+float(uq["bp"]))/2
            idea=qualify(s,snap,meta,bars.get(s,[]),stock,at,limits)
            idea["underlying_quote_at"]=uq["t"];out.append(idea)
        return out
    # ---- REV006 operator-stored Discord webhooks. The URL is written once into kv and never read back out
    # whole: every response and event carries only the redacted route report from discord_routes().
    def set_webhook(self,route,url):
        if route not in DISCORD_ROUTES:raise Gate("unknown webhook route")
        env=route_environment()
        if env=="invalid":raise Gate("invalid alert route environment")
        url=(url or "").strip()
        if url and not _parse_discord_url(url):raise Gate("invalid Discord webhook URL (https://discord.com/api/webhooks/<id>/<token>)")
        self.set(f"webhook:{env}:{route}",url or None)
        report=discord_routes()[route]
        if url and report["environment_overlap"]:
            self.set(f"webhook:{env}:{route}",None)
            raise Gate("stored webhook rejected: environment overlap with the other alert environment")
        if url and (report["state"]!="configured" or report["source"]!="stored:"+route):
            # The env var overrides what was just stored: say so instead of letting the save look dead.
            self.set(f"webhook:{env}:{route}",None)
            raise Gate("an environment variable overrides this route; unset it to manage the webhook here")
        self.event("webhook_config",f"{route} {'set' if url else 'cleared'} fingerprint={report['fingerprint']}")
        return self.webhook_status()
    def webhook_status(self):
        env=route_environment()
        routes=discord_routes()
        for route,r in routes.items():r["stored"]=bool(self.get(f"webhook:{env}:{route}"))
        return {"environment":env,"routes":routes}
    def webhook_test(self,route):
        """One [TEST]-labelled message through the real resolved webhook. Receipt or honest error, never both."""
        if route not in DISCORD_ROUTES:raise Gate("unknown webhook route")
        r=discord(f"AgentIQT webhook test | route {route} | {iso(now())} | configuration check only, not market data.",route)
        receipt=str((r or {}).get("id","")) or None
        self.event("webhook_test",f"{route} delivered receipt={receipt}")
        return {"route":route,"state":"delivered" if receipt else "sent_no_receipt","receipt_id":receipt}
    # ---- REV006 market-wide option flow (usstockradar). Supplemental observations ONLY: it never
    # qualifies a contract, never publishes an alert and never touches execution or the Alpaca scan.
    # Coverage is the provider's whole market, not the watchlist, so the view is not bounded by WATCHLIST.
    @staticmethod
    def flow_interval():
        try:v=int(os.getenv("FLOW_SCAN_INTERVAL_SECONDS","300"))
        except ValueError:v=300
        return v if 120<=v<=3600 else 300
    @staticmethod
    def flow_ttl():
        """Seconds after which a stored flow scan is labelled stale (at least two missed refresh intervals)."""
        return max(900,3*Service.flow_interval())
    def scan_flow(self):
        if not flow_enabled():raise Gate("flow signals disabled")
        out={"at":iso(now()),"trading_day":None,"requested_day":None,"categories":{},"errors":{}}
        def fetch(day):
            cats={};errs={}
            for category in FLOW_CATEGORIES:
                try:cats[category]=flow_signals(category,day)
                except ProviderError as e:errs[category]=str(e)
            return cats,errs
        try:
            day=flow_last_trading_day()["date"];out["requested_day"]=day
            cats,errs=fetch(day)
            # The provider sometimes reports a holiday as the last trading day (e.g. 25 Dec: zero signals
            # in every category). Step back one calendar day at a time, at most 4, until a day has data.
            # The label stays honest: trading_day is the day actually shown, requested_day what was asked.
            from datetime import date as _date
            steps=0
            while not errs and not any(cats.values()) and steps<4:
                day=( _date.fromisoformat(day)-timedelta(days=1)).isoformat();steps+=1
                cats,errs=fetch(day)
            out["trading_day"]=day;out["categories"]=cats;out["errors"]=errs
            if steps and any(cats.values()):out["fallback_days"]=steps
        except (ProviderError,ValueError) as e:out["errors"]["trading_day"]=str(e) if isinstance(e,ProviderError) else "flow_shape"
        out["state"]="complete" if not out["errors"] else "partial" if out["categories"] else "error"
        self.set("flow_signals",out)
        self.event("flow_scan",f"{sum(len(v) for v in out['categories'].values())} market-wide signals; {out['state']}")
        return out
    def flow_view(self):
        if not flow_enabled():return {"enabled":False,"state":"disabled"}
        saved=self.get("flow_signals")
        if not saved:return {"enabled":True,"state":"not_started"}
        try:age=(now()-parse(saved["at"])).total_seconds()
        except (KeyError,TypeError,ValueError):age=None
        return {**saved,"enabled":True,"stale":age is None or age<0 or age>self.flow_ttl()}
    def flow_summary(self):
        v=self.flow_view()
        return {**{k:v.get(k) for k in ("enabled","state","trading_day","at","stale")},
                "counts":{c:len(s) for c,s in (v.get("categories") or {}).items()}}
    def flow_context(self,ticker):
        """Flow observations for one ticker from the latest market-wide scan, for the research dossier.
        Absence is reported honestly; a stale scan is labelled stale, never passed off as current."""
        v=self.flow_view()
        if not v.get("enabled"):return {"status":"disabled"}
        if "categories" not in v:return {"status":"not_started"}
        matches=[s for sigs in v["categories"].values() for s in sigs if s.get("ticker")==ticker]
        return {"status":"stale" if v.get("stale") else "available","trading_day":v.get("trading_day"),"at":v.get("at"),"signals":matches[:10]}
    def dossier(self,symbol):
        i=self.find(symbol)
        if not i:raise Gate("contract not in latest scan")
        try: n=news(i["ticker"]);ns=self.news_state(n)
        except ProviderError:n=[];ns="unavailable"
        try:
            b=self.api.stock_bars(i["ticker"],iso(now()-timedelta(days=40)),iso());closes=[number(x.get("c")) for x in b if parse(x["t"]).date()<now().astimezone(ET).date()];closes=[x for x in closes if x is not None and x>0]
            technical={"completed_daily_closes":closes[-20:],"sma20":sum(closes[-20:])/20 if len(closes)>=20 else None}
        except (ProviderError,KeyError,TypeError,ValueError):technical={"status":"unavailable"}
        evidence={"contract_observations":i,"news":n,"news_status":ns,"technical":technical,"market_flow":self.flow_context(i["ticker"])}
        roles={"SCOUT":"technical trend and price context","FLOW":"relative option volume and liquidity","ATLAS":"news, sources and uncertainty","GUARD":"spread, max loss, quote freshness and other risks"}
        try:self.ai_reserve(len(roles));ai_allowed=True
        except Gate:ai_allowed=False
        def run(item):
            role,focus=item
            if not ai_allowed:return role,{"state":"unavailable","text":"ai_daily_call_limit_reached"}
            try:return role,{"state":"complete","text":analysis(role,{"focus":focus,**evidence})}
            except ProviderError as e:return role,{"state":"unavailable","text":str(e)}
        with ThreadPoolExecutor(max_workers=4) as ex: agents=dict(ex.map(run,roles.items()))
        result={"evidence":evidence,"agents":agents,"at":iso(),"execution_authority":False}
        self.set("research:"+symbol,result);self.event("research",symbol)
        return result
    @staticmethod
    def news_state(items):
        """available | stale | empty. Each item is labelled with its age; an unreadable timestamp counts as stale.
        The provider does not state a timezone for publishedDate: it is read as UTC and labelled so."""
        try:limit=float(os.getenv("NEWS_STALE_HOURS","72"))
        except ValueError:limit=72.0
        if not 1<=limit<=720:limit=72.0
        fresh=0
        for x in items:
            try:
                published=parse(x["publishedDate"])
                if published.tzinfo is None:published=published.replace(tzinfo=UTC)
                age=(now()-published).total_seconds()/3600
                x["age_hours"]=round(age,1);x["stale"]=not -1<=age<=limit
            except (KeyError,ValueError,TypeError):x["age_hours"]=None;x["stale"]=True
            x["timezone_assumed"]="UTC";fresh+=not x["stale"]
        return "empty" if not items else "available" if fresh else "stale"
    @staticmethod
    def ai_limit():
        try:v=int(os.getenv("AI_DAILY_CALL_LIMIT","200"))
        except ValueError:v=200
        return v if 0<=v<=5000 else 200
    def ai_usage(self):
        day=now().astimezone(ET).date().isoformat();used=self.get("ai_calls") or {}
        return {"day":day,"calls":used.get("count",0) if used.get("day")==day else 0,"limit":self.ai_limit()}
    def ai_reserve(self,calls):
        """Cost control: paid model calls per ET day are capped; the reservation is durable across restarts."""
        with self.lock:
            u=self.ai_usage()
            if u["calls"]+calls>u["limit"]:raise Gate("AI daily call limit reached")
            self.set("ai_calls",{"day":u["day"],"count":u["calls"]+calls})
    def ask(self,symbol,question):
        dossier=self.get("research:"+symbol)
        if not dossier:raise Gate("Run four-agent research first")
        if not 1<=len(question)<=1000:raise Gate("Question must be 1–1000 characters")
        self.ai_reserve(1)
        return {"text":analysis("trade explanation assistant",{"question":question,"dossier":dossier}),"at":iso(),"execution_authority":False}
    def publish_recheck(self,idea):
        """Requalify at the moment of sending: the scan's verdict can be up to a cycle old (REV004 audit).
        Returns (reason or None, quote timestamp). Same bounds as the scan; nothing is relaxed."""
        try:q=(self.api.quote(idea["symbol"]).get("latestQuote") or {})
        except (ProviderError,KeyError,TypeError,AttributeError):return "quote_unavailable_at_publish",None
        t=now()
        age=(t-parse(idea["observed_at"])).total_seconds()
        if age>120 or age<0:return "idea_aged_out",q.get("t")
        if not fresh_quote(q,t,self.limits["quote_age"]):return "stale_quote_at_publish",q.get("t")
        if spread(q)>self.limits["spread"]:return "spread_at_publish",q.get("t")
        return None,q.get("t")
    @staticmethod
    def publish_summary(cycle_id=None,state="ready"):
        return {"at":iso(),"cycle":cycle_id,"policy":"top_2_new_eligible_per_scan_once_per_contract_per_day",
                "state":state,"candidates":0,"attempted":0,"delivered":0,"unknown":0,"sent":0,"suppressed":{}}
    def publish_alerts(self,cycle_id=None):
        latest=self.last_coverage()
        cycle_id=cycle_id or (latest or {}).get("cycle")
        summary=self.publish_summary(cycle_id)
        def suppress(reason):summary["suppressed"][reason]=summary["suppressed"].get(reason,0)+1
        try:
            if os.getenv("DISCORD_ENABLED","false").lower()!="true":
                summary["state"]="disabled";return
            if self.get("alert_environment")!=route_environment():
                summary["state"]="environment_mismatch";return
            if self.get("scan_state")!="complete" or not latest or latest["state"]!="complete" or latest.get("mode")!="full" or latest["cycle"]!=cycle_id:
                summary["state"]="incomplete_coverage";return
            day=now().astimezone(ET).date().isoformat()
            # Existing rank order unchanged, but skip already-alerted or stale contracts rather than starving
            # lower-ranked valid candidates. At most TWO network attempts per complete cycle, not per day.
            for i in self.list():
                if summary["attempted"]>=2:break
                summary["candidates"]+=1
                if not i["actionable"]:suppress("not_actionable");continue
                market_clock=self.api.clock()
                if not self.flow_window(market_clock,now()):suppress("outside_session");break
                k=day+":"+i["symbol"]
                if self.alert_exists(k):suppress("already_alerted_today");continue
                reason,quote_at=self.publish_recheck(i)
                if reason:suppress(reason);continue
                # A blocking quote refresh can run past the cutoff or invalidate the clock.
                if not self.flow_window(market_clock,now()):suppress("outside_session");break
                if not self.alert_begin(k):suppress("already_alerted_today");continue
                # A write lock can also delay dispatch. Preserve the reservation and
                # distinguish this known suppression from a send with no receipt.
                dispatch_at=now()
                if not self.flow_window(market_clock,dispatch_at):
                    with self.conn() as c:
                        c.execute("UPDATE alerts SET state='suppressed',resolved_at=?,failure_category='outside_session' WHERE k=? AND state='sending'",(iso(dispatch_at),k))
                    suppress("outside_session");break
                summary["attempted"]+=1
                try:
                    receipt=discord(f"AgentIQT | OBSERVED OPTION ACTIVITY — {i['symbol']} | {i['flow']['relative_volume']:.2f}× prior median daily volume | gross premium estimate ${i['flow']['gross_premium_estimate']:,.0f} | observed {i['observed_at']} | quote {quote_at} | NOT a buy/sell instruction; direction/identity unknown.")
                    state,why=self.alert_resolve(k,receipt=receipt)
                except ProviderError as e:state,why=self.alert_resolve(k,error=e)
                if state=="delivered":summary["delivered"]+=1
                else:summary["unknown"]+=1
                summary["sent"]=summary["delivered"]  # backwards compatible name, now receipt-confirmed only
                self.event("alert",k+" "+state+(" "+why if why else ""))
            summary["state"]="complete"
        except (ProviderError,Gate,ValueError,KeyError,TypeError):
            summary["state"]="publish_error"
            raise
        finally:self.set("last_publish",summary)
    @staticmethod
    def flow_window(clock,t):
        if not options_session(clock,t):return False
        if "next_close" not in clock:return True
        try:return t<parse(clock["next_close"])
        except (TypeError,ValueError,OverflowError):return False
    def status(self):
        providers=provider_states()
        return {"mode":self.api.mode,"kill":self.get("kill",True),"scan":self.get("scan_state","not_started"),"last_scan":self.get("last_scan"),
           "errors":self.get("scan_errors",[]),"watchlist":self.watch,"limits":self.limits,"observation_only":observation_only(),"routes":discord_routes(),"last_publish":self.get("last_publish"),"alert_environment":self.get("alert_environment"),"build_sha":os.getenv("BUILD_SHA","unknown"),"coverage":self.last_coverage(),"feeds":{"stock":getattr(self.api,"stock_feed",None),"stock_consolidated":getattr(self.api,"stock_feed",None)=="sip","options":"opra"},
           "providers":providers,"ai_usage":self.ai_usage(),"market_flow":self.flow_summary(),
           "configured":{k:providers[k]["config"]=="configured" for k in ("data","broker","news","ai","discord")},
           "live_manual_enabled":not observation_only() and self.api.mode=="live" and os.getenv("ENABLE_LIVE_MANUAL")=="I_ACCEPT_LIVE_MANUAL_RISK" and os.getenv("REV004_LIVE_APPROVED")=="YES",
           "autopilot":"paper_enabled" if self.auto_enabled() else "locked", "auto_position":self.get("auto_position"),"auto_blocker":self.get("auto_blocker"),"operations":self.health()}
    def last_coverage(self):
        last=next((c for c in self.scan_cycles(5) if c["state"]!="running"),None)
        return last and {**(last["coverage"] or {}),"cycle":last["id"],"state":last["state"],"last_full_rotation_at":self.get("last_full_rotation_at")}
    def broker_view(self):
        a=self.api.account()
        return {"mode":self.api.mode,"account":{k:a.get(k) for k in ("status","equity","cash","buying_power","options_buying_power","options_trading_level","trading_blocked")},
                "positions":self.api.positions(),"orders":self.api.orders("all")}
    def execution_gate(self):
        """Observation-only lock (REV004 audit P0). Checked first on every submit/cancel/arm path."""
        if observation_only():raise Gate("observation-only mode: order execution is disabled on this server")
    def set_kill(self,enabled):
        with self.lock:
            if not enabled:
                if self.get("recovery_mode",True):raise Gate("exit recovery mode before arming")
                self.execution_gate()
            self.set("kill",bool(enabled));self.event("kill_switch","engaged" if enabled else "disengaged")
        return self.status()
    def check_order(self,symbol,qty,side,price=None):
        self.execution_gate()
        if self.get("kill",True):raise Gate("kill switch engaged")
        if self.get("recovery_mode",True):raise Gate("recovery mode engaged")
        if self.api.mode=="live" and (os.getenv("ENABLE_LIVE_MANUAL")!="I_ACCEPT_LIVE_MANUAL_RISK" or os.getenv("REV004_LIVE_APPROVED")!="YES"):raise Gate("live manual routing locked")
        if type(qty) is not int or not 1<=qty<=int(os.getenv("MAX_CONTRACTS","1")):raise Gate("quantity exceeds configured limit")
        if side not in {"buy","sell"}:raise Gate("invalid side")
        clock=self.api.clock();t0=now()
        if side=="buy" and not rth(clock,t0):raise Gate("entry window closed")
        if side=="sell" and (clock.get("is_open") is not True or not -2<=(t0-parse(clock["timestamp"])).total_seconds()<=30):raise Gate("broker session closed")
        root,expiry,cp,k=contract_parts(symbol)
        meta=self.api.contract(symbol)
        if meta.get("symbol")!=symbol or meta.get("underlying_symbol")!=root or meta.get("tradable") is not True or meta.get("status")!="active" or number(meta.get("multiplier"))!=100 or number(meta.get("size"))!=100:raise Gate("contract not verified standard")
        a=self.api.account()
        if not a.get("id") or a.get("id")!=os.getenv("EXPECTED_BROKER_ACCOUNT_ID"):raise Gate("account identity not pinned")
        if a.get("trading_blocked") is not False or a.get("status")!="ACTIVE":raise Gate("account unavailable")
        # Never allow short positions. Fail closed if another order is open.
        if self.api.orders("open"):raise Gate("open broker order must be reconciled first")
        with self.conn() as c:
            if c.execute("select count(*) from tickets where state in ('submitting','unknown')").fetchone()[0]:raise Gate("unresolved submission; reconcile first")
        positions=self.api.positions()
        q=self.api.quote(symbol).get("latestQuote") or {};t=now()
        if not fresh_quote(q,t):raise Gate("quote stale or invalid")
        if spread(q)>self.limits["spread"]:raise Gate("spread gate")
        actual=float(q["ap"] if side=="buy" else q["bp"])
        # Use conservative nickel increment even for penny contracts; rounded buy down, sell up.
        actual=(math.floor(actual*20+1e-7) if side=="buy" else math.ceil(actual*20-1e-7))/20
        if actual<=0:raise Gate("invalid rounded limit")
        if price is not None and (side=="buy" and actual>price or side=="sell" and actual<price):raise Gate("price moved; preview again")
        limit=actual if price is None else price
        if side=="buy":
            i=self.find(symbol)
            if not i or not i["actionable"]:raise Gate("no recent fully qualified scan")
            latest=self.api.quote(symbol); ds=number((latest.get("greeks") or {}).get("delta")); oi=number(meta.get("open_interest"))
            if ds is None or not self.limits["delta_min"]<=abs(ds)<=self.limits["delta_max"] or oi is None or oi<self.limits["oi"]:raise Gate("contract qualification changed")
            # Same gates as the scan's qualification, re-read from the current feed (REV004 audit): signed delta,
            # open-interest date, positive IV and a fresh underlying quote. No threshold differs from core.qualify.
            if (cp=="C" and ds<=0) or (cp=="P" and ds>=0):raise Gate("contract qualification changed: delta sign")
            iv=number(latest.get("impliedVolatility"))
            if iv is None or iv<=0:raise Gate("contract qualification changed: implied volatility")
            try:oiage=(now().astimezone(ET).date()-datetime.fromisoformat(meta["open_interest_date"]).date()).days
            except (KeyError,ValueError,TypeError):oiage=None
            if oiage is None or not 0<=oiage<=5:raise Gate("contract qualification changed: open interest date")
            if not fresh_quote(self.api.stock_quote(root),now()):raise Gate("underlying quote stale")
            if not fresh_quote(latest.get("latestQuote") or {},now()) or spread(latest["latestQuote"])>self.limits["spread"]:raise Gate("latest quote invalid")
            if float(latest["latestQuote"]["ap"])>float(q["ap"]):raise Gate("ask moved; retry preview")
            dte=(expiry-now().astimezone(ET).date()).days
            if not self.limits["dte_min"]<=dte<=self.limits["dte_max"]:raise Gate("DTE changed")
            if any(p.get("symbol")==symbol for p in positions):raise Gate("existing position")
            equity=number(a.get("equity"));cash=number(a.get("cash"));bp=number(a.get("options_buying_power"))
            if not equity or cash is None or bp is None or min(cash,bp)<limit*qty*100:raise Gate("cash or options buying power insufficient")
            cap=float(os.getenv("MAX_ORDER_DEBIT","500"))
            daily=float(os.getenv("MAX_DAILY_DEBIT","1000"))
            if not 0<cap<=10000 or not 0<daily<=20000:raise Gate("invalid debit limits")
            debit=limit*qty*100
            if debit>min(cap,equity*.01):raise Gate("maximum loss budget exceeded")
            self.risk_check(a,positions,debit)
            day=t.astimezone(ET).date().isoformat()
            with self.conn() as c:
                prior=[json.loads(r[0]) for r in c.execute("select data from tickets where state not in ('preview','expired','cancelled')")]
            used=sum(x["limit_price"]*x["qty"]*100 for x in prior if x.get("side")=="buy" and x.get("day")==day)
            if used+debit>daily:raise Gate("daily debit cap exceeded")
            if any(number(p.get("qty")) is None or number(p.get("qty"))<0 for p in positions):raise Gate("existing short/unknown position")
        else:
            owned=next((number(p.get("qty")) for p in positions if p.get("symbol")==symbol and p.get("side")=="long"),None)
            if owned is None or owned<qty:raise Gate("sell exceeds owned long position")
        return {"symbol":symbol,"side":side,"qty":qty,"limit_price":limit,"account_id":a["id"],"mode":self.api.mode,"day":t.astimezone(ET).date().isoformat(),"at":iso(t)}
    def preview(self,s,q,side):
        with self.lock:
            o=self.check_order(s,q,side);cid="aiqt-"+uuid.uuid4().hex[:30];o["id"]=cid
            o["expires_at"]=iso(now()+timedelta(seconds=30))
            with self.conn() as c:c.execute("insert into tickets values(?,?,?,?)",(cid,"preview",json.dumps(o),iso()))
            return o
    def confirm(self,cid,confirmation):
        with self.lock:
            with self.conn() as c:r=c.execute("select state,data from tickets where id=?",(cid,)).fetchone()
            if not r or r[0]!="preview":raise Gate("preview consumed or missing")
            o=json.loads(r[1])
            if confirmation!=("SUBMIT "+o["mode"].upper()):raise Gate("explicit order confirmation required")
            if parse(o["expires_at"])<now():raise Gate("preview expired")
            latest=self.check_order(o["symbol"],o["qty"],o["side"],o["limit_price"])
            if latest["account_id"]!=o["account_id"] or latest["mode"]!=o["mode"]:raise Gate("account changed")
            with self.conn() as c:
                if c.execute("update tickets set state='submitting' where id=? and state='preview'",(cid,)).rowcount!=1:raise Gate("preview consumed")
            payload={"symbol":o["symbol"],"qty":str(o["qty"]),"side":o["side"],"type":"limit","limit_price":f"{o['limit_price']:.2f}",
                     "time_in_force":"day","position_intent":"buy_to_open" if o["side"]=="buy" else "sell_to_close","client_order_id":cid}
            try:
                response=self.api.submit(payload)
                if not isinstance(response,dict) or not response.get("id"):raise ProviderError("missing_broker_order_id")
                # The ack must describe THIS order; an id alone proves nothing about what the broker accepted.
                problem=self.ack_mismatch(o,cid,response)
                if problem:
                    self.event("order_ack_mismatch",cid+" "+problem);raise ProviderError("broker_ack_identity_mismatch")
                state="broker_acknowledged"
            except ExecutionDisabled:
                # The adapter refused before any network call: provably nothing reached the broker.
                state="blocked_observation_only";response={"status":"not sent; observation-only mode"}
            except (ProviderError,ValueError,TypeError,KeyError):state="unknown";response={"status":"unknown; reconcile by client order ID"}
            with self.conn() as c:c.execute("update tickets set state=? where id=?",(state,cid))
            if state=="broker_acknowledged":self.record_reconciliation(cid,response)
            self.event("order",cid+" "+state)
            return {"client_order_id":cid,"state":state,"broker_status":response.get("status"),"broker_order_id":response.get("id"),"filled_qty":response.get("filled_qty")}
    @staticmethod
    def ack_mismatch(ticket,cid,order):
        """First field of a broker order that does not match our ticket, or None."""
        if order.get("client_order_id")!=cid:return "client_order_id"
        if order.get("symbol")!=ticket["symbol"]:return "symbol"
        if order.get("side")!=ticket["side"]:return "side"
        if number(order.get("qty"))!=ticket["qty"]:return "qty"
        account=order.get("account_id")   # not on every broker payload; when present it must be the pinned account
        if account is not None and account!=ticket["account_id"]:return "account"
        return None
    def reconcile(self,cid):
        with self.lock:
            with self.conn() as c:r=c.execute("select state,data from tickets where id=?",(cid,)).fetchone()
            if not r or r[0] not in {"unknown","submitting","broker_acknowledged"}:raise Gate("unknown ticket")
            ticket=json.loads(r[1]);acct=self.api.account()
            if acct.get("id")!=ticket["account_id"] or acct.get("id")!=os.getenv("EXPECTED_BROKER_ACCOUNT_ID") or self.api.mode!=ticket["mode"]:raise Gate("reconciliation account mismatch")
            order=self.api.by_client_id(cid)
            if order.get("symbol")!=ticket["symbol"] or order.get("side")!=ticket["side"]:raise Gate("reconciliation order mismatch")
            if order.get("client_order_id")!=cid or not order.get("id"):raise Gate("reconciliation mismatch")
            if number(order.get("qty"))!=ticket["qty"]:raise Gate("reconciliation quantity mismatch")
            filled=number(order.get("filled_qty"))
            if filled is not None and not 0<=filled<=ticket["qty"]:raise Gate("reconciliation fill exceeds order")
            with self.conn() as c:c.execute("update tickets set state='broker_acknowledged' where id=?",(cid,))
            self.record_reconciliation(cid,order)
            self.event("reconcile",cid+" "+str(order.get("status")))
            return {"state":"broker_acknowledged","broker_status":order.get("status"),"filled_qty":order.get("filled_qty"),"broker_order_id":order.get("id")}
    def tickets(self):
        with self.conn() as c:return [{"id":r[0],"state":r[1],"data":json.loads(r[2])} for r in c.execute("select id,state,data from tickets order by at desc limit 100")]
    def auto_enabled(self):
        return not observation_only() and self.api.mode=="paper" and os.getenv("ENABLE_PAPER_AUTOPILOT")=="I_ACCEPT_PAPER_AUTOMATION"
    def auto_tick(self):
        """Paper-only autonomous pilot; deliberately never routes live. One dedicated position.
        Uncertain submissions and mismatched inventory require operator reconciliation.
        """
        if not self.auto_enabled() or self.get("kill",True):return
        try:
            with self.lock:
                self._auto_tick_locked()
        except (ProviderError,Gate,ValueError,KeyError,TypeError) as e:
            reason=str(e) if isinstance(e,(ProviderError,Gate)) else "invalid_provider_payload"
            if self.get("auto_blocker")!=reason:self.event("paper_auto_blocked",reason)
            self.set("auto_blocker",reason)
    def _auto_tick_locked(self):
        clock=self.api.clock();t=now()
        if clock.get("is_open") is not True or not -2<=(t-parse(clock["timestamp"])).total_seconds()<=30:return
        if self.api.account().get("id")!=os.getenv("EXPECTED_BROKER_ACCOUNT_ID"):raise Gate("auto account not pinned")
        active=self.get("auto_position")
        positions=self.api.positions()
        open_orders=self.api.orders("open")
        terminal={"filled","canceled","expired","rejected","done_for_day"}
        if active:
            cid=active.get("pending_id")
            if cid:
                # A preview persisted before confirmation can be abandoned safely only if
                # its durable ticket still says preview (no sending transition occurred).
                with self.conn() as c: local=c.execute("SELECT state FROM tickets WHERE id=?",(cid,)).fetchone()
                if local and local[0]=="preview":
                    with self.conn() as c:c.execute("UPDATE tickets SET state='expired' WHERE id=? AND state='preview'",(cid,))
                    if active["phase"]=="entry":
                        if positions:raise Gate("untracked position after unsent preview")
                        self.set("auto_position",None);self.event("auto_unsent_preview",cid);return
                    active.update({"phase":"holding","pending_id":None})
                    self.set("auto_position",active);self.event("auto_unsent_preview",cid);return
                # Only broker-reported terminal statuses permit the next state.
                order=self.api.by_client_id(cid)
                if order.get("client_order_id")!=cid:raise Gate("auto order identity mismatch")
                st=order.get("status")
                if st not in terminal:
                    # Do not resubmit/cancel automatically; operator may intervene.
                    raise Gate("auto pending order: "+str(st))
                self.reconcile(cid)
                qty=number(order.get("filled_qty"))
                if qty is None or qty not in (0,1):raise Gate("unexpected auto fill quantity")
                if active["phase"]=="entry":
                    if qty==0:
                        if positions:raise Gate("untracked position during entry")
                        self.set("auto_position",None);return
                    avg=number(order.get("filled_avg_price"))
                    if not avg or avg<=0:raise Gate("missing confirmed entry price")
                    active.update({"phase":"holding","pending_id":None,"entry_price":avg,"entry_at":order.get("filled_at") or iso(t)})
                    self.set("auto_position",active)
                else:
                    if qty==1:
                        if positions:raise Gate("position not flat after exit; verify broker")
                        self.set("auto_position",None);self.event("paper_auto_exit_fill",cid);return
                    active.update({"phase":"holding","pending_id":None})
                    self.set("auto_position",active)
            if len(positions)!=1 or positions[0].get("symbol")!=active["symbol"] or positions[0].get("side")!="long" or number(positions[0].get("qty"))!=1:
                raise Gate("auto inventory mismatch")
            if open_orders:raise Gate("auto waits for open order reconciliation")
            q=self.api.quote(active["symbol"]).get("latestQuote") or {}
            if not fresh_quote(q,now()):raise Gate("auto exit quote stale")
            bid=float(q["bp"]);entry=active["entry_price"];elapsed=(t-parse(active["entry_at"])).total_seconds()
            _,exp,_,_=contract_parts(active["symbol"])
            reason=active.get("exit_reason")
            if not reason:
                if bid<=entry*.8:reason="paper_stop_threshold"
                elif bid>=entry*1.4:reason="paper_target_threshold"
                elif elapsed>=3600:reason="paper_time_exit"
                elif (exp-t.astimezone(ET).date()).days<=1:reason="paper_expiry_guard"
            if reason:
                p=self.preview(active["symbol"],1,"sell")
                active.update({"phase":"exit","pending_id":p["id"],"exit_reason":reason});self.set("auto_position",active)
                self.confirm(p["id"],"SUBMIT PAPER")
                self.event("paper_auto_exit_requested",reason)
            self.set("auto_blocker",None)
            return
        if positions or open_orders:raise Gate("auto requires dedicated flat paper account")
        if not rth(clock,t):return
        day=t.astimezone(ET).date().isoformat()
        if self.get("auto_last_entry_day")==day:return
        i=next((x for x in self.list() if x["actionable"]),None)
        if not i:return
        p=self.preview(i["symbol"],1,"buy")
        # Persist intention before sending; uncertain state is never retried blindly.
        self.set("auto_position",{"symbol":i["symbol"],"phase":"entry","pending_id":p["id"]})
        self.set("auto_last_entry_day",day)
        self.confirm(p["id"],"SUBMIT PAPER")
        self.event("paper_auto_entry_requested",i["symbol"])
        self.set("auto_blocker",None)
