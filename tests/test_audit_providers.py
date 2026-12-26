"""REV004 audit P1 providers/integrations (A11-A13): redacted state, read-only retries, explicit feeds,
news staleness, AI schema failures and cost cap, IBKR read-only snapshot validation. No network."""
import io, json, os, unittest, urllib.error
from datetime import timedelta
from unittest.mock import patch
import agentiqt.providers as providers
from agentiqt.providers import Alpaca, ProviderError
from agentiqt.operations import ibkr_snapshot
from agentiqt.service import Service, Gate
from test_service import ServiceFixture, T, S

class Reply:
    def __init__(self,body):self.body=body if isinstance(body,bytes) else json.dumps(body).encode()
    def read(self,*a):return self.body
    def __enter__(self):return self
    def __exit__(self,*a):return False
def http(code,retry_after=None):
    return urllib.error.HTTPError("https://x.test",code,"x",{"Retry-After":retry_after} if retry_after is not None else {},io.BytesIO(b"secret upstream body"))
class Script:
    """Answers OPENER.open from a list; records every request."""
    def __init__(self,*answers):self.answers=list(answers);self.requests=[]
    def open(self,req,timeout=None):
        self.requests.append(req);a=self.answers.pop(0)
        if isinstance(a,Exception):raise a
        return Reply(a)
class Wire(unittest.TestCase):
    def setUp(self):
        self.sleeps=[]
        for p in (patch.object(providers,"SLEEP",self.sleeps.append),patch.dict(os.environ,{"ALPACA_DATA_KEY":"k","ALPACA_DATA_SECRET":"s","ALPACA_BROKER_KEY":"k","ALPACA_BROKER_SECRET":"s","BROKER_MODE":"paper","STOCK_FEED":"sip","OBSERVATION_ONLY":"false"}),
                  patch.dict(providers.HEALTH,clear=True)):p.start();self.addCleanup(p.stop)
        os.environ.pop("PROVIDER_READ_RETRIES",None)
    def script(self,*answers):
        s=Script(*answers);p=patch.object(providers.OPENER,"open",s.open);p.start();self.addCleanup(p.stop);return s

class ReadRetries(Wire):
    def test_a_read_is_retried_once_after_429_5xx_or_timeout(self):
        for first in (http(429),http(503),http(502),TimeoutError("slow")):
            s=self.script(first,{"ok":1});self.sleeps.clear()
            self.assertEqual(providers.request("https://x.test","/r",{"a":1}),{"ok":1})
            self.assertEqual((len(s.requests),self.sleeps),(2,[0.5]))
    def test_retries_are_bounded_and_the_error_survives(self):
        s=self.script(http(503),http(503),{"ok":1})
        with self.assertRaises(ProviderError) as e:providers.request("https://x.test","/r")
        self.assertEqual((e.exception.http_status,len(s.requests)),(503,2))
        with patch.dict(os.environ,{"PROVIDER_READ_RETRIES":"0"}):
            s=self.script(http(503),{"ok":1})
            with self.assertRaises(ProviderError):providers.request("https://x.test","/r")
            self.assertEqual(len(s.requests),1)
        with patch.dict(os.environ,{"PROVIDER_READ_RETRIES":"3"}):
            s=self.script(http(503),http(503),http(503),{"ok":1});self.sleeps.clear()
            self.assertEqual(providers.request("https://x.test","/r"),{"ok":1});self.assertEqual(self.sleeps,[0.5,1.0,2.0])
        for junk in ("9","-1","x"):
            with patch.dict(os.environ,{"PROVIDER_READ_RETRIES":junk}):self.assertEqual(providers.read_retries(),1)
    def test_client_errors_are_not_retried(self):
        for code in (400,401,403,404,406,422):
            s=self.script(http(code),{"ok":1})
            with self.assertRaises(ProviderError):providers.request("https://x.test","/r")
            self.assertEqual(len(s.requests),1,code)
    def test_retry_after_is_honoured_when_short_and_not_slept_through_when_long(self):
        s=self.script(http(429,"1"),{"ok":1});self.assertEqual(providers.request("https://x.test","/r"),{"ok":1});self.assertEqual(self.sleeps,[1.0])
        s=self.script(http(429,"120"),{"ok":1})
        with self.assertRaises(ProviderError):providers.request("https://x.test","/r")
        self.assertEqual((len(s.requests),self.sleeps),(1,[1.0]))
    def test_a_write_is_never_retried(self):
        for kw in ({"body":{"x":1},"method":"POST"},{"method":"DELETE"},{"body":{"x":1}},{"method":"POST"}):
            for failure in (http(503),http(429),TimeoutError("slow")):
                s=self.script(failure,{"id":"second attempt"})
                with self.assertRaises(ProviderError):providers.request("https://x.test","/w",**kw)
                self.assertEqual(len(s.requests),1,kw)
        self.assertEqual(self.sleeps,[])
    def test_order_submit_and_cancel_make_exactly_one_attempt(self):
        s=self.script(http(503),{"id":"dup"})
        with self.assertRaises(ProviderError):Alpaca().submit({"symbol":S})
        self.assertEqual(len(s.requests),1)
        s=self.script(TimeoutError("slow"),{})
        with self.assertRaises(ProviderError):Alpaca().cancel("oid")
        self.assertEqual(len(s.requests),1)
    def test_error_never_carries_the_upstream_body(self):
        self.script(http(403))
        with self.assertRaises(ProviderError) as e:providers.request("https://x.test","/r")
        self.assertEqual(str(e.exception),"provider_http_403");self.assertNotIn("secret",repr(e.exception.__dict__))

class Feeds(Wire):
    def test_feed_is_explicit_on_every_stock_call_and_never_downgraded(self):
        s=self.script(http(403),{"quotes":{"AAPL":{"bp":1,"ap":2}}})
        with self.assertRaises(ProviderError):Alpaca().stock_quote("AAPL")      # entitlement refused: no second try on another feed
        self.assertEqual(len(s.requests),1);self.assertIn("feed=sip",s.requests[0].full_url)
        s=self.script({"bars":{"AAPL":[]}});Alpaca().stock_bars("AAPL","a","b");self.assertIn("feed=sip",s.requests[0].full_url)
        s=self.script({"snapshots":{S:{}}});Alpaca().quote(S);self.assertIn("feed=opra",s.requests[0].full_url)
    def test_only_sip_or_explicit_iex_is_accepted(self):
        for bad in ("","delayed_sip","indicative","SIP"):
            with patch.dict(os.environ,{"STOCK_FEED":bad}),self.assertRaises(ValueError):Alpaca()
        with patch.dict(os.environ,{"STOCK_FEED":"iex"}):self.assertEqual(Alpaca().stock_feed,"iex")
    def test_incomplete_stock_bars_are_refused(self):
        self.script({"bars":{"AAPL":[{}]},"next_page_token":"more"})
        with self.assertRaisesRegex(ProviderError,"stock_bars_incomplete"):Alpaca().stock_bars("AAPL","a","b")

EMPTY={k:"" for keys in providers.REQUIRED.values() for k in keys}
class States(Wire):
    def setUp(self):
        super().setUp();p=patch.dict(os.environ,{**EMPTY,"DISCORD_WEBHOOK_URL":"","DISCORD_WEBHOOK_URL_FLOW":"","DISCORD_WEBHOOK_URL_ADVISORY":""});p.start();self.addCleanup(p.stop)
    def test_missing_partial_configured(self):
        st=providers.provider_states()
        self.assertEqual({v["state"] for v in st.values()},{"missing"})
        self.assertEqual(set(st),{"data","broker","news","ai","flow_data","android","alerthubpro","orderiqt","ibkr","discord","discord_flow","discord_advisory"})
        with patch.dict(os.environ,{"ALPACA_DATA_KEY":"k","OPENAI_API_KEY":"sk-fixture","ALPACA_BROKER_KEY":"k","ALPACA_BROKER_SECRET":"s","FMP_API_KEY":"f"}):
            st=providers.provider_states()
        self.assertEqual((st["data"]["state"],st["data"]["missing"]),("partial",["ALPACA_DATA_SECRET"]))
        self.assertEqual((st["ai"]["state"],st["ai"]["missing"]),("partial",["OPENAI_MODEL"]))          # a key without a model is not "configured"
        self.assertEqual((st["broker"]["state"],st["broker"]["missing"]),("partial",["EXPECTED_BROKER_ACCOUNT_ID"]))
        self.assertEqual(st["news"]["state"],"configured")
    def test_available_then_degraded_with_a_fixed_error_word(self):
        with patch.dict(os.environ,{"ALPACA_DATA_KEY":"k","ALPACA_DATA_SECRET":"s"}):
            self.script({"quotes":{"AAPL":{"bp":1,"ap":2}}});Alpaca().stock_quote("AAPL")
            st=providers.provider_states()["data"]
            self.assertEqual(st["state"],"available");self.assertTrue(st["last_success"]);self.assertIsNone(st["last_error_class"])
            self.script(http(429,"60"))
            with self.assertRaises(ProviderError):Alpaca().stock_quote("AAPL")
            st2=providers.provider_states()["data"]
            self.assertEqual((st2["state"],st2["last_error_class"],st2["last_success"]),("degraded","rate_limited",st["last_success"]))
            self.script({"quotes":{"AAPL":{"bp":1,"ap":2}}});Alpaca().stock_quote("AAPL")
            self.assertEqual(providers.provider_states()["data"]["state"],"available")
    def test_state_never_contains_a_secret(self):
        secrets={"ALPACA_DATA_KEY":"AKFIXTUREKEY000001","ALPACA_DATA_SECRET":"fixture-secret-value-000001","OPENAI_API_KEY":"sk-fixture-000001","OPENAI_MODEL":"fixture-model",
                 "DISCORD_WEBHOOK_URL":"https://discord.com/api/webhooks/424242/FIXTURE-TOKEN-000001","ORDERIQT_RELAY_URL":"https://relay.example.test/h","ORDERIQT_RELAY_SECRET":"r"*40}
        with patch.dict(os.environ,secrets):text=json.dumps(providers.provider_states())
        for value in secrets.values():self.assertNotIn(value,text)
        for fragment in ("424242","relay.example.test","FIXTURE"):self.assertNotIn(fragment,text)
class StatusPage(ServiceFixture):
    def test_status_keeps_the_old_flags_and_adds_states_feeds_and_usage(self):
        st=self.s.status()
        self.assertEqual(set(st["configured"]),{"data","broker","news","ai","discord"})
        self.assertIn(st["providers"]["broker"]["state"],{"missing","partial","configured","available","degraded"})
        self.assertEqual(set(st["providers"]["data"]),{"config","state","missing","last_success","last_error_at","last_error_class"})
        self.assertEqual(st["ai_usage"]["limit"],200);self.assertEqual(st["feeds"]["options"],"opra")

def story(hours_old,**extra):return {"title":"t","publishedDate":(T-timedelta(hours=hours_old)).strftime("%Y-%m-%d %H:%M:%S"),"publisher":"p","url":"https://news.example.test/a",**extra}
class News(Wire):
    def test_malformed_feed_is_unavailable_not_invented(self):
        with patch.dict(os.environ,{"FMP_API_KEY":"f"}):
            for bad in ({"Error Message":"limit"},"text",{"news":[]}):
                self.script(bad)
                with self.assertRaisesRegex(ProviderError,"news_shape"):providers.news("AAPL")
            self.script([story(1),"junk",None,{"title":"x"*5000}]);items=providers.news("AAPL")
            self.assertEqual(len(items),2);self.assertEqual(len(items[1]["title"]),600)
        with patch.dict(os.environ,{"FMP_API_KEY":""}),self.assertRaisesRegex(ProviderError,"fmp_not_configured"):providers.news("AAPL")
class NewsLabels(ServiceFixture):
    def state(self,items):
        with patch.dict(os.environ):
            os.environ.pop("NEWS_STALE_HOURS",None);return Service.news_state(items),items
    def test_fresh_stale_empty_and_unreadable(self):
        self.assertEqual(self.state([])[0],"empty")
        state,items=self.state([story(2),story(100)])
        self.assertEqual((state,[i["stale"] for i in items],items[0]["age_hours"],items[0]["timezone_assumed"]),("available",[False,True],2.0,"UTC"))
        self.assertEqual(self.state([story(73),story(500)])[0],"stale")
        state,items=self.state([{"title":"t","publishedDate":"yesterday"},{"title":"t"},story(-5)])
        self.assertEqual((state,[i["stale"] for i in items],items[0]["age_hours"]),("stale",[True,True,True],None))
        self.assertFalse(self.state([story(72)])[1][0]["stale"]);self.assertTrue(self.state([story(72.1)])[1][0]["stale"])
    def test_dossier_carries_the_label(self):
        self.f.stock_bars=lambda *a:[]
        for items,want in (([story(1)],"available"),([story(200)],"stale"),([],"empty")):
            with patch("agentiqt.service.news",return_value=items),patch("agentiqt.service.analysis",return_value="text"):
                self.assertEqual(self.s.dossier(S)["evidence"]["news_status"],want)
        with patch("agentiqt.service.news",side_effect=ProviderError("news_shape")),patch("agentiqt.service.analysis",return_value="text"):
            d=self.s.dossier(S);self.assertEqual((d["evidence"]["news_status"],d["evidence"]["news"]),("unavailable",[]))

GOOD={"status":"completed","output":[{"type":"reasoning"},{"type":"message","content":[{"type":"output_text","text":"Observed: x."}]}]}
class Ai(Wire):
    def setUp(self):
        super().setUp();p=patch.dict(os.environ,{"OPENAI_API_KEY":"sk-fixture","OPENAI_MODEL":"fixture-model"});p.start();self.addCleanup(p.stop)
    def test_valid_answer_and_bounded_request(self):
        s=self.script(GOOD);self.assertEqual(providers.analysis("GUARD",{"a":1}),"Observed: x.")
        body=json.loads(s.requests[0].data)
        self.assertEqual((body["model"],body["max_output_tokens"],body["store"]),("fixture-model",400,False))
        self.assertNotIn("tools",body);self.assertIn("cannot authorize orders",body["instructions"])
    def test_missing_key_or_model_makes_no_call(self):
        for change in ({"OPENAI_MODEL":""},{"OPENAI_API_KEY":""}):
            s=self.script(GOOD)
            with patch.dict(os.environ,change),self.assertRaisesRegex(ProviderError,"ai_not_configured"):providers.analysis("GUARD",{})
            self.assertEqual(s.requests,[])
    def test_oversized_evidence_is_refused_before_the_paid_call(self):
        s=self.script(GOOD)
        with self.assertRaisesRegex(ProviderError,"ai_input_too_large"):providers.analysis("GUARD",{"blob":"x"*providers.AI_INPUT_LIMIT})
        self.assertEqual(s.requests,[])
    def test_every_broken_response_is_an_explicit_failure(self):
        incomplete=[{"status":"incomplete","output":GOOD["output"]},{"status":"completed","output":[]},{"status":"completed"},{},
                    {"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"   "}]}]},
                    {"status":"completed","output":[{"type":"message","content":[{"type":"refusal","refusal":"no"}]}]},
                    {"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":123}]}]}]
        invalid=[["x"],{"status":"completed","output":["x"]},{"status":"completed","output":[{"type":"message","content":["x"]}]},{"status":"completed","output":{"a":1}},{"status":"completed","output":[{"type":"message","content":7}]}]
        for body in incomplete:
            self.script(body)
            with self.assertRaisesRegex(ProviderError,"ai_response_incomplete",msg=body):providers.analysis("GUARD",{})
        for body in invalid:
            self.script(body)
            with self.assertRaisesRegex(ProviderError,"ai_response_(invalid|incomplete)",msg=body):providers.analysis("GUARD",{})
        self.script(http(500))
        with self.assertRaisesRegex(ProviderError,"provider_http_500"):providers.analysis("GUARD",{})
class AiBudget(ServiceFixture):
    def setUp(self):
        super().setUp();self.calls=[];self.f.stock_bars=lambda *a:[]
        def fake(role,evidence):self.calls.append(role);return "text"
        for p in (patch("agentiqt.service.analysis",side_effect=fake),patch("agentiqt.service.news",return_value=[]),patch.dict(os.environ,{"AI_DAILY_CALL_LIMIT":"9"})):p.start();self.addCleanup(p.stop)
    def test_daily_cap_stops_paid_calls_and_is_durable(self):
        self.s.dossier(S);self.s.dossier(S);self.assertEqual((len(self.calls),self.s.ai_usage()["calls"]),(8,8))
        d=self.s.dossier(S)                                           # 4 more would exceed 9: no model call at all
        self.assertEqual({a["state"] for a in d["agents"].values()},{"unavailable"})
        self.assertEqual({a["text"] for a in d["agents"].values()},{"ai_daily_call_limit_reached"})
        self.assertEqual(len(self.calls),8)
        self.assertEqual(self.s.ask(S,"why?")["text"],"text")           # 1 call still fits
        with self.assertRaisesRegex(Gate,"AI daily call limit"):self.s.ask(S,"again?")
        self.assertEqual(len(self.calls),9)
        s2=Service(self.f,self.s.db)
        with self.assertRaisesRegex(Gate,"AI daily call limit"):s2.ask(S,"after restart?")
        self.assertEqual(self.s.status()["ai_usage"],{"day":"2026-12-16","calls":9,"limit":9})
    def test_new_day_resets_and_zero_disables(self):
        for _ in range(2):self.s.dossier(S)
        with patch("agentiqt.service.now",return_value=T+timedelta(days=1)):
            self.assertEqual(self.s.ai_usage()["calls"],0)
        with patch.dict(os.environ,{"AI_DAILY_CALL_LIMIT":"0"}):
            with self.assertRaisesRegex(Gate,"AI daily call limit"):self.s.ask(S,"q")
        for junk,want in (("x",200),("-1",200),("999999",200),("50",50)):
            with patch.dict(os.environ,{"AI_DAILY_CALL_LIMIT":junk}):self.assertEqual(Service.ai_limit(),want)

SNAP={"schema":"agentiqt.ibkr.readonly.v1","as_of":None,"equity":"1000.5","cash":"10","currency":"USD","positions":[{"symbol":"AAPL","quantity":"3","market_value":"600","account":"U1234567","order":{"x":1}}]}
class Ibkr(Wire):
    """A11: only a fresh, valid, read-only relay snapshot is accepted."""
    def setUp(self):
        super().setUp()
        for p in (patch.dict(os.environ,{"IBKR_READONLY_RELAY_URL":"https://ibkr-relay.example.test/snapshot","IBKR_READONLY_RELAY_SECRET":"i"*40}),patch("agentiqt.operations.now",return_value=T)):p.start();self.addCleanup(p.stop)
    def snap(self,age=0,**change):return {**SNAP,"as_of":(T-timedelta(seconds=age)).isoformat(),**change}
    def test_valid_snapshot_is_sanitised_and_read_only(self):
        s=self.script(self.snap(30));r=ibkr_snapshot()
        self.assertEqual((r["equity"],r["cash"],r["currency"],r["execution_authority"]),(1000.5,10.0,"USD",False))
        self.assertEqual(r["positions"],[{"symbol":"AAPL","quantity":3.0,"market_value":600.0}])      # account id and any order field dropped
        req=s.requests[0];self.assertEqual((req.get_method(),req.data),("GET",None))
        self.assertEqual(providers.provider_states()["ibkr"]["state"],"available")
    def test_stale_future_and_malformed_are_refused(self):
        bad=[self.snap(61),self.snap(-3),self.snap(as_of="yesterday"),self.snap(as_of=None),self.snap(currency="EUR"),self.snap(equity="n/a"),self.snap(equity=float("inf")) if False else self.snap(cash=None),
             self.snap(positions="none"),self.snap(positions=[{"symbol":"AAPL"}]),self.snap(positions=[{"symbol":7,"quantity":1}]),self.snap(positions=["AAPL"]),self.snap(positions=[{"symbol":"A","quantity":1}]*1001)]
        for body in bad:
            self.script(body)
            with self.assertRaisesRegex(ProviderError,"ibkr_relay_snapshot_invalid",msg=str(body)[:80]):ibkr_snapshot()
        for body in (self.snap(schema="agentiqt.ibkr.v2"),["x"],{}):
            self.script(body)
            with self.assertRaisesRegex(ProviderError,"ibkr_relay_schema_invalid"):ibkr_snapshot()
        self.assertEqual(providers.provider_states()["ibkr"]["state"],"degraded")
    def test_boundaries(self):
        for age in (60,-2,0):
            self.script(self.snap(age));self.assertEqual(ibkr_snapshot()["currency"],"USD")
    def test_unsafe_relay_configuration_makes_no_call(self):
        for change in ({"IBKR_READONLY_RELAY_URL":"http://ibkr-relay.example.test/s"},{"IBKR_READONLY_RELAY_URL":"https://user:pw@ibkr-relay.example.test/s"},
                       {"IBKR_READONLY_RELAY_URL":"https://ibkr-relay.example.test/s?token=x"},{"IBKR_READONLY_RELAY_SECRET":"short"}):
            s=self.script(self.snap())
            with patch.dict(os.environ,change),self.assertRaisesRegex(ProviderError,"not_configured"):ibkr_snapshot()
            self.assertEqual(s.requests,[])
