"""REV006 operator-stored Discord webhooks. FIXTURES ONLY: temp DB, scripted sender, no network.
Covers: validation, env-var override wins, store resolves without restart, redaction everywhere,
clear falls back to env, environment isolation, test send receipt, API auth + observer lockout."""
import json, os, tempfile, unittest
from unittest.mock import patch
import agentiqt.providers as providers
from agentiqt.providers import ProviderError
from agentiqt.service import Service, Gate
from test_service import ServiceFixture

HOOK="https://discord.com/api/webhooks/424242424242/token-FIXTURE-000001"
HOOK2="https://discord.com/api/webhooks/555555555555/token-FIXTURE-000002"
def no_env():
    return patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":"","DISCORD_WEBHOOK_URL_FLOW":"","DISCORD_WEBHOOK_URL_ADVISORY":"",
                                  "DISCORD_WEBHOOK_URL_FLOW_TEST":"","DISCORD_WEBHOOK_URL_ADVISORY_TEST":""})

class Store(ServiceFixture):
    def setUp(self):
        super().setUp();p=no_env();p.start();self.addCleanup(p.stop)
    def test_set_resolves_immediately_without_restart_and_is_redacted(self):
        before=providers.discord_routes()["flow"]
        self.assertEqual(before["state"],"missing")
        out=self.s.set_webhook("flow",HOOK)
        r=out["routes"]["flow"]
        self.assertEqual((r["state"],r["source"],r["stored"]),("configured","stored:flow",True))
        self.assertTrue(r["fingerprint"])
        # Redaction: neither the API payload nor the event log carries the URL or token.
        text=json.dumps(out)
        self.assertNotIn("424242424242",text);self.assertNotIn("token-FIXTURE",text)
        self.assertNotIn("token-FIXTURE",json.dumps(self.s.events()))
        # providers._discord_url resolves the stored value (WIRED: this is what discord() sends to).
        name,raw,u=providers._discord_url("flow")
        self.assertEqual((name,raw),("stored:flow",HOOK));self.assertTrue(u)
    def test_invalid_url_rejected_and_nothing_stored(self):
        for bad in ("http://discord.com/api/webhooks/1/t","https://evil.test/api/webhooks/1/t",
                    "https://discord.com/api/webhooks/1/t?x=1","https://discord.com/other/1/t","junk"):
            with self.assertRaisesRegex(Gate,"invalid Discord webhook URL"):self.s.set_webhook("flow",bad)
        self.assertIsNone(self.s.get("webhook:production:flow"))
        with self.assertRaisesRegex(Gate,"unknown webhook route"):self.s.set_webhook("orders",HOOK)
    def test_env_var_overrides_stored_and_the_save_says_so(self):
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL_FLOW":HOOK2}):
            with self.assertRaisesRegex(Gate,"environment variable overrides"):self.s.set_webhook("flow",HOOK)
            self.assertIsNone(self.s.get("webhook:production:flow"))   # rejected save leaves nothing behind
            name,_,_=providers._discord_url("flow")
            self.assertEqual(name,"DISCORD_WEBHOOK_URL_FLOW")
    def test_clear_falls_back_to_legacy_env(self):
        self.s.set_webhook("flow",HOOK)
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":HOOK2}):
            self.s.set_webhook("flow","")
            name,raw,_=providers._discord_url("flow")
            self.assertEqual((name,raw),("DISCORD_WEBHOOK_URL",HOOK2))
        self.assertFalse(self.s.webhook_status()["routes"]["flow"]["stored"])
    def test_environment_isolation_stored_production_never_leaks_into_test(self):
        self.s.set_webhook("flow",HOOK)
        with patch.dict(os.environ,{"ALERT_ROUTE_ENVIRONMENT":"test"}):
            name,raw,u=providers._discord_url("flow")
            self.assertEqual(raw,"");self.assertIsNone(u)              # test env never inherits production webhooks
            # And the production webhook ID is refused as a test webhook (overlap guard sees the store).
            with self.assertRaisesRegex(Gate,"environment overlap"):self.s.set_webhook("flow",HOOK)
    def test_broken_store_falls_back_to_env_instead_of_breaking_alerts(self):
        providers.register_webhook_store(lambda e,r:(_ for _ in ()).throw(RuntimeError("db gone")))
        self.addCleanup(lambda:providers.register_webhook_store(lambda e,r:self.s.get(f"webhook:{e}:{r}")))
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":HOOK2}):
            name,raw,_=providers._discord_url("flow")
            self.assertEqual((name,raw),("DISCORD_WEBHOOK_URL",HOOK2))
    def test_webhook_test_sends_through_resolved_route_with_receipt(self):
        self.s.set_webhook("flow",HOOK)
        sent=[]
        def fake(message,route="flow"):sent.append((message,route));return {"id":"1585700000000000001"}
        with patch("agentiqt.service.discord",fake):
            out=self.s.webhook_test("flow")
        self.assertEqual((out["state"],out["receipt_id"]),("delivered","1585700000000000001"))
        self.assertIn("webhook test",sent[0][0]);self.assertEqual(sent[0][1],"flow")
        self.assertNotIn("token-FIXTURE",json.dumps(self.s.events()))
    def test_webhook_test_surfaces_provider_error_honestly(self):
        self.s.set_webhook("flow",HOOK)
        with patch("agentiqt.service.discord",side_effect=ProviderError("provider_http_404")):
            with self.assertRaisesRegex(ProviderError,"provider_http_404"):self.s.webhook_test("flow")

class WebhookApi(unittest.TestCase):
    def test_admin_flow_set_read_redacted_and_observer_locked_out(self):
        from fastapi.testclient import TestClient
        from agentiqt.app import app
        with tempfile.TemporaryDirectory() as d, no_env(), patch.dict(os.environ,{"ADMIN_TOKEN":"test_token_"+"a"*40,"DB_FILE":d+"/api.db","SCAN_ENABLED":"false","ALLOW_LEGACY_ADMIN_TOKEN":"YES","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO"}):
            with TestClient(app) as c:
                h={"Authorization":"Bearer "+"test_token_"+"a"*40}
                self.assertEqual(c.get("/api/webhooks").status_code,401)
                self.assertEqual(c.post("/api/webhooks",json={"route":"flow","url":HOOK}).status_code,401)
                r=c.post("/api/webhooks",headers=h,json={"route":"flow","url":HOOK})
                self.assertEqual(r.status_code,200)
                body=r.json()["routes"]["flow"]
                self.assertEqual((body["state"],body["source"],body["stored"]),("configured","stored:flow",True))
                self.assertNotIn("token-FIXTURE",r.text);self.assertNotIn("424242424242",r.text)
                g=c.get("/api/webhooks",headers=h)
                self.assertEqual(g.json()["routes"]["flow"]["stored"],True)
                self.assertNotIn("token-FIXTURE",g.text)
                self.assertEqual(c.post("/api/webhooks",headers=h,json={"route":"flow","url":"junk"}).status_code,409)
                self.assertIn("Discord webhooks",c.get("/login").text)   # workspace markup lives at /login; / is the landing page
if __name__=="__main__":unittest.main()
