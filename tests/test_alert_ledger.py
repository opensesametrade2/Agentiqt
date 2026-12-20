"""REV004 audit P0-2: the observed-activity alert ledger keeps the receipt, the failure reason and
both timestamps. FIXTURES ONLY: temp DB, patched clock, fake provider, fake Discord (no egress)."""
import io, json, os, sqlite3, tempfile, unittest, urllib.error
from datetime import timedelta
from unittest.mock import patch
from fastapi.testclient import TestClient
from agentiqt import providers
from agentiqt.providers import ProviderError
from agentiqt.service import Service
from agentiqt.ledger import ROUTE_OBSERVED_ACTIVITY, alert_event_id, failure
from test_service import Fake, T, S

DAY=T.astimezone(__import__("agentiqt.core",fromlist=["ET"]).ET).date().isoformat()
KEY=DAY+":"+S
WEBHOOK="https://discord.com/api/webhooks/111122223333/TEST-ONLY-token-never-called"

class Clock:
    """Patched now(): starts at T and moves 1 s per reading, so requested_at != resolved_at."""
    def __init__(self):self.t=T
    def __call__(self):
        self.t+=timedelta(seconds=1);return self.t
class Sends:
    def __init__(self,result):self.result=result;self.messages=[]
    def __call__(self,message):
        self.messages.append(message)
        if isinstance(self.result,Exception):raise self.result
        return self.result
def http_error(code):
    e=ProviderError(f"provider_http_{code}");e.http_status=code;e.kind=None;return e
def transport(kind):
    e=ProviderError("provider_transport_or_json_error");e.http_status=None;e.kind=kind;return e

class LedgerFixture(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.db=self.temp.name+"/ledger.db"
        env=patch.dict(os.environ,{"WATCHLIST":"AAPL","DISCORD_ENABLED":"true","DISCORD_WEBHOOK_URL":WEBHOOK,"ENABLE_LIVE_MANUAL":"NO"})
        env.start();self.addCleanup(env.stop)
        self.clock=Clock()
        for target in ("agentiqt.service.now","agentiqt.ledger.now"):
            p=patch(target,side_effect=lambda:self.clock());p.start();self.addCleanup(p.stop)
        # The provider clock must stay inside the 30 s RTH freshness window while the patched clock moves.
        self.fake=Fake();self.fake.clock=lambda:{"is_open":True,"timestamp":self.clock.t.isoformat()}
        self.fake.stock_quote=lambda s:{"bp":199,"ap":201,"t":self.clock.t.isoformat()}
        self.fake.quote=lambda s:{"latestQuote":{"bp":1.95,"ap":2,"t":self.clock.t.isoformat()},"greeks":{"delta":.5},"impliedVolatility":.35}
        self.fake.chain=lambda *a:{S:self.fake.quote(S)}
    def service(self):return Service(self.fake,self.db)
    def scan(self,result):
        sends=Sends(result)
        with patch("agentiqt.service.discord",sends):
            s=self.service();s.scan()
        return s,sends
    def row(self,s,key=KEY):return next((r for r in s.alert_ledger() if r["k"]==key),None)

class Delivered(LedgerFixture):
    def test_receipt_route_event_and_both_timestamps_are_kept(self):
        s,sends=self.scan({"id":"1322334455667788990"})
        self.assertEqual(s.get("scan_state"),"complete")
        self.assertEqual(len(sends.messages),1)
        r=self.row(s)
        self.assertEqual(r["state"],"delivered")
        self.assertEqual(r["receipt_id"],"1322334455667788990")
        self.assertEqual(r["http_status"],200)
        self.assertIsNone(r["failure_category"])
        self.assertEqual(r["route"],ROUTE_OBSERVED_ACTIVITY)
        self.assertEqual(r["event_id"],alert_event_id(ROUTE_OBSERVED_ACTIVITY,KEY))
        self.assertEqual(r["at"],r["requested_at"])                 # `at` keeps its old meaning: first attempt
        self.assertGreater(r["resolved_at"],r["requested_at"])      # the final timestamp is its own column
        self.assertIn("alert",[e["kind"] for e in s.events()])
    def test_one_logical_alert_per_day_per_contract(self):
        s,first=self.scan({"id":"1"})
        again=Sends({"id":"2"})
        with patch("agentiqt.service.discord",again):
            s.scan();Service(self.fake,self.db).scan()             # same process, then after a restart
        self.assertEqual(len(first.messages),1)
        self.assertEqual(again.messages,[])
        self.assertEqual(self.row(s)["receipt_id"],"1")
        self.assertEqual(len(s.alert_ledger()),1)
    def test_ledger_never_holds_the_webhook(self):
        s,_=self.scan(http_error(403))
        dump=json.dumps(s.alert_ledger())+json.dumps(s.events())
        for secret in (WEBHOOK,"TEST-ONLY-token","111122223333"):self.assertNotIn(secret,dump)

class Failures(LedgerFixture):
    CASES=[(http_error(401),"auth_rejected",401),(http_error(403),"auth_rejected",403),(http_error(404),"webhook_not_found",404),
           (http_error(429),"rate_limited",429),(http_error(400),"request_rejected",400),(http_error(502),"provider_unavailable",502),
           (transport("timeout"),"timeout",None),(transport("transport"),"transport_error",None),(transport("malformed_body"),"malformed_body",None),
           (ProviderError("discord_not_configured_or_invalid"),"route_not_configured",None),({},"missing_receipt_id",200),({"id":""},"missing_receipt_id",200)]
    def test_every_failure_keeps_its_category_and_is_never_retried(self):
        for n,(result,category,status) in enumerate(self.CASES):
            with self.subTest(category=category,status=status):
                self.db=self.temp.name+f"/case{n}.db"
                s,sends=self.scan(result)
                r=self.row(s)
                self.assertEqual(len(sends.messages),1)
                self.assertEqual((r["state"],r["failure_category"],r["http_status"]),("delivery_unknown_no_auto_retry",category,status))
                self.assertIsNone(r["receipt_id"])
                self.assertGreater(r["resolved_at"],r["requested_at"])
                retry=Sends({"id":"late"})
                with patch("agentiqt.service.discord",retry):s.scan()
                self.assertEqual(retry.messages,[],"a failed or unknown send must not be retried")
                self.assertEqual(self.row(s)["failure_category"],category)
    def test_legacy_error_text_without_attributes_is_still_classified(self):
        self.assertEqual(failure(ProviderError("provider_http_429")),("rate_limited",429))
        self.assertEqual(failure(ProviderError("provider_transport_or_json_error")),("transport_or_malformed_body",None))

class Migration(LedgerFixture):
    OLD=[("2026-12-14:AAPL270115C00190000","delivered","2026-12-14T15:00:01+00:00"),
         ("2026-12-15:AAPL270115C00195000","delivery_unknown_no_auto_retry","2026-12-15T15:00:02+00:00"),
         (KEY,"sending","2026-12-16T14:59:00+00:00")]                # a process died mid-send, today, for today's contract
    def legacy_db(self):
        c=sqlite3.connect(self.db)
        c.execute("CREATE TABLE alerts(k TEXT PRIMARY KEY,state TEXT NOT NULL,at TEXT NOT NULL)")   # the e48778f schema
        c.executemany("INSERT INTO alerts VALUES(?,?,?)",self.OLD);c.commit();c.close()
    def test_old_rows_survive_sending_becomes_unknown_and_nothing_is_replayed(self):
        self.legacy_db()
        s,sends=self.scan({"id":"must-not-be-sent"})
        self.assertEqual(s.get("scan_state"),"complete")
        self.assertEqual(sends.messages,[],"an old unknown alert must never be replayed")
        rows={r["k"]:r for r in s.alert_ledger()}
        self.assertEqual(set(rows),{k for k,_,_ in self.OLD})
        for k,state,at in self.OLD:
            self.assertEqual(rows[k]["at"],at);self.assertEqual(rows[k]["requested_at"],at)
            self.assertEqual(rows[k]["route"],ROUTE_OBSERVED_ACTIVITY)
        self.assertEqual(rows[self.OLD[0][0]]["state"],"delivered")
        self.assertIsNone(rows[self.OLD[0][0]]["receipt_id"])       # the old id was discarded; it is not invented
        self.assertEqual(rows[self.OLD[1][0]]["state"],"delivery_unknown_no_auto_retry")
        stuck=rows[KEY]
        self.assertEqual((stuck["state"],stuck["failure_category"]),("delivery_unknown","interrupted_before_receipt"))
        self.assertIsNotNone(stuck["resolved_at"])
        resolved=stuck["resolved_at"]
        again=Service(self.fake,self.db)                             # a second start changes nothing
        self.assertEqual({r["k"]:r for r in again.alert_ledger()}[KEY]["resolved_at"],resolved)
        self.assertEqual(len(again.alert_ledger()),3)

class ProviderFailureDetail(unittest.TestCase):
    def raised(self,effect):
        with patch.object(providers.OPENER,"open",side_effect=effect):
            with self.assertRaises(ProviderError) as ctx:providers.request("https://example.invalid","/x")
        return ctx.exception
    def test_cause_is_a_fixed_word_and_the_message_is_unchanged(self):
        e=self.raised(urllib.error.HTTPError("https://example.invalid/x",429,"Too Many",{},io.BytesIO(b"secret body")))
        self.assertEqual((str(e),e.http_status,e.kind),("provider_http_429",429,None))
        for effect,kind in ((TimeoutError("timed out"),"timeout"),(urllib.error.URLError(TimeoutError("timed out")),"timeout"),
                            (ConnectionRefusedError("refused"),"transport"),(urllib.error.URLError("dns failure"),"transport")):
            e=self.raised(effect)
            self.assertEqual((str(e),e.http_status,e.kind),("provider_transport_or_json_error",None,kind))
    def test_a_body_that_is_not_json_is_malformed(self):
        class Body:
            def __enter__(self):return self
            def __exit__(self,*a):return False
            def read(self,n):return b"<html>edge error</html>"
        with patch.object(providers.OPENER,"open",return_value=Body()):
            with self.assertRaises(ProviderError) as ctx:providers.request("https://example.invalid","/x")
        self.assertEqual((str(ctx.exception),ctx.exception.kind),("provider_transport_or_json_error","malformed_body"))

class LedgerEndpoint(unittest.TestCase):
    def test_ledger_is_private_and_read_only(self):
        token="test_token_"+"a"*40
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"ADMIN_TOKEN":token,"DB_FILE":d+"/api.db","SCAN_ENABLED":"false","ALLOW_LEGACY_ADMIN_TOKEN":"YES","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO","DISCORD_ENABLED":"false"}):
            from agentiqt.app import app
            with TestClient(app) as c:
                self.assertEqual(c.get("/api/alerts").status_code,401)
                r=c.get("/api/alerts",headers={"Authorization":"Bearer "+token})
                self.assertEqual((r.status_code,r.json()),(200,[]))
                self.assertEqual(c.post("/api/alerts",headers={"Authorization":"Bearer "+token},json={}).status_code,405)
