"""A deliberately bounded natural-language strategy draft compiler, never enables routing."""
import hashlib,json,re
RULE=re.compile(r"^(?:test|backtest)\s+([A-Z][A-Z0-9.]{0,5})\s+(?:using|with)\s+(?:a\s+)?(?:daily\s+)?(\d{1,2})[- ](?:day\s+)?SMA\s+crossover(?:\s+(?:at|with)\s+(\d{1,3}(?:\.\d{1,2})?)\s+bps(?:\s+per\s+side)?)?\.?$",re.I)
def draft(text):
    if not isinstance(text,str) or len(text)>300:raise ValueError('Request must be 1–300 characters')
    m=RULE.fullmatch(text.strip())
    if not m:raise ValueError('Supported format: Backtest SPY using a 20-day SMA crossover with 5 bps per side')
    symbol,period,cost=m.groups();period=int(period);cost=float(cost or 5)
    if not 2<=period<=50 or not 0<=cost<=100:raise ValueError('SMA period must be 2–50; costs 0–100 bps/side')
    spec={'symbol':symbol.upper(),'period':period,'cost_bps':cost}
    return {'spec':spec,'rule':'daily_sma_cross','version':1,
            'entry':'Completed daily close crosses above its SMA; model entry at next observed open.',
            'exit':'Completed daily close crosses below its SMA; model exit at next observed open.',
            'draft_id':hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest(),
            'scope':'historical stock-only simulation','execution_authority':False,'saved':False}
