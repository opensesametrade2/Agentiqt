"""MARKET_24H: options session 07:30 ET -> 15:00 ET entry cutoff; stock session 23x5.

Clock documents are TEST DATA in the Alpaca /v2/clock shape (is_open, timestamp, next_open,
next_close). The live clock still reports is_open only 09:30-16:00 ET (read 29 Dec 2026), so
pre-market / overnight are attested by next_open.
"""
import os,unittest
from datetime import datetime
from unittest.mock import patch
from agentiqt.core import ET,UTC,iso,rth,options_session,stock_session
from agentiqt.service import Service
from agentiqt.institutional import Institutional

def et(y,m,d,h,mi=0): return datetime(y,m,d,h,mi,tzinfo=ET).astimezone(UTC)
def clock(t,is_open,next_open,next_close=None):
    return {"is_open":is_open,"timestamp":iso(t),"next_open":iso(next_open),"next_close":iso(next_close or next_open)}
WED_OPEN=et(2026,12,9,9,30); THU_OPEN=et(2026,12,10,9,30); MON_OPEN=et(2026,12,14,9,30)

class Sessions(unittest.TestCase):
    def setUp(self):
        p=patch.dict(os.environ,{"AGENTIQT_MARKET_24H":"1"});p.start();self.addCleanup(p.stop)
    def test_options_session_edges(self):
        for h,mi,is_open,nxt,want in ((7,29,False,WED_OPEN,False),(7,30,False,WED_OPEN,True),(9,29,False,WED_OPEN,True),
                                      (9,30,True,THU_OPEN,True),(14,59,True,THU_OPEN,True),(15,0,True,THU_OPEN,False),(16,30,False,THU_OPEN,False)):
            t=et(2026,12,9,h,mi);self.assertEqual(options_session(clock(t,is_open,nxt),t),want,(h,mi))
    def test_options_session_closed_on_holiday_and_weekend(self):
        t=et(2026,12,25,8,0);self.assertFalse(options_session(clock(t,False,et(2026,12,28,9,30)),t))   # Christmas, Friday
        t=et(2026,12,26,8,0);self.assertFalse(options_session(clock(t,False,et(2026,12,28,9,30)),t))   # Saturday
    def test_options_session_dst_date(self):
        t=et(2026,7,8,7,30);self.assertTrue(options_session(clock(t,False,et(2026,7,8,9,30)),t))
        self.assertEqual(t.hour,11)   # 07:30 EDT = 11:30 UTC: computed in ET, not a UTC constant
    def test_stale_or_broken_clock_is_closed(self):
        t=et(2026,12,9,8,0);c=clock(et(2026,12,9,7,58),False,WED_OPEN)
        self.assertFalse(options_session(c,t));self.assertFalse(stock_session(c,t))
        self.assertFalse(options_session({"is_open":False,"timestamp":iso(t)},t))
    def test_stock_session_23x5(self):
        sun=et(2026,12,13,20,59);self.assertFalse(stock_session(clock(sun,False,MON_OPEN),sun))
        sun=et(2026,12,13,21,0);self.assertTrue(stock_session(clock(sun,False,MON_OPEN),sun))           # week opens Sunday 21:00 ET
        t=et(2026,12,9,3,0);self.assertTrue(stock_session(clock(t,False,WED_OPEN),t))                    # overnight
        t=et(2026,12,9,12,0);self.assertTrue(stock_session(clock(t,True,THU_OPEN),t))                    # regular
        t=et(2026,12,9,19,59);self.assertTrue(stock_session(clock(t,False,THU_OPEN),t,"2026-12-09"))     # post-market
        t=et(2026,12,9,20,0);self.assertFalse(stock_session(clock(t,False,THU_OPEN),t,"2026-12-09"))     # 20:00-21:00 ET break
        t=et(2026,12,9,20,59);self.assertFalse(stock_session(clock(t,False,THU_OPEN),t,"2026-12-09"))
        t=et(2026,12,9,21,0);self.assertTrue(stock_session(clock(t,False,THU_OPEN),t,"2026-12-09"))      # Thursday's overnight
        fri=et(2026,12,11,19,59);self.assertTrue(stock_session(clock(fri,False,MON_OPEN),fri,"2026-12-11"))
        fri=et(2026,12,11,20,0);self.assertFalse(stock_session(clock(fri,False,MON_OPEN),fri,"2026-12-11"))  # week closes Friday 20:00 ET
        sat=et(2026,12,12,12,0);self.assertFalse(stock_session(clock(sat,False,MON_OPEN),sat,"2026-12-11"))
    def test_stock_session_holiday(self):
        nxt=et(2026,12,28,9,30)
        t=et(2026,12,24,22,0);self.assertFalse(stock_session(clock(t,False,nxt),t,"2026-12-24"))        # no overnight into Christmas
        t=et(2026,12,25,12,0);self.assertFalse(stock_session(clock(t,False,nxt),t,"2026-12-24"))
        t=et(2026,12,27,21,0);self.assertTrue(stock_session(clock(t,False,nxt),t,"2026-12-24"))
    def test_post_market_needs_calendar_attestation(self):
        t=et(2026,12,9,17,0);self.assertFalse(stock_session(clock(t,False,THU_OPEN),t))
    def test_kill_switch_is_rth_exactly(self):
        with patch.dict(os.environ,{"AGENTIQT_MARKET_24H":"0"}):
            for h,mi,is_open in ((7,30,False),(9,29,False),(9,30,True),(14,59,True),(15,0,True),(22,0,False)):
                t=et(2026,12,9,h,mi);c=clock(t,is_open,THU_OPEN if is_open else WED_OPEN)
                self.assertEqual(options_session(c,t),rth(c,t));self.assertEqual(stock_session(c,t,"2026-12-09"),rth(c,t))
            t=et(2026,12,9,8,0);self.assertFalse(options_session(clock(t,False,WED_OPEN),t))
    def test_flag_is_on_only_for_literal_1(self):
        t=et(2026,12,9,8,0);c=clock(t,False,WED_OPEN)
        for v in ("","0","true","on","yes"):
            with patch.dict(os.environ,{"AGENTIQT_MARKET_24H":v}):self.assertFalse(options_session(c,t),v)
        with patch.dict(os.environ):
            os.environ.pop("AGENTIQT_MARKET_24H",None);self.assertFalse(options_session(c,t));self.assertFalse(stock_session(c,t))
    def test_order_entry_gate_is_still_rth(self):
        """Broker order entry must not widen with the scan window."""
        import inspect
        src=inspect.getsource(Service)
        self.assertIn('if side=="buy" and not rth(clock,t0):raise Gate("entry window closed")',src)
        self.assertIn('if side=="sell" and (clock.get("is_open") is not True',src)
        t=et(2026,12,9,8,0);self.assertFalse(rth(clock(t,False,WED_OPEN),t))
    def test_flow_window_follows_the_options_session(self):
        t=et(2026,12,9,8,0);self.assertTrue(Service.flow_window(clock(t,False,WED_OPEN,et(2026,12,9,16,0)),t))
        t=et(2026,12,9,6,0);self.assertFalse(Service.flow_window(clock(t,False,WED_OPEN,et(2026,12,9,16,0)),t))

class Advisory(unittest.TestCase):
    class Api:
        def __init__(self,c,days):self.c=c;self.days=days;self.calls=0
        def clock(self):return self.c
        def calendar(self,a,b):self.calls+=1;return [{"date":d} for d in self.days if a<=d<=b]
    def window(self,t,c,days,flag="1"):
        obj=Institutional.__new__(Institutional);obj.api=self.Api(c,days)
        with patch.dict(os.environ,{"AGENTIQT_MARKET_24H":flag}),patch("agentiqt.institutional.now",lambda:t):
            return obj.advisory_window(),obj.api.calls
    def test_advisory_window_is_the_stock_session(self):
        t=et(2026,12,9,22,0);self.assertEqual(self.window(t,clock(t,False,THU_OPEN),["2026-12-09"]),(True,0))
        t=et(2026,12,9,17,0);self.assertEqual(self.window(t,clock(t,False,THU_OPEN),["2026-12-09"]),(True,1))
        t=et(2026,12,25,17,0);self.assertEqual(self.window(t,clock(t,False,et(2026,12,28,9,30)),["2026-12-24","2026-12-28"]),(False,1))
        t=et(2026,12,9,20,30);self.assertEqual(self.window(t,clock(t,False,THU_OPEN),["2026-12-09"])[0],False)
    def test_advisory_kill_switch(self):
        t=et(2026,12,9,22,0);self.assertEqual(self.window(t,clock(t,False,THU_OPEN),["2026-12-09"],"0"),(False,0))
        t=et(2026,12,9,10,0);self.assertEqual(self.window(t,clock(t,True,THU_OPEN),["2026-12-09"],"0"),(True,0))
if __name__=="__main__":unittest.main()

# --- wired: the production scan cycle (Service.scan, started by app.py's supervised loop) -------
from test_scan_cycles import CycleFixture
class ScanCycleWindow(CycleFixture):
    WATCH="AAPL"
    def state_at(self,t,is_open,nxt,flag="1"):
        self.clock.t=t
        self.api.clock=lambda:{"is_open":is_open,"timestamp":iso(t),"next_open":iso(nxt),"next_close":iso(nxt)}
        with patch.dict(os.environ,{"AGENTIQT_MARKET_24H":flag}):
            s=self.service();s.scan();return s.get("scan_state")
    def test_premarket_cycle_runs_and_overnight_cycle_does_not(self):
        self.assertNotEqual(self.state_at(et(2026,12,9,8,0),False,WED_OPEN),"outside_session")
        self.assertEqual(self.state_at(et(2026,12,9,7,0),False,WED_OPEN),"outside_session")
        self.assertEqual(self.state_at(et(2026,12,25,8,0),False,et(2026,12,28,9,30)),"outside_session")
    def test_kill_switch_keeps_premarket_cycle_closed(self):
        self.assertEqual(self.state_at(et(2026,12,9,8,0),False,WED_OPEN,"0"),"outside_session")
