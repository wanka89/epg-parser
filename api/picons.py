"""Picon endpoints and picon collection jobs.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.models import StopSource, ChannelUnavailable, ScheduleUnavailable
from core.picon_assignments import change as change_picon_assignment, batch_change as batch_picon_assignment, AssignmentConflict
from core.picon_health import audit as audit_picon_health, restore as restore_picon_health
from core.picon_import import import_images, MAX_UPLOAD as MAX_PICON_IMPORT
from core.picon_matching import report as picon_match_report, bulk_preview as picon_bulk_preview
from core.picon_processing import profile as validate_picon_profile, is_current as picon_is_current
from core.picon_storage import optimize as optimize_picon_storage
from core.picons import Picons, MAX_BYTES, ID
from core.progress import collection_scope
from datetime import datetime, timedelta, date, timezone
from fastapi import Request, HTTPException, APIRouter
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
import json, sqlite3
from api.shared import enabled
from api.channels import channels
router=APIRouter()

def known_channel(cid):
    if not ID.fullmatch(cid) or cid.split('.')[0] not in main.REGISTRY: raise HTTPException(404,'Unknown channel')
    with main.store.db() as c:
        row=c.execute('SELECT id FROM channels WHERE id=?',(cid,)).fetchone()
    if not row: raise HTTPException(404,'Unknown channel')

@router.get('/picons/{cid}.png')
def picon_file(cid: str):
    known_channel(cid)
    path,_=main.picons.get(cid)
    if not path: raise HTTPException(404,'No local picon')
    try: raw=main.picon_output.render(path)
    except FileNotFoundError: raise HTTPException(404,'No local picon')
    except (ValueError,OSError) as exc: raise HTTPException(422,'Invalid local picon') from exc
    return Response(raw,media_type='image/png',headers={'Cache-Control':'no-cache','X-Content-Type-Options':'nosniff'})

@router.get('/api/picon-library')
def get_picon_library(q: str='',status: str='all',page: int=1,limit: int=50):
    try: return main.picon_library.report(q,status,page,limit)
    except ValueError as exc: raise HTTPException(400,str(exc))


@router.get('/api/picon-library/health')
def picon_library_health():
    return audit_picon_health(main.picons,main.channel_groups,enabled())


@router.post('/api/picon-library/restore-assigned')
async def restore_assigned_picons(request: Request):
    if request.headers.get('x-epg-upload')!='1': raise HTTPException(400,'Upload header required')
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings())
        return await run_in_threadpool(restore_picon_health,main.picons,main.picon_library,main.channel_groups,enabled())
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,'Ошибка восстановления пиконов') from exc
    finally: main.lock.release()


@router.post('/api/picon-library/optimize')
async def optimize_picon_library(request: Request):
    if request.headers.get('x-epg-upload')!='1': raise HTTPException(400,'Upload header required')
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        return await run_in_threadpool(optimize_picon_storage,main.picons,main.picon_library)
    except OSError as exc: raise HTTPException(507,'Ошибка оптимизации хранилища') from exc
    finally: main.lock.release()


@router.post('/api/picon-library/import')
async def import_picon_library(request: Request,filename: str):
    if request.headers.get('x-epg-upload')!='1': raise HTTPException(400,'Upload header required')
    if request.headers.get('content-type','').split(';')[0] not in ('image/png','application/zip','application/x-zip-compressed','application/octet-stream'):
        raise HTTPException(415,'PNG or ZIP required')
    if len(filename)>240: raise HTTPException(400,'Invalid filename')
    raw=bytearray()
    async for chunk in request.stream():
        if len(raw)+len(chunk)>MAX_PICON_IMPORT: raise HTTPException(413,'Maximum 64 MiB')
        raw.extend(chunk)
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings())
        return await run_in_threadpool(import_images,main.picon_library,filename,bytes(raw))
    except ValueError as exc: raise HTTPException(400,str(exc))
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,'Ошибка записи; ранее сохранённые PNG остаются в библиотеке') from exc
    finally: main.lock.release()


@router.get('/api/picon-library/images/{digest}.png')
def picon_library_image(digest: str,width: int|None=None,height: int|None=None):
    try:
        if width is None and height is None: raw=main.picon_library.image(digest)
        elif width is not None and height is not None: raw=main.picon_library.resized(digest,width,height)
        else: raise ValueError('Both dimensions required')
    except KeyError: raise HTTPException(404,'Пикон не найден')
    except ValueError as exc: raise HTTPException(400,str(exc))
    return Response(raw,media_type='image/png',headers={'Cache-Control':
                    'public, max-age=31536000, immutable' if width is None else 'no-store',
                    'X-Content-Type-Options':'nosniff'})


@router.get('/api/picon-library/provider/{cid}.png')
def picon_provider_preview(cid: str):
    known_channel(cid)
    # Never resolve through get(): a manual/library icon is not a
    # provider preview. Only read an existing local auto file.
    try: raw=main.picon_output.render(main.picons.path(cid,'auto'))
    except FileNotFoundError: raise HTTPException(404,'Провайдерский пикон отсутствует')
    except (ValueError,OSError) as exc: raise HTTPException(422,'Invalid local picon') from exc
    return Response(raw,media_type='image/png',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


@router.get('/api/picon-library/matches')
def get_picon_matches(q: str='',status: str='all',page: int=1,limit: int=25):
    try: return picon_match_report(main.picon_library,main.channel_groups,q,status,page,limit,picons=main.picons)
    except ValueError as exc: raise HTTPException(400,str(exc))


@router.get('/api/picon-library/bulk-preview')
def get_picon_bulk_preview(q: str='',status: str='all'):
    try: return picon_bulk_preview(main.picon_library,main.channel_groups,main.picons,q,status)
    except ValueError as exc: raise HTTPException(400,str(exc))


@router.post('/api/picon-library/assignments/batch')
async def batch_assign_picons(request: Request):
    data=await picon_json(request,max_bytes=512*1024)
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings())
        return await run_in_threadpool(batch_picon_assignment,main.picons,main.picon_library,main.channel_groups,data)
    except ValueError as exc: raise HTTPException(400,str(exc))
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,str(exc))
    finally: main.lock.release()


@router.put('/api/picon-library/assignments/{gid}')
async def assign_picon(gid: str,request: Request):
    data=await picon_json(request)
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings())
        return await run_in_threadpool(change_picon_assignment,main.picons,main.picon_library,main.channel_groups,gid,data)
    except AssignmentConflict as exc: raise HTTPException(409,str(exc))
    except KeyError: raise HTTPException(404,'Канал или изображение не найдены')
    except ValueError as exc: raise HTTPException(400,str(exc))
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,str(exc))
    finally: main.lock.release()


@router.get('/api/picons')
def picon_list():
    cfgs=main.settings()['sources']
    cfg=cfgs.get('yandex',{})
    attempts={}
    readiness={}
    for name in ('yandex','tricolor'):
        sc=cfgs.get(name,{})
        if not sc: continue
        attempts.update({cid:a for cid,a in main.picons.attempts(collection_scope(sc)).items() if cid.startswith(name+'.')})
        ready=bool(sc.get('enabled'))
        readiness[name]={'source_ready':ready,'download_ready':ready,'auto_picons':sc.get('auto_picons') is True}
    rows=channels()
    meta=main.picons.metadata(); current_profile=main.picons.profile(); backgrounds=main.picons.backgrounds()
    for row in rows:
        kind=row['picon_kind']
        processing=meta.get((row['id'],kind),{})
        row.update(kind=kind,processing=processing,background_override=backgrounds.get(row['id']),standard=bool(row['picon'] and (kind=='library' or picon_is_current(processing,current_profile))),**attempts.get(row['id'],{}))
    return {'channels':rows,'total':len(rows),'local':sum(bool(r['picon']) for r in rows),
            'coverage':{'assigned':sum(r['kind']=='library' for r in rows),
                        'assigned_missing':sum(r['kind']=='library' and not r['picon'] for r in rows),
                        'manual':sum(r['kind']=='manual' and bool(r['picon']) for r in rows),
                        'provider':sum(r['kind']=='auto' and bool(r['picon']) for r in rows),
                        'unassigned_missing':sum(r['kind']!='library' and not r['picon'] for r in rows)},
            'verified_names':sum(r['name_verified'] for r in rows),'profile':current_profile,
            'standard':sum(r['standard'] for r in rows),'output':main.picon_output.report(),'background':main.picons.background(),
            'custom_background':(main.picons.root/'custom-background.bin').is_file(),
            'source_ready':bool(cfg.get('enabled')),
            'download_ready':bool(cfg.get('enabled')),
            'auto_picons':cfg.get('auto_picons') is True,
            'download_sources':readiness,'job':main.picon_state.copy()}

@router.put('/api/picons/{cid}')
async def upload_picon(cid: str,request: Request):
    known_channel(cid)
    if request.headers.get('x-epg-upload')!='1': raise HTTPException(400,'Upload header required')
    if request.headers.get('content-type','').split(';')[0] not in ('image/png','image/jpeg','image/webp','application/octet-stream'):
        raise HTTPException(415,'PNG, JPEG or WebP required')
    data=bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data)>MAX_BYTES: raise HTTPException(413,'Maximum 2 MiB')
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings()); await run_in_threadpool(main.picons.save,cid,bytes(data))
    except ValueError as exc: raise HTTPException(400,str(exc))
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,str(exc))
    finally: main.lock.release()
    return {'picon':main.picons.url(cid)}

@router.delete('/api/picons/{cid}')
def delete_picon(cid: str,request: Request):
    known_channel(cid)
    if request.headers.get('x-epg-upload')!='1': raise HTTPException(400,'Upload header required')
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        if main.picons.get(cid)[1]=='library': raise HTTPException(409,'Снимите назначение в разделе подбора пиконов')
        main.picons.remove(cid)
    finally: main.lock.release()
    return {'removed':True}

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

@router.get('/api/picon-output')
def get_picon_output(): return main.picon_output.report()


@router.put('/api/picon-output')
async def set_picon_output(request: Request):
    data=await picon_json(request)
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings())
        return await run_in_threadpool(main.picon_output.set,data)
    except ValueError as exc: raise HTTPException(400,str(exc))
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,str(exc))
    finally: main.lock.release()


@router.get('/api/picon-profile')
def get_picon_profile(): return main.picons.profile()

@router.put('/api/picon-profile')
async def set_picon_profile(request: Request):
    data=await picon_json(request)
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings())
        return main.picons.set_profile(data)
    except ValueError as exc: raise HTTPException(400,str(exc))
    except (OSError,main.StorageFailure) as exc: raise HTTPException(507,str(exc))
    finally: main.lock.release()

@router.get('/api/picons/{cid}/original')
def original_preview(cid: str):
    known_channel(cid)
    try: data=main.picons.preview(cid,original=True)
    except ValueError as exc: raise HTTPException(404,str(exc))
    return Response(data,media_type='image/png',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

@router.post('/api/picons/{cid}/preview')
async def preview_picon(cid: str,request: Request):
    known_channel(cid)
    data=await picon_json(request)
    try:
        background=data.pop('background',None)
        result=await run_in_threadpool(main.picons.preview,cid,validate_picon_profile(data),background=background)
    except ValueError as exc: raise HTTPException(400,str(exc))
    return Response(result,media_type='image/png',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

def process_local_picons(tasks,p,restore,restyle=False):
    try:
        cfg=main.settings()
        for cid,kind in tasks:
            if main.halted(): break
            main.disk_guard(cfg)
            main.picon_state['message']=cid+' ('+kind+')'
            try:
                if restyle: main.picons.restyle(cid,kind)
                else: main.picons.reprocess(cid,kind,p,restore=restore)
                main.picon_state['saved']+=1
            except ValueError as exc:
                main.picon_state['errors']+=1
                main.log.info('Picon processing %s: %s',cid,exc)
            main.picon_state['done']+=1
        main.picon_state['message']='Остановлено' if main.halted() else 'Локальная обработка завершена'
    except Exception as exc:
        main.picon_state['errors']+=1; main.picon_state['message']=str(exc)
        main.log.info('Picon processing: %s',exc)
        if isinstance(exc,(sqlite3.DatabaseError,OSError,main.StorageFailure)): main.paused.set()
    finally:
        main.picon_state['running']=False
        main.lock.release()

@router.post('/api/picons/process')
async def process_picons(request: Request):
    data=await picon_json(request)
    mode=data.get('mode','all')
    ids=data.get('ids',[])
    if mode not in ('all','outdated','selected','restore','background','background_selected') or not isinstance(ids,list) or len(ids)>2000 or any(not isinstance(x,str) or not ID.fullmatch(x) for x in ids):
        raise HTTPException(400,'Invalid processing selection')
    if mode in ('selected','restore','background_selected') and not ids: raise HTTPException(400,'Select channels')
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        p=main.picons.profile()
        meta=main.picons.metadata()
        with main.store.db() as db:
            known={cid for cid,source in db.execute('SELECT id,source FROM channels') if source in main.REGISTRY}
        if any(cid not in known for cid in ids): raise HTTPException(404,'Unknown channel')
        tasks=[]
        for cid in sorted(known if mode in ('all','outdated','background') else set(ids)):
            if main.picons.get(cid)[1]=='library': continue
            for kind in ('manual','auto'):
                if not ID.fullmatch(cid) or not main.picons.path(cid,kind).is_file(): continue
                if mode=='restore' and main.picons.get(cid)[1]!=kind: continue
                if mode=='outdated' and picon_is_current(meta.get((cid,kind),{}),p): continue
                tasks.append((cid,kind))
        main.cancel.clear()
        main.picon_state.update(running=True,selected=len(tasks),done=0,saved=0,missing=0,errors=0,
                           recognized=0,names_updated=0,names_only=False,processing=True,message='Локальная обработка')
        main.threading.Thread(target=process_local_picons,args=(tasks,p,mode=='restore',mode in ('background','background_selected')),daemon=True).start()
    except Exception:
        main.picon_state['running']=False; main.lock.release(); raise
    return {'started':True,'selected':len(tasks)}

@router.put('/api/picon-background')
async def set_background(request: Request):
    data=await picon_json(request)
    cid=data.get('channel','')
    if not isinstance(cid,str): raise HTTPException(400,'Invalid channel')
    if cid: known_channel(cid)
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings())
        return main.picons.set_background(cid,data.get('style'))
    except ValueError as exc: raise HTTPException(400,str(exc))
    finally: main.lock.release()

@router.put('/api/picon-background/custom')
async def upload_background(request: Request):
    if request.headers.get('x-epg-upload')!='1': raise HTTPException(400,'Upload header required')
    data=bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data)>MAX_BYTES: raise HTTPException(413,'Maximum 2 MiB')
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора или обработки')
    try:
        main.disk_guard(main.settings())
        await run_in_threadpool(main.picons.upload_background,bytes(data))
    except ValueError as exc: raise HTTPException(400,str(exc))
    finally: main.lock.release()
    return {'saved':True}

def collect_tricolor_picons(cfg,interval,limit,source_name='tricolor'):
    source=cdn=None
    try:
        c=main.settings(); main.disk_guard(c)
        main.picons.cleanup_assigned()
        source=main.REGISTRY[source_name][0].Source(cfg)
        scope=collection_scope(cfg)
        with main.store.db() as db:
            known={cid:(name,logo) for cid,name,logo in db.execute("SELECT id,name,logo FROM channels WHERE source=?",(source_name,))}
        selected=main.picons.select(known,scope,interval,limit)
        main.picon_state['selected']=len(selected)
        from sources.tricolor import AGENT as TRICOLOR_AGENT
        cdn=main.CDN(TRICOLOR_AGENT,lambda:main.picon_wait(source),hosts={'www.tricolor.ru'},require_robots=True)
        for cid in selected:
            if main.halted(): break
            if main.picons.covered(cid): continue
            main.disk_guard(c)
            label,logo=known[cid]
            main.picon_state['message']=label+' ('+cid+')'
            try:
                if not logo:
                    main.picons.record(cid,scope,'Логотип не распознан')
                    main.picon_state['missing']+=1
                else:
                    main.picon_state['recognized']+=1
                    data=cdn.fetch(logo)
                    main.disk_guard(c)
                    main.picons.save(cid,data,'auto')
                    main.picons.record(cid,scope,'Сохранён')
                    main.picon_state['saved']+=1
                    main.log.info('Picons/Tricolor: %s: saved',cid)
            except ValueError as exc:
                main.picons.record(cid,scope,str(exc))
                main.picon_state['errors']+=1
                main.log.info('Picons/Tricolor: %s: %s',cid,exc)
            except StopSource as exc:
                if not main.halted(): main.picons.record(cid,scope,str(exc))
                raise
            main.picon_state['done']+=1
        main.picon_state['message']='Остановлено' if main.halted() else 'Завершено'
    except Exception as exc:
        main.picon_state['errors']+=1; main.picon_state['message']=str(exc)
        main.log.info('Picons/Tricolor: %s',exc)
        if isinstance(exc,(sqlite3.DatabaseError,OSError,main.StorageFailure,StopSource)): main.paused.set()
    finally:
        try:
            if cdn: cdn.close()
            if source: source.close()
        finally:
            main.picon_state['running']=False
            main.lock.release()

def collect_picons(cfg,interval,limit,names_only=False):
    source=cdn=None
    try:
        c=main.settings(); main.disk_guard(c)
        if not names_only: main.picons.cleanup_assigned()
        source=main.REGISTRY['yandex'][0].Source(cfg)
        # Reuse the official discovery route; do not construct slugs from names.
        items={ch.id:ch for ch in main.module_candidates('yandex',cfg,source)}
        with main.store.db() as db:
            known={r[0]:(r[1],bool(r[2])) for r in db.execute("SELECT id,name,name_verified FROM channels WHERE source='yandex'")}
        scope=collection_scope(cfg)
        eligible=[cid for cid in known if cid.split('.',1)[1] in items]
        if names_only:
            scope+=':names'
            attempts=main.picons.attempts(scope)
            cutoff=datetime.now(timezone.utc)-timedelta(hours=interval)
            selected=sorted((cid for cid in eligible if not known[cid][1] and
                             (cid not in attempts or datetime.fromisoformat(attempts[cid]['last_attempt'])<=cutoff)),
                            key=lambda cid:(attempts.get(cid,{}).get('last_attempt',''),cid))[:limit]
        else:
            selected=main.picons.select(eligible,scope,interval,limit)
        main.picon_state['selected']=len(selected)
        def wait(): main.picon_wait(source)
        from sources.yandex import channel_logo, channel_name, AGENT
        if not names_only: cdn=main.CDN(AGENT,wait)
        for cid in selected:
            if main.halted(): break
            main.disk_guard(c)
            if not names_only and main.picons.covered(cid): continue
            ch=items[cid.split('.',1)[1]]
            main.picon_state['message']=known[cid][0]+' ('+cid+')'
            try:
                # A confirmed catalogue logo can avoid a page request.
                # Otherwise fetch one public channel page, not its week of schedules.
                page=''
                if names_only or not ch.logo or not known[cid][1]:
                    page=source.channel_page(ch,datetime.now(source.zone).date())
                original=channel_name(page) if page else ''
                if original:
                    main.store.confirm_name(cid,original)
                    main.picon_state['names_updated']+=1
                    main.picon_state['message']=original+' ('+cid+')'
                if names_only:
                    main.picons.record(cid,scope,'Название подтверждено' if original else 'Название не распознано')
                    main.picon_state['saved' if original else 'missing']+=1
                    main.picon_state['done']+=1
                    continue
                logo=(channel_logo(page,ch,page_is_channel=True) if page else '') or ch.logo
                if not logo:
                    main.picons.record(cid,scope,'Логотип не распознан')
                    main.picon_state['missing']+=1
                    main.log.info('Picons: %s: logo not recognized',main.picon_state['message'])
                else:
                    main.picon_state['recognized']+=1
                    main.log.info('Picons: %s: logo found %s',main.picon_state['message'],logo)
                    with main.store.db() as db:
                        db.execute('UPDATE channels SET logo=? WHERE id=?',(logo,cid))
                    data=cdn.fetch(logo)
                    main.picons.save(cid,data,'auto')
                    path=main.picons.path(cid,'auto')
                    main.log.info('Picons: %s: saved %d bytes',main.picon_state['message'],path.stat().st_size)
                    main.picons.record(cid,scope,'Сохранён')
                    main.picon_state['saved']+=1
            except (ChannelUnavailable,ScheduleUnavailable,ValueError) as exc:
                main.picons.record(cid,scope,str(exc))
                main.picon_state['errors']+=1
                main.log.info('Picons: %s: %s',main.picon_state['message'],exc)
            main.picon_state['done']+=1
        main.picon_state['message']='Остановлено' if main.halted() else 'Завершено'
    except Exception as exc:
        main.picon_state['errors']+=1; main.picon_state['message']=str(exc)
        main.log.info('Picons: %s',exc)
        if isinstance(exc,(sqlite3.DatabaseError,OSError,main.StorageFailure,StopSource)):
            main.paused.set()
    finally:
        try:
            if cdn: cdn.close()
            if source: source.close()
        finally:
            main.picon_state['running']=False
            main.lock.release()

@router.post('/api/picons/update')
async def update_picons(request: Request):
    data=await picon_json(request)
    try:
        source_name=data.get('source','yandex')
        if source_name not in ('yandex','tricolor'): raise ValueError('Unknown picon source')
        names_only=data.get('names_only') is True
        if names_only and source_name!='yandex': raise ValueError('Name lookup is only supported for Yandex')
        interval=data.get('interval',168); limit=data.get('limit',20)
        if type(interval) is not int or not 1<=interval<=720 or type(limit) is not int or not 1<=limit<=50: raise ValueError('Invalid interval or limit')
    except (ValueError,TypeError,AttributeError) as exc: raise HTTPException(400,str(exc))
    cfg=main.settings()['sources'].get(source_name,{})
    if not cfg.get('enabled'):
        raise HTTPException(409,'Включите выбранный источник в настройках')
    if not main.lock.acquire(blocking=False): raise HTTPException(409,'Дождитесь окончания сбора EPG')
    main.cancel.clear()
    main.picon_state.update(running=True,selected=0,done=0,saved=0,missing=0,errors=0,recognized=0,names_updated=0,names_only=names_only,processing=False,message='Обнаружение каталога')
    try:
        worker,args=(collect_tricolor_picons,(cfg,interval,limit,source_name)) if source_name=='tricolor' else (collect_picons,(cfg,interval,limit,names_only))
        main.threading.Thread(target=worker,args=args,daemon=True).start()
    except Exception:
        main.picon_state['running']=False; main.lock.release(); raise
    return {'started':True}
