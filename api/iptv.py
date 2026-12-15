"""IPTV playlist endpoints.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.channel_groups import Conflict as ChannelGroupConflict
from core.iptv_playlists import parse as parse_playlist, MAX_BYTES as MAX_PLAYLIST_BYTES
from fastapi import Request, HTTPException, APIRouter
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from urllib.parse import quote
import re
from api.shared import channel_group_body, export_base, playlist_json, prepare_iptv_epg
router=APIRouter()

@router.get('/api/iptv/playlists')
def iptv_list():
    return playlist_json({'playlists':main.playlists.list()})

@router.post('/api/iptv/import-preview')
@router.post('/api/iptv/import')
async def iptv_import(request: Request,name: str='',token: str=''):
    payload=bytearray()
    async for chunk in request.stream():
        if len(payload)+len(chunk)>MAX_PLAYLIST_BYTES: raise HTTPException(413,'Файл больше 4 МиБ')
        payload.extend(chunk)
    try:
        if request.url.path.endswith('/import-preview'):
            return playlist_json(await run_in_threadpool(parse_playlist,bytes(payload)))
        if not re.fullmatch(r'[0-9a-f]{64}',token): raise ValueError('Требуется предварительная проверка')
        main.disk_guard(main.settings())
        return playlist_json(await run_in_threadpool(main.playlists.save,name,bytes(payload),token))
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))

@router.get('/api/iptv/playlists/{playlist_id}')
def iptv_detail(playlist_id: str):
    try: return playlist_json(main.playlists.detail(playlist_id))
    except KeyError: raise HTTPException(404,'Плейлист не найден')

@router.get('/api/iptv/playlists/{playlist_id}/matches')
def iptv_matches(playlist_id: str):
    try: return playlist_json(main.playlist_matches.report(playlist_id))
    except KeyError: raise HTTPException(404,'Плейлист не найден')

@router.post('/api/iptv/playlists/{playlist_id}/matches/automatic')
def iptv_match_automatic(playlist_id: str):
    try:
        main.disk_guard(main.settings())
        return playlist_json(main.playlist_matches.automatic(playlist_id))
    except KeyError: raise HTTPException(404,'Плейлист не найден')
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))

@router.put('/api/iptv/playlists/{playlist_id}/matches')
async def iptv_match_edit(playlist_id: str,request: Request):
    data=await channel_group_body(request)
    try:
        main.disk_guard(main.settings())
        return playlist_json(await run_in_threadpool(main.playlist_matches.edit,playlist_id,data))
    except KeyError: raise HTTPException(404,'Плейлист не найден')
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))

@router.post('/api/iptv/playlists/{playlist_id}/matches/confirm-names')
def iptv_confirm_names(playlist_id: str):
    try:
        main.disk_guard(main.settings())
        return playlist_json(main.playlist_matches.automatic(playlist_id,include_names=True))
    except KeyError: raise HTTPException(404,'Плейлист не найден')
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))

@router.get('/api/iptv/playlists/{playlist_id}/epg')
def iptv_epg_report(playlist_id: str,request: Request):
    try:
        result=main.playlist_epg.report(playlist_id,main.settings(),tuple(main.REGISTRY))
        slug=main.playlists.slug(playlist_id)
        base=export_base(request)+'/epg/profiles/'+quote(slug,safe='')+'.xml'
        return playlist_json({**result,'slug':slug,'xml_url':base,'gzip_url':base+'.gz'})
    except KeyError: raise HTTPException(404,'Плейлист не найден')

@router.put('/api/iptv/playlists/{playlist_id}/epg')
async def iptv_epg_options(playlist_id: str,request: Request):
    data=await channel_group_body(request)
    try:
        main.disk_guard(main.settings())
        return playlist_json(await run_in_threadpool(main.playlist_epg.update,playlist_id,data,main.settings()))
    except KeyError: raise HTTPException(404,'Плейлист не найден')
    except ChannelGroupConflict as exc: raise HTTPException(409,str(exc))
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))

@router.get('/epg/iptv/{playlist_id}.xml')
@router.get('/epg/iptv/{playlist_id}.xml.gz')
def iptv_epg_xml(playlist_id: str,request: Request):
    compressed=request.url.path.endswith('.gz')
    try:
        data=main.export_cache.get(lambda:prepare_iptv_epg(request,playlist_id),compressed=compressed)
        return Response(data,media_type='application/gzip' if compressed else 'application/xml',
                        headers={'Cache-Control':'no-cache'})
    except KeyError: raise HTTPException(404,'Плейлист не найден')

@router.get('/api/iptv/playlists/{playlist_id}/original')
def iptv_original(playlist_id: str):
    try:
        return Response(main.playlists.original(playlist_id),media_type='application/octet-stream',
            headers={'Cache-Control':'no-store','Content-Disposition':'attachment; filename="playlist.m3u8"',
                     'X-Content-Type-Options':'nosniff'})
    except KeyError: raise HTTPException(404,'Плейлист не найден')

@router.delete('/api/iptv/playlists/{playlist_id}')
def iptv_delete(playlist_id: str):
    try:
        main.disk_guard(main.settings())
        return playlist_json(main.playlists.delete(playlist_id))
    except KeyError: raise HTTPException(404,'Плейлист не найден')
    except main.StorageFailure as exc: raise HTTPException(503,str(exc))
