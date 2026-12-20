"""REV004 audit P1 login/security (A02): read-only observer role, redacted auth configuration,
trusted-proxy client identity, single-worker guard. Fixture credentials only."""
import hashlib, json, os, tempfile, unittest
from unittest.mock import patch
from fastapi import HTTPException
from fastapi.testclient import TestClient
from agentiqt.security import Sessions
import agentiqt.app as appmod

def pbkdf2(password,salt=b"0123456789abcdef",rounds=310000):
    return f"pbkdf2_sha256${rounds}${salt.hex()}${hashlib.pbkdf2_hmac('sha256',password.encode(),salt,rounds).hex()}"
ADMIN_HASH=pbkdf2("operator-fixture-password");OBSERVER_HASH=pbkdf2("observer-fixture-password",b"fedcba9876543210")
BASE={"ADMIN_TOKEN":"x"*48,"ADMIN_USERNAME":"owner@example.test","ADMIN_PASSWORD":"","ADMIN_PASSWORD_HASH":ADMIN_HASH,"ALLOW_LEGACY_ADMIN_TOKEN":"NO",
      "SESSION_TTL_SECONDS":"60","OBSERVER_USERNAME":"auditor@example.test","OBSERVER_PASSWORD_HASH":OBSERVER_HASH}
class Roles(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,BASE);env.start();self.addCleanup(env.stop)
        self.t=100.;self.s=Sessions(lambda:self.t)
    def test_each_account_gets_its_own_role(self):
        op=self.s.login("c","owner@example.test","operator-fixture-password");ob=self.s.login("c","auditor@example.test","observer-fixture-password")
        self.assertEqual((op["role"],ob["role"]),("operator","observer"))
        self.assertEqual((self.s.role(op["token"]),self.s.role(ob["token"])),("operator","observer"))
    def test_credentials_do_not_cross_accounts(self):
        for user,password in (("owner@example.test","observer-fixture-password"),("auditor@example.test","operator-fixture-password"),("auditor@example.test",""),("","observer-fixture-password")):
            with self.assertRaises(HTTPException) as e:self.s.login("c"+user+password,user,password)
            self.assertEqual(e.exception.status_code,401)
    def test_unknown_token_is_never_an_operator(self):
        self.assertEqual(self.s.role("not-a-session"),"observer")
        ob=self.s.login("c","auditor@example.test","observer-fixture-password")["token"]
        self.s.revoke(ob);self.assertEqual(self.s.role(ob),"observer")
        with self.assertRaises(HTTPException):self.s.authorize("Bearer "+ob)
    def test_observer_session_expires(self):
        ob=self.s.login("c","auditor@example.test","observer-fixture-password")["token"];self.t+=61
        with self.assertRaises(HTTPException):self.s.authorize("Bearer "+ob)
    def test_bad_observer_configuration_refuses_to_start(self):
        for change in ({"OBSERVER_PASSWORD_HASH":""},{"OBSERVER_USERNAME":""},{"OBSERVER_PASSWORD_HASH":"observer-fixture-password"},
                       {"OBSERVER_PASSWORD_HASH":pbkdf2("x",rounds=1000)},{"OBSERVER_USERNAME":"owner@example.test"}):
            with patch.dict(os.environ,change),self.assertRaises(RuntimeError):Sessions()
        with patch.dict(os.environ,{"OBSERVER_USERNAME":"","OBSERVER_PASSWORD_HASH":""}):
            s=Sessions();self.assertFalse(s.config_report()["observer_configured"])
            with self.assertRaises(HTTPException):s.login("c","","")
    def test_config_report_is_redacted(self):
        r=self.s.config_report();text=json.dumps(r)
        self.assertEqual((r["admin_token_length_ok"],r["password_hash_configured"],r["password_hash_format_ok"],r["plaintext_password_in_use"],r["legacy_admin_token_enabled"],r["observer_configured"],r["session_ttl_seconds"]),
                         (True,True,True,False,False,True,60))
        for secret in ("x"*48,ADMIN_HASH,OBSERVER_HASH,"example.test","pbkdf2","fixture-password"):self.assertNotIn(secret,text)
        with patch.dict(os.environ,{"ADMIN_PASSWORD_HASH":"","ADMIN_PASSWORD":"plain-fixture-password"}):
            r=Sessions().config_report();self.assertEqual((r["plaintext_password_in_use"],r["password_hash_format_ok"]),(True,None))

APP={**BASE,"SCAN_ENABLED":"false","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO","ADVISORY_SCAN_ENABLED":"false"}
class Http(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        env=patch.dict(os.environ,{**APP,"DB_FILE":self.temp.name+"/api.db"});env.start();self.addCleanup(env.stop)
        for k in ("TRUSTED_PROXY_IPS","WEB_CONCURRENCY"):os.environ.pop(k,None)
    def login(self,c,user,password,**kw):return c.post("/api/login",json={"username":user,"password":password},**kw)
    def test_observer_reads_everything_and_writes_nothing(self):
        posts=sorted(r.path for r in appmod.app.routes if "POST" in getattr(r,"methods",()) and r.path not in ("/api/login","/api/logout"))
        self.assertGreaterEqual(len(posts),12);self.assertIn("/api/kill",posts);self.assertIn("/api/config",posts)
        with TestClient(appmod.app) as c:
            r=self.login(c,"auditor@example.test","observer-fixture-password");self.assertEqual(r.json()["role"],"observer")
            ob={"Authorization":"Bearer "+r.json()["token"]}
            op={"Authorization":"Bearer "+self.login(c,"owner@example.test","operator-fixture-password").json()["token"]}
            before=appmod.svc.events()
            for path in posts:
                r=c.post(path,headers=ob,json={})
                self.assertEqual((r.status_code,r.json()),(403,{"detail":"Observer role is read-only"}),path)
                self.assertNotIn(c.post(path,headers=op,json={}).status_code,(401,403),path)      # the same route is open to the operator
            for path in ("status","ideas","events","operations","scan-cycles","alerts","tickets","reconciliation","advisories","session"):
                self.assertEqual(c.get("/api/"+path,headers=ob).status_code,200,path)
            for path in ("broker","ibkr"):self.assertNotIn(c.get("/api/"+path,headers=ob).status_code,(401,403),path)
            self.assertEqual(c.get("/api/session",headers=ob).json(),{"role":"observer"})
            self.assertEqual(c.get("/api/session",headers=op).json(),{"role":"operator"})
            status=c.get("/api/status",headers=ob).json()
            self.assertTrue(status["auth"]["observer_configured"]);self.assertNotIn("pbkdf2",json.dumps(status))
            self.assertEqual(c.post("/api/logout",headers=ob).status_code,200)
            self.assertEqual(c.get("/api/status",headers=ob).status_code,401)
    def test_legacy_token_is_an_operator(self):
        with patch.dict(os.environ,{"ALLOW_LEGACY_ADMIN_TOKEN":"YES"}),TestClient(appmod.app) as c:
            h={"Authorization":"Bearer "+"x"*48}
            self.assertEqual(c.get("/api/session",headers=h).json(),{"role":"operator"})
            self.assertEqual(c.post("/api/kill",headers=h,json={"enabled":True}).status_code,200)
    def bad(self,c,forwarded):return self.login(c,"owner@example.test","wrong",headers={"X-Forwarded-For":forwarded}).status_code
    def test_forwarded_header_is_ignored_from_an_untrusted_peer(self):
        with TestClient(appmod.app) as c:
            codes=[self.bad(c,"10.0.0.%d"%i) for i in range(6)]
        self.assertEqual(codes,[401]*5+[429])                          # rotating the header buys nothing
    def test_trusted_proxy_separates_clients_and_ignores_a_spoofed_prefix(self):
        with patch.dict(os.environ,{"TRUSTED_PROXY_IPS":"testclient, 10.9.9.9"}),TestClient(appmod.app) as c:
            self.assertEqual([self.bad(c,"203.0.113.7") for _ in range(6)],[401]*5+[429])
            self.assertEqual(self.bad(c,"198.51.100.4"),401)           # another client is not throttled by the first
            self.assertEqual(self.bad(c,"198.51.100.99, 203.0.113.7"),429)        # attacker-supplied prefix does not change the key
            self.assertEqual(self.bad(c,"203.0.113.7, 10.9.9.9"),429)             # a second trusted hop is skipped
    def test_more_than_one_worker_refuses_to_start(self):
        with patch.dict(os.environ,{"WEB_CONCURRENCY":"2"}),self.assertRaisesRegex(RuntimeError,"exactly one worker"):
            with TestClient(appmod.app):pass
        with patch.dict(os.environ,{"WEB_CONCURRENCY":"1"}),TestClient(appmod.app) as c:
            self.assertEqual(c.get("/healthz").json()["process"],"ready")
