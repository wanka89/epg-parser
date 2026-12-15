"""Cross-domain HTTP helpers shared by the api routers.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.alias_export import AliasExport
from core.export_selection import current_selection, included
from core.group_routing import GroupRouter, routing_enabled
from core.images import image_url
from core.store import archive_cutoff
from datetime import datetime, timezone
from fastapi import Request, HTTPException, APIRouter
from fastapi.responses import JSONResponse
from urllib.parse import urlsplit
import json, html
router=APIRouter()

def esc(s): return html.escape(str(s))
def enabled(): return {k for k,v in main.settings()['sources'].items() if k in main.REGISTRY and v.get('enabled')}
def export_base(request):
    return main.settings().get('export_base_url','') or str(request.base_url).rstrip('/')

def export_context():
    cfg=main.settings()
    active={k for k,v in cfg['sources'].items() if k in main.REGISTRY and v.get('enabled')}
    return cfg,active,current_selection(cfg,main.REGISTRY)

def prepare_export(request):
    cfg,active,selection=export_context()
    base=cfg.get('export_base_url','') or str(request.base_url).rstrip('/')
    days=cfg.get('archive_days',7)
    now=datetime.now(timezone.utc)
    sources=set(main.REGISTRY)
    output_size=main.picon_output.size()
    key=(base,output_size,tuple(sorted(sources)),tuple(sorted(active)),
         json.dumps(selection,sort_keys=True),days,archive_cutoff(days,now),routing_enabled(cfg),
         tuple(sorted((s, str(v.get('region','')),v['timezone'],v['interval_hours']) for s,v in cfg['sources'].items() if s in sources)))
    def build():
        router=GroupRouter(main.channel_groups,cfg,sources,now) if routing_enabled(cfg) else None
        raw=main.store.xml(sources,lambda cid: export_picon(base,cid,output_size),remote_channel_icons=False,
                         channel_filter=lambda cid,source: included(cid,source,active,selection),
                         archive_days=days,now=now,router=router,alias_export=AliasExport(main.channel_groups,sources))
        return raw,router.expires_at if router else None
    return key,build
def channel_logo_view(cid,remote,size):
    info=main.picons.describe(cid)
    if info['picon_revision']:
        info['picon_revision']+='-'+str(size[0])+'x'+str(size[1])
    remote='' if info['picon_kind']=='library' else image_url(remote)
    return {**info,'logo':info['picon'] or remote,'remote_logo':remote}


# IPTV files are local data; never fetch URLs from uploaded playlists.
def playlist_json(data):
    return JSONResponse(data,headers={'Cache-Control':'no-store'})

def prepare_standalone_epg(request,pid):
    cfg=main.settings();now=datetime.now(timezone.utc);base=cfg.get('export_base_url','') or str(request.base_url).rstrip('/')
    output_size=main.picon_output.size()
    context=('standalone',pid,base,output_size,archive_cutoff(0,now),json.dumps(cfg,sort_keys=True),tuple(sorted(main.REGISTRY)))
    return context,lambda:main.standalone_epg.xml(pid,cfg,tuple(main.REGISTRY),now,lambda cid:export_picon(base,cid,output_size))


def prepare_named_profile(request,ref):
    # Both profile types share the readable namespace. Canonical cache keys
    # are still the internal UUID + type, including for the legacy endpoints.
    with main.store.db() as db:
        db.execute('BEGIN')
        try: pid=main.standalone_epg._resolve(db,ref)
        except KeyError:
            pid=main.playlists.resolve_path(db,ref)
            kind='iptv'
        else: kind='standalone'
    return prepare_iptv_epg(request,pid) if kind=='iptv' else prepare_standalone_epg(request,pid)


def prepare_iptv_epg(request,pid):
    cfg=main.settings();now=datetime.now(timezone.utc);base=cfg.get('export_base_url','') or str(request.base_url).rstrip('/')
    # The database revision covers both assignments and per-playlist options.
    output_size=main.picon_output.size()
    context=('iptv',pid,base,output_size,archive_cutoff(0,now),json.dumps(cfg,sort_keys=True),tuple(sorted(main.REGISTRY)))
    return context,lambda:main.playlist_epg.xml(pid,cfg,tuple(main.REGISTRY),now,lambda cid:export_picon(base,cid,output_size))

async def channel_group_body(request):
    body=await request.body()
    if len(body)>65536: raise HTTPException(400,'Слишком большой запрос')
    try: return json.loads(body)
    except (ValueError,TypeError) as exc: raise HTTPException(400,'Некорректный JSON') from exc
def export_picon(base,cid,output_size):
    path,kind=main.picons.get(cid)
    if not path: return ''
    try: revision=path.stat().st_mtime_ns
    except FileNotFoundError: return ''
    token=path.stem if kind=='library' else str(revision)
    return base.rstrip('/')+'/picons/'+cid+'.png?v='+token+'-'+str(output_size[0])+'x'+str(output_size[1])

def validate_export_base(value):
    if not isinstance(value,str): raise ValueError('URL required')
    value=value.strip().rstrip('/')
    if not value: return ''
    if len(value)>1024 or any(ord(c)<33 or c in '\\<>"' for c in value):
        raise ValueError('Invalid URL')
    parts=urlsplit(value)
    if (parts.scheme not in ('http','https') or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment or '?' in value or '#' in value
            or parts.port==0):
        raise ValueError('Enter an HTTP(S) base URL without credentials, query or fragment')
    return value

async def picon_json(request,max_bytes=65536):
    if request.headers.get('content-type','').split(';')[0]!='application/json':
        raise HTTPException(415,'JSON required')
    raw=bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>max_bytes: raise HTTPException(413,'Request too large')
    try:
        value=json.loads(raw)
        if not isinstance(value,dict): raise ValueError()
        return value
    except (ValueError,TypeError): raise HTTPException(400,'Invalid JSON')
