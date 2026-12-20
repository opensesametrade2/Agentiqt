"""REV004 audit, P0 scanner reliability: every scan cycle is accounted for, and health tells a live
worker, a running scan, a stuck scan and the last successful data apart.
FIXTURES ONLY: temp DB, patched clock + monotonic clock, fake provider, Discord off (no egress)."""
import asyncio, os, tempfile, unittest
from datetime import timedelta
from unittest.mock import patch
from fastapi.testclient import TestClient
from agentiqt.core import parse
from agentiqt.service import Service
from agentiqt import app as appmod
from test_service import T, bars, metadata
from test_alert_ledger import Clock, http_error, transport

def occ(ticker):return ticker+"270115C00200000"
class Market:
    """SYNTHETIC provider. AAPL qualifies; AMD has one contract that fails spread + open interest;
    MSFT has no contract in the delta band; NVDA is rate limited; TSLA times out; QQQ has a stale quote."""
    mode="paper"
    def __init__(self,clock):self.c=clock;self.clock_error=None;self.open=True;self.on_ticker=None
    def clock(self):
        if self.clock_error:raise self.clock_error
        return {"is_open":self.open,"timestamp":self.c.t.isoformat()}
    def stock_quote(self,s):
        if s=="NVDA":raise http_error(429)
        if s=="TSLA":raise transport("timeout")
        if s=="BOOM":raise RuntimeError("not an expected provider failure")
        t=self.c.t-timedelta(seconds=60) if s=="QQQ" else self.c.t
        return {"bp":199,"ap":201,"t":t.isoformat()}
    def quote(self,s):
        wide=s.startswith("AMD")
        return {"latestQuote":{"bp":1.0 if wide else 1.95,"ap":2,"t":self.c.t.isoformat()},"greeks":{"delta":.5},"impliedVolatility":.35}
    def chain(self,ticker,*a):
        if self.on_ticker:self.on_ticker(ticker)
        return {} if ticker=="MSFT" else {occ(ticker):self.quote(occ(ticker))}
    def bars(self,symbols,*a):return {s:bars() for s in symbols}
    def contract(self,s):
        m=metadata();m["symbol"]=s;m["underlying_symbol"]=s[:-15]
        if s.startswith("AMD"):m["open_interest"]="20"
        return m

class CycleFixture(unittest.TestCase):
    WATCH="AAPL,AMD,MSFT,NVDA,TSLA,QQQ"
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.db=self.temp.name+"/cycles.db"
        env=patch.dict(os.environ,{"WATCHLIST":self.WATCH,"DISCORD_ENABLED":"false","SCAN_ENABLED":"true","SCAN_INTERVAL_SECONDS":"90","ENABLE_LIVE_MANUAL":"NO"})
        env.start();self.addCleanup(env.stop)
        self.clock=Clock()
        for target in ("agentiqt.service.now","agentiqt.ledger.now"):
            p=patch(target,side_effect=lambda:self.clock());p.start();self.addCleanup(p.stop)
        self.api=Market(self.clock)
        self.ticks=0
    def mono(self):
        self.ticks+=1;return self.ticks*0.25                         # every reading is 250 ms later
    def service(self):
        s=Service(self.api,self.db);s.mono=self.mono;return s

class Accounting(CycleFixture):
    def test_partial_cycle_counts_reasons_latency_and_next_due(self):
        s=self.service();s.scan()
        self.assertEqual(s.get("scan_state"),"partial")
        cycles=s.scan_cycles()
        self.assertEqual(len(cycles),1)
        c=cycles[0]
        self.assertEqual(c["state"],"partial")
        self.assertEqual((c["configured"],c["scanned"],c["failed"],c["skipped"]),(6,3,3,0))
        self.assertEqual((c["contracts"],c["qualified"]),(2,1))
        self.assertEqual(c["rejections"],{"no_shortlisted_contract":1,"open_interest":1,"spread":1})
        p=c["provider"]
        self.assertEqual(p["errors_by_category"],{"rate_limited":1,"stale_quote":1,"timeout":1})
        self.assertEqual(p["rate_limited"],1)
        self.assertEqual(p["latency_category"],"timeout")
        self.assertEqual((p["ticker_ms_max"],p["ticker_ms_median"]),(250,250))   # one monotonic step per ticker
        self.assertEqual(c["duration_ms"],(self.ticks-1)*250)                    # first reading to last reading
        self.assertEqual(c["duration_ms"],13*250)                                # begin + 6 tickers x 2 + end
        self.assertGreater(c["ended_at"],c["started_at"])
        self.assertEqual(c["next_due_at"],(parse(c["ended_at"])+timedelta(seconds=90)).isoformat())
        self.assertEqual([(e["ticker"],e["category"]) for e in c["errors"]],[("NVDA","rate_limited"),("TSLA","timeout"),("QQQ","stale_quote")])
        self.assertEqual(s.status()["errors"],c["errors"])
        self.assertIsNone(s.get("last_complete_scan"))                           # partial data is not "last successful"
        self.assertIsNotNone(s.get("last_scan"))
    def test_complete_cycle_is_the_last_successful_scan(self):
        os.environ["WATCHLIST"]="AAPL,MSFT"
        s=self.service();s.scan()
        c=s.scan_cycles()[0]
        self.assertEqual((c["state"],c["configured"],c["scanned"],c["failed"],c["skipped"],c["qualified"]),("complete",2,2,0,0,1))
        self.assertEqual(c["rejections"],{"no_shortlisted_contract":1})
        self.assertEqual(c["provider"]["latency_category"],"normal")
        self.assertEqual(s.get("last_complete_scan"),c["ended_at"])
        self.assertEqual(s.scanner_state()["last_successful_scan"],c["ended_at"])
    def test_a_cycle_longer_than_its_interval_is_reported_slow(self):
        os.environ["WATCHLIST"]="AAPL"
        s=self.service();steps=iter([0,0,100,100]);s.mono=lambda:next(steps)   # 100 s of work, 90 s interval
        s.scan()
        c=s.scan_cycles()[0]
        self.assertEqual((c["state"],c["duration_ms"],c["provider"]["latency_category"]),("complete",100000,"slower_than_interval"))

class CurrentCycleErrors(CycleFixture):
    def test_top_level_error_replaces_the_previous_cycles_errors(self):
        s=self.service();s.scan()
        before=s.status()["errors"]
        self.assertEqual(len(before),3)
        self.api.clock_error=http_error(503)                         # the broker clock fails before any ticker
        s.scan()
        now_errors=s.status()["errors"]
        latest=s.scan_cycles()[0]
        self.assertEqual(s.get("scan_state"),"error")
        self.assertEqual(now_errors,[{"ticker":"*","error":"provider_http_503","category":"provider_unavailable","cycle":latest["id"]}])
        self.assertEqual((latest["state"],latest["error"],latest["scanned"],latest["failed"],latest["skipped"]),("error","provider_http_503",0,0,6))
        self.assertEqual(latest["errors"],now_errors)
        self.assertEqual(s.scan_cycles()[1]["errors"],before)        # the older cycle keeps its own errors
    def test_outside_session_shows_no_stale_errors(self):
        s=self.service();s.scan()
        self.api.open=False;s.scan()
        c=s.scan_cycles()[0]
        self.assertEqual((s.get("scan_state"),c["state"],c["skipped"],c["scanned"]),("outside_session","outside_session",6,0))
        self.assertEqual(s.status()["errors"],[])
    def test_unexpected_exception_closes_the_cycle_and_frees_the_lock(self):
        os.environ["WATCHLIST"]="AAPL,BOOM,MSFT"
        s=self.service()
        with self.assertRaises(RuntimeError):s.scan()
        c=s.scan_cycles()[0]
        self.assertEqual((c["state"],c["error"],c["scanned"],c["skipped"]),("error","unexpected_error",1,2))
        self.assertEqual(s.get("scan_state"),"error")
        self.assertEqual(s.status()["errors"][0]["cycle"],c["id"])
        os.environ["WATCHLIST"]="AAPL";s.watch=["AAPL"];s.scan()     # the scan lock was released
        self.assertEqual(s.scan_cycles()[0]["state"],"complete")

class ScannerState(CycleFixture):
    def setUp(self):
        super().setUp();os.environ["WATCHLIST"]="AAPL,MSFT"
    def beat(self,s,seconds_ago):s.set("scan_heartbeat",(self.clock.t-timedelta(seconds=seconds_ago)).isoformat())
    def test_disabled_and_not_started(self):
        s=self.service()
        st=s.scanner_state()
        self.assertEqual((st["state"],st["worker_alive"],st["scan_in_progress"],st["last_successful_scan"]),("not_started",False,False,None))
        with patch.dict(os.environ,{"SCAN_ENABLED":"false"}):
            self.assertEqual(s.scanner_state()["state"],"disabled")
    def test_running_is_seen_from_inside_a_scan_and_idle_after_it(self):
        s=self.service();seen=[]
        self.api.on_ticker=lambda ticker:seen.append(s.scanner_state())
        s.scan()
        first,second=seen
        self.assertEqual((first["state"],first["scan_in_progress"],first["scan_stalled"],first["worker_alive"]),("running",True,False,True))
        self.assertEqual((first["current_cycle"]["scanned"],second["current_cycle"]["scanned"]),(0,1))
        self.beat(s,5)
        st=s.scanner_state()
        self.assertEqual((st["state"],st["worker_alive"],st["scan_in_progress"]),("idle",True,False))
        self.assertEqual(st["last_cycle"]["state"],"complete")
        self.assertEqual(st["next_due_at"],st["last_cycle"]["next_due_at"])
    def test_a_scan_without_progress_is_stalled_not_alive(self):
        s=self.service();s.scan();good=s.get("last_complete_scan")
        cycle=s.cycle_begin(2)                                       # a cycle that started and then hangs
        st=s.scanner_state()
        self.assertEqual(st["stall_after_seconds"],600)
        self.assertEqual((st["state"],st["scan_stalled"]),("running",False))
        self.clock.t+=timedelta(seconds=601)
        st=s.scanner_state()
        self.assertEqual((st["state"],st["scan_in_progress"],st["scan_stalled"],st["worker_alive"]),("stalled",True,True,False))
        self.assertEqual(st["current_cycle"]["id"],cycle.id)
        self.assertEqual(st["last_successful_scan"],good)            # old good data is still reported, with its age
        self.assertGreater(st["last_successful_scan_age_seconds"],600)
    def test_a_worker_that_stopped_coming_back_is_overdue(self):
        s=self.service();s.scan();self.beat(s,0)
        self.clock.t+=timedelta(seconds=90+600+5);
        st=s.scanner_state()
        self.assertEqual((st["state"],st["worker_alive"],st["scan_in_progress"]),("overdue",False,False))
    def test_restart_closes_a_cycle_left_running(self):
        s=self.service();cycle=s.cycle_begin(2);cycle.scanned=1;s.cycle_progress(cycle)
        again=self.service()
        row=again.scan_cycles()[0]
        self.assertEqual((row["id"],row["state"],row["error"],row["scanned"],row["skipped"]),(cycle.id,"interrupted","process_restarted",1,1))
        self.assertFalse(again.scanner_state()["scan_in_progress"])

class ProductionEntrypoint(CycleFixture):
    def test_supervised_loop_writes_a_cycle_and_health_reports_it(self):
        """app.lifespan schedules supervised_loop(svc,'scan',svc.scan,interval): drive exactly that."""
        os.environ["WATCHLIST"]="AAPL,MSFT"
        s=self.service()
        async def stop(_):raise asyncio.CancelledError()
        with patch("agentiqt.app.asyncio.sleep",stop):
            with self.assertRaises(asyncio.CancelledError):asyncio.run(appmod.supervised_loop(s,"scan",s.scan,90))
        self.assertEqual([c["state"] for c in s.scan_cycles()],["complete"])
        h=s.health()
        self.assertEqual(h["scanner"]["last_cycle"]["scanned"],2)
        self.assertEqual(h["scan_state"],"complete")                 # the fields that existed before are still there
        self.assertIn("scan_loop_stale",h)
    def test_endpoints_are_private(self):
        token="test_token_"+"a"*40
        with patch.dict(os.environ,{"ADMIN_TOKEN":token,"DB_FILE":self.temp.name+"/api.db","SCAN_ENABLED":"false","ALLOW_LEGACY_ADMIN_TOKEN":"YES","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO"}):
            with TestClient(appmod.app) as c:
                self.assertEqual(c.get("/api/scan-cycles").status_code,401)
                h={"Authorization":"Bearer "+token}
                self.assertEqual(c.get("/api/scan-cycles",headers=h).json(),[])
                self.assertEqual(c.get("/api/operations",headers=h).json()["scanner"]["state"],"disabled")
                self.assertEqual(c.get("/api/status",headers=h).json()["operations"]["scanner"]["scan_in_progress"],False)
