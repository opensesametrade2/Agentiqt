"""Deterministic, evidence-only contract discovery. No transactions in this module."""
import math, re, statistics
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

ET=ZoneInfo("America/New_York")
UTC=timezone.utc
def now(): return datetime.now(UTC)
def iso(t=None): return (t or now()).isoformat()
def parse(s): return datetime.fromisoformat(str(s).replace("Z","+00:00"))
def number(v):
    try:
        n=float(v)
        return n if math.isfinite(n) else None
    except (ValueError,TypeError): return None
def fresh_quote(q,t,age=15):
    b,a=number(q.get("bp")),number(q.get("ap"))
    try: delta=(t-parse(q["t"])).total_seconds()
    except (KeyError,ValueError,TypeError): return False
    return b is not None and a is not None and a>=b>0 and -2<=delta<=age
def spread(q):
    a,b=float(q["ap"]),float(q["bp"])
    return 100*(a-b)/((a+b)/2)
def rth(clock,t):
    try: clock_age=(t-parse(clock["timestamp"])).total_seconds()
    except (KeyError,ValueError,TypeError): return False
    local=t.astimezone(ET)
    return clock.get("is_open") is True and -2<=clock_age<=30 and local.weekday()<5 and (9,30)<=(local.hour,local.minute)<(15,0)
# --- MARKET_24H -----------------------------------------------------------------------------
# One definition of the two US sessions (verified on Alpaca data 17-29 Dec 2026):
#   options: 07:30-16:00 ET on a trading date (first OPRA print 12:30:0x UTC, none after 21:15 UTC)
#   stocks : 21:00 ET of the previous calendar day -> 20:00 ET of the trading date (SIP bars in
#            every hour except 20:00-21:00 ET; week opens Sunday 21:00 ET, closes Friday 20:00 ET)
# The broker clock still reports is_open only 09:30-16:00 ET, so everything outside that is
# attested by clock.next_open (the next trading date) - a holiday never has next_open "today".
# rth() above is unchanged and still gates order entry. AGENTIQT_MARKET_24H unset (or anything but 1) makes both sessions == rth().
import os as _os
OPTIONS_OPEN=(7,30); ENTRY_CUTOFF=(15,0)   # 15:00 ET new-entry cutoff is a strategy rule, unchanged
STOCK_OPEN_HOUR=21; STOCK_CLOSE_HOUR=20
def market_24h(): return _os.getenv("AGENTIQT_MARKET_24H")=="1"   # literal 1 = ON, anything else = the old rth() window
def _clock_fresh(clock,t):
    try: return -2<=(t-parse(clock["timestamp"])).total_seconds()<=30
    except (KeyError,ValueError,TypeError,AttributeError): return False
def _next_open(clock):
    try: return parse(clock["next_open"]).astimezone(ET)
    except (KeyError,ValueError,TypeError,AttributeError): return None
def options_session(clock,t):
    """Scan / option-alert window: 07:30 ET -> the 15:00 ET entry cutoff, trading dates only."""
    if not market_24h(): return rth(clock,t)
    if not _clock_fresh(clock,t): return False
    local=t.astimezone(ET)
    if local.weekday()>=5 or not OPTIONS_OPEN<=(local.hour,local.minute)<ENTRY_CUTOFF: return False
    if clock.get("is_open") is True: return True
    nxt=_next_open(clock)
    return nxt is not None and nxt.date()==local.date() and local<nxt
def stock_session(clock,t,last_session=None):
    """Stock window, 23x5. `last_session` (ISO date of the last completed regular session, from the
    broker calendar) attests the 16:00-20:00 ET tail; without it that tail stays closed."""
    if not market_24h(): return rth(clock,t)
    if not _clock_fresh(clock,t): return False
    if clock.get("is_open") is True: return True
    local=t.astimezone(ET); nxt=_next_open(clock)
    if nxt is not None and local<nxt:
        start=(nxt-timedelta(days=1)).replace(hour=STOCK_OPEN_HOUR,minute=0,second=0,microsecond=0)
        if local>=start: return True
    return last_session is not None and str(last_session)==local.date().isoformat() and local.hour<STOCK_CLOSE_HOUR
def contract_parts(s):
    m=re.fullmatch(r"([A-Z]{1,6})(\d{6})([CP])(\d{8})",s)
    if not m: raise ValueError("nonstandard contract symbol")
    return m[1],datetime.strptime(m[2],"%y%m%d").date(),m[3],int(m[4])/1000
def baseline(bars,t):
    today=t.astimezone(ET).date().isoformat()
    # Daily US options bars use the session date in the timestamp. Missing sessions
    # are not assumed to be zero; minimum observed sessions required.
    dated={}
    for b in bars:
        v=number(b.get("v"))
        try: d=parse(b["t"]).date().isoformat()
        except (KeyError,ValueError,TypeError): continue
        if v is not None and v>=0 and d<=today: dated[d]=b
    history=[number(dated[d]["v"]) for d in sorted(dated) if d<today][-20:]
    active=dated.get(today)
    if len(history)<10 or not active or statistics.median(history)<=0: return None
    vol=number(active.get("v")); vw=number(active.get("vw"))
    if not vol or vw is None or vw<=0: return None
    return {"volume":int(vol),"median_daily_volume":statistics.median(history),"history_days":len(history),
            "relative_volume":vol/statistics.median(history),"gross_premium_estimate":vol*vw*100,
            "bar_date":today,"basis":"partial current session / median observed prior full sessions"}
def qualify(symbol,snap,meta,bars,spot,t,limits):
    root,expiry,cp,strike=contract_parts(symbol)
    dte=(expiry-t.astimezone(ET).date()).days
    q=snap.get("latestQuote") or {}; greeks=snap.get("greeks") or {}
    delta=number(greeks.get("delta")); iv=number(snap.get("impliedVolatility"))
    oi=number(meta.get("open_interest")); stat=baseline(bars,t)
    problems=[]
    if not fresh_quote(q,t,limits["quote_age"]): problems.append("stale_or_invalid_quote")
    sp=spread(q) if fresh_quote(q,t,limits["quote_age"]) else None
    if sp is None or sp>limits["spread"]: problems.append("spread")
    if delta is None or not limits["delta_min"]<=abs(delta)<=limits["delta_max"] or (cp=="C" and delta<=0) or (cp=="P" and delta>=0): problems.append("delta")
    if iv is None or iv<=0: problems.append("iv_missing")
    if oi is None or oi<limits["oi"]: problems.append("open_interest")
    try:
        oid=datetime.fromisoformat(meta["open_interest_date"]).date()
        oiage=(t.astimezone(ET).date()-oid).days
        if not 0<=oiage<=5: problems.append("open_interest_date")
    except (KeyError,ValueError,TypeError): problems.append("open_interest_date")
    if not (meta.get("tradable") is True and meta.get("status")=="active" and number(meta.get("size"))==100 and number(meta.get("multiplier"))==100 and meta.get("underlying_symbol")==root and meta.get("symbol")==symbol): problems.append("contract_metadata")
    if not limits["dte_min"]<=dte<=limits["dte_max"]: problems.append("dte")
    if not stat: problems.append("insufficient_history_or_current_bar")
    elif stat["relative_volume"]<limits["relative_volume"] or stat["gross_premium_estimate"]<limits["premium"]: problems.append("flow_threshold")
    if stat and oi and stat["volume"]/oi<limits["volume_oi"]: problems.append("volume_oi")
    ask=number(q.get("ap")); bid=number(q.get("bp"))
    return {"symbol":symbol,"ticker":root,"side":"call" if cp=="C" else "put","expiry":str(expiry),"dte":dte,"strike":strike,
            "stock_price":spot,"bid":bid,"ask":ask,"quote_at":q.get("t"),"delta":delta,"iv":iv,"spread_pct":sp,"open_interest":oi,
            "expected_move":spot*iv*math.sqrt(dte/365) if iv and dte>0 else None,"expiration_breakeven":strike+(ask if cp=="C" else -ask) if ask else None,
            "max_loss_per_contract":ask*100 if ask else None,"flow":stat,"qualified":not problems,"reasons":problems,"observed_at":iso(t),
            "warning":"Gross premium is estimated traded notional, not directional net flow; opening status and identity unknown."}
def default_limits():
    return {"quote_age":15,"spread":10,"delta_min":.35,"delta_max":.70,"oi":100,"dte_min":7,"dte_max":30,
            "relative_volume":3,"premium":100000,"volume_oi":1.5}
