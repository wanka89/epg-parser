"""Status, sources, settings, dashboard and home endpoints.

The router resolves runtime state (store, settings, ...) through the
`main` module at call time, so tests may monkeypatch main.*.
Import this module only via main.py (it imports main itself).
"""
import main
from core.catalogues import bundled_snapshot
from core.images import image_url
from core.registry import merged_config, fields_for, apply_form, is_single
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from fastapi import Request, HTTPException, APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from urllib.parse import parse_qs
from webui import render_home
import json, shutil
from api.shared import enabled, esc, prepare_export
from api.export import export_info
router=APIRouter()

@router.get('/api/status')
def status(): return JSONResponse({**main.state,'paused':main.paused.is_set(),'stopping':main.cancel.is_set() and main.state['running'],'recovery':main.recovery.all()})
@router.post('/update')
def update():
    if not main.launch(manual=True): raise HTTPException(409,'Collection already running')
    return RedirectResponse('/',303)
@router.post('/stop')
def pause_collection():
    main.paused.set(); main.cancel.set()
    return RedirectResponse('/',303)
@router.get('/api/sources')
def sources_status():
    c=main.settings()
    return [{'id':name,'title':meta['title'],'catalogue_mode':meta.get('catalogue_mode'),
             'channel_id':meta.get('channel_id') if is_single(meta) else None,'config':c['sources'][name],
             'status':main.state['sources'].get(name,{})} for name,(_,meta) in main.REGISTRY.items()]
@router.post('/update/{name}')
def update_source(name: str):
    if name not in main.REGISTRY: raise HTTPException(404,'Unknown source')
    if name not in enabled(): raise HTTPException(409,'Source disabled')
    if not main.launch([name],manual=True): raise HTTPException(409,'Collection already running')
    return RedirectResponse('/',303)
@router.post('/settings/{name}')
async def configure_source(name: str, request: Request):
    if name not in main.REGISTRY: raise HTTPException(404,'Unknown source')
    raw=await request.body()
    if len(raw)>8192: raise HTTPException(400,'Form too large')
    try:
        form=parse_qs(raw.decode(),keep_blank_values=True)
        with main.config_lock:
            c=merged_config(json.loads(main.CONFIG.read_text()),main.REGISTRY)
            c['sources'][name]=apply_form(c['sources'][name],main.REGISTRY[name][1],form)
            tmp=main.CONFIG.with_suffix('.tmp')
            tmp.write_text(json.dumps(c,ensure_ascii=False,indent=2))
            tmp.replace(main.CONFIG)
    except (ValueError, KeyError, TypeError) as exc: raise HTTPException(400,str(exc))
    return RedirectResponse('/',303)
def source_panel(name,meta,cfg):
    """Render settings from the registry; collection and catalogue APIs stay unchanged."""
    groups={'general':[], 'schedule':[], 'picons':[], 'scope':[], 'extra':[]}
    labels={'enabled':'Источник включён', 'inherit_days_forward':'Использовать общий горизонт',
            'days_forward':'Дней вперёд', 'inherit_interval':'Использовать общий интервал',
            'interval_hours':'Интервал, часов', 'all_channels':'Весь каталог',
            'test_channel_limit':'Лимит каналов в ограниченном режиме',
            'auto_picons':'Автоматически загружать отсутствующие пиконы'}
    for field,spec in fields_for(meta).items():
        value=cfg.get(field,'')
        label=esc(labels.get(field,spec['label']))
        key=esc(field)
        group=('general' if field in ('enabled','timezone','region','delay') else
               'schedule' if field in ('inherit_days_forward','days_forward','inherit_interval','interval_hours') else
               'picons' if field=='auto_picons' else
               'scope' if field in ('all_channels','test_channel_limit') else 'extra')
        if spec['type']=='bool':
            control=f'<label class="source-check"><input type="checkbox" name="{key}" {"checked" if value else ""}> {label}</label>'
        elif spec['type']=='int':
            control=f'<label class="source-field"><span>{label}</span><input type="number" name="{key}" min="{spec["min"]}" max="{spec["max"]}" value="{esc(value)}" required></label>'
        else:
            control=f'<label class="source-field"><span>{label}</span><input name="{key}" value="{esc(value)}" required></label>'
        groups[group].append(control)
    headings={'general':'Основные параметры','schedule':'Расписание обновлений',
              'picons':'Пиконы','scope':'Объём сбора','extra':'Дополнительные параметры'}
    hints={'schedule':'Общий интервал и горизонт можно наследовать независимо. Значения сохраняются в форме; при наследовании действуют общие настройки.',
           'scope':'Ограниченный режим применяется, когда выключен сбор всего каталога.'}
    settings_groups=''.join(
        f'<fieldset class="source-fieldset"><legend>{headings[group]}</legend>'
        f'<div class="source-fields">{"".join(controls)}</div>'
        + (f'<small>{hints[group]}</small>' if group in hints else '') + '</fieldset>'
        for group,controls in groups.items() if controls)
    disabled='disabled' if not cfg.get('enabled') or main.state['running'] else ''
    key=esc(name)
    title=esc(meta['title'])
    catalogue_panel=''
    mode=meta.get('catalogue_mode')
    if mode in ('independent','grouped'):
        independent=mode=='independent'
        controls=f'<button type="button" class="secondary" data-catalogue-action="refresh" {disabled}>Обновить каталог</button>'
        if independent:
            controls+='<button type="button" class="secondary" data-catalogue-action="edit">Импорт / редактор JSON</button>'
        editor=(f'<dialog class="catalogue-editor" aria-labelledby="catalogue-title-{key}">'
                f'<h3 id="catalogue-title-{key}">Каталог — {title}</h3>'
                '<p class="muted">Импорт заменяет список кандидатов, но не удаляет расписания и пиконы.</p>'
                '<p class="catalogue-editor-error" role="alert" hidden></p>'
                '<label>Открыть файл JSON <input type="file" class="catalogue-file" accept=".json,application/json"></label>'
                '<label>Каталог JSON <textarea class="catalogue-json" rows="12" spellcheck="false"></textarea></label>'
                '<div class="actions"><button type="button" data-catalogue-action="save">Сохранить каталог</button>'
                '<button type="button" class="secondary" data-catalogue-action="close">Закрыть</button></div></dialog>') if independent else ''
        info=('Обновление дополняет каталог, не удаляя отсутствующие каналы.' if independent else
              'Обновление получает список из группового ответа без записи расписания.')
        catalogue_panel=f'''<article class="panel source-catalogue" data-catalogue="{key}">
            <h3>Каталог каналов</h3>
            <div class="source-metrics">
              <div><small>Каналов</small><b data-catalogue-count>—</b></div>
              <div><small>Названия</small><b data-catalogue-names>—</b></div>
              <div><small>Логотипы</small><b data-catalogue-logos>—</b></div>
            </div>
            <p class="catalogue-status muted" role="status">Загрузка каталога…</p>
            <p class="muted">{info}</p>
            <div class="actions">{controls}<a class="btn source-export-link" href="/api/catalogues/{key}/download">Экспорт JSON</a></div>
            {editor}</article>'''
    single_note=''
    if is_single(meta):
        single_note='<p class="muted">Часовой пояс должен соответствовать времени публикации. Изменение настройки не исправляет автоматически уже сохранённые передачи. При расхождении проверьте эфир и расписание.</p>'
        url=image_url(meta.get('schedule_url',''))
        if url: single_note+=f'<p><a href="{esc(url)}" target="_blank" rel="noopener noreferrer">Официальная программа передач ↗</a></p>'
    mode_label={'independent':'Индивидуальный сбор','grouped':'Групповой сбор','single':'Один телеканал · '+esc(name+'.'+str(meta.get('channel_id','')))}.get(mode,'Модуль EPG')
    return f'''<section class="source-workspace" data-source="{key}">
      <header class="source-workspace-head"><div><h2>{title}</h2><small>{mode_label}</small></div>
        <span class="source-state status" aria-live="polite">{"Включён" if cfg.get("enabled") else "Выключен"}</span></header>
      <div class="source-layout">
        <article class="panel source-settings-panel"><h3>Настройки модуля</h3>
          <p class="muted">Общие параметры находятся в разделе <a href="#settings">Настройки</a>.</p>
          {single_note}
          <form action="/settings/{key}" class="source-module-form" method="post">
            {settings_groups}<div class="source-save"><button>Сохранить настройки</button></div>
          </form>
        </article>
        <div class="source-side">
          {catalogue_panel}
          <article class="panel source-management"><h3>Управление источником</h3>
            <div class="live-source" aria-live="polite"><p class="muted">Загрузка состояния…</p></div>
            <form action="/update/{key}" method="post"><button {disabled}>Обновить источник</button></form>
            <div class="source-links"><a href="#queue" data-source-queue="{key}">Очередь сбора →</a><a href="#logs" data-source-log="{key}">Журнал →</a></div>
          </article>
        </div>
      </div>
    </section>'''

@router.get('/api/system')
def system_info():
    usage=shutil.disk_usage(main.DATA)
    return {'version':main.VERSION,'disk_total':usage.total,'disk_free':usage.free,
            'database_bytes':(main.DATA/'epg.sqlite').stat().st_size,
            'min_free_mb':int(main.settings().get('min_free_mb',500))}

@router.get('/api/dashboard')
def dashboard(request: Request):
    cfg=main.settings()
    allowed={name for name in main.REGISTRY if cfg['sources'][name].get('enabled')}
    days=cfg.get('archive_days',7)
    now=datetime.now(timezone.utc)
    sample=main.overview.statistics(days,now)
    ids={cid for cid,source in sample['channels'] if source in allowed}
    counts={cid:(n,desc,first,last) for cid,n,desc,first,last in sample['counts']}
    rows=[counts[cid] for cid in ids if cid in counts]
    pending=main.recovery.all()
    sources=[]
    for name,(module,meta) in main.REGISTRY.items():
        sc=cfg['sources'][name]
        st=main.state['sources'].get(name,{})
        rec=pending.get(name)
        saved={cid for cid,source in sample['channels'] if source==name and cid in counts}
        catalogue=main.catalogues.get(name,sc)
        if not catalogue['channels']:
            catalogue=bundled_snapshot(module,sc) or {'channels':[]}
        candidates=({name+'.'+str(meta['channel_id'])} if is_single(meta) else
                    {name+'.'+str(ch['id']) for ch in catalogue['channels']})
        next_run=None
        if name in allowed and not main.paused.is_set() and not st.get('running'):
            if rec:
                next_run=rec['retry_at'] if not rec['blocked'] else None
            else:
                last=st.get('last_run')
                next_run=(datetime.fromisoformat(last)+timedelta(hours=sc['interval_hours'])).isoformat() if last else now.isoformat()
        sources.append({'id':name,'title':meta['title'],'enabled':name in allowed,
                        'channels_with_schedule':len(saved),
                        'catalogue_channels':len(candidates) if candidates else None,
                        'covered_catalogue_channels':len(saved & candidates) if candidates else None,
                        'last_run':st.get('last_run'),'next_run':next_run,'recovery':rec,
                        'last_publication_success':st.get('last_publication_success')})
    export=export_info(request)
    export.update(main.export_cache.info(lambda: prepare_export(request)))
    system=system_info()
    system.update(main.overview.process(),picon_bytes=sample['picon_bytes'],backup_bytes=sample['backup_bytes'])
    return {'channels':len(ids),'channels_with_schedule':len(rows),
            'programmes':sum(row[0] for row in rows),'described':sum(row[1] for row in rows),
            'first_start':min((row[2] for row in rows),default=None),
            'last_start':max((row[3] for row in rows),default=None),
            'archive_days':days,'sampled_at':sample['sampled_at'],'sources':sources,
            'status':{**main.state,'paused':main.paused.is_set(),'stopping':main.cancel.is_set() and main.state['running'],
                      'picons_running':main.picon_state['running'],'recovery':pending},
            'system':system,'export':export}

@router.post('/settings-common')
async def configure_common(request: Request):
    raw=await request.body()
    try:
        if len(raw)>1024: raise ValueError()
        form=parse_qs(raw.decode())
        values={}
        for flag in ('group_collection','group_routing','auto_channel_merge','auto_channel_aliases'):
            if flag+'_present' in form:
                if form[flag+'_present']!=['1'] or form.get(flag,[]) not in ([],['on']): raise ValueError()
                values[flag]=flag in form
        for key,lo,hi in (('archive_days',7,30),('days_forward',1,14),('interval_hours',1,168)):
            if len(form[key])!=1: raise ValueError()
            value=int(form[key][0])
            if not lo<=value<=hi: raise ValueError()
            values[key]=value
    except (ValueError,KeyError,TypeError):
        raise HTTPException(400,'Архив 7–30 дней, вперёд 1–14 дней, интервал 1–168 часов')
    with main.config_lock:
        cfg=json.loads(main.CONFIG.read_text()); cfg.update(values)
        tmp=main.CONFIG.with_suffix('.tmp')
        tmp.write_text(json.dumps(cfg,ensure_ascii=False,indent=2)); tmp.replace(main.CONFIG)
    return RedirectResponse('/#settings',303)

@router.post('/settings-system')
async def configure_system(request: Request):
    raw=await request.body()
    try:
        if len(raw)>1024: raise ValueError()
        reserve=int(parse_qs(raw.decode())['min_free_mb'][0])
        if not 100<=reserve<=10240: raise ValueError()
    except (ValueError,KeyError,TypeError): raise HTTPException(400,'Reserve: 100–10240 MiB')
    with main.config_lock:
        cfg=json.loads(main.CONFIG.read_text()); cfg['min_free_mb']=reserve
        tmp=main.CONFIG.with_suffix('.tmp')
        tmp.write_text(json.dumps(cfg,ensure_ascii=False,indent=2)); tmp.replace(main.CONFIG)
    return RedirectResponse('/#settings',303)

@router.get('/',response_class=HTMLResponse)
def home(channel: str='', images: bool=False):
    c=main.settings()
    panels=''.join(source_panel(name,meta,c['sources'][name]) for name,(_,meta) in main.REGISTRY.items())
    modules=[(name,meta['title'],c['sources'][name]) for name,(_,meta) in main.REGISTRY.items()]
    single_ids={name for name,(_,meta) in main.REGISTRY.items() if is_single(meta)}
    return HTMLResponse(render_home(main.VERSION,panels,int(c.get('min_free_mb',500)),c,modules,single_ids=single_ids),
                        headers={'Cache-Control':'no-cache'})
