import os,tempfile,asyncio,unittest
from datetime import timedelta
from unittest.mock import patch,Mock,AsyncMock
from fastapi import HTTPException
from fastapi.testclient import TestClient
from agentiqt.security import Sessions
from agentiqt.app import app,supervised_loop
from agentiqt.strategy import completed_bars,cross_signals,backtest
from agentiqt.operations import event_id,relay,ibkr_snapshot
from agentiqt.service import Gate
from agentiqt.providers import ProviderError
from test_service import ServiceFixture,T,S,metadata

class Security(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{"ADMIN_TOKEN":"x"*48,"ADMIN_USERNAME":"owner","ADMIN_PASSWORD":"fixture-password","ADMIN_PASSWORD_HASH":"","ALLOW_LEGACY_ADMIN_TOKEN":"NO","SESSION_TTL_SECONDS":"60"})
        self.env.start();self.addCleanup(self.env.stop)
        self.t=100.;self.s=Sessions(lambda:self.t)
    def test_session_expiry(self):
        token=self.s.login("local","owner","fixture-password")["token"]
        self.assertEqual(self.s.authorize("Bearer "+token),token)
        self.t+=61
        with self.assertRaises(HTTPException):self.s.authorize("Bearer "+token)
    def test_logout_revocation(self):
        token=self.s.login("local","owner","fixture-password")["token"]
        self.s.revoke(token)
        with self.assertRaises(HTTPException):self.s.authorize("Bearer "+token)
    def test_no_legacy_default(self):
        with self.assertRaises(HTTPException):self.s.authorize("Bearer "+"x"*48)
    def test_rate_limit(self):
        for _ in range(5):
            with self.assertRaises(HTTPException) as e:self.s.login("local","owner","wrong")
            self.assertEqual(e.exception.status_code,401)
        with self.assertRaises(HTTPException) as e:self.s.login("local","owner","fixture-password")
        self.assertEqual(e.exception.status_code,429)
        self.t+=301
        self.assertTrue(self.s.login("local","owner","fixture-password")["ok"])
    def test_http_login_and_logout(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{"DB_FILE":d+"/test.db","SCAN_ENABLED":"false","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO","ADVISORY_SCAN_ENABLED":"false"}):
            with TestClient(app) as c:
                self.assertEqual(c.post("/api/login",json={"username":"owner","password":"bad"}).status_code,401)
                r=c.post("/api/login",json={"username":"owner","password":"fixture-password"})
                self.assertEqual(r.status_code,200);h={"Authorization":"Bearer "+r.json()["token"]}
                self.assertEqual(c.get("/api/operations",headers=h).status_code,200)
                self.assertEqual(c.post("/api/kill",headers=h,json={"enabled":False}).status_code,409)
                self.assertEqual(c.post("/api/logout",headers=h).status_code,200)
                self.assertEqual(c.get("/api/status",headers=h).status_code,401)

class Operations(ServiceFixture):
    def test_recovery_and_risk(self):
        self.assertTrue(self.s.get("recovery_mode"))
        self.s.set_recovery(False);self.assertTrue(self.s.get("kill"))
        self.s.set("kill",False)
        self.s.preview(S,1,"buy")
        self.s.set_recovery(True)
        self.assertTrue(self.s.get("kill"))
    def test_aggregate_loss(self):
        self.arm()
        account=self.f.account(); account["last_equity"]="1100000"
        self.f.account=lambda:account
        with self.assertRaisesRegex(Gate,"daily equity loss"):self.s.preview(S,1,"buy")
    def test_aggregate_exposure(self):
        self.arm()
        self.f.positions=lambda:[{"symbol":"OTHER","asset_class":"us_option","side":"long","qty":"1","cost_basis":"35000","market_value":"30000"}]
        with self.assertRaisesRegex(Gate,"exposure limit"):self.s.preview(S,1,"buy")
    def test_config_invalidate(self):
        self.s.configure(["AAPL","MSFT","MSFT"])
        self.assertEqual(self.s.watch,["AAPL","MSFT"])
        self.assertFalse(self.s.list()[0]["actionable"])
        with self.assertRaises(Gate):self.s.configure(["BAD!"])
    def test_config_persistent(self):
        self.s.configure(["MSFT"])
        from agentiqt.service import Service
        self.assertEqual(Service(self.f,self.s.db).watch,["MSFT"])
    def test_busy_config(self):
        with self.s.scan_lock:
            with self.assertRaises(Gate):self.s.configure(["MSFT"])
    def test_reconciliation_account(self):
        self.arm();p=self.s.preview(S,1,"buy");self.s.confirm(p["id"],"SUBMIT PAPER")
        with patch.dict(os.environ,{"EXPECTED_BROKER_ACCOUNT_ID":"wrong"}):
            with self.assertRaisesRegex(Gate,"account mismatch"):self.s.reconcile(p["id"])
    def test_paper_cancel(self):
        self.arm();p=self.s.preview(S,1,"buy");self.s.confirm(p["id"],"SUBMIT PAPER")
        self.f.orders=lambda *a:[{"id":"oid","client_order_id":p["id"],"symbol":S,"side":"buy"}]
        self.f.cancel=Mock()
        r=self.s.cancel_owned_order("oid","CANCEL PAPER ORDER")
        self.assertFalse(r["terminal"]);self.f.cancel.assert_called_once_with("oid")
        self.assertTrue(self.s.get("recovery_mode"))
    def test_cancel_live_denied(self):
        self.f.mode="live"
        with self.assertRaises(Gate):self.s.cancel_owned_order("oid","CANCEL PAPER ORDER")
    def test_confirmed_event_dedupe(self):
        from agentiqt.core import iso
        closes=[100]*20+[105]
        self.f.stock_bars=lambda *a:[{"t":iso(T-timedelta(days=len(closes)-i)),"o":c,"c":c} for i,c in enumerate(closes)]
        with patch("agentiqt.institutional.now",return_value=T),patch.dict(os.environ,{"DISCORD_ADVISORY_ENABLED":"true","ADVISORY_SMA_PERIOD":"20","ADVISORY_DELIVERY_ENABLED":"true"}):
            r=self.s.scan_advisory();self.assertEqual(r["state"],"complete");self.assertEqual(len(r["events"]),1)
            self.s.scan_advisory()
            with patch("agentiqt.institutional.relay",return_value="receipt") as mock:
                self.s.deliver_advisories();self.s.deliver_advisories();mock.assert_called_once()
            self.assertEqual(len(self.s.advisories()["events"]),1)
            self.assertEqual(self.s.advisories()["deliveries"][0]["state"],"delivered")

class Strategies(unittest.TestCase):
    def test_closed_bars_exclude_today(self):
        rows=[{"t":(T-timedelta(days=1)).isoformat(),"o":1,"c":2},{"t":T.isoformat(),"o":2,"c":3}]
        self.assertEqual(len(completed_bars(rows,T)),1)
    def test_next_open_not_signal_close(self):
        bars=[{"date":str(i),"open":o,"close":c} for i,(o,c) in enumerate([(10,10),(10,10),(10,11),(20,11),(11,9),(8,8)])]
        signals=cross_signals(bars,2)
        self.assertEqual([s["side"] for s in signals],["BUY","SELL"])
        r=backtest(bars,2,0)
        self.assertEqual(r["closed_trades"][0]["return_pct"],-60)
    def test_relay_unconfigured(self):
        with patch.dict(os.environ,{"ANDROID_RELAY_URL":"","ANDROID_RELAY_SECRET":""}):
            with self.assertRaises(ProviderError):relay("android",{"id":"e"})
    def test_ibkr_unconfigured(self):
        with patch.dict(os.environ,{"IBKR_READONLY_RELAY_URL":"","IBKR_READONLY_RELAY_SECRET":""}):
            with self.assertRaises(ProviderError):ibkr_snapshot()
    def test_supervisor_busy_then_continues(self):
        async def run():
            calls=[];service=Mock()
            def work():
                calls.append(1)
                if len(calls)==1:raise Gate("busy")
            async def snooze(_):
                if len(calls)>=2:raise asyncio.CancelledError
            with patch("agentiqt.app.asyncio.sleep",side_effect=snooze):
                with self.assertRaises(asyncio.CancelledError):await supervised_loop(service,"scan",work,90)
            self.assertEqual(len(calls),2)
        asyncio.run(run())
