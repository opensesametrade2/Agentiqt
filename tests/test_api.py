import unittest, tempfile, os
from unittest.mock import patch
from fastapi.testclient import TestClient
from agentiqt.app import app

class API(unittest.TestCase):
    def test_private_api_and_asset_delivery(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"ADMIN_TOKEN":"test_token_"+"a"*40,"DB_FILE":d+"/api.db","SCAN_ENABLED":"false","ALLOW_LEGACY_ADMIN_TOKEN":"YES","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO"}):
            with TestClient(app) as c:
                self.assertEqual(c.get("/").status_code,200)
                self.assertIn("AgentIQT",c.get("/").text)
                self.assertEqual(c.get("/app.js").status_code,200)
                self.assertIn("Privacy policy",c.get("/legal").text)
                self.assertIn("Privacy policy",c.get("/").text)   # landing footer links to legal
                self.assertEqual(c.get("/style.css").status_code,200)
                self.assertEqual(c.get("/api/status").status_code,401)
                self.assertEqual(c.post("/api/kill",json={"enabled":False}).status_code,401)
                h={"Authorization":"Bearer "+"test_token_"+"a"*40}
                r=c.get("/api/status",headers=h)
                self.assertEqual(r.status_code,200)
                self.assertTrue(r.json()["kill"])
                self.assertEqual(c.get("/api/ideas",headers=h).json(),[])
                self.assertEqual(c.get("/healthz").json()["process"],"ready")
                self.assertIn("frame-ancestors 'none'",r.headers["content-security-policy"])
                self.assertEqual(c.post("/api/preview",headers=h,json={"symbol":"AAPL270115C00200000","qty":1,"side":"buy"}).status_code,409)
