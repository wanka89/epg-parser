"""Quality, diagnostics and per-source history endpoints.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.channel_regions import CITIES, channel_link
from core.picons import ID
from datetime import timezone
from fastapi import Request, HTTPException, APIRouter
import re
from api.shared import enabled, picon_json
router=APIRouter()

@router.get('/api/quality')
def quality_report():
    c=main.settings()
    return {name:main.quality.report(name,c['sources'][name]) for name in main.REGISTRY}
@router.get('/api/channel-diagnostics/{name}')
def channel_diagnostics(name: str):
    if name not in main.REGISTRY: raise HTTPException(404,'Unknown source')
    cfg=main.settings()['sources'][name]
    assignments=main.regions.all() if name=='yandex' else {}
    return {'source':name,'region':str(cfg.get('region','')),'timezone':cfg['timezone'],
            'cities':CITIES if name=='yandex' else [],'channels':main.progress.current_diagnostics(name,cfg,assignments)}

@router.post('/api/channel-retry')
async def retry_channels(request: Request):
    data=await picon_json(request)
    ids=data.get('ids',[])
    if not isinstance(ids,list) or not 1<=len(ids)<=50 or any(not isinstance(cid,str) or not re.fullmatch(r'[0-9]{1,12}',cid) for cid in ids):
        raise HTTPException(400,'Выберите от 1 до 50 каналов')
    if 'yandex' not in enabled(): raise HTTPException(409,'Источник Яндекс выключен')
    cfg=main.settings()['sources']['yandex']
    rows={r['id']:r for r in main.progress.current_diagnostics('yandex',cfg,main.regions.all())}
    selected=[cid for cid in dict.fromkeys(ids) if cid in rows and rows[cid]['retry_ready'] and rows[cid]['status'] not in ('complete','cached')]
    if not selected: raise HTTPException(409,'Нет проблемных каналов, готовых к повторной попытке')
    if not main.launch(['yandex'],manual=True,target=selected): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    return {'started':True,'selected':len(selected),'deferred':len(set(ids))-len(selected)}

@router.put('/api/channel-region/{cid}')
async def set_channel_region(cid: str,request: Request):
    data=await picon_json(request)
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        # Remember the catalogue path if known, without guessing a slug.
        if not data.get('url') and data.get('region'):
            cfg=main.settings()['sources']['yandex']
            old=main.regions.all().get(cid,{})
            row=main.progress.saved_links('yandex').get(cid,{})
            url=old.get('url') or row.get('url','')
            if url: data['url']=channel_link(url,cid)[1]
        return main.regions.set(cid,data)
    except (ValueError,TypeError,AttributeError) as exc: raise HTTPException(400,str(exc))
    finally: main.lock.release()

@router.post('/api/channel-refresh/{cid}')
def refresh_channel(cid: str):
    if not re.fullmatch(r'[0-9]{1,12}',cid): raise HTTPException(400,'Invalid channel ID')
    if 'yandex' not in enabled(): raise HTTPException(409,'Источник Яндекс выключен')
    if main.regions.all().get(cid,{}).get('excluded'): raise HTTPException(409,'Канал исключён из сбора')
    if not main.launch(['yandex'],manual=True,target=cid): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    return {'started':True}

@router.get('/api/history/{name}')
def source_history(name: str, limit: int=20):
    if name not in main.REGISTRY: raise HTTPException(404,'Unknown source')
    return main.quality.history(name,limit)
