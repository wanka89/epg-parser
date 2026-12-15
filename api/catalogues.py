"""Source catalogue endpoints.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.catalogues import bundled_channels, bundled_snapshot, validate_rows, MAX_BYTES as MAX_CATALOGUE_BYTES
from core.models import StopSource
from dataclasses import asdict
from datetime import date
from fastapi import Request, HTTPException, APIRouter
from fastapi.responses import Response
import json
from api.shared import enabled
router=APIRouter()

def catalogue_module(name):
    if name not in main.REGISTRY: raise HTTPException(404,'Unknown source')
    module,meta=main.REGISTRY[name]
    if meta.get('catalogue_mode') not in ('independent','grouped'):
        raise HTTPException(404,'Catalogue not supported')
    return module,meta,main.settings()['sources'][name]

@router.get('/api/catalogues/{name}')
def get_catalogue(name: str, summary: bool=False):
    module,meta,cfg=catalogue_module(name)
    result=main.catalogues.get(name,cfg)
    if not result['channels']:
        seed=bundled_snapshot(module,cfg)
        if seed is not None:
            rows=validate_rows(seed['channels'],getattr(module,'validate_catalogue_channel',None))
            result.update(channels=[asdict(ch) for ch in rows],origin='bundled',updated_at=seed.get('updated_at'))
    rows=main.catalogues.enrich(name,result['channels'])
    result['channels']=[asdict(ch) for ch in rows]
    result['mode']=meta['catalogue_mode']
    result['count']=len(rows)
    result['verified_names']=sum(ch.name_verified for ch in rows)
    result['logos']=sum(bool(ch.logo) for ch in rows)
    if summary: del result['channels']
    return result

@router.get('/api/catalogues/{name}/download')
def download_catalogue(name: str):
    data=get_catalogue(name)
    return Response(json.dumps(data,ensure_ascii=False,indent=2),
                    media_type='application/json',
                    headers={'Content-Disposition':f'attachment; filename="{name}.channels.json"'})

@router.put('/api/catalogues/{name}')
async def import_catalogue(name: str,request: Request):
    if request.headers.get('content-type','').split(';')[0]!='application/json':
        raise HTTPException(415,'JSON required')
    raw=bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>MAX_CATALOGUE_BYTES: raise HTTPException(413,'Request too large')
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        module,meta,cfg=catalogue_module(name)
        if meta['catalogue_mode']!='independent':
            raise HTTPException(409,'Групповой источник получает каталог из ответа расписания')
        main.disk_guard(main.settings())
        rows=main.catalogues.import_snapshot(name,cfg,json.loads(raw),module.validate_catalogue_channel)
        return {'count':len(rows)}
    except (ValueError,TypeError,AttributeError) as exc: raise HTTPException(400,str(exc))
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,str(exc))
    finally: main.lock.release()

@router.post('/api/catalogues/{name}/refresh')
def refresh_catalogue(name: str):
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    source=None
    try:
        module,meta,cfg=catalogue_module(name)
        if not cfg.get('enabled'): raise HTTPException(409,'Источник выключен')
        main.disk_guard(main.settings())
        main.cancel.clear()
        main.state.update(running=True,current={'source':name,'name':'Обновление каталога','channel':None,'date':None})
        source=module.Source(cfg)
        if hasattr(source,'cancelled'): source.cancelled=main.halted
        if meta['catalogue_mode']=='grouped':
            rows=main.catalogues.save(name,cfg,source.channels(),'grouped',merge=True,seed=bundled_channels(module,cfg))
        else:
            rows=main.module_candidates(name,cfg,source,refresh=True)
        return {'count':len(rows)}
    except (StopSource,ValueError) as exc: raise HTTPException(502,str(exc))
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,str(exc))
    finally:
        try:
            if source is not None: source.close()
        finally:
            main.state.update(running=False,current=None)
            main.lock.release()
