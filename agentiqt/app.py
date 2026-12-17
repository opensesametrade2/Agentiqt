from contextlib import asynccontextmanager
import asyncio, os, hmac, secrets, threading
from pathlib import Path
from fastapi import FastAPI, Header, HTTPException, Depends
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, StrictInt
from .service import Service, Gate
from .providers import ProviderError

svc=None
auth=None
research_lock=threading.Lock()
def cfg():
    token=os.getenv("ADMIN_TOKEN","")
    if len(token)<32: raise RuntimeError("Set ADMIN_TOKEN to a random secret of at least 32 characters")
    return token
@asynccontextmanager
async def lifespan(app):
    global svc,auth
    auth=cfg();svc=Service()
    interval=max(60,int(os.getenv("SCAN_INTERVAL_SECONDS","90")))
    async def poll():
        while True:
            await asyncio.to_thread(svc.scan)
            await asyncio.sleep(interval)
    task=asyncio.create_task(poll()) if os.getenv("SCAN_ENABLED","true").lower()=="true" else None
    async def auto_loop():
        while True:
            await asyncio.to_thread(svc.auto_tick)
            await asyncio.sleep(15)
    auto=asyncio.create_task(auto_loop()) if svc.auto_enabled() else None
    yield
    if task:task.cancel()
    if auto:auto.cancel()
app=FastAPI(title="AgentIQT",docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
@app.middleware("http")
async def headers(req,call_next):
    res=await call_next(req)
    for k,v in {"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer",
        "X-Frame-Options":"DENY","Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"}.items():res.headers[k]=v
    return res
def authorized(authorization:str=Header(default="")):
    if not auth or not hmac.compare_digest(authorization.encode(),("Bearer "+auth).encode()):raise HTTPException(401,"Authentication required")
class Login(BaseModel):
    username:str
    password:str
@app.post("/api/login")
def login(creds:Login):
    u=os.getenv("ADMIN_USERNAME","admin@agentiqt.com")
    p=os.getenv("ADMIN_PASSWORD","")
    if not p or creds.username!=u or creds.password!=p:raise HTTPException(401,"Invalid credentials")
    return {"ok":True,"token":auth}
@app.exception_handler(Gate)
async def gate_error(req,e):return JSONResponse({"detail":str(e)},status_code=409)
@app.exception_handler(ProviderError)
async def provider_error(req,e):return JSONResponse({"detail":str(e)},status_code=503)
BASE=Path(__file__).resolve().parent.parent/"web"
@app.get("/")
def index():return FileResponse(BASE/"index.html")
@app.get("/app.js")
def js():return FileResponse(BASE/"app.js",media_type="application/javascript")
@app.get("/style.css")
def css():return FileResponse(BASE/"style.css",media_type="text/css")
@app.get("/healthz")
def health():return {"process":"ready" if svc else "starting","build_sha":os.getenv("BUILD_SHA","unknown")} # no personal info
@app.get("/api/status",dependencies=[Depends(authorized)])
def status():return svc.status()
@app.get("/api/ideas",dependencies=[Depends(authorized)])
def ideas():return svc.list()
@app.get("/api/events",dependencies=[Depends(authorized)])
def events():return svc.events()
@app.get("/api/tickets",dependencies=[Depends(authorized)])
def tickets():return svc.tickets()
@app.get("/api/broker",dependencies=[Depends(authorized)])
def broker():return svc.broker_view()
@app.post("/api/scan",dependencies=[Depends(authorized)])
def scan():svc.scan();return svc.status()
class Research(BaseModel):
    symbol:str
@app.post("/api/research",dependencies=[Depends(authorized)])
def research(r:Research):
    if not research_lock.acquire(False):raise Gate("research already running")
    try:return svc.dossier(r.symbol)
    finally:research_lock.release()
class Kill(BaseModel):
    enabled:bool
@app.post("/api/kill",dependencies=[Depends(authorized)])
def kill(r:Kill):
    with svc.lock:svc.set("kill",r.enabled);svc.event("kill_switch","engaged" if r.enabled else "disengaged")
    return svc.status()
class Preview(BaseModel):
    symbol:str
    qty:StrictInt
    side:str
@app.post("/api/preview",dependencies=[Depends(authorized)])
def preview(r:Preview):
    if svc.auto_enabled():raise Gate("manual routing disabled while paper autopilot configured")
    return svc.preview(r.symbol,r.qty,r.side)
class Confirm(BaseModel):
    id:str
    confirmation:str
@app.post("/api/confirm",dependencies=[Depends(authorized)])
def confirm(r:Confirm):
    if svc.auto_enabled():raise Gate("manual routing disabled while paper autopilot configured")
    return svc.confirm(r.id,r.confirmation)
class Reconcile(BaseModel):
    id:str
@app.post("/api/reconcile",dependencies=[Depends(authorized)])
def reconcile(r:Reconcile):return svc.reconcile(r.id)

class Ask(BaseModel):
    symbol:str
    question:str
@app.post("/api/ask",dependencies=[Depends(authorized)])
def ask(r:Ask):return svc.ask(r.symbol,r.question)
