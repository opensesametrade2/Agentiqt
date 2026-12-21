"""REV005 regression tests; no real requests, broker or alerts."""
import os, copy, tempfile, unittest
from unittest.mock import patch
from agentiqt import providers
from agentiqt.service import Service, Gate
from agentiqt.operations import relay
from test_service import Fake, ServiceFixture, T, S
from test_alert_ledger import LedgerFixture, Sends, http_error, KEY
from test_audit_scanner import CLEAN, CycleFixture
from test_audit_alerts import OutboxFixture, FLOW, ADV, OLD

class DeliveryAccounting(LedgerFixture):
    def test_attempt_failure_does_not_increment_sent_and_no_retry(self):
        for n,result in enumerate((http_error(403),{},{"id":"fixture"})):
            with self.subTest(n=n):
                self.db=self.temp.name+f"/rev5-{n}.db"
                s,send=self.scan(result); p=s.get("last_publish")
                self.assertEqual(p["attempted"],1)
                self.assertEqual(p["delivered"],int(n==2))
                self.assertEqual(p["sent"],int(n==2))
                self.assertEqual(p["unknown"],int(n!=2))
                self.assertEqual(len(send.messages),1)
                later=Sends({"id":"later"})
                with patch("agentiqt.service.discord",later):s.scan()
                self.assertEqual(later.messages,[])
    def test_next_ranked_new_contracts_are_considered_and_two_attempt_cap(self):
        s,_=self.scan({"id":"first"})
        base=s.list()[0]
        # Mock the ranked results, retaining real ledger and publish validation.
        alternatives=[]
        for n in range(4):
            q=copy.deepcopy(base);q["symbol"]=f"FIXTURE{n}";alternatives.append(q)
        sends=Sends({"id":"new"})
        with patch.object(s,"list",return_value=[base,*alternatives]),patch.object(s,"publish_recheck",return_value=(None,"fixture")),patch("agentiqt.service.discord",sends):
            s.publish_alerts()
        self.assertEqual(len(sends.messages),2)
        self.assertEqual(s.get("last_publish")["suppressed"]["already_alerted_today"],1)
        self.assertEqual(s.get("last_publish")["delivered"],2)

class Coverage(CycleFixture):
    WATCH=CLEAN
    def test_clean_chunk_never_authorises_or_sends_even_after_full_rotation(self):
        with patch.dict(os.environ,{"SCAN_CHUNK_SIZE":"2","DISCORD_ENABLED":"true","OBSERVATION_ONLY":"false"}),patch("agentiqt.service.discord") as sender:
            s=self.service()
            for _ in range(3):s.scan()
            self.assertEqual(s.get("scan_state"),"rotating_complete")
            self.assertTrue(s.get("last_full_rotation_at"))
            self.assertFalse(any(x["actionable"] for x in s.list()))
            self.assertIsNone(s.get("last_complete_scan"))
            s.publish_alerts()
            sender.assert_not_called()
    def test_budget_overrun_on_last_ticker_is_partial(self):
        with patch.dict(os.environ,{"SCAN_BUDGET_SECONDS":"30","WATCHLIST":"AAPL","DISCORD_ENABLED":"true"}),patch("agentiqt.service.discord") as sender:
            s=self.service()
            # Begin=0, start=1, finish=40, end=41. One last ticker overran deadline.
            with patch.object(s,"mono",side_effect=[0,1,40,41]):s.scan()
            c=s.scan_cycles()[0]
            self.assertEqual(c["state"],"partial")
            self.assertTrue(c["coverage"]["budget_exceeded"])
            self.assertEqual(c["skipped"],0)
            self.assertFalse(any(x["actionable"] for x in s.list()))
            sender.assert_not_called()

class IsolatedRoutes(unittest.TestCase):
    def setUp(self):
        self.e=patch.dict(os.environ,{"ALERT_ROUTE_ENVIRONMENT":"production","DISCORD_WEBHOOK_URL":OLD,
            "DISCORD_WEBHOOK_URL_FLOW":FLOW,"DISCORD_WEBHOOK_URL_ADVISORY":ADV,
            "DISCORD_WEBHOOK_URL_FLOW_TEST":"","DISCORD_WEBHOOK_URL_ADVISORY_TEST":"",
            "DISCORD_ENABLED":"false","DISCORD_ADVISORY_ENABLED":"false","ADVISORY_DELIVERY_ENABLED":"false"})
        self.e.start();self.addCleanup(self.e.stop)
    def test_test_does_not_fallback_and_same_webhook_id_is_blocked(self):
        with patch.dict(os.environ,{"ALERT_ROUTE_ENVIRONMENT":"test"}),patch.object(providers,"request") as request:
            with self.assertRaises( providers.ProviderError):providers.discord("fixture")
            os.environ["DISCORD_WEBHOOK_URL_FLOW_TEST"]=FLOW.replace("FLOW-TOKEN","OTHER-TOKEN")
            with self.assertRaisesRegex(providers.ProviderError,"overlap"):providers.discord("fixture")
            request.assert_not_called()
    def test_production_refuses_test_webhook_id_even_if_token_differs(self):
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL_FLOW_TEST":FLOW.replace("FLOW-TOKEN","OTHER-TOKEN")}),patch.object(providers,"request") as request:
            with self.assertRaisesRegex(providers.ProviderError,"overlap"):providers.discord("fixture")
            request.assert_not_called()
    def test_two_enabled_flows_cannot_share_legacy_route(self):
        with patch.dict(os.environ,{"DISCORD_WEBHOOK_URL_FLOW":"","DISCORD_WEBHOOK_URL_ADVISORY":"","DISCORD_ENABLED":"true","DISCORD_ADVISORY_ENABLED":"true","ADVISORY_DELIVERY_ENABLED":"true"}),patch.object(providers,"request") as request:
            with self.assertRaisesRegex(providers.ProviderError,"shared_enabled"):providers.discord("fixture")
            request.assert_not_called()
    def test_test_mode_blocks_broker_and_non_discord_relays(self):
        with patch.dict(os.environ,{"ALERT_ROUTE_ENVIRONMENT":"test","OBSERVATION_ONLY":"false"}),patch.object(providers,"request") as request:
            self.assertTrue(providers.observation_only())
            with self.assertRaises(providers.ExecutionDisabled):providers.Alpaca().submit({})
            with self.assertRaisesRegex(providers.ProviderError,"test_route"):relay("orderiqt",{})
            request.assert_not_called()
    def test_database_cannot_be_reused_across_environments(self):
        with tempfile.TemporaryDirectory() as d:
            db=d+"/existing.db"
            Service(Fake(),db)
            with patch.dict(os.environ,{"ALERT_ROUTE_ENVIRONMENT":"test"}):
                with self.assertRaisesRegex(Gate,"environment mismatch"):Service(Fake(),db)
                s=Service(Fake(),d+"/fresh-test.db")
                self.assertEqual(s.get("alert_environment"),"test")

class OutboxCounting(OutboxFixture):
    def test_failed_advisory_is_not_delivered(self):
        self.enable("discord");self.add();self.result=http_error(429)
        r=self.s.deliver_advisories()
        self.assertEqual((r["attempted"],r["sent"],r["unknown"]),(1,0,1))
        self.assertEqual(len(self.calls),1)
        self.s.deliver_advisories();self.assertEqual(len(self.calls),1)

class RuntimeEvidence(unittest.TestCase):
    def test_readonly_runtime_report_on_isolated_fixture(self):
        import importlib.util, pathlib, sqlite3
        script=pathlib.Path(__file__).resolve().parent.parent/"scripts/rev005_runtime_audit.py"
        spec=importlib.util.spec_from_file_location("runtime_audit",script)
        mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{
            "DB_FILE":d+"/fixture.db","ALERT_ROUTE_ENVIRONMENT":"production","BROKER_MODE":"paper",
            "OBSERVATION_ONLY":"true","ENABLE_LIVE_MANUAL":"NO","REV004_LIVE_APPROVED":"NO",
            "ENABLE_PAPER_AUTOPILOT":"NO","WEB_CONCURRENCY":"1","DISCORD_ENABLED":"false",
            "ALPACA_DATA_KEY":"very-private-fixture-key","DISCORD_ADVISORY_ENABLED":"false",
            "ADVISORY_DELIVERY_ENABLED":"false","DISCORD_WEBHOOK_URL":"","DISCORD_WEBHOOK_URL_FLOW":"",
            "DISCORD_WEBHOOK_URL_ADVISORY":"","DISCORD_WEBHOOK_URL_FLOW_TEST":"","DISCORD_WEBHOOK_URL_ADVISORY_TEST":""}):
            s=Service(Fake(),os.environ["DB_FILE"])
            with patch.object(providers,"request") as request:
                report=mod.run();request.assert_not_called()
            self.assertEqual(report["hard_blockers"],[])
            self.assertEqual(report["database"]["schema_version"],5)
            self.assertIn("no_complete_scan_record",report["pending_evidence"])
            self.assertNotIn("very-private-fixture-key",str(report))
            s.set("kill",False)
            self.assertIn("runtime_kill_or_recovery_not_locked",mod.run()["hard_blockers"])
