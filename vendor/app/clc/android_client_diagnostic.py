"""Volatile client metadata; no broker reason, IO, task or public channel."""
from collections import deque
from contextvars import ContextVar
import contextlib, time, re
_owner=ContextVar('android_admission_owner',default=None)
_events=deque(maxlen=64)
TTL=300.
@contextlib.contextmanager
def owner_scope(owner):
    token=_owner.set(owner)
    try:yield
    finally:_owner.reset(token)
def _expire(now):
    while _events and now-_events[0][0]>=TTL:_events.popleft()
def record(stage,category,duration,request_id,available):
    try:
        owner=_owner.get()
        if type(owner) is not tuple or len(owner)!=2 or any(type(x) is not str or not 1<=len(x)<=200 for x in owner):return
        if stage not in {'prepare','connect','peer','send','receive','frame','json','schema','complete'}:return
        if category not in {'client','timeout','eof','frame','peer','schema','socket','success'}:return
        if type(request_id) is not str or re.fullmatch('[a-f0-9]{32}',request_id) is None:return
        now=time.monotonic();_expire(now)
        event={'stage':stage,'class':category,'duration_ms':max(0,min(1000000,int(duration*1000))),
               'request_id':request_id,'reason_available':False}
        if type(available) is bool:event['available']=available
        _events.append((now,owner,event))
    except Exception:pass

def status(owner):
    try:
        _expire(time.monotonic())
        return {'reason_available':False,'retention_seconds':300,'events':[dict(e) for _,o,e in _events if o==owner]}
    except Exception:return {'reason_available':False,'events':[]}
