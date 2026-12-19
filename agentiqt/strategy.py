"""Closed-session SMA crossover; advisory only. Backtests execute next observed open."""
from datetime import datetime, timezone
from .core import parse, number, ET

def completed_bars(rows, at):
    today=at.astimezone(ET).date()
    by_date={}
    for row in rows:
        try:
            date=parse(row["t"]).date()
            o,c=number(row["o"]),number(row["c"])
        except (KeyError,ValueError,TypeError): continue
        if date<today and o is not None and c is not None and o>0 and c>0:
            if date in by_date: raise ValueError("duplicate daily bar")
            by_date[date]={"date":str(date),"open":o,"close":c}
    return [by_date[d] for d in sorted(by_date)]

def cross_signals(bars, period=20):
    if not 2<=period<=100: raise ValueError("period out of range")
    out=[]
    for i in range(period,len(bars)):
        prev=sum(b["close"] for b in bars[i-period:i])/period
        curr=sum(b["close"] for b in bars[i-period+1:i+1])/period
        a,b=bars[i-1]["close"],bars[i]["close"]
        side="BUY" if a<=prev and b>curr else "SELL" if a>=prev and b<curr else None
        if side: out.append({"index":i,"bar_date":bars[i]["date"],"side":side,"close":b,"sma":curr})
    return out

def backtest(bars, period=20, cost_bps=5):
    if len(bars)<period+2: raise ValueError("insufficient completed bars")
    if not 0<=cost_bps<=100: raise ValueError("cost_bps out of range")
    signals=cross_signals(bars,period)
    next_open={s["index"]+1:s for s in signals if s["index"]+1<len(bars)}
    cost=cost_bps/10000
    cash=10000.; qty=0.; entry=None; trades=[]; equity=[]; peak=cash; drawdown=0.
    for i,b in enumerate(bars):
        s=next_open.get(i)
        if s and s["side"]=="BUY" and not qty:
            entry=b["open"]*(1+cost);qty=cash/entry;cash=0.
        elif s and s["side"]=="SELL" and qty:
            exit=b["open"]*(1-cost);cash=qty*exit
            trades.append({"exit_date":b["date"],"return_pct":100*(exit/entry-1)})
            qty=0.;entry=None
        value=cash+qty*b["close"]
        peak=max(peak,value);drawdown=max(drawdown,1-value/peak)
        equity.append({"date":b["date"],"equity":round(value,2)})
    return {"strategy":"daily_sma_cross","period":period,"cost_bps_per_side":cost_bps,
            "bars":len(bars),"closed_trades":trades,"open_position":bool(qty),
            "return_pct":round((equity[-1]["equity"]/10000-1)*100,4),
            "max_drawdown_pct":round(drawdown*100,4),"equity":equity,
            "disclaimer":"Historical stock-only simulation, next observed open, no options pricing, no execution authority."}
