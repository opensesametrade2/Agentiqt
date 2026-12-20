"""REV004 audit P1 (web/app.js:4-15): the UI read every 401 as "session expired" and assumed JSON.
This file takes the app's REAL responses (wrong password, login rate limit, expired session,
provider unavailable, gate refusal) and feeds them to the shipped web/errors.js.
FIXTURES ONLY: temp DB, no provider keys, no egress. The node half needs a `node` binary
(CI has one; tests/web/errors.test.mjs is the same check run by node directly)."""
import json, os, shutil, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from agentiqt import app as appmod

ROOT=Path(__file__).resolve().parent.parent
TOKEN="test_token_"+"a"*40
ENV={"ADMIN_TOKEN":TOKEN,"ADMIN_USERNAME":"admin@agentiqt.com","ADMIN_PASSWORD":"correct horse battery","ALLOW_LEGACY_ADMIN_TOKEN":"NO",
     "SCAN_ENABLED":"false","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO","DISCORD_ENABLED":"false",
     "ALPACA_DATA_KEY":"","ALPACA_DATA_SECRET":"","ALPACA_BROKER_KEY":"","ALPACA_BROKER_SECRET":""}

def explain(cases):
    """cases: [(context,status,body,retry_after)] -> [{kind,message,...}] from the shipped errors.js."""
    script="const {explain}=require(process.argv[1]).AgentErrors;const c=JSON.parse(require('fs').readFileSync(0,'utf8'));console.log(JSON.stringify(c.map(x=>explain(...x))))"
    out=subprocess.run(["node","-e",script,str(ROOT/"web"/"errors.js")],input=json.dumps(cases),capture_output=True,text=True,timeout=30)
    if out.returncode:raise AssertionError(out.stderr)
    return json.loads(out.stdout)

class Responses(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        env=patch.dict(os.environ,{**ENV,"DB_FILE":self.temp.name+"/ui.db"});env.start();self.addCleanup(env.stop)
    def collect(self):
        """The five situations, as the server really answers them."""
        seen={}
        with TestClient(appmod.app) as c:
            good={"username":"admin@agentiqt.com","password":"correct horse battery"}
            r=c.post("/api/login",json={**good,"password":"wrong"});seen["wrong_credentials"]=("login",r.status_code,r.json(),r.headers.get("retry-after"))
            token=c.post("/api/login",json=good).json()["token"];h={"Authorization":"Bearer "+token}
            self.assertEqual(c.get("/api/status",headers=h).status_code,200)
            r=c.get("/api/broker",headers=h);seen["upstream"]=("api",r.status_code,r.json(),r.headers.get("retry-after"))
            r=c.post("/api/kill",headers=h,json={"enabled":False});seen["gate"]=("api",r.status_code,r.json(),None)
            appmod.auth.clock=lambda base=appmod.auth.clock:base()+appmod.auth.ttl+1          # the session TTL passes
            r=c.get("/api/status",headers=h);seen["expired"]=("api",r.status_code,r.json(),r.headers.get("retry-after"))
            for _ in range(5):c.post("/api/login",json={**good,"password":"wrong"})
            r=c.post("/api/login",json=good);seen["rate_limited"]=("login",r.status_code,r.json(),r.headers.get("retry-after"))
        return seen
    def test_server_answers_are_distinguishable(self):
        seen=self.collect()
        self.assertEqual({k:v[1] for k,v in seen.items()},{"wrong_credentials":401,"upstream":503,"gate":409,"expired":401,"rate_limited":429})
        self.assertEqual(seen["rate_limited"][3],"300")
        self.assertEqual(seen["upstream"][2],{"detail":"alpaca_broker_not_configured"})
        dump=json.dumps(seen)
        for secret in (TOKEN,"correct horse battery"):self.assertNotIn(secret,dump)
    @unittest.skipUnless(shutil.which("node"),"node binary not available; run `node --test tests/web/errors.test.mjs`")
    def test_shipped_errors_js_gives_each_answer_its_own_message(self):
        seen=self.collect();names=list(seen)
        got=dict(zip(names,explain([seen[n] for n in names])))
        self.assertEqual({n:got[n]["kind"] for n in names},{"wrong_credentials":"wrong_credentials","upstream":"upstream_unavailable","gate":"rejected",
                                                             "expired":"session_expired","rate_limited":"rate_limited"})
        self.assertEqual(got["wrong_credentials"]["message"],"Incorrect email or password.")
        self.assertEqual(got["rate_limited"]["message"],"Too many sign-in attempts. Try again in about 5 minutes.")
        self.assertEqual(got["expired"]["message"],"Your session expired. Sign in again.")
        self.assertEqual(got["upstream"]["message"],"This integration is not configured on the server.")
        self.assertEqual(got["gate"]["message"],"exit recovery mode before arming")
        self.assertEqual([n for n in names if got[n].get("signOut")],["expired"])
        self.assertEqual(len({got[n]["message"] for n in names}),5)

class Wiring(unittest.TestCase):
    def test_the_page_loads_the_classifier_before_app_js_and_app_js_uses_it(self):
        html=(ROOT/"web"/"index.html").read_text();js=(ROOT/"web"/"app.js").read_text()
        self.assertIn('<script src="/errors.js"></script><script src="/app.js"></script>',html)
        self.assertGreaterEqual(js.count("AgentErrors.explain("),4)
        self.assertNotIn("Session expired. Sign in again.",js)       # the old unconditional 401 sentence is gone
        self.assertNotIn('d.detail||"Invalid credentials"',js)
    def test_errors_js_is_served_publicly_like_app_js(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{**ENV,"DB_FILE":d+"/w.db"}):
            with TestClient(appmod.app) as c:
                r=c.get("/errors.js")
                self.assertEqual(r.status_code,200)
                self.assertIn("javascript",r.headers["content-type"])
                self.assertIn("AgentErrors",r.text)
                self.assertEqual(c.get("/").status_code,200)
