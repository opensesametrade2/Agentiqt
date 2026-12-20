"""REV004 audit, P0 execution safeguards (acceptance A14-A16). Fake broker only: no network."""
import os, tempfile, unittest
from unittest.mock import patch, Mock
from fastapi.testclient import TestClient
import agentiqt.providers as providers
from agentiqt.providers import Alpaca, ExecutionDisabled, ProviderError
from agentiqt.service import Service, Gate
from test_service import ServiceFixture, Fake, T, S

LOCK="observation-only"
class ObservationOnly(ServiceFixture):
    """A14: with the lock on, every order/arm/cancel path refuses and the fake broker sees no write."""
    def setUp(self):
        super().setUp()
        # Everything an operator could do to "unlock" by hand is already done; only the env lock remains.
        self.arm();self.f.cancel=Mock()
        self.f.orders=lambda *a:[{"id":"oid","client_order_id":"x","symbol":S,"side":"buy"}]
        locked=patch.dict(os.environ,{"OBSERVATION_ONLY":"true","ENABLE_PAPER_AUTOPILOT":"I_ACCEPT_PAPER_AUTOMATION"});locked.start();self.addCleanup(locked.stop)
    def test_default_is_locked(self):
        with patch.dict(os.environ):
            os.environ.pop("OBSERVATION_ONLY",None)
            self.assertTrue(providers.observation_only())
            for word in ("true","TRUE","yes","0","no","off",""," False x"):
                os.environ["OBSERVATION_ONLY"]=word;self.assertTrue(providers.observation_only(),word)
            os.environ["OBSERVATION_ONLY"]="false";self.assertFalse(providers.observation_only())
    def test_preview_confirm_cancel_arm_all_refuse(self):
        for side in ("buy","sell"):
            with self.assertRaisesRegex(Gate,LOCK):self.s.preview(S,1,side)
        with self.assertRaisesRegex(Gate,LOCK):self.s.cancel_owned_order("oid","CANCEL PAPER ORDER")
        self.s.set("kill",True)   # recovery already exited by arm(): only the lock stands between the operator and arming
        with self.assertRaisesRegex(Gate,LOCK):self.s.set_kill(False)
        self.assertTrue(self.s.get("kill"))
        self.assertEqual(self.f.submitted,[]);self.f.cancel.assert_not_called()
        self.assertTrue(self.s.status()["observation_only"])
    def test_preview_made_while_unlocked_cannot_be_confirmed_after_lock(self):
        self.f.orders=lambda *a:[]
        with patch.dict(os.environ,{"OBSERVATION_ONLY":"false","ENABLE_PAPER_AUTOPILOT":"NO"}):p=self.s.preview(S,1,"buy")
        with self.assertRaisesRegex(Gate,LOCK):self.s.confirm(p["id"],"SUBMIT PAPER")
        self.assertEqual(self.f.submitted,[])
    def test_autopilot_cannot_run_under_lock(self):
        self.assertFalse(self.s.auto_enabled())
        self.s.auto_tick()
        self.assertEqual(self.f.submitted,[]);self.assertEqual(self.s.status()["autopilot"],"locked")
    def test_engaging_kill_and_recovery_still_allowed(self):
        self.s.set_kill(True);self.s.set_recovery(True)
        self.assertTrue(self.s.get("kill"));self.assertTrue(self.s.get("recovery_mode"))

class AdapterBoundary(unittest.TestCase):
    """The lowest boundary: the real Alpaca adapter refuses before building any request."""
    def setUp(self):
        env=patch.dict(os.environ,{"BROKER_MODE":"paper","ALPACA_BROKER_KEY":"k","ALPACA_BROKER_SECRET":"s","OBSERVATION_ONLY":"true"});env.start();self.addCleanup(env.stop)
        self.wire=patch.object(providers,"request",return_value={"id":"1"});self.request=self.wire.start();self.addCleanup(self.wire.stop)
    def test_submit_and_cancel_never_reach_the_wire(self):
        with self.assertRaises(ExecutionDisabled):Alpaca().submit({"symbol":S})
        with self.assertRaises(ExecutionDisabled):Alpaca().cancel("oid")
        self.request.assert_not_called()
    def test_unlocked_adapter_does_send(self):
        with patch.dict(os.environ,{"OBSERVATION_ONLY":"false"}):
            Alpaca().submit({"symbol":S});Alpaca().cancel("oid")
        self.assertEqual([c.args[5] for c in self.request.call_args_list],["POST","DELETE"])
    def test_adapter_refusal_inside_confirm_is_not_an_unknown_submission(self):
        # Defence in depth: service gate bypassed on purpose -> adapter still refuses and the ticket is NOT 'unknown'.
        class Guarded(Fake):
            def submit(self,o):providers.execution_guard();return super().submit(o)
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{"WATCHLIST":"AAPL","EXPECTED_BROKER_ACCOUNT_ID":"paper-1","DISCORD_ENABLED":"false","OBSERVATION_ONLY":"false"}),patch("agentiqt.service.now",return_value=T):
            f=Guarded();f.submitted=[];s=Service(f,d+"/t.db");s.scan();s.set("recovery_mode",False);s.set("kill",False)
            p=s.preview(S,1,"buy")
            with patch.object(Service,"execution_gate",lambda self:None),patch.dict(os.environ,{"OBSERVATION_ONLY":"true"}):
                r=s.confirm(p["id"],"SUBMIT PAPER")
            self.assertEqual(r["state"],"blocked_observation_only");self.assertEqual(f.submitted,[])
            with s.conn() as c:self.assertEqual(c.execute("select count(*) from tickets where state in ('unknown','submitting')").fetchone()[0],0)

class ApiLock(unittest.TestCase):
    def test_http_paths_answer_409_under_default_lock(self):
        token="test_token_"+"a"*40
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{"ADMIN_TOKEN":token,"DB_FILE":d+"/api.db","SCAN_ENABLED":"false","ALLOW_LEGACY_ADMIN_TOKEN":"YES","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO","ADVISORY_SCAN_ENABLED":"false"}):
            os.environ.pop("OBSERVATION_ONLY",None)
            from agentiqt.app import app
            import agentiqt.app as appmod
            with TestClient(app) as c:
                h={"Authorization":"Bearer "+token}
                appmod.svc.set("recovery_mode",False)
                for path,body in (("kill",{"enabled":False}),("preview",{"symbol":S,"qty":1,"side":"buy"}),("confirm",{"id":"x","confirmation":"SUBMIT PAPER"}),("cancel",{"order_id":"oid","confirmation":"CANCEL PAPER ORDER"})):
                    r=c.post("/api/"+path,headers=h,json=body)
                    if path=="confirm":self.assertEqual(r.status_code,409,path);continue   # unknown preview id: refused before anything else
                    self.assertEqual(r.status_code,409,path);self.assertIn(LOCK,r.json()["detail"],path)
                self.assertTrue(c.get("/api/status",headers=h).json()["observation_only"])
                self.assertEqual(c.post("/api/kill",headers=h,json={"enabled":True}).status_code,200)
