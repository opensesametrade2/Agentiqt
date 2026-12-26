from contextlib import asynccontextmanager
import asyncio, os, threading, logging
from pathlib import Path
from fastapi import FastAPI, Header, HTTPException, Depends, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, StrictInt, Field
from .service import Service, Gate
from .providers import ProviderError
from .security import Sessions
from .core import iso

svc=None
auth=None
research_lock=threading.Lock()
log=logging.getLogger("agentiqt")
async def supervised_loop(service,name,work,interval):
    while True:
        try:
            await asyncio.to_thread(work)
        except Gate as e:
            # Expected busy scan/recovery state must not kill the scheduler.
            log.info("%s temporarily blocked: %s",name,e)
        except Exception:
            log.exception("%s cycle failed",name)
            try:await asyncio.to_thread(service.event,"loop_failure",name)
            except Exception:log.exception("could not persist loop failure")
        finally:
            try:await asyncio.to_thread(service.set,name+"_heartbeat",iso())
            except Exception:log.exception("could not persist heartbeat")
        await asyncio.sleep(interval)
def delivery_interval():
    try:v=int(os.getenv("ADVISORY_DELIVERY_INTERVAL_SECONDS","30"))
    except ValueError:v=30
    return v if 15<=v<=300 else 30
@asynccontextmanager
async def lifespan(app):
    global svc,auth
    # Sessions, the scan lock and the advisory lock live in this process: a second worker would split them.
    if os.getenv("WEB_CONCURRENCY","1").strip() not in ("","1"):raise RuntimeError("AgentIQT must run exactly one worker (WEB_CONCURRENCY=1)")
    auth=Sessions();svc=Service()
    interval=max(60,int(os.getenv("SCAN_INTERVAL_SECONDS","90")))
    tasks=[]
    if os.getenv("SCAN_ENABLED","true").lower()=="true":
        tasks.append(asyncio.create_task(supervised_loop(svc,"scan",svc.scan,interval)))
    if svc.auto_enabled():
        tasks.append(asyncio.create_task(supervised_loop(svc,"auto",svc.auto_tick,15)))
    advisory_scan=os.getenv("ADVISORY_SCAN_ENABLED","false").lower()=="true"
    if advisory_scan:
        def run_advisory():
            if not advisory_lock.acquire(False):return
            try:svc.scan_advisory()
            finally:advisory_lock.release()
        tasks.append(asyncio.create_task(supervised_loop(svc,"advisory",run_advisory,300)))
    if os.getenv("FLOW_SIGNALS_ENABLED","false").lower()=="true":
        # REV006 market-wide flow view (usstockradar). Read-only, supplemental; its failure never touches the scanner.
        tasks.append(asyncio.create_task(supervised_loop(svc,"flow",svc.scan_flow,svc.flow_interval())))
    if advisory_scan or svc.delivery_authorised():
        # Delivery is its own bounded worker: a 300 s scan cadence can no longer starve a 300 s TTL.
        # It always runs the backfill/expiry bookkeeping; it SENDS only when ADVISORY_DELIVERY_ENABLED=true.
        tasks.append(asyncio.create_task(supervised_loop(svc,"advisory_delivery",svc.deliver_advisories,delivery_interval())))
    try:yield
    finally:
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
app=FastAPI(title="AgentIQT",docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
@app.middleware("http")
async def headers(req,call_next):
    res=await call_next(req)
    for k,v in {"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer",
        "X-Frame-Options":"DENY","Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"}.items():res.headers[k]=v
    return res
def authorized(authorization:str=Header(default="")):
    if not auth:raise HTTPException(401,"Authentication required")
    return auth.authorize(authorization)
def operator(token:str=Depends(authorized)):
    # Every state-changing or provider-spending endpoint (all POSTs except logout). An observer session reads only.
    if auth.role(token)!="operator":raise HTTPException(403,"Observer role is read-only")
    return token
def client_ip(request):
    """Rate-limit key. X-Forwarded-For is believed ONLY when the socket peer is a configured proxy, and then
    only its right-most entry that is not itself a trusted proxy (the part our own proxy wrote)."""
    peer=request.client.host if request.client else "unknown"
    trusted={x.strip() for x in os.getenv("TRUSTED_PROXY_IPS","").split(",") if x.strip()}
    if peer not in trusted:return peer
    for hop in reversed([x.strip() for x in request.headers.get("x-forwarded-for","").split(",") if x.strip()]):
        if hop not in trusted:return hop[:64]
    return peer
class Login(BaseModel):
    username:str=Field(min_length=1,max_length=254)
    password:str=Field(min_length=1,max_length=512)
@app.post("/api/login")
def login(creds:Login,request:Request):
    return auth.login(client_ip(request),creds.username,creds.password)
@app.get("/api/session")
def session(token:str=Depends(authorized)):return {"role":auth.role(token)}
@app.post("/api/logout")
def logout(token:str=Depends(authorized)):
    auth.revoke(token)
    return {"ok":True}
@app.exception_handler(Gate)
async def gate_error(req,e):return JSONResponse({"detail":str(e)},status_code=409)
@app.exception_handler(ProviderError)
async def provider_error(req,e):return JSONResponse({"detail":str(e)},status_code=503)
BASE=Path(__file__).resolve().parent.parent/"web"
@app.get("/")
def index():return FileResponse(BASE/"landing.html")
@app.get("/login")
def login_page():return FileResponse(BASE/"index.html")
@app.get("/legal")
def legal_page():return FileResponse(BASE/"legal.html")
@app.get("/app.js")
def js():return FileResponse(BASE/"app.js",media_type="application/javascript")
@app.get("/errors.js")
def errors_js():return FileResponse(BASE/"errors.js",media_type="application/javascript")
@app.get("/style.css")
def css():return FileResponse(BASE/"style.css",media_type="text/css")
@app.get("/icon.svg")
def icon():return FileResponse(BASE/"icon.svg",media_type="image/svg+xml")
@app.get("/healthz")
def health():return {"process":"ready" if svc else "starting","build_sha":os.getenv("BUILD_SHA","unknown"),"revision":"REV005"}
@app.get("/api/operations",dependencies=[Depends(authorized)])
def operations():return svc.health()
@app.get("/api/status",dependencies=[Depends(authorized)])
def status():return {**svc.status(),"auth":auth.config_report()}
@app.get("/api/ideas",dependencies=[Depends(authorized)])
def ideas():return svc.list()
@app.get("/api/events",dependencies=[Depends(authorized)])
def events():return svc.events()
@app.get("/api/scan-cycles",dependencies=[Depends(authorized)])
def scan_cycles(limit:int=50):return svc.scan_cycles(limit)
@app.get("/api/alerts",dependencies=[Depends(authorized)])
def alert_ledger():return svc.alert_ledger()
@app.get("/api/tickets",dependencies=[Depends(authorized)])
def tickets():return svc.tickets()
@app.get("/api/broker",dependencies=[Depends(authorized)])
def broker():return svc.broker_view()
@app.get("/api/flow",dependencies=[Depends(authorized)])
def flow():return svc.flow_view()
@app.post("/api/flow-scan",dependencies=[Depends(operator)])
def flow_scan():return svc.scan_flow()
@app.get("/api/webhooks",dependencies=[Depends(operator)])
def webhooks():return svc.webhook_status()
class Webhook(BaseModel):
    route:str=Field(min_length=1,max_length=16)
    url:str=Field(default="",max_length=400)
@app.post("/api/webhooks",dependencies=[Depends(operator)])
def webhook_set(r:Webhook):return svc.set_webhook(r.route,r.url)
class WebhookTest(BaseModel):
    route:str=Field(min_length=1,max_length=16)
@app.post("/api/webhooks/test",dependencies=[Depends(operator)])
def webhook_test(r:WebhookTest):return svc.webhook_test(r.route)
@app.post("/api/scan",dependencies=[Depends(operator)])
def scan():svc.scan();return svc.status()
class Research(BaseModel):
    symbol:str
@app.post("/api/research",dependencies=[Depends(operator)])
def research(r:Research):
    if not research_lock.acquire(False):raise Gate("research already running")
    try:return svc.dossier(r.symbol)
    finally:research_lock.release()
class Kill(BaseModel):
    enabled:bool
@app.post("/api/kill",dependencies=[Depends(operator)])
def kill(r:Kill):return svc.set_kill(r.enabled)
class Preview(BaseModel):
    symbol:str
    qty:StrictInt
    side:str
@app.post("/api/preview",dependencies=[Depends(operator)])
def preview(r:Preview):
    if svc.auto_enabled():raise Gate("manual routing disabled while paper autopilot configured")
    return svc.preview(r.symbol,r.qty,r.side)
class Confirm(BaseModel):
    id:str
    confirmation:str
@app.post("/api/confirm",dependencies=[Depends(operator)])
def confirm(r:Confirm):
    if svc.auto_enabled():raise Gate("manual routing disabled while paper autopilot configured")
    return svc.confirm(r.id,r.confirmation)
class Reconcile(BaseModel):
    id:str
@app.post("/api/reconcile",dependencies=[Depends(operator)])
def reconcile(r:Reconcile):return svc.reconcile(r.id)

class Ask(BaseModel):
    symbol:str
    question:str
@app.post("/api/ask",dependencies=[Depends(operator)])
def ask(r:Ask):return svc.ask(r.symbol,r.question)


class Config(BaseModel):
    watchlist:list[str]=Field(min_length=1,max_length=100)
@app.post("/api/config",dependencies=[Depends(operator)])
def configure(r:Config):return svc.configure(r.watchlist)

class Recovery(BaseModel):
    enabled:bool
@app.post("/api/recovery",dependencies=[Depends(operator)])
def recovery(r:Recovery):return svc.set_recovery(r.enabled)

class Cancel(BaseModel):
    order_id:str=Field(min_length=1,max_length=128)
    confirmation:str
@app.post("/api/cancel",dependencies=[Depends(operator)])
def cancel(r:Cancel):return svc.cancel_owned_order(r.order_id,r.confirmation)

@app.get("/api/reconciliation",dependencies=[Depends(authorized)])
def reconciliation():return svc.reconciliation()

advisory_lock=threading.Lock()
@app.get("/api/advisories",dependencies=[Depends(authorized)])
def advisories():return svc.advisories()
@app.post("/api/advisory-scan",dependencies=[Depends(operator)])
def advisory_scan():
    if not advisory_lock.acquire(False):raise Gate("advisory scan already running")
    try:
        result=svc.scan_advisory()
        # Queue only; the separately authorised scheduled worker is the only delivery path.
        svc.outbox_backfill()
        return result
    finally:advisory_lock.release()

class StrategyDraft(BaseModel):
    text:str=Field(min_length=1,max_length=300)
@app.post("/api/strategy-draft",dependencies=[Depends(operator)])
def strategy_draft(r:StrategyDraft):
    from .strategy_draft import draft
    from fastapi import HTTPException
    try:return draft(r.text)
    except ValueError as ex:raise HTTPException(status_code=422,detail=str(ex))

class Backtest(BaseModel):
    symbol:str=Field(min_length=1,max_length=6)
    period:int=Field(default=20,ge=2,le=50)
    cost_bps:float=Field(default=5,ge=0,le=100)
@app.post("/api/backtest",dependencies=[Depends(operator)])
def historical_test(r:Backtest):return svc.backtest_symbol(r.symbol.upper(),r.period,r.cost_bps)

@app.get("/api/ibkr",dependencies=[Depends(authorized)])
def ibkr_readonly():
    from .operations import ibkr_snapshot
    return ibkr_snapshot()
