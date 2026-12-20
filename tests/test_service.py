import os, tempfile, unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from agentiqt.core import *
from agentiqt.service import Service,Gate
from agentiqt.providers import ProviderError
T=datetime(2026,12,16,15,0,tzinfo=timezone.utc)
S="AAPL270115C00200000"
def quote(t=T):return {"bp":1.95,"ap":2,"t":t.isoformat()}
def snapshot():return {"latestQuote":quote(),"greeks":{"delta":.5},"impliedVolatility":.35}
def metadata():return {"symbol":S,"underlying_symbol":"AAPL","tradable":True,"status":"active","size":"100","multiplier":"100","open_interest":"200","open_interest_date":"2026-12-15"}
def bars():
    days=[T-timedelta(days=x) for x in range(1,17) if (T-timedelta(days=x)).weekday()<5]
    return [{"t":d.isoformat(),"v":100,"vw":2} for d in days]+[{"t":T.isoformat(),"v":1000,"vw":2}]
class Fake:
    mode="paper"
    fails=False
    submitted=[]
    def clock(self):return {"is_open":True,"timestamp":T.isoformat()}
    def stock_quote(self,s):return {"bp":199,"ap":201,"t":T.isoformat()}
    def chain(self,*a):return {S:snapshot()}
    def bars(self,*a):return {S:bars()}
    def quote(self,s):return snapshot()
    def contract(self,s):return metadata()
    def account(self):return {"id":"paper-1","status":"ACTIVE","trading_blocked":False,"equity":"1000000","last_equity":"1000000","cash":"1000000","options_buying_power":"1000000"}
    def positions(self):return []
    def orders(self,*a):return []
    def submit(self,o):
        self.submitted.append(o)
        if self.fails:raise ProviderError("provider_transport_or_json_error")
        # A real broker ack echoes the order; the service now verifies that echo (REV004 audit).
        return {"id":"order-id","status":"accepted","filled_qty":"0","client_order_id":o["client_order_id"],"symbol":o["symbol"],"side":o["side"],"qty":o["qty"]}
    def by_client_id(self,cid):return {"client_order_id":cid,"symbol":S,"side":"buy","qty":"1","id":"order-id","status":"filled","filled_qty":"1"}
class Core(unittest.TestCase):
    def test_quote(self):
        self.assertTrue(fresh_quote(quote(),T))
        self.assertFalse(fresh_quote(quote(T-timedelta(seconds=16)),T))
        self.assertFalse(fresh_quote({"bp":3,"ap":2,"t":iso(T)},T))
    def test_baseline(self):
        self.assertEqual(baseline(bars(),T)["relative_volume"],10)
        self.assertIsNone(baseline(bars()[-3:],T))
    def test_qualify(self):
        i=qualify(S,snapshot(),metadata(),bars(),200,T,default_limits())
        self.assertTrue(i["qualified"],i["reasons"])
        self.assertEqual(i["max_loss_per_contract"],200)
        bad=metadata();bad["size"]="50"
        self.assertFalse(qualify(S,snapshot(),bad,bars(),200,T,default_limits())["qualified"])
    def test_rth(self):
        self.assertTrue(rth({"is_open":True,"timestamp":iso(T)},T))
        late=T.replace(hour=21)
        self.assertFalse(rth({"is_open":True,"timestamp":iso(late)},late))
class ServiceFixture(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.env=patch.dict(os.environ,{"WATCHLIST":"AAPL","EXPECTED_BROKER_ACCOUNT_ID":"paper-1","MAX_CONTRACTS":"1","MAX_ORDER_DEBIT":"500","MAX_DAILY_DEBIT":"1000","DISCORD_ENABLED":"false","ENABLE_LIVE_MANUAL":"NO",
            "OBSERVATION_ONLY":"false"})  # the execution tests below exercise the unlocked path; tests/test_audit_execution.py covers the default lock
        self.env.start();self.addCleanup(self.env.stop)
        self.time=patch("agentiqt.service.now",return_value=T);self.time.start();self.addCleanup(self.time.stop)
        self.f=Fake();self.f.submitted=[];self.f.fails=False
        self.s=Service(self.f,self.temp.name+"/test.db");self.s.scan()
    def arm(self):self.s.set("recovery_mode",False);self.s.set("kill",False)
class Integration(ServiceFixture):
    def test_scan(self):
        self.assertEqual(self.s.status()["scan"],"complete")
        self.assertTrue(self.s.list()[0]["actionable"])
    def test_kill(self):
        with self.assertRaisesRegex(Gate,"kill switch"):self.s.preview(S,1,"buy")
        self.assertFalse(self.f.submitted)
    def test_confirmation_and_idempotency(self):
        self.arm();p=self.s.preview(S,1,"buy")
        with self.assertRaisesRegex(Gate,"explicit"):self.s.confirm(p["id"],"wrong")
        r=self.s.confirm(p["id"],"SUBMIT PAPER")
        self.assertEqual(r["broker_status"],"accepted")
        self.assertEqual(r["filled_qty"],"0")
        with self.assertRaises(Gate):self.s.confirm(p["id"],"SUBMIT PAPER")
        self.assertEqual(len(self.f.submitted),1)
    def test_unknown_no_retry(self):
        self.arm();p=self.s.preview(S,1,"buy");self.f.fails=True
        self.assertEqual(self.s.confirm(p["id"],"SUBMIT PAPER")["state"],"unknown")
        with self.assertRaisesRegex(Gate,"unresolved"):self.s.preview(S,1,"buy")
        self.assertEqual(len(self.f.submitted),1)
        self.assertEqual(self.s.reconcile(p["id"])["broker_status"],"filled")
    def test_live_lock(self):
        self.arm();self.f.mode="live"
        with self.assertRaisesRegex(Gate,"live manual"):self.s.preview(S,1,"buy")
    def test_size(self):
        self.arm()
        with self.assertRaisesRegex(Gate,"quantity"):self.s.preview(S,2,"buy")
    def test_no_short(self):
        self.arm()
        with self.assertRaisesRegex(Gate,"owned"):self.s.preview(S,1,"sell")
    def test_expired(self):
        self.arm();p=self.s.preview(S,1,"buy")
        # Stored preview expiration based on mocked clock; move beyond it.
        with patch("agentiqt.service.now",return_value=T+timedelta(seconds=31)):
            with self.assertRaisesRegex(Gate,"expired"): self.s.confirm(p["id"],"SUBMIT PAPER")
    def test_account_pin(self):
        self.arm()
        with patch.dict(os.environ,{"EXPECTED_BROKER_ACCOUNT_ID":"wrong"}):
            with self.assertRaisesRegex(Gate,"pinned"):self.s.preview(S,1,"buy")
    def test_partial_fail_closed(self):
        self.s.set("scan_state","partial");self.arm()
        with self.assertRaisesRegex(Gate,"qualified"):self.s.preview(S,1,"buy")
    def test_restart_kill(self):
        self.arm();s2=Service(self.f,self.temp.name+"/test.db")
        self.assertTrue(s2.get("kill"))

class PaperAuto(ServiceFixture):
    # Test paper autopilot independently of manual execution checks.
    def test_paper_auto_entry(self):
        self.arm()
        with patch.dict(os.environ,{"ENABLE_PAPER_AUTOPILOT":"I_ACCEPT_PAPER_AUTOMATION"}):
            self.s.auto_tick()
            self.assertEqual(len(self.f.submitted),1)
            self.assertEqual(self.s.get("auto_position")["phase"],"entry")
            self.assertEqual(self.f.submitted[0]["position_intent"],"buy_to_open")
    def test_paper_auto_never_live(self):
        self.arm();self.f.mode="live"
        with patch.dict(os.environ,{"ENABLE_PAPER_AUTOPILOT":"I_ACCEPT_PAPER_AUTOMATION","ENABLE_LIVE_MANUAL":"I_ACCEPT_LIVE_MANUAL_RISK"}):
            self.s.auto_tick()
            self.assertEqual(len(self.f.submitted),0)
    def test_paper_auto_exit_confirmed_entry(self):
        self.arm()
        with patch.dict(os.environ,{"ENABLE_PAPER_AUTOPILOT":"I_ACCEPT_PAPER_AUTOMATION"}):
            self.s.auto_tick();cid=self.s.get("auto_position")["pending_id"]
            self.f.by_client_id=lambda c:{"client_order_id":c,"symbol":S,"side":"buy","qty":"1","id":"order-id","status":"filled","filled_qty":"1","filled_avg_price":"3","filled_at":T.isoformat()}
            self.f.positions=lambda:[{"symbol":S,"side":"long","qty":"1"}]
            self.s.auto_tick()
            self.assertEqual(len(self.f.submitted),2)
            self.assertEqual(self.f.submitted[-1]["position_intent"],"sell_to_close")
            self.assertEqual(self.s.get("auto_position")["phase"],"exit")
