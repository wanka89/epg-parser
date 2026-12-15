import json, os, re, threading, time, logging, sqlite3, shutil
from pathlib import Path
from datetime import datetime, timedelta, date, timezone
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from core.store import Store
from core.channel_groups import ChannelGroups
from core.alias_library import accumulate as accumulate_aliases
from core.auto_merge import run_periodic, record_periodic_attempt, idle_readiness
from core.group_collection import GroupCollection
from core.profile_collection import demands as profile_demands, prioritize as prioritize_profiles
from core.group_audit import run as run_group_audit
from core.group_guard import holds, latest_updates
from core.group_routing import routing_enabled
from core.export_selection import current_selection
from core.export_cache import ExportCache
from core.group_quality import run as run_group_quality
from core.iptv_playlists import PlaylistLibrary
from core.iptv_matches import PlaylistMatches
from core.iptv_epg import PlaylistEPG
from core.standalone_epg import StandaloneEPG
from core.recovery import Recovery
from core.overview import Overview
from core.quality import Quality
from core.progress import Progress, collection_scope
from core.diagnostics import new_result, mark as mark_day, finish as finish_diagnostic, publication_success
from core.channel_regions import Regions, effective, channel_link
from core.catalogues import Catalogues, bundled_channels
from sources.yandex import VERIFIED_REGIONS
from core.models import Channel
from core.http_source import wait_request
from core.picons import Picons, CDN, ID
from core.picon_library import PiconLibrary
from core.picon_output import PiconOutput
from core.test_cleanup import remove_demo_data
from dataclasses import replace
from core.models import StopSource, TransientNetworkError, ChannelUnavailable, ScheduleUnavailable, ScheduleNotPublished
from core.registry import discover_modules, merged_config, due_sources, migrate_common, migrate_legacy_flags, is_single, single_channels

logging.basicConfig(level=logging.INFO)
log=logging.getLogger('epg')
VERSION=Path(__file__).with_name('VERSION').read_text().strip()
DATA=Path(os.environ.get('EPG_DATA','data')); DATA.mkdir(parents=True,exist_ok=True)
CONFIG=DATA/'config.json'
if not CONFIG.exists(): CONFIG.write_text(Path(__file__).with_name('config.json').read_text())
store=Store(DATA/'epg.sqlite')
TEST_MODE=os.environ.get('EPG_TEST_MODE')=='1'
REGISTRY=discover_modules(include_test=TEST_MODE)
quality=Quality(store)
progress=Progress(store)
recovery=Recovery(store)
regions=Regions(store)
catalogues=Catalogues(store)
channel_groups=ChannelGroups(store)
playlists=PlaylistLibrary(store)
playlist_matches=PlaylistMatches(channel_groups)
playlist_epg=PlaylistEPG(playlist_matches)
standalone_epg=StandaloneEPG(playlist_matches)
picons=Picons(store,DATA/'picons')
picon_library=PiconLibrary(Path(__file__).with_name('picon_220x132'),DATA/'picons'/'imports')
picon_output=PiconOutput(store)
export_cache=ExportCache(store.path,picons.root)
overview=Overview(store,DATA)
if not TEST_MODE:
    remove_demo_data(store,picons)
picons.cleanup_assigned()
# Retire obsolete settings without deleting previously collected data.
raw_config=json.loads(CONFIG.read_text())
changed=migrate_common(raw_config)
changed=migrate_legacy_flags(raw_config) or changed
for section in ('sources','export_selection'):
    entries=raw_config.get(section,{})
    for retired in (('dzen',) if TEST_MODE else ('demo','dzen')):
        if retired in entries and (retired!='demo' or section=='sources'):
            del entries[retired]
            changed=True
if changed:
    tmp=CONFIG.with_suffix('.tmp')
    tmp.write_text(json.dumps(raw_config,ensure_ascii=False,indent=2)); tmp.replace(CONFIG)
picon_state={'running':False,'selected':0,'done':0,'saved':0,'missing':0,'errors':0,'recognized':0,'message':''}
lock=threading.Lock(); config_lock=threading.Lock(); stop=threading.Event()
cancel=threading.Event(); paused=threading.Event()
duplicate_scan_lock=threading.Lock()
class StorageFailure(RuntimeError): pass

def halted(): return stop.is_set() or cancel.is_set()
def disk_guard(cfg):
    if shutil.disk_usage(DATA).free < int(cfg.get('min_free_mb',500))*1024**2:
        raise StorageFailure('Недостаточно свободного места для записи EPG')

state={'version':VERSION,'running':False,'last_run':None,'messages':[], 'success':0,'errors':0,'skipped':0,'reused':0,'sources':quality.latest(REGISTRY)}

def settings():
    with config_lock: return merged_config(json.loads(CONFIG.read_text()), REGISTRY)
def save(c):
    with config_lock:
        tmp=CONFIG.with_suffix('.tmp'); tmp.write_text(json.dumps(c,ensure_ascii=False,indent=2)); tmp.replace(CONFIG)
def message(s, source=None):
    log.info(s); state['messages']=(state['messages']+[s])[-100:]
    if source is not None:
        source['messages']=(source['messages']+[s])[-50:]
PICON_RETRY_HOURS=168

def picon_wait(source):
    wait_request(source,halted)

class InlinePicons:
    """One bounded attempt per missing channel, on an existing EPG page."""
    def __init__(self,source,cfg,global_cfg,stat,name='yandex'):
        self.name=name
        self.source=source
        self.scope=collection_scope(cfg)
        self.global_cfg=global_cfg
        self.stat=stat
        self.attempts=picons.attempts(self.scope)
        self.attempts_by_scope={self.scope:self.attempts}
        self.cutoff=datetime.now(timezone.utc)-timedelta(hours=PICON_RETRY_HOURS)
        self.done=set()
        self.cdn=None
        self.blocked=False

    def set_scope(self,scope):
        if scope!=self.scope:
            if scope not in self.attempts_by_scope:
                self.attempts_by_scope[scope]=picons.attempts(scope)
            self.scope=scope
            self.attempts=self.attempts_by_scope[scope]

    def eligible(self,cid):
        if self.blocked or halted() or cid in self.done or not ID.fullmatch(cid): return False
        if picons.covered(cid):
            self.done.add(cid)
            self.stat['picons_existing']+=1
            return False
        stamp=self.attempts.get(cid,{}).get('last_attempt')
        if stamp and datetime.fromisoformat(stamp)>self.cutoff:
            self.done.add(cid)
            self.stat['picons_deferred']+=1
            return False
        return True

    def attempt(self,cid,channel,logo):
        if not self.eligible(cid) or not logo: return
        self.done.add(cid)
        label=f'{channel.name} ({cid})'
        try:
            disk_guard(self.global_cfg)
            if self.cdn is None:
                if self.name=='tricolor':
                    from sources.tricolor import AGENT as TRICOLOR_AGENT
                    self.cdn=CDN(TRICOLOR_AGENT,lambda:picon_wait(self.source),hosts={'www.tricolor.ru'},require_robots=True)
                else:
                    from sources.yandex import AGENT
                    self.cdn=CDN(AGENT,lambda:picon_wait(self.source))
            message(f'Picons/EPG: {label}: logo found {logo}',self.stat)
            data=self.cdn.fetch(logo)
            disk_guard(self.global_cfg)
            picons.save(cid,data,'auto')
            picons.record(cid,self.scope,'Сохранён')
            self.stat['picons_saved']+=1
            message(f'Picons/EPG: {label}: saved',self.stat)
        except StopSource as exc:
            self.blocked=True
            if halted(): return
            picons.record(cid,self.scope,str(exc))
            self.stat['picons_errors']+=1
            self.stat['picons_blocked']=True
            message(f'Picons/EPG: {label}: CDN остановлен до следующего запуска: {exc}',self.stat)
            if self.name=='tricolor': raise
        except ValueError as exc:
            picons.record(cid,self.scope,str(exc))
            self.stat['picons_errors']+=1
            message(f'Picons/EPG: {label}: {exc}',self.stat)

    def missing(self,cid,channel):
        if not self.eligible(cid): return
        self.done.add(cid)
        picons.record(cid,self.scope,'Логотип не распознан')
        self.stat['picons_missing']+=1
        message(f'Picons/EPG: {channel.name} ({cid}): logo not recognized',self.stat)

    def close(self):
        if self.cdn: self.cdn.close()

def module_candidates(name,cfg,source,refresh=False):
    module,meta=REGISTRY[name]
    if meta.get('catalogue_mode')=='independent':
        cached=catalogues.get(name,cfg)
        seed=None if cached['channels'] else bundled_channels(module,cfg)
        rows=catalogues.candidates(name,cfg,source,module.validate_catalogue_channel,refresh,seed)
        log.info('%s: catalogue %s, %d candidates',name,
                 'stored' if cached['channels'] and not refresh else 'bundled' if seed is not None else 'discovered',len(rows))
        return rows
    return source.collection_candidates()

def collect(names,target=None,manual=False):
    try:
        state.update(running=True,messages=[],success=0,errors=0,skipped=0,reused=0,current=None)
        c=settings()
        disk_guard(c)
        picons.cleanup_assigned()
        # Explicit source/channel commands retain their existing semantics.
        group_policy=None
        needed={}
        if not target and (not manual or len(names)>1):
            try:
                needed=profile_demands(playlist_epg,c,REGISTRY,standalone_epg)
            except Exception:
                # A profile failure must not stop ordinary collection.
                log.exception('EPG profile demand unavailable; retaining normal collection queue')
        if c.get('group_collection') is True and not target and not (manual and len(names)==1):
            with store.db() as db:
                db.execute('BEGIN')
                group_policy=GroupCollection(channel_groups._list(db),c,REGISTRY,current_selection(c,REGISTRY),held=holds(db))
            names=group_policy.order_sources(names)
        auto_merge_ready=False
        for name in names:
            if halted(): break
            cfg=c['sources'].get(name,{})
            if name not in REGISTRY or not cfg.get('enabled'): continue
            if manual and not target:
                recovery.clear(name)
            previous=state['sources'].get(name,{})
            stat={'running':True,'last_run':None,'last_success':previous.get('last_success'),'channels':0,'expected':0,'success':0,'errors':0,'skipped':0,'reused':0,'skipped_channels':0,'skipped_unrequested':0,'missing_schedule_days':0,'unavailable_schedule_days':0,'channels_with_data':0,'completed_channels':0,'messages':[]}
            single=is_single(REGISTRY[name][1])
            if single: stat['last_publication_success']=previous.get('last_publication_success')
            state['sources'][name]=stat
            source=None; inline=None; diagnostic=None; channel=None; channel_cfg=cfg
            completed=False
            assignments=regions.all() if name=='yandex' else {}
            targets=set(target if isinstance(target,(list,tuple,set)) else [target]) if target else set()
            stat['targeted']=bool(targets)
            stat['schedule_calls']=0
            stat['channel_results']={}
            try:
                disk_guard(c)
                state['current']={'source':name,'channel':None,'date':None}
                source=REGISTRY[name][0].Source(cfg)
                if name=='yandex' and not targets:
                    installed=regions.apply_verified_defaults(cfg,VERIFIED_REGIONS)
                    if installed:
                        assignments=regions.all()
                        message(f'{name}: проверенные региональные привязки: {", ".join(installed)}',stat)
                grouped=not single and getattr(source,'grouped',False) is True
                if grouped or hasattr(source,'cancelled'): source.cancelled=halted
                if name in ('yandex','tricolor') and cfg.get('auto_picons') is True:
                    stat.update(picons_saved=0,picons_existing=0,picons_missing=0,picons_errors=0,picons_deferred=0,picons_blocked=False)
                    inline=InlinePicons(source,cfg,c,stat,name=name)
                rotating=not single and callable(getattr(source,'collection_candidates',None))
                if rotating:
                    saved_links=progress.saved_links(name) if targets else {}
                    resolved={}
                    for cid in targets:
                        a=assignments.get(cid,{})
                        row=saved_links.get(cid,{})
                        url=a.get('url') or row.get('url')
                        if url and name=='yandex':
                            try: _,url=channel_link(url,cid)
                            except ValueError: continue
                            resolved[cid]=Channel(cid,row.get('name',cid),url,name_verified=bool(row.get('name_verified')))
                    if targets and targets<=resolved.keys():
                        candidates=list(resolved.values())
                    else:
                        candidates=list({ch.id:ch for ch in module_candidates(name,cfg,source)}.values())
                        candidates.extend(resolved.values())
                    by_id={ch.id:ch for ch in candidates}
                    for cid,a in assignments.items():
                        if a.get('url') and cid not in by_id:
                            by_id[cid]=Channel(cid,cid,a['url'])
                    candidates=[ch for ch in by_id.values() if not assignments.get(ch.id,{}).get('excluded')]
                    limit=None if source.all_channels else source.test_channel_limit
                    if targets:
                        channels=[ch for ch in candidates if ch.id in targets]
                        stat['deferred_channels']=0
                    else:
                        eligible=progress.select(name,cfg,candidates,None,assignments=assignments)
                        stat['deferred_channels']=len(candidates)-len(eligible)
                        # Grouped endpoints already fetch batches; do not pretend
                        # that skipping a row avoids a grouped HTTP request.
                        if group_policy and not grouped and REGISTRY[name][1].get('catalogue_mode')=='independent':
                            delegated=group_policy.delegations(name,eligible,regions.all(),recovery.all(),progress.fresh_snapshot,
                                                               verification_updates=latest_updates(store,name),protected=needed)
                            stat['delegated_channels']=len(delegated)
                            stat['delegated_ids']=delegated
                            original_queue=eligible if limit is None else eligible[:limit]
                            stat['delegated_within_limit']=sum(ch.id in delegated for ch in original_queue)
                            eligible=[ch for ch in eligible if ch.id not in delegated]
                            if delegated: message(f'{name}: резервных каналов не запрошено: {len(delegated)}; актуальное расписание у приоритетных участников',stat)
                        channels=eligible if limit is None else eligible[:limit]
                        if not manual and not grouped and REGISTRY[name][1].get('catalogue_mode')=='independent' and needed:
                            # Only finite independent queues can benefit from
                            # advancement. No additional collection requests.
                            snapshot={}
                            if limit is not None and 1<limit<len(eligible) and any(name+'.'+ch.id in needed for ch in eligible):
                                snapshot=progress.fresh_snapshot(name,cfg)
                            channels,profile_stat=prioritize_profiles(name,cfg,eligible,limit,needed,assignments,snapshot)
                            stat.update(profile_stat)
                            if stat['profile_advanced_ids']:
                                message(f"{name}: приоритет профилей EPG: {len(stat['profile_advanced_ids'])} каналов продвинуто в текущую очередь",stat)
                        if group_policy and not grouped and REGISTRY[name][1].get('catalogue_mode')=='independent':
                            stat['verification_ids']=[ch.id for ch in channels if ch.id in group_policy.verification_ids]
                            if stat['verification_ids']: message(f"{name}: в обычной очереди резервов для контрольного обновления: {len(stat['verification_ids'])}",stat)
                    if targets and not channels: raise ValueError('Канал не найден в каталоге или исключён; проверьте ссылку и настройки')
                    if not channels:
                        message(f'{name}: нет каналов, готовых к сбору; отложено {stat["deferred_channels"]}',stat)
                    stat['selected_ids']=[ch.id for ch in channels]
                    message(f"{name}: очередь: выбрано {len(channels)} из {len(candidates)}, ID: {','.join(stat['selected_ids'])}",stat)
                else:
                    channels=single_channels(source,REGISTRY[name][1],targets) if single else source.channels()
                    if REGISTRY[name][1].get('catalogue_mode')=='grouped' and channels:
                        catalogues.save(name,cfg,list({ch.id:ch for ch in channels}.values()),'grouped',merge=True,seed=bundled_channels(REGISTRY[name][0],cfg))
                channels=list({ch.id:ch for ch in channels}.values())
                with store.db() as db:
                    known_names={cid:(label,bool(verified)) for cid,label,verified in db.execute('SELECT id,name,name_verified FROM channels WHERE source=?',(name,))}
                    known_logos=dict(db.execute('SELECT id,logo FROM channels WHERE source=?',(name,))) if inline else {}
                channels=[replace(ch,name=known_names[name+'.'+ch.id][0],name_verified=True) if known_names.get(name+'.'+ch.id,('',False))[1] else ch for ch in channels]
                stat['selected_ids']=[ch.id for ch in channels]
                stat['channel_names']={ch.id:ch.name for ch in channels}
                stat['verified_names']=[ch.id for ch in channels if ch.name_verified]
                if not target and channels: quality.catalogue(name,cfg,channels)
                stat['channels']=len(channels)
                stat['candidate_count']=getattr(source,'candidate_count',len(channels))
                stat['expected']=len(channels)*(cfg['days_forward']+1)
                message(f'{name}: найдено каналов {len(channels)}',stat)
                stat['finished_ids']=[]
                use_freshness=(rotating or grouped) and not isinstance(target,str)
                fresh_snapshot=progress.fresh_snapshot(name,cfg) if use_freshness and channels else {}
                if use_freshness:
                    log.info('%s: SQLite freshness snapshot: %d channel/scope pairs, %d days',
                             name,len(fresh_snapshot),sum(map(len,fresh_snapshot.values())))
                for channel in channels:
                    if halted(): break
                    saved=0; fetched=False
                    assignment=assignments.get(channel.id,{})
                    channel_cfg=effective(cfg,assignment)
                    if name=='yandex' and rotating:
                        source.region=str(channel_cfg['region']); source.zone=ZoneInfo(channel_cfg['timezone'])
                        if assignment.get('url') or assignment.get('region'):
                            _,url=channel_link(assignment.get('url') or channel.url,channel.id)
                            channel=replace(channel,url=url)
                        if inline:
                            scope=collection_scope(channel_cfg)
                            inline.set_scope(scope)
                    day=datetime.now(ZoneInfo(channel_cfg['timezone'])).date()
                    diagnostic=new_result(cfg['days_forward']+1)
                    stat['channel_results'][channel.id]=diagnostic
                    cid=name+'.'+channel.id
                    if inline: inline.eligible(cid)
                    fresh=progress.fresh_days(name,channel_cfg,channel,snapshot=fresh_snapshot) if use_freshness else set()
                    for delta in range(-1,cfg['days_forward']):
                        if halted(): break
                        d=day+timedelta(days=delta)
                        state['current']={'source':name,'channel':channel.id,'name':channel.name,'date':d.isoformat()}
                        try:
                            if d.isoformat() in fresh:
                                state['reused']+=1; stat['reused']+=1
                                mark_day(diagnostic,d,'cached')
                            else:
                                disk_guard(c)
                                stat['schedule_calls']+=1
                                events=source.schedule(channel,d)
                                fetched=True
                                original=getattr(source,'last_channel_name','')
                                if original:
                                    channel=replace(channel,name=original,name_verified=True)
                                    stat['channel_names'][channel.id]=original
                                    if channel.id not in stat['verified_names']: stat['verified_names'].append(channel.id)
                                    state['current']['name']=original
                                logo=getattr(source,'last_channel_logo','')
                                if logo: channel=replace(channel,logo=logo)
                                if rotating or grouped:
                                    store.put(name,channel,d,events,cache_scope=collection_scope(channel_cfg),replace_scope=bool(assignment.get('region')))
                                else:
                                    store.put(name,channel,d,events)
                                state['success']+=1; stat['success']+=1
                                mark_day(diagnostic,d,'saved')
                            saved+=1
                            if saved==1: stat['channels_with_data']+=1
                            if inline:
                                inline.attempt(cid,channel,channel.logo or known_logos.get(cid,''))
                        except ChannelUnavailable as exc:
                            remaining=cfg['days_forward']-delta
                            mark_day(diagnostic,d,'region_unavailable',exc)
                            for following in range(1,remaining):
                                mark_day(diagnostic,d+timedelta(days=following),'not_requested','После регионального перенаправления')
                            state['skipped']+=remaining; stat['skipped']+=remaining
                            stat['skipped_channels']+=1
                            stat['skipped_unrequested']+=remaining-1
                            message(f'{name}/{channel.id} ({channel.name})/{d}: {exc}; пропущено дней {remaining}',stat)
                            break
                        except ScheduleUnavailable as exc:
                            state['skipped']+=1; stat['skipped']+=1
                            key='missing_schedule_days' if isinstance(exc,ScheduleNotPublished) else 'unavailable_schedule_days'
                            stat[key]+=1
                            mark_day(diagnostic,d,'not_published' if isinstance(exc,ScheduleNotPublished) else 'unavailable',exc)
                            original=getattr(source,'last_channel_name','')
                            if original:
                                channel=replace(channel,name=original,name_verified=True)
                                stat['channel_names'][channel.id]=original
                                if channel.id not in stat['verified_names']: stat['verified_names'].append(channel.id)
                                store.confirm_name(cid,original)
                            message(f'{name}/{channel.id} ({channel.name})/{d}: {exc}',stat)
                        except (sqlite3.DatabaseError, OSError, StorageFailure, StopSource) as exc:
                            if d.isoformat() not in diagnostic['days']: mark_day(diagnostic,d,'stopped',exc)
                            raise
                        except Exception as exc:
                            if d.isoformat() not in diagnostic['days']: mark_day(diagnostic,d,'error',exc)
                            state['errors']+=1; stat['errors']+=1
                            message(f'{name}/{channel.id} ({channel.name})/{d}: {exc}',stat)
                    finish_diagnostic(diagnostic,halted())
                    finished=not halted()
                    stat['channel_results'][channel.id]=progress.save_diagnostic(
                        name,channel_cfg,channel,diagnostic,finished=rotating and finished)
                    diagnostic=None
                    if finished and not halted():
                        if inline and (fetched or name=='tricolor') and not (channel.logo or known_logos.get(cid,'')): inline.missing(cid,channel)
                        stat['finished_ids'].append(channel.id)
                    if saved==cfg['days_forward']+1:
                        stat['completed_channels']+=1
                completed=not halted()
            except StopSource as exc:
                state['errors']+=1; stat['errors']+=1; message(f'{name}: {exc}',stat)
                if not halted():
                    temporary=isinstance(exc,TransientNetworkError)
                    # A targeted timeout does not schedule an unsolicited full run.
                    # Protective stops always hold automatic collection of this source.
                    if not target or not temporary:
                        pending=recovery.fail(name,exc,temporary=temporary)
                        if pending['blocked']:
                            message(f'{name}: автоматический сбор остановлен до ручного запуска: {pending["reason"]}',stat)
                        else:
                            message(f'{name}: повторный сбор не раньше {pending["retry_at"]} (попытка {pending["attempts"]})',stat)
            except (sqlite3.DatabaseError, OSError, StorageFailure) as exc:
                stat['errors']+=1; message(f'{name}: {exc}',stat)
                paused.set(); raise
            except Exception as exc:
                state['errors']+=1; stat['errors']+=1; message(f'{name}: {exc}',stat)
                if not target and not halted() and name in recovery.all():
                    recovery.fail(name,exc,temporary=False)
            finally:
                if diagnostic is not None and channel is not None:
                    finish_diagnostic(diagnostic,True)
                    try: stat['channel_results'][channel.id]=progress.save_diagnostic(name,channel_cfg,channel,diagnostic)
                    except (sqlite3.DatabaseError,OSError) as exc:
                        paused.set(); message(f'Диагностика не сохранена: {exc}',stat)
                try:
                    if inline: inline.close()
                    if source is not None: source.close()
                except Exception as exc:
                    state['errors']+=1; stat['errors']+=1; message(f'{name}: close: {exc}',stat)
                stat.update(running=False,last_run=datetime.now().astimezone().isoformat(timespec='seconds'))
                if stat['expected'] and stat['success']+stat['reused']==stat['expected'] and not stat['errors']:
                    stat['last_success']=stat['last_run']
                try:
                    if not target:
                        if completed and not halted(): recovery.clear(name)
                        stat['collection_completed']=completed and not halted()
                        if single:
                            stat['publication_success']=publication_success(stat)
                            if stat['publication_success']: stat['last_publication_success']=stat['last_run']
                        quality.finish(name,stat)
                except (sqlite3.DatabaseError,OSError) as exc:
                    paused.set(); message(f'История не сохранена: {exc}',stat)
                    raise
                if completed and stat['success']>0 and not target: auto_merge_ready=True
                if target: state['sources'][name]=previous
                log.info('%s: использовано свежих расписаний из SQLite %d',name,stat['reused'])
                log.info('%s: нет опубликованного расписания %d, недоступных отдельных дней %d',name,stat['missing_schedule_days'],stat['unavailable_schedule_days'])
                log.info('%s: сохранено %d/%d, пропущено %d, ошибок %d; каналы с данными %d, полные %d, пропущенные %d',name,stat['success'],stat['expected'],stat['skipped'],stat['errors'],stat['channels_with_data'],stat['completed_channels'],stat['skipped_channels'])
        if not halted(): store.prune(settings().get('archive_days',7))
        if auto_merge_ready and not halted() and not paused.is_set():
            after_collection_group_audit()
            after_collection_auto_merge()
            after_collection_quality()
            after_collection_aliases()
        elif not target and settings().get('auto_channel_merge') is True:
            note_auto_merge_attempt('cancelled' if halted() or paused.is_set() else 'no_new_data')
    except (sqlite3.DatabaseError,OSError,StorageFailure) as exc:
        paused.set(); state['errors']+=1; message(f'Сбор приостановлен: {exc}')
    except Exception as exc:
        state['errors']+=1; message(str(exc))
    finally:
        state.update(running=False,current=None,last_run=datetime.now().astimezone().isoformat(timespec='seconds')); lock.release()
def note_auto_merge_attempt(status,trigger='collection',*,persist=True):
    attempt={'status':status,'at':datetime.now(timezone.utc).isoformat(),'trigger':trigger}
    state['auto_merge_attempt']=attempt
    if persist:
        try:
            disk_guard(settings())
            record_periodic_attempt(channel_groups,attempt)
        except (sqlite3.DatabaseError,OSError,StorageFailure):
            # Keep the in-memory diagnosis without masking the original failure.
            log.exception('Не сохранена диагностика автообъединения')
    return status


def after_collection_auto_merge(trigger='collection'):
    cfg=settings()
    if cfg.get('auto_channel_merge') is not True: return note_auto_merge_attempt('disabled',trigger)
    if halted() or paused.is_set(): return note_auto_merge_attempt('cancelled',trigger)
    if recovery.all(): return note_auto_merge_attempt('recovery',trigger)
    if not duplicate_scan_lock.acquire(blocking=False): return note_auto_merge_attempt('busy',trigger)
    try:
        disk_guard(cfg)
        note_auto_merge_attempt('started',trigger)
        # Recheck the switch and source settings before committing, without
        # holding the configuration lock across the entire scan.
        result=run_periodic(channel_groups,cfg,cancelled=lambda:halted() or paused.is_set() or settings()!=cfg or bool(recovery.all()))
        note_auto_merge_attempt(result['status'],trigger)
        if result['status']=='completed':
            message(f"Автообъединение: {result['merged']} операций, расширений {result['extensions']}, на проверку {result['review']}, новых наблюдений {result['new_observations']}")
        return result['status']
    except (sqlite3.DatabaseError,OSError,StorageFailure):
        note_auto_merge_attempt('error',trigger,persist=False)
        raise
    except Exception as exc:
        note_auto_merge_attempt('error',trigger)
        log.exception('Автообъединение: %s',exc)
        message(f'Автообъединение не выполнено: {exc}')
        return 'error'
    finally:
        duplicate_scan_lock.release()


def idle_auto_merge():
    """Use cached evidence only while the normal collection lock is free."""
    cfg=settings()
    if cfg.get('auto_channel_merge') is not True: return 'disabled'
    if halted() or paused.is_set(): return 'cancelled'
    if not lock.acquire(blocking=False): return 'busy'
    try:
        if halted() or paused.is_set(): return 'cancelled'
        if recovery.all(): return note_auto_merge_attempt('recovery','idle')
        disk_guard(cfg)
        readiness=idle_readiness(channel_groups,cfg)
        if readiness=='cooldown': return readiness
        if readiness!='ready': return note_auto_merge_attempt(readiness,'idle')
        # Preserve the audit-before-merge order of the normal collection path.
        after_collection_group_audit()
        return after_collection_auto_merge('idle')
    except (sqlite3.DatabaseError,OSError,StorageFailure) as exc:
        paused.set()
        note_auto_merge_attempt('error','idle',persist=False)
        message(f'Автообъединение приостановлено: {exc}')
        return 'error'
    finally:
        lock.release()

def after_collection_group_audit():
    if halted() or paused.is_set(): return
    if not duplicate_scan_lock.acquire(blocking=False): return
    try:
        cfg=settings()
        disk_guard(cfg)
        result=run_group_audit(channel_groups,cfg,cancelled=lambda:halted() or paused.is_set() or settings()!=cfg)
        if result['status']=='completed':
            c=result['counts']
            message(f"Контроль объединений: совпадают {c['verified']}, конфликтов {c['conflict']}, требуют проверки {c['review']+c['scope']}, недостаточно данных {c['insufficient']}")
            if result['suspended']: message('Независимый сбор и XMLTV восстановлены для групп: '+', '.join(result['suspended']))
            if result['resumed']: message('Единое расписание восстановлено для групп: '+', '.join(result['resumed']))
    except (sqlite3.DatabaseError,OSError,StorageFailure):
        raise
    except Exception as exc:
        log.exception('Контроль объединений: %s',exc)
        message(f'Контроль объединений не выполнен: {exc}')
    finally:
        duplicate_scan_lock.release()

def launch(names=None, manual=False,target=None):
    if not lock.acquire(blocking=False): return False
    if paused.is_set() and not manual:
        lock.release(); return False
    if manual: paused.clear()
    cancel.clear()
    state['running']=True
    try:
        threading.Thread(target=collect,args=(list(REGISTRY) if names is None else list(names),target,manual),daemon=True).start()
    except Exception:
        state['running']=False; lock.release(); raise
    return True

def after_collection_aliases():
    cfg=settings()
    if cfg.get('auto_channel_aliases') is not True or halted() or paused.is_set() or recovery.all(): return
    disk_guard(cfg)
    result=accumulate_aliases(channel_groups,cfg,cancelled=lambda:halted() or paused.is_set() or settings()!=cfg)
    if result['added']: message(f"Библиотека алиасов: добавлено {result['added']} имён")


def idle_aliases():
    if settings().get('auto_channel_aliases') is not True or not lock.acquire(blocking=False): return
    try:
        after_collection_aliases()
    except (sqlite3.DatabaseError,OSError,StorageFailure) as exc:
        paused.set()
        message(f'Пополнение алиасов приостановлено: {exc}')
    finally:
        lock.release()


def after_collection_quality():
    cfg=settings()
    if not routing_enabled(cfg) or halted() or paused.is_set() or recovery.all(): return
    disk_guard(cfg)
    try:
        result=run_group_quality(channel_groups,cfg,cancelled=lambda:halted() or paused.is_set() or settings()!=cfg or bool(recovery.all()))
    except (sqlite3.DatabaseError,OSError,StorageFailure):
        raise
    except Exception as exc:
        log.exception('Оценка качества: %s',exc)
        return
    if result['promoted']:
        message('Качество EPG: новый основной источник для '+', '.join(result['promoted']))


def idle_quality():
    if not lock.acquire(blocking=False): return
    try:
        after_collection_quality()
    except (sqlite3.DatabaseError,OSError,StorageFailure) as exc:
        paused.set()
        message(f'Оценка качества приостановлена: {exc}')
    except Exception as exc:
        log.exception('Оценка качества: %s',exc)
    finally:
        lock.release()


def scheduler():
    next_idle_check=0
    while not stop.is_set():
        try:
            if not state['running'] and not paused.is_set():
                names=due_sources(settings(),REGISTRY,state['sources'],datetime.now().astimezone(),recovery.all())
                if names: launch(names)
                elif time.monotonic()>=next_idle_check:
                    next_idle_check=time.monotonic()+300
                    idle_auto_merge()
                    idle_quality()
                    idle_aliases()
        except Exception as exc:
            log.exception('Scheduler: %s',exc)
        stop.wait(10)
@asynccontextmanager
async def lifespan(app):
    stop.clear(); t=threading.Thread(target=scheduler,daemon=True); t.start()
    yield
    stop.set(); t.join(timeout=2)
    export_cache.close()
app=FastAPI(title='Modular EPG',version=VERSION,lifespan=lifespan)
app.mount('/static',StaticFiles(directory=Path(__file__).with_name('webui')/'static'),name='static')

# HTTP-эндпоинты вынесены в api/<домен>.py; роутеры подключаются здесь,
# после определения рантайма. Модули api резолвят состояние через этот
# модуль во время вызова (import main), поэтому monkeypatch main.* в
# тестах продолжает работать.
from api import export as api_export, channels as api_channels
from api import aliases as api_aliases, profiles as api_profiles
from api import iptv as api_iptv, picons as api_picons
from api import catalogues as api_catalogues, diagnostics as api_diagnostics
from api import programmes as api_programmes, control as api_control
for _module in (api_export, api_channels, api_aliases, api_profiles, api_iptv,
               api_picons, api_catalogues, api_diagnostics, api_programmes, api_control):
    app.include_router(_module.router)
# re-export: тесты и внешний код обращаются к ним как к атрибутам main
from api.shared import enabled  # noqa: F401
from api.picons import collect_tricolor_picons  # noqa: F401

