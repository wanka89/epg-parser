"""Programme guide endpoints.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.group_routing import GroupRouter, routing_enabled
from datetime import datetime, timedelta, date, timezone
from fastapi import HTTPException, APIRouter
import time
from api.shared import enabled
router=APIRouter()

def guide_snapshot(cfg,ids):
    router=GroupRouter(main.channel_groups,cfg,main.REGISTRY,targets=ids) if routing_enabled(cfg) else None
    return main.store.snapshot(cfg.get('archive_days',7),router=router,corrected=True)[1]

@router.get('/api/programmes')
def programmes(channel: str):
    cfg=main.settings()
    if channel.split('.')[0] not in main.REGISTRY or not cfg['sources'].get(channel.split('.')[0],{}).get('enabled'): return []
    return [{'start':r[1],'stop':r[2],'title':r[3],'description':r[4],'category':r[5],'subtitle':r[6],'episode':r[7],'rating':r[8],'image':r[9]} for r in guide_snapshot(cfg,[channel]) if r[0]==channel]
@router.get('/api/guide')
def guide(day: date, ids: str):
    requested=list(dict.fromkeys(ids.split(',')))
    if len(requested)>8 or len(ids)>1024: raise HTTPException(400,'Up to 8 channels')
    start=datetime.combine(day,datetime.min.time(),timezone.utc).isoformat()
    end=(datetime.fromisoformat(start)+timedelta(days=1)).isoformat()
    cfg=main.settings()
    allowed={s for s in main.REGISTRY if cfg['sources'].get(s,{}).get('enabled')}
    rows=guide_snapshot(cfg,requested)
    return [{'channel':r[0],'start':r[1],'stop':r[2],'title':r[3],'description':r[4],
             'category':r[5],'subtitle':r[6],'episode':r[7],'rating':r[8],'image':r[9]}
            for r in rows if r[0] in requested and r[0].split('.')[0] in allowed
            and r[1]<end and (r[1]>=start or (r[2] and r[2]>start))]
