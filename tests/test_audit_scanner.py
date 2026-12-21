"""REV004 audit, P0 scanner reliability, remaining items (A05/A06): time budget, rotating coverage,
immutable per-cycle configuration, requalification at publish, session-aware advisory freshness.
FIXTURES ONLY: temp DB, patched clocks, fake provider, fake Discord sender."""
import os, unittest
from datetime import timedelta
from unittest.mock import patch
import agentiqt.providers as providers
from agentiqt.providers import Alpaca, ProviderError
from agentiqt.ledger import scan_error_category, config_version
from agentiqt.service import Service, Gate
from agentiqt.core import iso
from test_service import ServiceFixture, T, S
from test_alert_ledger import LedgerFixture, Sends, KEY
from test_scan_cycles import CycleFixture, occ

CLEAN="AAPL,GOOG,META,IBM,ORCL"
class Budget(CycleFixture):
    WATCH=CLEAN
    def mono(self):
        self.ticks+=1;return self.ticks*20.0                         # every reading is 20 s later
    def test_cycle_stops_at_the_budget_and_names_what_it_did_not_reach(self):
        sends=Sends({"id":"1"})
        with patch.dict(os.environ,{"SCAN_BUDGET_SECONDS":"30","DISCORD_ENABLED":"true"}),patch("agentiqt.service.discord",sends):
            s=self.service();s.scan()
        c=s.scan_cycles()[0]
        self.assertEqual((c["state"],c["configured"],c["scanned"],c["failed"],c["skipped"]),("partial",5,1,0,4))
        self.assertEqual(c["coverage"]["budget_exceeded"],True);self.assertEqual(c["coverage"]["attempted"],1)
        stamp=s.get("scan_errors")[-1]
        self.assertEqual((stamp["error"],stamp["category"],stamp["skipped"]),("scan_budget_exceeded","budget_exceeded",["GOOG","META","IBM","ORCL"]))
        self.assertEqual(s.get("scan_state"),"partial")
        self.assertEqual(sends.messages,[])                           # partial coverage never publishes
        self.assertFalse(any(i["actionable"] for i in s.list()))
        self.assertIsNone(s.get("last_complete_scan"))
    def test_budget_zero_disables_and_default_is_300(self):
        with patch.dict(os.environ,{"SCAN_BUDGET_SECONDS":"0"}):
            s=self.service();s.scan();self.assertEqual(s.scan_cycles()[0]["scanned"],5)
        for raw,want in ((None,300),("junk",300),("5",300),("99999",300),("45",45),("0",0)):
            with patch.dict(os.environ):
                os.environ.pop("SCAN_BUDGET_SECONDS",None)
                if raw is not None:os.environ["SCAN_BUDGET_SECONDS"]=raw
                self.assertEqual(Service.scan_budget(),want,raw)

class Rotation(CycleFixture):
    WATCH=CLEAN
    def setUp(self):
        super().setUp();env=patch.dict(os.environ,{"SCAN_CHUNK_SIZE":"2"});env.start();self.addCleanup(env.stop)
    def chunk(self,s):
        s.scan();return s.scan_cycles()[0]
    def test_chunks_walk_the_universe_and_keep_earlier_ideas(self):
        s=self.service()
        seen=[self.chunk(s)["coverage"]["symbols"] for _ in range(3)]
        self.assertEqual(seen,[["AAPL","GOOG"],["META","IBM"],["ORCL","AAPL"]])
        self.assertEqual({i["ticker"] for i in s.list()},{"AAPL","GOOG","META","IBM","ORCL"})
        c=s.scan_cycles()[0]
        self.assertEqual((c["state"],c["configured"],c["scanned"],c["coverage"]["mode"],c["coverage"]["universe"]),("rotating_complete",2,2,"rotating",5))
        self.assertIsNone(s.get("last_complete_scan"))                 # a chunk is never reported as a complete scan
        self.assertTrue(s.get("last_full_rotation_at"))
        self.assertEqual(s.status()["coverage"]["mode"],"rotating")
    def test_rotation_not_finished_is_visible(self):
        s=self.service();self.chunk(s)
        self.assertIsNone(s.get("last_full_rotation_at"));self.assertEqual(s.status()["coverage"]["last_full_rotation_at"],None)
    def test_cursor_survives_restart_and_resets_when_the_universe_changes(self):
        s=self.service();self.chunk(s)
        s2=self.service();self.assertEqual(self.chunk(s2)["coverage"]["symbols"],["META","IBM"])
        s2.configure(["GOOG","META","IBM"])                           # stored cursor index is 4: must not carry over
        self.assertEqual(self.chunk(s2)["coverage"]["symbols"],["GOOG","META"])
        self.assertEqual({i["ticker"] for i in s2.list()},{"GOOG","META","IBM"})          # AAPL left the universe
    def test_chunk_at_least_universe_is_plain_full_coverage(self):
        with patch.dict(os.environ,{"SCAN_CHUNK_SIZE":"5"}):
            s=self.service();c=self.chunk(s)
        self.assertEqual((c["coverage"]["mode"],c["scanned"]),("full",5));self.assertTrue(s.get("last_complete_scan"))
    def test_failed_symbol_in_a_chunk_makes_it_partial(self):
        with patch.dict(os.environ,{"WATCHLIST":"AAPL,NVDA,GOOG"}):
            s=self.service();c=self.chunk(s)
        self.assertEqual((c["state"],c["failed"]),("partial",1))
class RotationBudget(Rotation):
    def mono(self):
        self.ticks+=1;return self.ticks*20.0
    def test_cursor_only_moves_past_what_was_attempted(self):
        with patch.dict(os.environ,{"SCAN_BUDGET_SECONDS":"30"}):
            s=self.service();first=self.chunk(s);self.ticks=0;second=self.chunk(s)
        self.assertEqual((first["coverage"]["symbols"],first["coverage"]["attempted"]),(["AAPL","GOOG"],1))
        self.assertEqual(second["coverage"]["symbols"],["GOOG","META"])

class CycleConfiguration(CycleFixture):
    WATCH="AAPL,GOOG"
    def test_ideas_carry_the_cycle_and_its_configuration_version(self):
        s=self.service();s.scan();c=s.scan_cycles()[0]
        version=config_version(("AAPL","GOOG"),s.limits)
        self.assertEqual(c["coverage"]["config_version"],version)
        for i in s.list():self.assertEqual((i["cycle_id"],i["config_version"]),(c["id"],version))
        self.assertNotEqual(version,config_version(("AAPL",),s.limits))
        self.assertNotEqual(version,config_version(("AAPL","GOOG"),{**s.limits,"oi":101}))
    def test_a_change_made_mid_cycle_does_not_reach_that_cycle(self):
        s=self.service()
        def meddle(ticker):
            s.limits["oi"]=10**9;s.watch=["AAPL","GOOG","META","IBM"]       # what a concurrent writer would do
        self.api.on_ticker=meddle;s.scan();c=s.scan_cycles()[0]
        self.assertEqual((c["configured"],c["scanned"],c["qualified"]),(2,2,2))
        self.assertEqual({i["ticker"] for i in s.list()},{"AAPL","GOOG"})

class PublishRecheck(LedgerFixture):
    """A06: the quote is re-read when the alert is sent, not trusted from the scan."""
    def flaky(self,publish_quote):
        scan_quote=self.fake.quote;calls=[]
        def quote(s):
            calls.append(s)
            if len(calls)<=2:return scan_quote(s)                     # the scan reads it twice: chain, then snapshot
            return publish_quote() if callable(publish_quote) else publish_quote
        self.fake.quote=quote;return scan_quote
    def expect_suppressed(self,reason):
        s,sends=self.scan({"id":"1"})
        self.assertEqual(sends.messages,[])
        self.assertEqual(s.get("last_publish")["suppressed"],{reason:1});self.assertEqual(s.get("last_publish")["sent"],0)
        self.assertEqual(s.alert_ledger(),[])                         # the day's key is NOT consumed by a suppression
        return s
    def test_stale_quote_at_publish_is_not_sent_and_a_later_fresh_one_is(self):
        fresh=self.flaky(lambda:{"latestQuote":{"bp":1.95,"ap":2,"t":(self.clock.t-timedelta(seconds=20)).isoformat()}})
        s=self.expect_suppressed("stale_quote_at_publish")
        self.fake.quote=fresh;sends=Sends({"id":"2"})
        with patch("agentiqt.service.discord",sends):s.scan()
        self.assertEqual(len(sends.messages),1)
        self.assertRegex(sends.messages[0],r"\| quote 2026-12-16T15:0\d:\d\d\+00:00 \|")
        self.assertEqual(self.row(s)["receipt_id"],"2")
    def test_spread_widened_at_publish(self):
        self.flaky(lambda:{"latestQuote":{"bp":1.0,"ap":2,"t":self.clock.t.isoformat()}});self.expect_suppressed("spread_at_publish")
    def test_quote_unavailable_at_publish(self):
        def boom():raise ProviderError("provider_http_429")
        self.flaky(boom);self.expect_suppressed("quote_unavailable_at_publish")
    def test_empty_quote_at_publish(self):
        self.flaky({});self.expect_suppressed("stale_quote_at_publish")
    def test_idea_older_than_its_window_is_refused(self):
        s,_=self.scan({"id":"1"});idea=s.list()[0]
        self.clock.t+=timedelta(seconds=121)
        self.assertEqual(s.publish_recheck(idea)[0],"idea_aged_out")
    def test_policy_and_dedupe_reason_are_recorded(self):
        s,first=self.scan({"id":"1"});self.assertEqual(s.get("last_publish")["sent"],1)
        again=Sends({"id":"2"})
        with patch("agentiqt.service.discord",again):s.scan()
        p=s.get("last_publish")
        self.assertEqual((p["policy"],p["candidates"],p["sent"],p["suppressed"]),("top_2_new_eligible_per_scan_once_per_contract_per_day",1,0,{"already_alerted_today":1}))
        self.assertEqual(p["cycle"],s.scan_cycles()[0]["id"]);self.assertEqual(again.messages,[])
        self.assertEqual(s.status()["last_publish"],p)

def daily(last_day,n=21,jump=True):
    closes=[100]*(n-1)+[105 if jump else 100]
    return [{"t":iso(last_day-timedelta(days=n-1-i)),"o":c,"c":c} for i,c in enumerate(closes)]
class AdvisorySessions(ServiceFixture):
    """The newest completed bar must be the exchange's last completed session, not 'within 4 calendar days'."""
    def setUp(self):
        super().setUp()
        for p in (patch("agentiqt.institutional.now",return_value=T),patch.dict(os.environ,{"ADVISORY_SMA_PERIOD":"20"})):p.start();self.addCleanup(p.stop)
    def sessions(self,*dates):self.f.calendar=lambda a,b:[{"date":d} for d in dates]+[{"date":"2026-12-16"}]
    def test_last_completed_session_bar_is_accepted(self):
        self.f.stock_bars=lambda *a:daily(T-timedelta(days=1));self.sessions("2026-12-14","2026-12-15")
        r=self.s.scan_advisory();self.assertEqual((r["state"],len(r["events"])),("complete",1))
    def test_missing_yesterday_is_stale_even_though_it_is_inside_four_days(self):
        self.f.stock_bars=lambda *a:daily(T-timedelta(days=2));self.sessions("2026-12-14","2026-12-15")
        r=self.s.scan_advisory()
        self.assertEqual((r["state"],r["errors"]),("partial",[{"symbol":"AAPL","reason":"invalid_or_incomplete_bars"}]))
        del self.f.calendar                                           # same bars under the old day-gap rule: accepted
        self.assertEqual(self.s.scan_advisory()["state"],"complete")
    def test_long_closure_is_not_stale_when_the_calendar_says_no_session_since(self):
        self.f.stock_bars=lambda *a:daily(T-timedelta(days=6));self.sessions("2026-12-09","2026-12-10")
        self.assertEqual(self.s.scan_advisory()["state"],"complete")
        del self.f.calendar
        self.assertEqual(self.s.scan_advisory()["state"],"partial")    # old rule called the same bars stale
    def test_calendar_unavailable_fails_closed(self):
        self.f.stock_bars=lambda *a:daily(T-timedelta(days=1))
        for broken in (lambda a,b:[],lambda a,b:[{"date":"2026-12-16"}],lambda a,b:{"x":1}):
            self.f.calendar=broken
            with self.assertRaisesRegex(Gate,"calendar unavailable"):self.s.scan_advisory()
        def down(a,b):raise ProviderError("provider_http_503")
        self.f.calendar=down
        with self.assertRaisesRegex(Gate,"calendar unavailable"):self.s.scan_advisory()
        self.assertEqual(self.s.advisories()["status"]["errors"][0]["reason"],"exchange_calendar_unavailable")
        self.assertEqual(self.s.advisories()["events"],[])
    def test_one_failing_symbol_suppresses_every_signal_and_says_so(self):
        self.s.configure(["AAPL","MSFT"])
        self.f.stock_bars=lambda sym,*a:daily(T-timedelta(days=1)) if sym=="AAPL" else []
        r=self.s.scan_advisory();status=self.s.advisories()["status"]
        self.assertEqual((r["state"],r["events"],r["suppressed_signals"]),("partial",[],1))
        self.assertEqual((status["suppressed_signals"],status["policy"]),(1,"any_symbol_error_suppresses_all_signals"))
        self.assertEqual(self.s.advisories()["events"],[])

class Coverage(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{"ALPACA_DATA_KEY":"k","ALPACA_DATA_SECRET":"s","ALPACA_BROKER_KEY":"k","ALPACA_BROKER_SECRET":"s","BROKER_MODE":"paper","STOCK_FEED":"sip"});env.start();self.addCleanup(env.stop)
    def test_page_cap_is_its_own_category(self):
        for name in ("chain_pagination_cap","bars_pagination_cap"):self.assertEqual(scan_error_category(ProviderError(name)),"pagination_cap")
        self.assertEqual(scan_error_category(ProviderError("provider_transport_or_json_error")),"transport_or_malformed_body")
    def test_chain_and_bars_never_return_a_truncated_result(self):
        calls=[]
        def endless(base,path,params=None,*a,**kw):
            calls.append(dict(params));return {"snapshots":{"X%d"%len(calls):{}},"bars":{"X":[{}]},"next_page_token":"more"}
        with patch.object(providers,"request",side_effect=endless):
            with self.assertRaisesRegex(ProviderError,"chain_pagination_cap"):Alpaca().chain("AAPL",200,"2026-12-23","2027-01-15")
            with self.assertRaisesRegex(ProviderError,"bars_pagination_cap"):Alpaca().bars(["X"],"a","b")
        self.assertTrue(all(c.get("feed","opra")=="opra" for c in calls))
    def test_calendar_is_a_broker_read(self):
        with patch.object(providers,"request",return_value=[{"date":"2026-12-15"}]) as r:
            self.assertEqual(Alpaca().calendar("2026-12-02","2026-12-16"),[{"date":"2026-12-15"}])
        self.assertEqual(r.call_args.args[1:3],("/v2/calendar",{"start":"2026-12-02","end":"2026-12-16"}))
        self.assertIsNone(r.call_args.args[4]);self.assertIsNone(r.call_args.args[5])   # no body, no write method
