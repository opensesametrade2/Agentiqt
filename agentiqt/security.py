"""Single-owner authentication: opaque short-lived sessions, revocation, bounded throttling."""
import hashlib, hmac, os, secrets, threading, time
from collections import deque, OrderedDict
from fastapi import HTTPException

class Sessions:
    def __init__(self, clock=time.monotonic):
        self.clock=clock
        self.lock=threading.RLock()
        self.sessions={}
        self.attempts=OrderedDict()
        self.ttl=int(os.getenv("SESSION_TTL_SECONDS","3600"))
        if not 60<=self.ttl<=86400:
            raise RuntimeError("SESSION_TTL_SECONDS must be 60–86400")
        self.legacy=os.getenv("ALLOW_LEGACY_ADMIN_TOKEN","NO")=="YES"
        self.secret=os.getenv("ADMIN_TOKEN","")
        if len(self.secret)<32: raise RuntimeError("ADMIN_TOKEN must contain at least 32 characters")
        self.username=os.getenv("ADMIN_USERNAME","admin@agentiqt.com")
        self.password=os.getenv("ADMIN_PASSWORD","")
        self.password_hash=os.getenv("ADMIN_PASSWORD_HASH","")
        if self.password_hash:
            try:
                algo,rounds,salt,digest=self.password_hash.split("$")
                if algo!="pbkdf2_sha256" or not 310000<=int(rounds)<=2000000 or len(bytes.fromhex(salt))<16 or len(bytes.fromhex(digest))!=32: raise ValueError()
            except ValueError: raise RuntimeError("Invalid ADMIN_PASSWORD_HASH") from None
        if not self.password_hash and not self.password and not self.legacy:
            raise RuntimeError("Configure ADMIN_PASSWORD_HASH or ADMIN_PASSWORD")
    def valid(self, username,password):
        if self.password_hash:
            _,rounds,salt,digest=self.password_hash.split("$")
            actual=hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),int(rounds)).hex()
            ok=hmac.compare_digest(actual,digest)
        else:
            ok=bool(self.password) and hmac.compare_digest(password.encode(),self.password.encode())
        return hmac.compare_digest(username.encode(),self.username.encode()) and ok
    @staticmethod
    def key(token): return hashlib.sha256(token.encode()).hexdigest()
    def login(self,client,username,password):
        # Proxy client identity is intentionally not trusted from arbitrary headers.
        with self.lock:
            t=self.clock()
            for key,queue in list(self.attempts.items()):
                while queue and t-queue[0]>=300: queue.popleft()
                if not queue: self.attempts.pop(key,None)
            if client not in self.attempts and len(self.attempts)>=2048:
                raise HTTPException(429,"Too many login attempts")
            queue=self.attempts.setdefault(client,deque())
            if len(queue)>=5 or sum(len(q) for q in self.attempts.values())>=100:
                raise HTTPException(429,"Too many login attempts",headers={"Retry-After":"300"})
            queue.append(t)
            if not self.valid(username,password): raise HTTPException(401,"Invalid credentials")
            self.attempts.pop(client,None)
            self.sessions={k:v for k,v in self.sessions.items() if v>t}
            if len(self.sessions)>=32: self.sessions.pop(next(iter(self.sessions)))
            token=secrets.token_urlsafe(48)
            self.sessions[self.key(token)]=t+self.ttl
            return {"ok":True,"token":token,"expires_in":self.ttl}
    def authorize(self,authorization):
        if not authorization.startswith("Bearer "): raise HTTPException(401,"Authentication required")
        token=authorization[7:]
        if len(token)>512: raise HTTPException(401,"Authentication required")
        with self.lock:
            if self.legacy and hmac.compare_digest(token.encode(),self.secret.encode()): return token
            if self.sessions.get(self.key(token),0)<=self.clock(): raise HTTPException(401,"Session expired or invalid")
            return token
    def revoke(self,token):
        with self.lock: self.sessions.pop(self.key(token),None)
