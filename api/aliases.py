"""Channel alias library endpoints.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.alias_library import report as alias_report, apply as apply_alias_suggestions, reject as reject_alias, edit_batch as edit_alias_batch
from core.alias_transfer import export as export_aliases, transfer as transfer_aliases, MAX_BYTES as MAX_ALIAS_BYTES
from core.channel_groups import Conflict as ChannelGroupConflict
from fastapi import Request, HTTPException, APIRouter
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
import csv
import json, re
from api.shared import channel_group_body
router=APIRouter()

@router.get('/api/channel-groups/aliases/export')
def channel_alias_export(fmt: str='json'):
    try:
        data=export_aliases(main.channel_groups,fmt)
        return Response(data,media_type='application/json' if fmt=='json' else 'text/csv',
                        headers={'Content-Disposition':f'attachment; filename="epg-aliases.{fmt}"'})
    except ValueError as exc: raise HTTPException(400,str(exc))

@router.post('/api/channel-groups/aliases/import-preview')
@router.post('/api/channel-groups/aliases/import-apply')
async def channel_alias_import(request: Request,fmt: str='json',token: str=''):
    payload=bytearray()
    async for chunk in request.stream():
        if len(payload)+len(chunk)>MAX_ALIAS_BYTES: raise HTTPException(413,'Файл больше 4 МиБ')
        payload.extend(chunk)
    try:
        preview=request.url.path.endswith('/import-preview')
        if not preview:
            if not re.fullmatch(r'[0-9a-f]{64}',token): raise ValueError('Требуется предварительная проверка')
            main.disk_guard(main.settings())
        return await run_in_threadpool(transfer_aliases,main.channel_groups,bytes(payload),fmt,tuple(main.REGISTRY),
                                       token=None if preview else token)
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError,csv.Error,RecursionError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))

@router.get('/api/channel-groups/aliases')
def channel_alias_library():
    return alias_report(main.channel_groups)

@router.post('/api/channel-groups/aliases/apply')
async def channel_alias_apply(request: Request):
    data=await channel_group_body(request)
    try:
        main.disk_guard(main.settings())
        return await run_in_threadpool(apply_alias_suggestions,main.channel_groups,data)
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))

@router.post('/api/channel-groups/aliases/edit-preview')
@router.post('/api/channel-groups/aliases/edit-batch')
async def channel_alias_edit_batch(request: Request):
    data=await channel_group_body(request)
    try:
        preview=request.url.path.endswith('/edit-preview')
        if not preview: main.disk_guard(main.settings())
        return await run_in_threadpool(edit_alias_batch,main.channel_groups,data,tuple(main.REGISTRY),preview=preview)
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))

@router.post('/api/channel-groups/aliases/reject')
async def channel_alias_reject(request: Request):
    data=await channel_group_body(request)
    try:
        main.disk_guard(main.settings())
        return await run_in_threadpool(reject_alias,main.channel_groups,data)
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))
