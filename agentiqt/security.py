"""Single-owner authentication: opaque short-lived sessions, revocation, bounded throttling."""
import hashlib, hmac, os, secrets, threading, time
from collections import deque, OrderedDict
from fastapi import HTTPException

class Sessions:
    def __init__(self, clock=time.monotonic):
        self.clock=clock
        self.lock=threading.RLock()
        self.sessions={};self.roles={}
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
        # Read-only observer (REV004 audit P1): GET only, enforced server-side. Hash only, never a plaintext password.
        self.observer_username=os.getenv("OBSERVER_USERNAME","").strip()
        self.observer_hash=os.getenv("OBSERVER_PASSWORD_HASH","")
        if self.observer_username or self.observer_hash:
            if not self.observer_username or not self.hash_ok(self.observer_hash): raise RuntimeError("Invalid OBSERVER_USERNAME / OBSERVER_PASSWORD_HASH")
            if hmac.compare_digest(self.observer_username.encode(),self.username.encode()): raise RuntimeError("OBSERVER_USERNAME must differ from ADMIN_USERNAME")
    @staticmethod
    def hash_ok(value):
        try:
            algo,rounds,salt,digest=value.split("$")
            return algo=="pbkdf2_sha256" and 310000<=int(rounds)<=2000000 and len(bytes.fromhex(salt))>=16 and len(bytes.fromhex(digest))==32
        except ValueError: return False
    @staticmethod
    def hash_matches(value,password):
        _,rounds,salt,digest=value.split("$")
        return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),int(rounds)).hex(),digest)
    def role_for(self,username,password):
        """'operator', 'observer' or None. Both checks always run, so timing does not name the account."""
        operator=self.valid(username,password)
        observer=bool(self.observer_username) and self.hash_matches(self.observer_hash,password) and hmac.compare_digest(username.encode(),self.observer_username.encode())
        return "operator" if operator else "observer" if observer else None
    def config_report(self):
        """What an auditor needs to confirm the login configuration. Booleans and numbers only: no secret, hash or name."""
        return {"admin_token_length_ok":len(self.secret)>=32,"password_hash_configured":bool(self.password_hash),
                "password_hash_format_ok":self.hash_ok(self.password_hash) if self.password_hash else None,
                "plaintext_password_in_use":not self.password_hash and bool(self.password),
                "legacy_admin_token_enabled":self.legacy,"session_ttl_seconds":self.ttl,"observer_configured":bool(self.observer_username),
                "session_store":"in_process_single_worker","active_sessions":len(self.sessions)}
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
            role=self.role_for(username,password)
            if not role: raise HTTPException(401,"Invalid credentials")
            self.attempts.pop(client,None)
            self.sessions={k:v for k,v in self.sessions.items() if v>t}
            self.roles={k:v for k,v in self.roles.items() if k in self.sessions}
            if len(self.sessions)>=32: self.roles.pop(next(iter(self.sessions)),None);self.sessions.pop(next(iter(self.sessions)))
            token=secrets.token_urlsafe(48)
            self.sessions[self.key(token)]=t+self.ttl;self.roles[self.key(token)]=role
            return {"ok":True,"token":token,"expires_in":self.ttl,"role":role}
    def authorize(self,authorization):
        if not authorization.startswith("Bearer "): raise HTTPException(401,"Authentication required")
        token=authorization[7:]
        if len(token)>512: raise HTTPException(401,"Authentication required")
        with self.lock:
            if self.legacy and hmac.compare_digest(token.encode(),self.secret.encode()): return token
            if self.sessions.get(self.key(token),0)<=self.clock(): raise HTTPException(401,"Session expired or invalid")
            return token
    def role(self,token):
        """Role of an ALREADY authorised token. Anything not known to be an operator is an observer."""
        with self.lock:
            if self.legacy and hmac.compare_digest(token.encode(),self.secret.encode()): return "operator"
            return "operator" if self.roles.get(self.key(token))=="operator" else "observer"
    def revoke(self,token):
        with self.lock: self.sessions.pop(self.key(token),None);self.roles.pop(self.key(token),None)
