"""Channel list and channel-group operations.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.auto_merge import preview as preview_auto_merge, apply as apply_auto_merge, periodic_status, duplicate_diagnostics, periodic_attempt
from core.channel_groups import Conflict as ChannelGroupConflict
from core.channel_lookup import lookup as lookup_channel
from core.group_audit import run as run_group_audit, report as group_audit_report
from core.group_guard import holds
from core.group_quality import view as group_quality_view
from core.merge_statistics import report as merge_statistics
from core.quality_history import report as quality_history_report
from core.schedule_quality import recommend as recommend_schedule_quality
from fastapi import Request, HTTPException, APIRouter
from starlette.concurrency import run_in_threadpool
import json
from api.shared import channel_group_body, channel_logo_view, enabled
router=APIRouter()

@router.get('/api/channels')
def channels():
    with main.store.db() as c: rows=c.execute('SELECT id,source,name,logo,name_verified FROM channels ORDER BY id').fetchall()
    allowed=enabled()
    size=main.picon_output.size()
    return [{'id':r[0],'source':r[1],'name':r[2],**channel_logo_view(r[0],r[3],size),
             'name_verified':bool(r[4])} for r in rows if r[1] in allowed]


def channel_group_view(group,allowed):
    size=main.picon_output.size()
    return {**group,'members':[{**m,**channel_logo_view(m['id'],m['logo'],size),
            'enabled':m['source'] in allowed} for m in group['members']]}

@router.get('/api/channel-groups')
def get_channel_groups():
    allowed=enabled()
    with main.store.db() as db:
        db.execute('BEGIN')
        held=holds(db)
        return {'channels':[{**channel_group_view(g,allowed),'hold':held.get(g['id']),**group_quality_view(db,g)} for g in main.channel_groups._list(db)]}

@router.get('/api/channel-groups/audit')
def get_group_audit():
    return group_audit_report(main.channel_groups,main.settings())

@router.post('/api/channel-groups/audit')
def check_group_audit():
    if not main.lock.acquire(blocking=False):
        raise HTTPException(409,'Дождитесь завершения сбора или другой операции')
    try:
        if not main.duplicate_scan_lock.acquire(blocking=False):
            raise HTTPException(409,'Поиск или контроль уже выполняется')
        try:
            cfg=main.settings()
            main.disk_guard(cfg)
            run_group_audit(main.channel_groups,cfg,force=True,cancelled=lambda:main.stop.is_set() or main.settings()!=cfg)
            return group_audit_report(main.channel_groups,main.settings())
        except main.StorageFailure as exc: raise HTTPException(503,str(exc))
        finally: main.duplicate_scan_lock.release()
    finally: main.lock.release()

@router.get('/api/channel-groups/duplicates')
def channel_duplicates(q: str=''):
    if len(q)>160: raise HTTPException(400,'Слишком длинный поиск')
    if not main.duplicate_scan_lock.acquire(blocking=False):
        raise HTTPException(409,'Поиск дубликатов уже выполняется')
    try:
        return duplicate_diagnostics(main.channel_groups,main.settings(),q)
    finally:
        main.duplicate_scan_lock.release()

@router.get('/api/channel-groups/merge-plan')
def channel_merge_plan():
    if not main.duplicate_scan_lock.acquire(blocking=False): raise HTTPException(409,'Поиск уже выполняется')
    try:
        cfg=main.settings()
        return {**preview_auto_merge(main.channel_groups,cfg),'periodic_enabled':cfg.get('auto_channel_merge') is True,
                'periodic_last':periodic_status(main.channel_groups),'periodic_attempt':main.state.get('auto_merge_attempt') or periodic_attempt(main.channel_groups),
                'statistics':merge_statistics(main.channel_groups,cfg,main.REGISTRY)}
    finally: main.duplicate_scan_lock.release()

@router.get('/api/channel-groups/quality-history')
def channel_quality_history(group_id: str|None=None,changes_only: bool=False,before: int|None=None,limit: int=50):
    try:
        return quality_history_report(main.channel_groups,group_id,changes_only=changes_only,before=before,limit=limit)
    except ValueError as exc:
        raise HTTPException(400,str(exc))


@router.get('/api/channel-groups/merge-history')
def channel_merge_history():
    return {'items':main.channel_groups.merge_history()}

@router.put('/api/channel-groups/exclusions')
async def channel_merge_exclusions(request: Request):
    data=await channel_group_body(request)
    try: return {'exclusions':await run_in_threadpool(main.channel_groups.exclude,data)}
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))

@router.post('/api/channel-groups/merge-batch')
async def channel_merge_batch(request: Request):
    data=await channel_group_body(request)
    if not main.duplicate_scan_lock.acquire(blocking=False): raise HTTPException(409,'Поиск уже выполняется')
    try:
        result=await run_in_threadpool(apply_auto_merge,main.channel_groups,main.settings(),data)
        return {'channels':[channel_group_view(g,enabled()) for g in result]}
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    finally: main.duplicate_scan_lock.release()

@router.post('/api/channel-groups/merge-history/{operation_id}/undo')
async def channel_merge_undo(operation_id: int):
    try:
        result=await run_in_threadpool(main.channel_groups.undo_merge,operation_id)
        return {'channels':[channel_group_view(g,enabled()) for g in result]}
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except KeyError: raise HTTPException(404,'Операция не найдена')
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))

@router.get('/api/channel-groups/lookup')
def channel_lookup(name: str='',tvg_id: str=''):
    try:
        return lookup_channel(main.channel_groups,name,tvg_id)
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))

@router.put('/api/channel-groups/{group_id}')
async def edit_channel_group(group_id: str,request: Request):
    body=await request.body()
    if len(body)>65536: raise HTTPException(400,'Слишком большой запрос')
    try:
        data=json.loads(body)
        group=await run_in_threadpool(main.channel_groups.update,group_id,data,tuple(main.REGISTRY))
        return channel_group_view(group,enabled())
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except KeyError: raise HTTPException(404,'Канал не найден')
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))


@router.post('/api/channel-groups/schedule-quality')
async def channel_schedule_quality(request: Request):
    data=await channel_group_body(request)
    try:
        return await run_in_threadpool(recommend_schedule_quality,main.channel_groups,data,main.settings())
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))

@router.post('/api/channel-groups/merge')
async def merge_channel_groups(request: Request):
    data=await channel_group_body(request)
    try:
        group=await run_in_threadpool(main.channel_groups.merge,data)
        return channel_group_view(group,enabled())
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))

@router.post('/api/channel-groups/{group_id}/split')
async def split_channel_group(group_id: str,request: Request):
    data=await channel_group_body(request)
    try:
        groups=await run_in_threadpool(main.channel_groups.split,group_id,data)
        allowed=enabled()
        return {'channels':[channel_group_view(g,allowed) for g in groups]}
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except KeyError: raise HTTPException(404,'Канал не найден')
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
