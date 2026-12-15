"""Standalone EPG profile endpoints.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.channel_groups import Conflict as ChannelGroupConflict
from core.iptv_playlists import MAX_BYTES as MAX_PLAYLIST_BYTES
from core.profile_import import preview as preview_profile_import
from fastapi import Request, HTTPException, APIRouter
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from urllib.parse import quote
import json
from api.shared import channel_group_body, export_base, playlist_json, prepare_named_profile
router=APIRouter()

@router.get('/api/epg/profiles')
def standalone_list():
    return playlist_json({'profiles':main.standalone_epg.list()})


@router.post('/api/epg/profiles')
async def standalone_create(request: Request):
    data=await channel_group_body(request)
    try:
        if not isinstance(data,dict) or set(data)!={'name'}: raise ValueError('Укажите название')
        main.disk_guard(main.settings())
        return playlist_json(await run_in_threadpool(main.standalone_epg.create,data['name']))
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))


@router.get('/api/epg/profiles/{profile_id}')
def standalone_report(profile_id: str,request: Request):
    try:
        result=main.standalone_epg.report(profile_id,main.settings(),tuple(main.REGISTRY))
        base=export_base(request)+'/epg/profiles/'+quote(result['slug'],safe='')+'.xml'
        return playlist_json({**result,'xml_url':base,'gzip_url':base+'.gz'})
    except KeyError: raise HTTPException(404,'Профиль не найден')


@router.post('/api/epg/profiles/{profile_id}/import-preview')
async def standalone_import_preview(profile_id: str,request: Request,revision: int):
    payload=bytearray()
    async for chunk in request.stream():
        if len(payload)+len(chunk)>MAX_PLAYLIST_BYTES: raise HTTPException(413,'Файл больше 4 МиБ')
        payload.extend(chunk)
    try:
        return playlist_json(await run_in_threadpool(preview_profile_import,main.standalone_epg,profile_id,bytes(payload),revision))
    except KeyError: raise HTTPException(404,'Профиль не найден')
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))


@router.put('/api/epg/profiles/{profile_id}')
async def standalone_update(profile_id: str,request: Request):
    # Bounded streaming body for up to 2000 output IDs.
    payload=bytearray()
    async for chunk in request.stream():
        if len(payload)+len(chunk)>2*1024*1024: raise HTTPException(413,'Слишком большой профиль')
        payload.extend(chunk)
    try:
        data=json.loads(payload)
        main.disk_guard(main.settings())
        return playlist_json(await run_in_threadpool(main.standalone_epg.update,profile_id,data,main.settings()))
    except KeyError: raise HTTPException(404,'Профиль не найден')
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))


@router.delete('/api/epg/profiles/{profile_id}')
def standalone_delete(profile_id: str,revision: int):
    try:
        main.disk_guard(main.settings())
        return playlist_json(main.standalone_epg.delete(profile_id,revision))
    except KeyError: raise HTTPException(404,'Профиль не найден')
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))


@router.get('/epg/profiles/{profile_id}.xml')
@router.get('/epg/profiles/{profile_id}.xml.gz')
def standalone_xml(profile_id: str,request: Request):
    compressed=request.url.path.endswith('.gz')
    try:
        data=main.export_cache.get(lambda:prepare_named_profile(request,profile_id),compressed=compressed)
        return Response(data,media_type='application/gzip' if compressed else 'application/xml',
                        headers={'Cache-Control':'no-cache'})
    except KeyError: raise HTTPException(404,'Профиль не найден')
