"""Reference RECEIVER for the agentiqt.advisory.v1 relay contract (REV004 audit P0-5, acceptance A10).

Test fixture only. It is what an Android / AlertHubPro / OrderIQT receiver has to enforce, written
independently of the sender so the two can disagree. It never executes anything: the contract carries
no order and no execution authority.
"""
import hashlib, hmac, json
from datetime import datetime

class Receiver:
    def __init__(self,secret,target,clock,max_age=300):
        self.secret=secret;self.target=target;self.clock=clock;self.max_age=max_age;self.seen={};self.accepted=[]
    def handle(self,raw,headers):
        """(http status, json body). `raw` is the exact byte string received."""
        h={k.lower():v for k,v in headers.items()}
        expected="sha256="+hmac.new(self.secret.encode(),raw,hashlib.sha256).hexdigest()
        if not hmac.compare_digest(h.get("x-agentiqt-signature",""),expected):return 401,{"error":"bad_signature"}
        try:body=json.loads(raw)
        except ValueError:return 400,{"error":"bad_json"}
        event=body.get("event") if isinstance(body,dict) else None
        if not isinstance(event,dict) or body.get("schema")!="agentiqt.advisory.v1":return 422,{"error":"schema"}
        if body.get("target")!=self.target:return 422,{"error":"wrong_target"}
        if body.get("execution_authority") is not False or event.get("execution_authority") is not False:return 422,{"error":"execution_authority"}
        if any(k in body or k in event for k in ("order","qty","quantity","limit_price","account_id")):return 422,{"error":"order_fields_present"}
        if self.target=="android":
            if body.get("platform")!="android":return 422,{"error":"platform"}
        elif "platform" in body:return 422,{"error":"platform"}
        eid=event.get("id")
        if not isinstance(eid,str) or not eid or h.get("idempotency-key")!=eid:return 400,{"error":"idempotency_key"}
        try:age=(self.clock()-datetime.fromisoformat(body["sent_at"])).total_seconds()
        except (KeyError,ValueError,TypeError):return 422,{"error":"sent_at"}
        if not -2<=age<=self.max_age:return 409,{"error":"stale"}
        if eid not in self.seen:
            self.seen[eid]="rcpt-%s-%d"%(self.target,len(self.seen)+1);self.accepted.append(body)
        return 200,{"accepted":True,"event_id":eid,"receipt_id":self.seen[eid]}
