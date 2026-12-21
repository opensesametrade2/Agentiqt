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

def stamp(n):return "2026-12-16T15:00:%02d.123456789Z"%n
def order(i,n):return {"id":"o%d"%i,"submitted_at":stamp(n),"status":"new"}
class OrderListCompleteness(unittest.TestCase):
    """A16: the open/all order list is complete or the read fails; arming never sees a truncated list.
    The fake below filters like the broker: rows strictly AFTER `after`, oldest first, `limit` rows."""
    def setUp(self):
        env=patch.dict(os.environ,{"BROKER_MODE":"paper","ALPACA_BROKER_KEY":"k","ALPACA_BROKER_SECRET":"s"});env.start();self.addCleanup(env.stop)
        self.book=[];self.calls=[]
        def fake(base,path,params=None,*a,**kw):
            self.calls.append(dict(params or {}))
            if not isinstance(self.book,list) or any(not isinstance(o,dict) or "submitted_at" not in o for o in self.book):return self.book
            after=params.get("after")
            rows=[o for o in sorted(self.book,key=lambda o:o["submitted_at"]) if not after or o["submitted_at"].replace("Z","")>after.replace("Z","")]
            return rows[:params["limit"]]
        w=patch.object(providers,"request",side_effect=fake);w.start();self.addCleanup(w.stop)
        self.a=Alpaca();self.a.ORDER_PAGE=3;self.a.ORDER_PAGES=4
    def ids(self,status="open"):return sorted(o["id"] for o in self.a.orders(status))
    def test_short_page_is_complete(self):
        self.book=[order(1,1),order(2,2)]
        self.assertEqual(self.ids(),["o1","o2"])
        self.assertEqual(self.calls,[{"status":"open","limit":3,"direction":"asc"}])
    def test_full_pages_are_walked_to_the_end(self):
        self.book=[order(i,i) for i in range(1,8)]
        self.assertEqual(self.ids("all"),["o%d"%i for i in range(1,8)])
        self.assertEqual(self.calls[1]["after"],"2026-12-16T15:00:03.123455Z")       # one microsecond before row 3
    def test_rows_sharing_the_boundary_timestamp_are_not_skipped(self):
        # o3 and o4 were submitted in the same instant; the page boundary falls between them.
        self.book=[order(1,1),order(2,2),order(3,3),order(4,3),order(5,5)]
        self.assertEqual(self.ids("all"),["o1","o2","o3","o4","o5"])
    def test_page_cap_fails_closed(self):
        self.book=[order(i,i) for i in range(1,40)]
        with self.assertRaisesRegex(ProviderError,"orders_list_incomplete"):self.a.orders("open")
        self.assertEqual(len(self.calls),4)
    def test_more_rows_in_one_instant_than_a_page_fails_closed(self):
        self.book=[order(i,7) for i in range(1,6)]
        with self.assertRaisesRegex(ProviderError,"orders_list_incomplete"):self.a.orders("open")
    def test_malformed_list_fails_closed(self):
        for bad in ({"orders":[]},[{"submitted_at":"t"}],["x"],[{"id":"a","submitted_at":"t1"},{"id":"b","submitted_at":"t2"},{"id":"c","submitted_at":"not a time"}]):
            self.book=bad
            with self.assertRaisesRegex(ProviderError,"orders_shape"):self.a.orders("open")
    def test_timestamp_step(self):
        self.assertEqual(Alpaca._just_before("2026-12-16T15:00:03.123456789Z"),"2026-12-16T15:00:03.123455Z")
        self.assertEqual(Alpaca._just_before("2026-12-16T15:00:03Z"),"2026-12-16T15:00:02.999999Z")
        self.assertEqual(Alpaca._just_before("2026-12-16T10:00:03.5-05:00"),"2026-12-16T15:00:03.499999Z")

class IncompleteListNeverArms(ServiceFixture):
    def test_recovery_exit_and_preview_refuse_when_the_list_cannot_be_read_completely(self):
        def incomplete(*a):raise ProviderError("orders_list_incomplete")
        self.f.orders=incomplete
        with self.assertRaisesRegex(ProviderError,"incomplete"):self.s.set_recovery(False)
        self.assertTrue(self.s.get("recovery_mode"))
        self.arm()
        with self.assertRaisesRegex(ProviderError,"incomplete"):self.s.preview(S,1,"buy")
        self.assertEqual(self.f.submitted,[])

class AckIdentity(ServiceFixture):
    """A15: an ack is recorded only when it describes our order; otherwise the ticket stays locked as unknown."""
    def ack(self,**change):
        real=Fake.submit
        def submit(o):
            r=real(self.f,o);r.update(change);return {k:v for k,v in r.items() if v is not None}
        self.f.submit=submit
    def confirm(self):
        self.arm();p=self.s.preview(S,1,"buy");return p,self.s.confirm(p["id"],"SUBMIT PAPER")
    def test_matching_ack_is_recorded_with_the_brokers_own_client_id(self):
        p,r=self.confirm()
        self.assertEqual(r["state"],"broker_acknowledged")
        rec=self.s.reconciliation()[0]
        self.assertEqual(rec["broker"]["client_order_id"],p["id"]);self.assertEqual(rec["broker"]["qty"],"1")
    def test_each_wrong_field_blocks_the_record(self):
        for field,value in (("client_order_id","aiqt-other"),("symbol","AAPL270115P00200000"),("side","sell"),("qty","2"),("account_id","someone-else"),("client_order_id",None),("qty",None)):
            with self.subTest(field=field,value=value):
                self.setUp();self.ack(**{field:value})
                p,r=self.confirm()
                self.assertEqual(r["state"],"unknown")
                self.assertEqual(self.s.reconciliation(),[])
                self.assertIn(("order_ack_mismatch",p["id"]+" "+("account" if field=="account_id" else field)),[(e["kind"],e["detail"]) for e in self.s.events()])
                with self.assertRaisesRegex(Gate,"unresolved"):self.s.preview(S,1,"buy")
                self.assertEqual(len(self.f.submitted),1)
    def test_pinned_account_on_the_ack_is_accepted(self):
        self.ack(account_id="paper-1");self.assertEqual(self.confirm()[1]["state"],"broker_acknowledged")
    def test_reconcile_checks_quantity_and_fill(self):
        self.f.fails=True;p,r=self.confirm();self.assertEqual(r["state"],"unknown")
        good=self.f.by_client_id
        self.f.by_client_id=lambda cid:{**good(cid),"qty":"2"}
        with self.assertRaisesRegex(Gate,"quantity mismatch"):self.s.reconcile(p["id"])
        self.f.by_client_id=lambda cid:{**good(cid),"filled_qty":"3"}
        with self.assertRaisesRegex(Gate,"fill exceeds"):self.s.reconcile(p["id"])
        with self.assertRaisesRegex(Gate,"unresolved"):self.s.preview(S,1,"buy")
    def test_unknown_and_submitting_block_across_restart(self):
        self.f.fails=True;p,_=self.confirm()
        for state in ("unknown","submitting"):
            with self.s.conn() as c:c.execute("update tickets set state=? where id=?",(state,p["id"]))
            s2=Service(self.f,self.s.db);s2.scan()
            with self.assertRaisesRegex(Gate,"unresolved tickets"):s2.set_recovery(False)
            s2.set("recovery_mode",False);s2.set("kill",False)
            with self.assertRaisesRegex(Gate,"unresolved"):s2.preview(S,1,"buy")
        self.assertEqual(len(self.f.submitted),1)
    def test_order_history_is_append_only(self):
        p,_=self.confirm()
        self.s.reconcile(p["id"]);self.s.reconcile(p["id"])          # same broker snapshot twice
        good=self.f.by_client_id
        self.f.by_client_id=lambda cid:{**good(cid),"status":"canceled","filled_qty":"0"}
        self.s.reconcile(p["id"])
        rec=self.s.reconciliation()[0]
        self.assertEqual([h["broker"]["status"] for h in rec["history"]],["accepted","filled","canceled"])
        self.assertEqual(rec["broker"]["status"],"canceled")

class ConfirmRevalidation(ServiceFixture):
    """A15: the order-time check re-reads the feed with the scan's own gates."""
    def expect(self,pattern):
        self.arm()
        with self.assertRaisesRegex(Gate,pattern):self.s.preview(S,1,"buy")
        self.assertEqual(self.f.submitted,[])
    def test_baseline_passes(self):
        self.arm();self.assertEqual(self.s.preview(S,1,"buy")["symbol"],S)
    def test_delta_sign(self):
        snap=self.f.quote(S);snap["greeks"]={"delta":-.5};self.f.quote=lambda s:snap;self.expect("delta sign")
    def test_missing_iv(self):
        snap=self.f.quote(S);snap["impliedVolatility"]=0;self.f.quote=lambda s:snap;self.expect("implied volatility")
    def test_open_interest_date(self):
        meta=self.f.contract(S)
        for bad in ("2026-12-01","2026-12-18",None,"junk"):
            m=dict(meta);m["open_interest_date"]=bad;self.f.contract=lambda s,m=m:m;self.expect("open interest date")
    def test_underlying_stale(self):
        from datetime import timedelta
        self.f.stock_quote=lambda s:{"bp":199,"ap":201,"t":(T-timedelta(seconds=16)).isoformat()};self.expect("underlying quote stale")
    def test_altered_preview_price_is_refused_at_confirm(self):
        self.arm();p=self.s.preview(S,1,"buy")
        snap=self.f.quote(S);snap["latestQuote"]={"bp":2.2,"ap":2.25,"t":T.isoformat()};self.f.quote=lambda s:snap
        with self.assertRaisesRegex(Gate,"price moved"):self.s.confirm(p["id"],"SUBMIT PAPER")
        self.assertEqual(self.f.submitted,[])
