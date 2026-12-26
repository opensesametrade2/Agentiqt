"""REV004 audit P0 alert evidence: route separation, advisory outbox, relay contract (A07-A10). No network."""
import io, json, os, tempfile, unittest, urllib.error
from datetime import timedelta
from unittest.mock import patch
from fastapi.testclient import TestClient
import agentiqt.providers as providers
from agentiqt.providers import ProviderError
from agentiqt.operations import relay, event_id, CHANNELS
from agentiqt.service import Service
from test_service import ServiceFixture, Fake, T, S
from receiver_contract import Receiver

FLOW="https://discord.com/api/webhooks/111111/FLOW-TOKEN-never-called"
ADV="https://discord.com/api/webhooks/222222/ADVISORY-TOKEN-never-called"
OLD="https://discord.com/api/webhooks/333333/LEGACY-TOKEN-never-called"
class Routes(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":OLD});env.start();self.addCleanup(env.stop)
        for k in ("DISCORD_WEBHOOK_URL_FLOW","DISCORD_WEBHOOK_URL_ADVISORY","ALERT_ROUTE_ENVIRONMENT"):os.environ.pop(k,None)
        self.sent=[]
        def fake(base,path,params=None,headers=None,body=None,method=None,timeout=20):
            self.sent.append((path,body["content"]));return {"id":"9"}
        w=patch.object(providers,"request",side_effect=fake);w.start();self.addCleanup(w.stop)
    def test_legacy_variable_is_the_fallback_for_both_and_is_reported_as_shared(self):
        providers.discord("a");providers.discord("b","advisory")
        self.assertEqual([p for p,_ in self.sent],["/api/webhooks/333333/LEGACY-TOKEN-never-called"]*2)
        r=providers.discord_routes()
        self.assertTrue(r["flow"]["shared_with_other_route"]);self.assertFalse(r["flow"]["dedicated"])
        self.assertEqual(r["flow"]["source"],"DISCORD_WEBHOOK_URL")
    def test_dedicated_routes_are_separate(self):
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL_FLOW":FLOW,"DISCORD_WEBHOOK_URL_ADVISORY":ADV}):
            providers.discord("a");providers.discord("b","advisory")
            r=providers.discord_routes()
        self.assertEqual([p for p,_ in self.sent],["/api/webhooks/111111/FLOW-TOKEN-never-called","/api/webhooks/222222/ADVISORY-TOKEN-never-called"])
        self.assertFalse(r["flow"]["shared_with_other_route"])
        self.assertNotEqual(r["flow"]["fingerprint"],r["advisory"]["fingerprint"])
        self.assertEqual((r["flow"]["source"],r["advisory"]["source"]),("DISCORD_WEBHOOK_URL_FLOW","DISCORD_WEBHOOK_URL_ADVISORY"))
        self.assertTrue(r["advisory"]["dedicated"])
    def test_identity_is_redacted(self):
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL_FLOW":FLOW,"DISCORD_WEBHOOK_URL_ADVISORY":ADV}):
            text=json.dumps(providers.discord_routes())
        for secret in ("TOKEN","111111","222222","333333","discord.com","/api/webhooks"):self.assertNotIn(secret,text)
    def test_states(self):
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":"","DISCORD_WEBHOOK_URL_ADVISORY":"https://example.com/api/webhooks/1/x"}):
            r=providers.discord_routes()
            self.assertEqual((r["flow"]["state"],r["advisory"]["state"]),("missing","invalid"))
            self.assertIsNone(r["advisory"]["fingerprint"])
            with self.assertRaises(ProviderError):providers.discord("x","advisory")
            with self.assertRaises(ProviderError):providers.discord("x")
        self.assertEqual(self.sent,[])
    def test_test_environment_is_labelled_and_invalid_environment_refuses(self):
        with patch.dict(os.environ,{"ALERT_ROUTE_ENVIRONMENT":"test","DISCORD_WEBHOOK_URL_FLOW_TEST":FLOW}):
            providers.discord("hello");self.assertEqual(providers.discord_routes()["flow"]["environment"],"test")
        self.assertEqual(self.sent[-1][1],"[TEST] hello")
        providers.discord("hello");self.assertEqual(self.sent[-1][1],"hello")
        with patch.dict(os.environ,{"ALERT_ROUTE_ENVIRONMENT":"staging"}):
            with self.assertRaisesRegex(ProviderError,"environment_invalid"):providers.discord("hello")
        self.assertEqual(len(self.sent),2)
    def test_advisory_relay_uses_the_advisory_route(self):
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL_FLOW":FLOW,"DISCORD_WEBHOOK_URL_ADVISORY":ADV}):
            self.assertEqual(relay("discord",{"symbol":"AAPL","side":"BUY","bar_date":"2026-12-15","id":"e"}),"9")
        self.assertEqual(self.sent[0][0],"/api/webhooks/222222/ADVISORY-TOKEN-never-called")

class FlowRouteFromPublish(ServiceFixture):
    def test_observed_activity_goes_to_the_flow_route_and_status_shows_redacted_routes(self):
        sent=[]
        def fake(base,path,*a,**kw):sent.append(path);return {"id":"77"}
        with patch.dict(os.environ,{"DISCORD_ENABLED":"true","DISCORD_WEBHOOK_URL":OLD,"DISCORD_WEBHOOK_URL_FLOW":FLOW,"DISCORD_WEBHOOK_URL_ADVISORY":ADV}),patch.object(providers,"request",side_effect=fake),patch("agentiqt.ledger.now",return_value=T):
            self.s.publish_alerts()
            status=self.s.status()
        self.assertEqual(sent,["/api/webhooks/111111/FLOW-TOKEN-never-called"])
        self.assertEqual(self.s.alert_ledger()[0]["receipt_id"],"77")
        self.assertEqual(status["routes"]["flow"]["source"],"DISCORD_WEBHOOK_URL_FLOW")
        self.assertNotIn("TOKEN",json.dumps(status))

class Clock:
    def __init__(self):self.t=T
    def __call__(self):return self.t
class OutboxFixture(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.clock=Clock()
        env=patch.dict(os.environ,{"WATCHLIST":"AAPL","DISCORD_ENABLED":"false","ADVISORY_DELIVERY_ENABLED":"true"});env.start();self.addCleanup(env.stop)
        for ch in CHANNELS:os.environ.pop(ch.upper()+"_ADVISORY_ENABLED",None)
        for k in ("ADVISORY_TTL_SECONDS","ADVISORY_DELIVERY_BATCH"):os.environ.pop(k,None)
        for target in ("agentiqt.service.now","agentiqt.institutional.now","agentiqt.ledger.now"):
            p=patch(target,side_effect=lambda:self.clock());p.start();self.addCleanup(p.stop)
        p=patch("agentiqt.institutional.iso",side_effect=lambda t=None:(t or self.clock()).isoformat());p.start();self.addCleanup(p.stop)
        self.f=Fake();self.f.clock=lambda:{"is_open":True,"timestamp":self.clock.t.isoformat()}
        self.s=Service(self.f,self.temp.name+"/t.db")
        self.calls=[]
        def fake_relay(ch,e):
            self.calls.append((ch,e["id"]))
            if isinstance(self.result,Exception):raise self.result
            return self.result
        self.result="receipt-1"
        p=patch("agentiqt.institutional.relay",side_effect=fake_relay);p.start();self.addCleanup(p.stop)
    def add(self,n=1,at=None):
        ids=[]
        with self.s.conn() as c:
            for i in range(n):
                eid=event_id("SYM%d"%(len(ids)+self.count()),"BUY","2026-12-15",20)
                e={"id":eid,"symbol":"AAPL","side":"BUY","bar_date":"2026-12-15","observed_at":(at or self.clock.t).isoformat(),"execution_authority":False}
                c.execute("INSERT INTO advisory_events VALUES(?,?,?)",(eid,json.dumps(e),e["observed_at"]));ids.append(eid)
        return ids
    def count(self):
        with self.s.conn() as c:return c.execute("select count(*) from advisory_events").fetchone()[0]
    def rows(self):return {(d["event_id"],d["channel"]):d for d in self.s.advisories()["deliveries"]}
    def enable(self,*channels):
        for ch in channels:os.environ[ch.upper()+"_ADVISORY_ENABLED"]="true"

class Outbox(OutboxFixture):
    def test_route_enabled_after_the_event_is_backfilled_inside_the_ttl(self):
        eid=self.add()[0]
        self.assertEqual(self.s.deliver_advisories()["sent"],0);self.assertEqual(self.rows(),{})
        self.clock.t+=timedelta(seconds=120);self.enable("discord")
        self.assertEqual(self.s.deliver_advisories()["sent"],1)
        row=self.rows()[(eid,"discord")]
        self.assertEqual((row["state"],row["receipt"],row["route"],row["failure_category"]),("delivered","receipt-1","advisory:discord",None))
        self.assertEqual(row["resolved_at"],self.clock.t.isoformat())
    def test_route_enabled_after_the_ttl_is_never_replayed(self):
        eid=self.add()[0];self.clock.t+=timedelta(seconds=301);self.enable("discord","android")
        self.assertEqual(self.s.deliver_advisories()["sent"],0)
        self.assertEqual(self.rows(),{});self.assertEqual(self.calls,[])
    def test_delivery_needs_its_own_authorisation(self):
        self.enable("discord");eid=self.add()[0]
        with patch.dict(os.environ,{"ADVISORY_DELIVERY_ENABLED":"false","ADVISORY_SCAN_ENABLED":"true"}):
            self.assertEqual(self.s.deliver_advisories(),{"state":"not_authorised","sent":0})
            self.assertEqual(self.rows()[(eid,"discord")]["state"],"pending")
            self.clock.t+=timedelta(seconds=301);self.s.deliver_advisories()
        row=self.rows()[(eid,"discord")]
        self.assertEqual((row["state"],row["failure_category"]),("expired","delivery_not_authorised"))
        self.assertEqual(self.calls,[])
        self.s.deliver_advisories();self.assertEqual(self.calls,[])      # authorising later does not resurrect it
    def test_default_is_not_authorised(self):
        os.environ.pop("ADVISORY_DELIVERY_ENABLED");self.assertFalse(self.s.delivery_authorised())
    def test_backlog_larger_than_one_batch_is_all_delivered_inside_the_ttl(self):
        self.enable("discord","android");self.add(25)
        sent=[self.s.deliver_advisories()["sent"] for _ in range(4)]
        self.assertEqual(sent,[20,20,10,0])
        self.assertEqual(len(set(self.calls)),50)
        counts=self.s.advisories()["counts"]
        self.assertEqual(counts["discord"]["delivered"],25);self.assertEqual(counts["android"]["delivered"],25)
        self.assertEqual(counts["discord"]["last_receipt_at"],T.isoformat())
        self.assertEqual(self.s.health()["advisory"]["counts"]["android"]["delivered"],25)
    def test_rows_past_the_ttl_all_get_an_explicit_final_state(self):
        self.enable("discord");self.add(25);self.s.deliver_advisories()
        self.clock.t+=timedelta(seconds=301);self.s.deliver_advisories()
        counts=self.s.advisories()["counts"]["discord"]
        self.assertEqual((counts["delivered"],counts["expired"],counts.get("pending",0)),(20,5,0))
        self.assertEqual({d["failure_category"] for d in self.s.advisories()["deliveries"] if d["state"]=="expired"},{"ttl_expired"})
        self.assertEqual(len(self.calls),20)
    def test_route_disabled_while_pending_is_named(self):
        self.enable("discord");eid=self.add()[0];self.s.outbox_backfill()
        os.environ["DISCORD_ADVISORY_ENABLED"]="false"
        self.assertEqual(self.s.deliver_advisories()["sent"],0)
        self.clock.t+=timedelta(seconds=301);self.s.deliver_advisories()
        self.assertEqual(self.rows()[(eid,"discord")]["failure_category"],"route_disabled");self.assertEqual(self.calls,[])
    def test_ambiguous_send_is_unknown_with_a_reason_and_is_never_retried(self):
        self.enable("discord");eid=self.add()[0]
        error=ProviderError("provider_http_503");error.http_status=503;self.result=error
        self.s.deliver_advisories();self.result="late-receipt";self.s.deliver_advisories();self.s.deliver_advisories()
        row=self.rows()[(eid,"discord")]
        self.assertEqual((row["state"],row["failure_category"],row["http_status"],row["receipt"]),("delivery_unknown","provider_unavailable",503,None))
        self.assertEqual(len(self.calls),1)
    def test_interrupted_send_is_unknown_after_restart_and_not_replayed(self):
        self.enable("discord");eid=self.add()[0];self.s.outbox_backfill()
        with self.s.conn() as c:c.execute("UPDATE outbox SET state='sending'")
        s2=Service(self.f,self.s.db);s2.deliver_advisories()
        row={(d["event_id"],d["channel"]):d for d in s2.advisories()["deliveries"]}[(eid,"discord")]
        self.assertEqual((row["state"],row["failure_category"]),("delivery_unknown","interrupted_before_receipt"));self.assertEqual(self.calls,[])
    def test_device_receipt_is_recorded_separately_from_acceptance(self):
        from agentiqt.operations import Receipt
        self.enable("android");eid=self.add()[0]
        r=Receipt("accept-1");r.device="device-9";self.result=r;self.s.deliver_advisories()
        row=self.rows()[(eid,"android")];self.assertEqual((row["receipt"],row["device_receipt"]),("accept-1","device-9"))
        eid2=self.add()[0];self.result=Receipt("accept-2");self.s.deliver_advisories()
        self.assertIsNone(self.rows()[(eid2,"android")]["device_receipt"])
    def test_outside_session_sends_nothing(self):
        self.enable("discord");self.add();self.f.clock=lambda:{"is_open":False,"timestamp":self.clock.t.isoformat()}
        self.assertEqual(self.s.deliver_advisories()["state"],"outside_session");self.assertEqual(self.calls,[])

class LegacyOutboxMigration(unittest.TestCase):
    def test_rev004_outbox_rows_survive_and_gain_columns(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{"WATCHLIST":"AAPL"}):
            db=sqlite3.connect(d+"/t.db")
            db.executescript("""CREATE TABLE advisory_events(id TEXT PRIMARY KEY,data TEXT NOT NULL,at TEXT NOT NULL);
              CREATE TABLE outbox(event_id TEXT NOT NULL,channel TEXT NOT NULL,state TEXT NOT NULL,receipt TEXT,at TEXT NOT NULL,PRIMARY KEY(event_id,channel));
              INSERT INTO advisory_events VALUES('e1','{"id":"e1","observed_at":"2026-12-01T15:00:00+00:00"}','2026-12-01T15:00:00+00:00');
              INSERT INTO outbox VALUES('e1','discord','delivered','old-receipt','2026-12-01T15:00:05+00:00');
              INSERT INTO outbox VALUES('e1','android','sending',NULL,'2026-12-01T15:00:06+00:00');""");db.commit();db.close()
            s=Service(Fake(),d+"/t.db");rows={x["channel"]:x for x in s.advisories()["deliveries"]}
            self.assertEqual((rows["discord"]["state"],rows["discord"]["receipt"],rows["discord"]["route"],rows["discord"]["requested_at"]),("delivered","old-receipt","advisory:discord","2026-12-01T15:00:05+00:00"))
            self.assertEqual((rows["android"]["state"],rows["android"]["failure_category"]),("delivery_unknown","interrupted_before_receipt"))

SECRET="s"*40
class Wire:
    """Stands where the network would be: hands the EXACT bytes urllib would send to the reference receiver."""
    def __init__(self,receiver,tamper=None,answer=None):self.receiver=receiver;self.tamper=tamper;self.answer=answer;self.requests=[]
    def open(self,req,timeout=None):
        raw=req.data if self.tamper is None else self.tamper(req.data)
        self.requests.append((req.full_url,req.get_method(),dict(req.header_items()),req.data))
        status,body=self.receiver.handle(raw,dict(req.header_items()))
        if self.answer:body=self.answer(body)
        if status!=200:raise urllib.error.HTTPError(req.full_url,status,"x",{},io.BytesIO(b""))
        payload=json.dumps(body).encode()
        class R:
            def read(self,*a):return payload
            def __enter__(self):return self
            def __exit__(self,*a):return False
        return R()
EVENT={"id":event_id("AAPL","BUY","2026-12-15",20),"symbol":"AAPL","side":"BUY","bar_date":"2026-12-15","strategy":"daily_sma_cross","execution_authority":False,"observed_at":T.isoformat()}
class RelayContract(unittest.TestCase):
    """A10: sender vs an independently written receiver, over the real request() path."""
    def run_relay(self,channel,secret=SECRET,receiver_secret=SECRET,sent_at=T,now=T,**wire):
        receiver=Receiver(receiver_secret,channel,lambda:now);w=Wire(receiver,**wire)
        env={channel.upper()+"_RELAY_URL":"https://relay.example.test/hook/"+channel,channel.upper()+"_RELAY_SECRET":secret}
        with patch.dict(os.environ,env),patch.object(providers.OPENER,"open",w.open),patch("agentiqt.operations.iso",return_value=sent_at.isoformat()):
            try:return relay(channel,dict(EVENT)),receiver,w
            except ProviderError as e:return e,receiver,w
    def test_every_relay_channel_is_accepted_with_exact_json_hmac(self):
        for ch in ("android","alerthubpro","orderiqt"):
            with self.subTest(ch):
                receipt,receiver,w=self.run_relay(ch)
                self.assertEqual(receipt,"rcpt-%s-1"%ch)
                body=receiver.accepted[0]
                self.assertEqual(body["event"]["id"],EVENT["id"]);self.assertIs(body["execution_authority"],False)
                self.assertEqual(body.get("platform"),"android" if ch=="android" else None)
                url,method,headers,raw=w.requests[0]
                self.assertEqual((url,method),("https://relay.example.test/hook/"+ch,"POST"))
                self.assertEqual({k.lower():v for k,v in headers.items()}["idempotency-key"],EVENT["id"])
                self.assertNotIn(SECRET,raw.decode());self.assertNotIn(SECRET,json.dumps(headers))
    def test_one_changed_byte_is_rejected(self):
        r,receiver,_=self.run_relay("orderiqt",tamper=lambda raw:raw.replace(b'"BUY"',b'"SELL"'))
        self.assertIsInstance(r,ProviderError);self.assertEqual(r.http_status,401);self.assertEqual(receiver.accepted,[])
    def test_wrong_secret_is_rejected(self):
        r,receiver,_=self.run_relay("alerthubpro",receiver_secret="t"*40)
        self.assertEqual(getattr(r,"http_status",None),401);self.assertEqual(receiver.accepted,[])
    def test_stale_and_future_messages_are_rejected(self):
        for now in (T+timedelta(seconds=301),T-timedelta(seconds=3)):
            r,receiver,_=self.run_relay("android",now=now)
            self.assertEqual(getattr(r,"http_status",None),409);self.assertEqual(receiver.accepted,[])
    def test_receipt_for_another_event_or_without_acceptance_is_not_a_delivery(self):
        for answer in (lambda b:{**b,"event_id":"other"},lambda b:{**b,"accepted":"yes"},lambda b:{**b,"receipt_id":""},lambda b:["accepted"]):
            r,_,_=self.run_relay("orderiqt",answer=answer)
            self.assertIsInstance(r,ProviderError);self.assertEqual(str(r),"relay_receipt_missing")
    def test_duplicate_send_is_idempotent_at_the_receiver(self):
        receiver=Receiver(SECRET,"orderiqt",lambda:T);w=Wire(receiver)
        with patch.dict(os.environ,{"ORDERIQT_RELAY_URL":"https://relay.example.test/h","ORDERIQT_RELAY_SECRET":SECRET}),patch.object(providers.OPENER,"open",w.open),patch("agentiqt.operations.iso",return_value=T.isoformat()):
            a=relay("orderiqt",dict(EVENT));b=relay("orderiqt",dict(EVENT))
        self.assertEqual(a,b);self.assertEqual(len(receiver.accepted),1)
    def test_android_device_receipt_is_separate_and_only_for_android(self):
        r,_,_=self.run_relay("android",answer=lambda b:{**b,"device_receipt_id":"fcm-1"})
        self.assertEqual((str(r),r.device),("rcpt-android-1","fcm-1"))
        r,_,_=self.run_relay("android");self.assertIsNone(r.device)
        r,_,_=self.run_relay("orderiqt",answer=lambda b:{**b,"device_receipt_id":"fcm-1"});self.assertIsNone(r.device)
    def test_the_receiver_refuses_what_the_contract_forbids(self):
        import hashlib,hmac
        rx=Receiver(SECRET,"orderiqt",lambda:T)
        def post(body,key=EVENT["id"]):
            raw=json.dumps(body).encode()
            return rx.handle(raw,{"X-AgentIQT-Signature":"sha256="+hmac.new(SECRET.encode(),raw,hashlib.sha256).hexdigest(),"Idempotency-Key":key})[0]
        good={"schema":"agentiqt.advisory.v1","event":dict(EVENT),"target":"orderiqt","execution_authority":False,"sent_at":T.isoformat()}
        self.assertEqual(post(good),200)
        self.assertEqual(post({**good,"execution_authority":True}),422)
        self.assertEqual(post({**good,"event":{**EVENT,"execution_authority":True}}),422)
        self.assertEqual(post({**good,"order":{"qty":1}}),422)
        self.assertEqual(post({**good,"platform":"android"}),422)
        self.assertEqual(post({**good,"target":"android"}),422)
        self.assertEqual(post(good,key="other"),400)
        self.assertEqual(post({k:v for k,v in good.items() if k!="sent_at"}),422)

class EntryPoint(unittest.TestCase):
    def test_app_starts_the_delivery_worker_and_manual_scan_does_not_send_without_authorisation(self):
        token="test_token_"+"a"*40
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{"ADMIN_TOKEN":token,"DB_FILE":d+"/api.db","SCAN_ENABLED":"false","ALLOW_LEGACY_ADMIN_TOKEN":"YES","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO","ADVISORY_SCAN_ENABLED":"true","DISCORD_ADVISORY_ENABLED":"true"}):
            os.environ.pop("ADVISORY_DELIVERY_ENABLED",None)
            import agentiqt.app as appmod, time
            with patch.object(Service,"scan_advisory",lambda self:{"state":"complete","events":[],"errors":[]}),patch("agentiqt.institutional.relay") as sender:
                with TestClient(appmod.app) as c:
                    h={"Authorization":"Bearer "+token}
                    for _ in range(100):
                        if appmod.svc.get("advisory_delivery_heartbeat") and appmod.svc.get("advisory_heartbeat"):break
                        time.sleep(.05)
                    self.assertTrue(appmod.svc.get("advisory_delivery_heartbeat"),"delivery worker never ticked")
                    self.assertTrue(appmod.svc.get("advisory_heartbeat"))
                    with appmod.svc.conn() as db:
                        from agentiqt.core import iso
                        db.execute("INSERT INTO advisory_events VALUES(?,?,?)",("e1",json.dumps({"id":"e1","symbol":"AAPL","side":"BUY","bar_date":"2026-12-15","observed_at":iso()}),iso()))
                    self.assertEqual(c.post("/api/advisory-scan",headers=h).status_code,200)
                    a=c.get("/api/advisories",headers=h).json()
                    self.assertFalse(a["delivery_authorised"]);self.assertEqual(a["counts"]["discord"],{"pending":1})
                    ops=c.get("/api/operations",headers=h).json()["advisory"]
                    self.assertTrue(ops["scan_heartbeat"]);self.assertTrue(ops["delivery_heartbeat"]);self.assertFalse(ops["delivery_authorised"])
                sender.assert_not_called()
