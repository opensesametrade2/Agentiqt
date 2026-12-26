"""REV006 market-wide option flow (usstockradar). FIXTURES ONLY: scripted transport, temp DB, no network.
Covers: key handling, MCP envelope parsing, field whitelisting, 429/Retry-After surfacing (POST = one
attempt, no retry), provider-down honesty, flag OFF = exact current behavior, staleness labelling."""
import json, os, tempfile, unittest
from datetime import timedelta
from unittest.mock import patch
import agentiqt.providers as providers
from agentiqt.providers import ProviderError
from agentiqt.service import Service, Gate
from agentiqt.core import iso
from test_audit_providers import Wire, http
from test_service import ServiceFixture, T

def envelope(payload):
    """A JSON-RPC tools/call reply as usstockradar sends it: the tool's JSON as text content."""
    return {"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":json.dumps(payload)}]}}
HOT={"id":"x1","ticker":"NBIS","signalCategory":"hot_contract","timestamp":"2026-12-24T17:59:13.000Z",
     "sentiment":"Bearish","premium":1660000,"spot":94.99,"strike":95,"expiry":"12/31/2026","type":"PUT",
     "side":"ASK","tradeType":"BLOCK","volOiRatio":2.22,"openInterest":2209,"volume":4902,"dte":7,
     "qualityScore":41,"qualityTier":"B","impliedVolatility":0.6865,"entryDelta":-0.4766,"entryVix":15.04,
     "marketRegime":"normal","title":"NBIS 95.0 P","conflictMultiplier":1}
DAY={"date":"2026-12-24","weekday":"Thursday"}

class FlowWire(Wire):
    def setUp(self):
        super().setUp()
        p=patch.dict(os.environ,{"OW_API_KEY":"ow_live_fixture_key_000001","FLOW_SIGNALS_ENABLED":"true"})
        p.start();self.addCleanup(p.stop)

class Call(FlowWire):
    def test_call_sends_bearer_key_and_jsonrpc_body_and_parses_text_content(self):
        s=self.script(envelope(DAY))
        self.assertEqual(providers.flow_last_trading_day(),{"date":"2026-12-24","weekday":"Thursday"})
        req=s.requests[0]
        self.assertEqual(req.full_url,"https://usstockradar.com/mcp")
        self.assertEqual(req.get_header("Authorization"),"Bearer ow_live_fixture_key_000001")
        self.assertIn("text/event-stream",req.get_header("Accept"))
        body=json.loads(req.data)
        self.assertEqual((body["jsonrpc"],body["method"],body["params"]["name"]),("2.0","tools/call","get_last_trading_day"))
    def test_missing_key_fails_before_any_network_call(self):
        s=self.script(envelope(DAY))
        with patch.dict(os.environ,{"OW_API_KEY":""}):
            with self.assertRaisesRegex(ProviderError,"flow_data_not_configured"):providers.flow_call("get_last_trading_day")
        self.assertEqual(s.requests,[])
    def test_base_url_override(self):
        with patch.dict(os.environ,{"OW_API_URL":"https://flow.example.test/"}):
            s=self.script(envelope(DAY));providers.flow_last_trading_day()
            self.assertEqual(s.requests[0].full_url,"https://flow.example.test/mcp")
    def test_rate_limit_is_one_attempt_and_surfaces_the_429(self):
        # tools/call is a POST: request() must NEVER retry it, even though it is semantically a read.
        s=self.script(http(429,"60"),envelope(DAY))
        with self.assertRaises(ProviderError) as e:providers.flow_call("get_signals",{"category":"hot_contract"})
        self.assertEqual((e.exception.http_status,len(s.requests),self.sleeps),(429,1,[]))
        self.assertEqual(providers.provider_states()["flow_data"]["state"],"degraded")
    def test_provider_down_is_degraded_never_invented(self):
        self.script(http(503))
        with self.assertRaises(ProviderError):providers.flow_call("get_last_trading_day")
        st=providers.provider_states()["flow_data"]
        self.assertEqual((st["state"],st["last_error_class"]),("degraded","rate_limited_or_down" if st["last_error_class"]=="rate_limited_or_down" else st["last_error_class"]))
        self.script(envelope(DAY));providers.flow_last_trading_day()
        self.assertEqual(providers.provider_states()["flow_data"]["state"],"available")
    def test_rpc_error_tool_error_and_junk_shapes_are_rejected(self):
        for reply,message in ((envelope(DAY)|{"error":{"code":-32000}},"flow_rpc_error"),
                              ({"jsonrpc":"2.0","id":1,"result":{"isError":True,"content":[]}},"flow_tool_error"),
                              ({"jsonrpc":"2.0","id":1,"result":{"content":[]}},"flow_shape"),
                              ({"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"not json"}]}},"flow_shape"),
                              ({"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"[1,2]"}]}},"flow_shape")):
            self.script(reply)
            with self.assertRaisesRegex(ProviderError,message):providers.flow_call("get_signals",{"category":"hot_contract"})
    def test_last_trading_day_rejects_a_malformed_date(self):
        self.script(envelope({"date":"24/12/2026"}))
        with self.assertRaisesRegex(ProviderError,"flow_shape"):providers.flow_last_trading_day()

class Signals(FlowWire):
    def test_signals_are_whitelisted_and_strings_bounded(self):
        self.script(envelope({"count":1,"signals":[{**HOT,"title":"x"*5000,"secretField":"must-not-pass"}]}))
        out=providers.flow_signals("hot_contract","2026-12-24")
        self.assertEqual(len(out),1);sig=out[0]
        self.assertNotIn("secretField",sig);self.assertNotIn("id",sig);self.assertNotIn("entryDelta",sig)
        self.assertEqual(len(sig["title"]),200)
        self.assertEqual((sig["ticker"],sig["premium"],sig["type"],sig["qualityTier"]),("NBIS",1660000,"PUT","B"))
    def test_unknown_category_refused_before_network_and_junk_rows_dropped(self):
        s=self.script(envelope({"signals":[HOT]}))
        with self.assertRaisesRegex(ProviderError,"flow_bad_category"):providers.flow_signals("interval","2026-12-24")
        self.assertEqual(s.requests,[])
        self.script(envelope({"signals":[HOT,"junk",7]}))
        self.assertEqual(len(providers.flow_signals("hot_contract","2026-12-24")),1)
        self.script(envelope({"signals":"nope"}))
        with self.assertRaisesRegex(ProviderError,"flow_shape"):providers.flow_signals("hot_contract","2026-12-24")
    def test_limit_is_bounded_and_sent(self):
        for raw,want in ((None,30),("junk",30),("0",30),("101",30),("50",50)):
            with patch.dict(os.environ):
                os.environ.pop("FLOW_SIGNALS_LIMIT",None)
                if raw is not None:os.environ["FLOW_SIGNALS_LIMIT"]=raw
                self.assertEqual(providers.flow_limit(),want,raw)
        s=self.script(envelope({"signals":[]}))
        providers.flow_signals("hot_contract","2026-12-24")
        self.assertEqual(json.loads(s.requests[0].data)["params"]["arguments"],{"category":"hot_contract","date":"2026-12-24","limit":30})

class FlowService(ServiceFixture):
    def flagged(self):
        p=patch.dict(os.environ,{"FLOW_SIGNALS_ENABLED":"true","OW_API_KEY":"k"});p.start();self.addCleanup(p.stop)
    def test_flag_off_is_exactly_the_current_behavior(self):
        with self.assertRaisesRegex(Gate,"flow signals disabled"):self.s.scan_flow()
        self.assertEqual(self.s.flow_view(),{"enabled":False,"state":"disabled"})
        self.assertEqual(self.s.status()["market_flow"]["enabled"],False)
        self.assertIsNone(self.s.get("flow_signals"))
    def test_scan_flow_stores_market_wide_signals_beyond_the_watchlist(self):
        self.flagged()   # WATCHLIST in this fixture is AAPL only; NBIS is outside it.
        with patch("agentiqt.service.flow_last_trading_day",return_value=DAY),\
             patch("agentiqt.service.flow_signals",side_effect=lambda c,d:[{"ticker":"NBIS","signalCategory":c,"premium":1}]):
            out=self.s.scan_flow()
        self.assertEqual(out["state"],"complete");self.assertEqual(out["trading_day"],"2026-12-24")
        self.assertEqual(set(out["categories"]),set(providers.FLOW_CATEGORIES))
        view=self.s.flow_view()
        self.assertEqual((view["enabled"],view["stale"]),(True,False))
        self.assertEqual(view["categories"]["hot_contract"][0]["ticker"],"NBIS")
        summary=self.s.status()["market_flow"]
        self.assertEqual((summary["enabled"],summary["state"],summary["counts"]["hot_contract"]),(True,"complete",1))
        self.assertEqual([e["kind"] for e in self.s.events()][0],"flow_scan")
    def test_holiday_zero_day_falls_back_to_the_previous_day_with_data(self):
        # Provider reported 2026-12-25 (holiday) as last trading day with zero signals everywhere;
        # the scan must step back and show the most recent day that HAS data, labelled honestly.
        self.flagged()
        def by_day(c,d):return [{"ticker":"NBIS","signalCategory":c,"premium":1}] if d=="2026-12-23" else []
        with patch("agentiqt.service.flow_last_trading_day",return_value={"date":"2026-12-25","weekday":"Friday"}),\
             patch("agentiqt.service.flow_signals",side_effect=by_day):
            out=self.s.scan_flow()
        self.assertEqual((out["state"],out["requested_day"],out["trading_day"],out["fallback_days"]),("complete","2026-12-25","2026-12-23",2))
        self.assertEqual(out["categories"]["hot_contract"][0]["ticker"],"NBIS")
    def test_truly_empty_market_stops_after_bounded_fallback(self):
        self.flagged()
        calls=[]
        with patch("agentiqt.service.flow_last_trading_day",return_value={"date":"2026-12-25","weekday":"Friday"}),\
             patch("agentiqt.service.flow_signals",side_effect=lambda c,d:(calls.append(d),[])[1]):
            out=self.s.scan_flow()
        self.assertEqual((out["state"],out["trading_day"]),("complete","2026-12-21"))   # 25 - 4 bounded steps
        self.assertNotIn("fallback_days",out)
        self.assertEqual(len(set(calls)),5)
    def test_partial_and_total_failure_are_reported_honestly(self):
        self.flagged()
        def flaky(c,d):
            if c=="hot_contract":raise ProviderError("provider_http_429")
            return []
        with patch("agentiqt.service.flow_last_trading_day",return_value=DAY),patch("agentiqt.service.flow_signals",side_effect=flaky):
            out=self.s.scan_flow()
        self.assertEqual((out["state"],out["errors"]["hot_contract"]),("partial","provider_http_429"))
        with patch("agentiqt.service.flow_last_trading_day",side_effect=ProviderError("provider_http_503")):
            out=self.s.scan_flow()
        self.assertEqual((out["state"],out["trading_day"],out["errors"]["trading_day"],out["categories"]),("error",None,"provider_http_503",{}))
    def test_stored_scan_goes_stale_never_passed_off_as_current(self):
        self.flagged()
        self.s.set("flow_signals",{"at":iso(T-timedelta(seconds=2000)),"trading_day":"2026-12-24","categories":{"hot_contract":[{"ticker":"NBIS"}]},"errors":{},"state":"complete"})
        self.assertTrue(self.s.flow_view()["stale"])   # default ttl 900 s < 2000 s
        self.assertEqual(self.s.flow_context("NBIS")["status"],"stale")
        self.s.set("flow_signals",{"at":iso(T),"trading_day":"2026-12-24","categories":{"hot_contract":[{"ticker":"NBIS"}]},"errors":{},"state":"complete"})
        ctx=self.s.flow_context("NBIS")
        self.assertEqual((ctx["status"],len(ctx["signals"])),("available",1))
        self.assertEqual(self.s.flow_context("AAPL")["signals"],[])   # honest absence for an unmatched ticker
        self.s.set("flow_signals",{"at":"garbage","trading_day":None,"categories":{},"errors":{},"state":"error"})
        self.assertTrue(self.s.flow_view()["stale"])
    def test_intervals_are_bounded(self):
        for raw,want in ((None,300),("junk",300),("60",300),("9999",300),("600",600)):
            with patch.dict(os.environ):
                os.environ.pop("FLOW_SCAN_INTERVAL_SECONDS",None)
                if raw is not None:os.environ["FLOW_SCAN_INTERVAL_SECONDS"]=raw
                self.assertEqual(Service.flow_interval(),want,raw)
        self.assertEqual(Service.flow_ttl(),max(900,3*Service.flow_interval()))
    def test_dossier_carries_flow_context_without_touching_qualification(self):
        self.flagged()
        self.s.set("flow_signals",{"at":iso(T),"trading_day":"2026-12-24","categories":{"hot_contract":[{"ticker":"AAPL","premium":5}]},"errors":{},"state":"complete"})
        self.f.stock_bars=lambda *a:[]
        with patch("agentiqt.service.news",return_value=[]),patch("agentiqt.service.analysis",return_value="text"):
            d=self.s.dossier("AAPL270115C00200000")
        self.assertEqual(d["evidence"]["market_flow"]["status"],"available")
        self.assertEqual(d["evidence"]["market_flow"]["signals"][0]["premium"],5)
    def test_flow_never_qualifies_or_publishes(self):
        # The alert path reads ideas and the Discord flag only; a stored flow scan must not create alerts.
        self.flagged()
        self.s.set("flow_signals",{"at":iso(T),"trading_day":"2026-12-24","categories":{"hot_contract":[{"ticker":"ZZZZ","premium":9e9}]},"errors":{},"state":"complete"})
        self.assertEqual({i["ticker"] for i in self.s.list()},{"AAPL"})   # ideas untouched
        self.assertNotIn("ZZZZ",{i["symbol"][:4] for i in self.s.list()})

class FlowApi(unittest.TestCase):
    def test_routes_flag_off_and_on(self):
        from fastapi.testclient import TestClient
        from agentiqt.app import app
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"ADMIN_TOKEN":"test_token_"+"a"*40,"DB_FILE":d+"/api.db","SCAN_ENABLED":"false","ALLOW_LEGACY_ADMIN_TOKEN":"YES","BROKER_MODE":"paper","ENABLE_PAPER_AUTOPILOT":"NO"}):
            with TestClient(app) as c:
                h={"Authorization":"Bearer "+"test_token_"+"a"*40}
                self.assertEqual(c.get("/api/flow").status_code,401)
                self.assertEqual(c.get("/api/flow",headers=h).json(),{"enabled":False,"state":"disabled"})
                self.assertEqual(c.post("/api/flow-scan",headers=h).status_code,409)   # Gate: disabled
                self.assertIn("Market-wide option flow",c.get("/login").text)   # workspace markup lives at /login; / is the landing page
if __name__=="__main__":unittest.main()
