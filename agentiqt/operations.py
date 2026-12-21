"""Operational evidence and durable advisory delivery. No external order execution."""
import os, json, hashlib, hmac, urllib.parse
from datetime import timedelta
from .core import now, iso, parse, number
from .providers import ProviderError, request, discord, observed, route_environment

CHANNELS=("discord","android","alerthubpro","orderiqt")
class Receipt(str):
    """The receiver's ACCEPTANCE receipt. `device` is a separate fact (a handset acknowledged it) and
    stays None unless the receiver reports one: acceptance is never presented as device delivery."""
    device=None
def relay(channel,event):
    if channel=="discord":return _relay(channel,event)          # discord() records its own outcome
    return observed(channel,lambda:_relay(channel,event))
def _relay(channel,event):
    if channel=="discord":
        receipt=discord(f"AgentIQT ADVISORY | {event['symbol']} {event['side']} | completed daily bar {event['bar_date']} | no execution authority","advisory")
        if not isinstance(receipt,dict) or not receipt.get("id"): raise ProviderError("discord_receipt_missing")
        return Receipt(receipt["id"])
    # Non-Discord relays are production-only until a real independent test receiver is separately configured.
    # Test mode must never leak events into a production downstream service.
    if route_environment()!="production":raise ProviderError("relay_test_route_not_configured")
    prefix=channel.upper()
    endpoint=os.getenv(prefix+"_RELAY_URL","")
    secret=os.getenv(prefix+"_RELAY_SECRET","")
    url=urllib.parse.urlsplit(endpoint)
    if url.scheme!="https" or not url.hostname or url.username or url.password or url.query or url.fragment or len(secret)<32:
        raise ProviderError("relay_not_configured")
    body={"schema":"agentiqt.advisory.v1","event":event,"target":channel,
          "execution_authority":False,"sent_at":iso()}
    if channel=="android": body["platform"]="android"
    # The receiver verifies HMAC over the exact JSON serialization used by request().
    encoded=json.dumps(body,allow_nan=False).encode()
    signature=hmac.new(secret.encode(),encoded,hashlib.sha256).hexdigest()
    response=request("https://"+url.netloc,url.path or "/",headers={"X-AgentIQT-Signature":"sha256="+signature,"Idempotency-Key":event["id"]},body=body,method="POST",timeout=10)
    if not isinstance(response,dict) or response.get("accepted") is not True or response.get("event_id")!=event["id"] or not response.get("receipt_id"):
        raise ProviderError("relay_receipt_missing")
    receipt=Receipt(str(response["receipt_id"])[:128])
    device=response.get("device_receipt_id")
    if channel=="android" and isinstance(device,(str,int)) and str(device):receipt.device=str(device)[:128]
    return receipt

def event_id(symbol,side,date,period):
    return hashlib.sha256(f"daily_sma_cross|{symbol}|{side}|{date}|{period}".encode()).hexdigest()

def ibkr_snapshot():return observed("ibkr",_ibkr_snapshot)
def _ibkr_snapshot():
    url=urllib.parse.urlsplit(os.getenv("IBKR_READONLY_RELAY_URL",""))
    secret=os.getenv("IBKR_READONLY_RELAY_SECRET","")
    if url.scheme!="https" or not url.hostname or url.username or url.password or url.query or url.fragment or len(secret)<32:
        raise ProviderError("ibkr_readonly_relay_not_configured")
    response=request("https://"+url.netloc,url.path or "/",headers={"Authorization":"Bearer "+secret},timeout=10)
    if not isinstance(response,dict) or response.get("schema")!="agentiqt.ibkr.readonly.v1":
        raise ProviderError("ibkr_relay_schema_invalid")
    try:
        age=(now()-parse(response["as_of"])).total_seconds()
        if not -2<=age<=60:raise ValueError()
        equity=number(response["equity"]);cash=number(response["cash"])
        if equity is None or cash is None or response["currency"]!="USD":raise ValueError()
        positions=response["positions"]
        if not isinstance(positions,list) or len(positions)>1000:raise ValueError()
        sanitized=[]
        for p in positions:
            if not isinstance(p.get("symbol"),str) or number(p.get("quantity")) is None:raise ValueError()
            sanitized.append({"symbol":p["symbol"][:64],"quantity":number(p["quantity"]),"market_value":number(p.get("market_value"))})
    except (ValueError,TypeError,KeyError,AttributeError):raise ProviderError("ibkr_relay_snapshot_invalid") from None
    return {"source":"configured_readonly_relay","as_of":response["as_of"],"equity":equity,"cash":cash,"currency":"USD","positions":sanitized,"execution_authority":False}
