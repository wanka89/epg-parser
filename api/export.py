"""XMLTV/gzip export endpoints and export selection settings.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.export_selection import validate_selection, included
from dataclasses import replace
from fastapi import Request, HTTPException, APIRouter
from fastapi.responses import Response
import json
from api.shared import channel_logo_view, export_context, picon_json, prepare_export, validate_export_base
router=APIRouter()

def export_xml(request):
    return main.export_cache.get(lambda: prepare_export(request),compressed=False)

@router.get('/epg.xml')
def xml(request: Request):
    return Response(export_xml(request),media_type='application/xml',headers={'Cache-Control':'no-cache'})
@router.get('/epg.xml.gz')
def zipped(request: Request):
    return Response(main.export_cache.get(lambda: prepare_export(request),compressed=True),
                    media_type='application/gzip',headers={'Cache-Control':'no-cache'})
@router.get('/api/export')
def export_info(request: Request):
    cfg,active,selection=export_context()
    configured=cfg.get('export_base_url','')
    base=configured or str(request.base_url).rstrip('/')
    with main.store.db() as db:
        rows=[cid for cid,source in db.execute('SELECT id,source FROM channels')
              if source in main.REGISTRY and included(cid,source,active,selection)]
    local=sum(bool(main.picons.get(cid)[0]) for cid in rows)
    return {'base_url':configured,'effective_base_url':base,
            'xml_url':base+'/epg.xml','gzip_url':base+'/epg.xml.gz',
            'channels':len(rows),'local_icons':local,'missing_icons':len(rows)-local}

@router.get('/api/export/selection')
def export_selection():
    cfg,active,selection=export_context()
    sources={name:{'id':name,'title':meta['title'],'collection_enabled':name in active,
                   'total':0,'included':0} for name,(_,meta) in main.REGISTRY.items()}
    with main.store.db() as db:
        rows=db.execute('SELECT id,source,name,name_verified FROM channels ORDER BY name COLLATE NOCASE,id').fetchall()
    result=[]
    size=main.picon_output.size()
    for cid,source,name,verified in rows:
        if source not in sources: continue
        selected=included(cid,source,active,selection)
        sources[source]['total']+=1
        sources[source]['included']+=int(selected)
        result.append({'id':cid,'source':source,'name':name,'name_verified':bool(verified),
                       'included':selected,**channel_logo_view(cid,'',size)})
    return {'selection':selection,'sources':list(sources.values()),'channels':result,
            'total':len(result),'included':sum(r['included'] for r in result)}

@router.put('/api/export/selection')
async def configure_export_selection(request: Request):
    if request.headers.get('content-type','').split(';')[0]!='application/json':
        raise HTTPException(415,'JSON required')
    raw=bytearray()
    async for chunk in request.stream():
        if len(raw)+len(chunk)>1024*1024: raise HTTPException(413,'Selection too large')
        raw.extend(chunk)
    try:
        data=json.loads(raw)
        if not isinstance(data,dict) or set(data)!={'selection'}: raise ValueError('Invalid selection request')
        selection=validate_selection(data['selection'],main.REGISTRY)
    except (ValueError,TypeError) as exc: raise HTTPException(400,str(exc))
    with main.config_lock:
        cfg=json.loads(main.CONFIG.read_text()); cfg['export_selection']=selection
        tmp=main.CONFIG.with_suffix('.tmp')
        tmp.write_text(json.dumps(cfg,ensure_ascii=False,indent=2)); tmp.replace(main.CONFIG)
    return export_selection()

@router.put('/api/export')
async def configure_export(request: Request):
    data=await picon_json(request)
    try: base=validate_export_base(data.get('base_url'))
    except ValueError as exc: raise HTTPException(400,str(exc))
    with main.config_lock:
        cfg=json.loads(main.CONFIG.read_text()); cfg['export_base_url']=base
        tmp=main.CONFIG.with_suffix('.tmp')
        tmp.write_text(json.dumps(cfg,ensure_ascii=False,indent=2)); tmp.replace(main.CONFIG)
    return export_info(request)
