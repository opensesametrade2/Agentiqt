"""Network-free regression checks for the combined REV005 review."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from datetime import timedelta
import unittest
from unittest.mock import patch

from agentiqt.service import Service
from test_service import Fake, T, quote, snapshot
from test_audit_alerts import OutboxFixture, FLOW

ROOT=Path(__file__).resolve().parent.parent


class SlowFeed(Fake):
    def __init__(self, start, quote_delay, close):
        self.t=start
        self.reads=0
        self.delay=timedelta(seconds=quote_delay)
        self.close=close

    def clock(self):
        data={"is_open":True,"timestamp":self.t.isoformat()}
        if self.close is not None:
            data["next_close"]=self.close
        return data

    def stock_quote(self,symbol):
        return {"bp":199,"ap":201,"t":self.t.isoformat()}

    def quote(self,symbol):
        self.reads+=1
        if self.reads==2:
            self.t+=self.delay
        return {**snapshot(),"latestQuote":quote(self.t)}


class Window(unittest.TestCase):
    def exercise(self,delay=0,reservation=0,close=None,start=None):
        feed=SlowFeed(start or T.replace(hour=19,minute=59,second=59),delay,close)
        env={"WATCHLIST":"AAPL","DISCORD_ENABLED":"true"}
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,env,clear=True), \
             patch("agentiqt.service.now",lambda:feed.t),patch("agentiqt.ledger.now",lambda:feed.t), \
             patch("agentiqt.service.discord",return_value={"id":"mock"}) as send:
            service=Service(feed,d+"/fixture.db")
            original=service.alert_begin
            def reserve(key):
                result=original(key)
                feed.t+=timedelta(seconds=reservation)
                return result
            with patch.object(service,"alert_begin",side_effect=reserve):
                service.scan()
            self.assertEqual(service.scan_cycles()[0]["qualified"],1)
            return service.get("last_publish"),send.call_count,service.alert_ledger()

    def test_pre_cutoff_still_sends(self):
        p,n,rows=self.exercise()
        self.assertEqual((n,p["sent"],rows[0]["state"]),(1,1,"delivered"))

    def test_quote_finishes_at_or_after_cutoff(self):
        for delay in (1,2):
            with self.subTest(seconds=delay):
                p,n,rows=self.exercise(delay=delay)
                self.assertEqual((n,p["attempted"],rows),(0,0,[]))
                self.assertEqual(p["suppressed"],{"outside_session":1})

    def test_reservation_finishes_after_cutoff(self):
        p,n,rows=self.exercise(reservation=2)
        self.assertEqual((n,p["attempted"],p["sent"]),(0,0,0))
        self.assertEqual((rows[0]["state"],rows[0]["failure_category"]),("suppressed","outside_session"))
        self.assertIsNone(rows[0]["receipt_id"])

    def test_provider_early_close_during_refresh(self):
        start=T.replace(hour=17,minute=59,second=59)
        p,n,rows=self.exercise(delay=2,start=start,close=(start+timedelta(seconds=1)).isoformat())
        self.assertEqual((n,p["attempted"],rows),(0,0,[]))

    def test_old_market_clock_during_refresh(self):
        p,n,rows=self.exercise(delay=31,start=T)
        self.assertEqual((n,p["attempted"],rows),(0,0,[]))


class RouteSwitch(OutboxFixture):
    def test_disabled_batch_does_not_block_new_channel_after_restart(self):
        self.enable("discord")
        ids=self.add(20)
        self.assertEqual(self.s.outbox_backfill(),20)
        self.clock.t+=timedelta(seconds=1)
        os.environ["DISCORD_ADVISORY_ENABLED"]="false"
        self.enable("android")
        service=Service(self.f,self.s.db)
        result=service.deliver_advisories()
        self.assertEqual(result["sent"],20)
        self.assertCountEqual(self.calls,[("android",eid) for eid in ids])
        self.assertEqual(service.deliver_advisories()["sent"],0)
        self.clock.t+=timedelta(seconds=301)
        service.deliver_advisories()
        counts=service.outbox_counts()
        self.assertEqual(counts["discord"]["expired"],20)
        self.assertEqual(counts["android"]["delivered"],20)
        self.assertEqual(len(self.calls),20)

    def test_one_slot_and_no_active_route(self):
        os.environ["ADVISORY_DELIVERY_BATCH"]="1"
        self.enable("discord")
        self.add(2)
        self.s.outbox_backfill()
        self.clock.t+=timedelta(seconds=1)
        os.environ["DISCORD_ADVISORY_ENABLED"]="false"
        self.assertEqual(self.s.deliver_advisories()["sent"],0)
        self.enable("android")
        self.assertEqual([self.s.deliver_advisories()["sent"] for _ in range(3)],[1,1,0])
        self.assertEqual(len(set(self.calls)),2)


class LockedAudit(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.env={"DB_FILE":temp.name+"/audit.db","BUILD_SHA":"a"*40,
                  "DISCORD_WEBHOOK_URL_FLOW":FLOW,"PYTHONDONTWRITEBYTECODE":"1"}
        with patch.dict(os.environ,self.env,clear=True):
            Service(Fake(),self.env["DB_FILE"])

    def report(self,locked=True,**overrides):
        command=[sys.executable,"-"]
        if locked:
            command.append("--locked")
        r=subprocess.run(command,input=(ROOT/"scripts/rev005_runtime_audit.py").read_text(),
                         env={**self.env,**overrides},cwd=ROOT,text=True,capture_output=True,timeout=15)
        self.assertNotIn(FLOW,r.stdout)
        return r.returncode,json.loads(r.stdout)

    def test_default_locks_and_full_sha(self):
        code,report=self.report()
        self.assertEqual((code,report["hard_blockers"]),(0,[]))
        self.assertIn("no_complete_scan_record",report["pending_evidence"])

    def test_locks_do_not_allow_active_delivery_or_stopped_scanner(self):
        code,report=self.report(DISCORD_ENABLED="true",ADVISORY_DELIVERY_ENABLED="true",SCAN_ENABLED="false")
        self.assertEqual(code,2)
        self.assertEqual(set(report["hard_blockers"]),{"flow_must_be_off","advisory_delivery_must_be_off","scanner_must_be_on"})

    def test_invalid_release_settings(self):
        code,report=self.report(SCAN_CHUNK_SIZE="2",STOCK_FEED="iex",ALLOW_LEGACY_ADMIN_TOKEN="YES",BUILD_SHA="a"*7)
        self.assertEqual(code,2)
        self.assertEqual(set(report["hard_blockers"]),{"full_scan_required","sip_required","legacy_admin_must_be_off","full_build_sha_required"})

    def test_diagnostic_remains_available(self):
        code,report=self.report(locked=False,DISCORD_ENABLED="true")
        self.assertEqual((code,report["hard_blockers"]),(0,[]))

    def test_deployment_check_uses_locked_profile(self):
        self.assertIn("python - --locked < scripts/rev005_runtime_audit.py",
                      (ROOT/"scripts/verify_rev005_deployment.sh").read_text())


class CombinedPage(unittest.TestCase):
    def test_both_panels_keep_their_controls(self):
        html=(ROOT/"web/index.html").read_text()
        js=(ROOT/"web/app.js").read_text()
        for key in ("strategyDraftForm","strategyRequest","strategyDraftResult","useStrategyDraft",
                    "publicationStatus","alertReceipts","backtestForm"):
            self.assertEqual(html.count('id="'+key+'"'),1,key)
            self.assertIn('"'+key+'"',js)
        self.assertNotIn("<<<<<<<",html)
        self.assertNotIn(">>>>>>>",html)

    def test_operator_draft_has_no_routing_or_scan_side_effects(self):
        from fastapi.testclient import TestClient
        from agentiqt.app import app
        from test_audit_security import APP
        path="/api/strategy-draft"
        body={"text":"Backtest SPY using a 20-day SMA crossover with 5 bps per side"}
        with tempfile.TemporaryDirectory() as d,patch.dict(os.environ,{**APP,"DB_FILE":d+"/test.db"},clear=True), \
             patch("agentiqt.providers.request") as request, TestClient(app) as client:
            def login(username,password):
                session=client.post("/api/login",json={"username":username,"password":password})
                return {"Authorization":"Bearer "+session.json()["token"]}
            self.assertEqual(client.post(path,json=body).status_code,401)
            obs=login(APP["OBSERVER_USERNAME"],"observer-fixture-password")
            self.assertEqual(client.post(path,json=body,headers=obs).status_code,403)
            op=login(APP["ADMIN_USERNAME"],"operator-fixture-password")
            r=client.post(path,json=body,headers=op)
            self.assertEqual(r.status_code,200)
            self.assertFalse(r.json()["execution_authority"])
            self.assertFalse(r.json()["saved"])
            self.assertEqual(client.post(path,json={"text":"Buy SPY now"},headers=op).status_code,422)
            status=client.get("/api/status",headers=op).json()
            self.assertTrue(status["kill"] and status["observation_only"])
            self.assertEqual(status["scan"],"not_started")
            self.assertEqual(client.get("/api/alerts",headers=op).json(),[])
            request.assert_not_called()
