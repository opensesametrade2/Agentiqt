"""Durable evidence for alert delivery (REV004 audit P0-2). Read/record only: nothing here sends.

The observed-activity alert ledger used to keep three words (sending / delivered /
delivery_unknown_no_auto_retry) and one timestamp taken BEFORE the send. The Discord message id
and the reason a send failed were thrown away, so a delivery could not be proven or diagnosed
afterwards. This module adds the missing columns and fills them; it never replays an alert.
"""
import hashlib
from .core import now, iso
from .providers import ProviderError

ROUTE_OBSERVED_ACTIVITY="discord:observed_activity"   # a route NAME; the webhook URL/token is never stored
ALERT_COLUMNS=(("route","TEXT"),("event_id","TEXT"),("receipt_id","TEXT"),("requested_at","TEXT"),
               ("resolved_at","TEXT"),("failure_category","TEXT"),("http_status","INTEGER"))
ALERT_FIELDS=("k","state","at","route","event_id","receipt_id","requested_at","resolved_at","failure_category","http_status")

def alert_event_id(route,key):
    """Stable correlation id for one logical alert (route + day:contract)."""
    return hashlib.sha256((route+"|"+key).encode()).hexdigest()[:32]

def failure(error):
    """(category, http_status) for a failed send. Categories are fixed words: no URL, token or body."""
    status=getattr(error,"http_status",None)
    kind=getattr(error,"kind",None)
    text=str(error)
    if status is None and text.startswith("provider_http_") and text[14:].isdigit():status=int(text[14:])
    if status is not None:
        if status in (401,403):return "auth_rejected",status
        if status==404:return "webhook_not_found",status
        if status==429:return "rate_limited",status
        if 500<=status<=599:return "provider_unavailable",status
        return "request_rejected",status
    if kind=="timeout":return "timeout",None
    if kind=="malformed_body":return "malformed_body",None
    if kind=="transport":return "transport_error",None
    if text=="discord_not_configured_or_invalid":return "route_not_configured",None
    if text=="provider_response_too_large":return "malformed_body",None
    return "transport_or_malformed_body",None

class Ledger:
    def init_ledger(self):
        with self.conn() as c:
            have={r[1] for r in c.execute("PRAGMA table_info(alerts)")}
            for name,kind in ALERT_COLUMNS:
                if name not in have:c.execute(f"ALTER TABLE alerts ADD COLUMN {name} {kind}")
            # Rows written before this migration: `at` was the moment the send was requested.
            c.execute("UPDATE alerts SET requested_at=at WHERE requested_at IS NULL")
            c.execute("UPDATE alerts SET route=? WHERE route IS NULL",(ROUTE_OBSERVED_ACTIVITY,))
            # A row still 'sending' belongs to a process that died mid-send. Whether Discord got the
            # message is unknowable from here, so it becomes delivery_unknown and is NEVER re-sent:
            # the primary key (day:contract) keeps publish_alerts from inserting it again.
            c.execute("UPDATE alerts SET state='delivery_unknown',resolved_at=?,failure_category='interrupted_before_receipt' WHERE state='sending'",(iso(now()),))
    def alert_begin(self,key,route=ROUTE_OBSERVED_ACTIVITY):
        """Reserve the one logical alert for this key. False = already recorded (any state): do not send."""
        t=iso(now())
        with self.conn() as c:
            cur=c.execute("INSERT OR IGNORE INTO alerts(k,state,at,route,event_id,requested_at) VALUES(?,?,?,?,?,?)",
                          (key,"sending",t,route,alert_event_id(route,key),t))
            return cur.rowcount==1
    def alert_resolve(self,key,receipt=None,error=None):
        """Final state of a send. `at` stays the first attempt; resolved_at is the final timestamp."""
        receipt_id=None;category=None;status=None
        if error is not None:
            state="delivery_unknown_no_auto_retry";category,status=failure(error)
        else:
            rid=receipt.get("id") if isinstance(receipt,dict) else None
            if rid:state="delivered";receipt_id=str(rid)[:64];status=200
            else:state="delivery_unknown_no_auto_retry";category="missing_receipt_id";status=200
        with self.conn() as c:
            c.execute("UPDATE alerts SET state=?,receipt_id=?,resolved_at=?,failure_category=?,http_status=? WHERE k=?",
                      (state,receipt_id,iso(now()),category,status,key))
        return state,category
    def alert_ledger(self,limit=100):
        with self.conn() as c:
            return [dict(zip(ALERT_FIELDS,r)) for r in c.execute("SELECT "+",".join(ALERT_FIELDS)+" FROM alerts ORDER BY requested_at DESC,k LIMIT ?",(int(limit),))]
