"""Adapter for the tv.mail.ru schedule, based on the observed public AJAX API.

The site is a JavaScript app; its schedule service returns JSON for a whole
broadcast day (channels plus their events), paginated. The schedule JSON has
no per-programme text besides the title; each event carries its own public
detail page whose meta og:description holds the announcement, which is
fetched lazily per event (best effort). Requests reuse an ordinary browser
session cookie and the CSRF token published on the public page itself — no
private credentials, no redirects, no anti-bot circumvention. Network access
respects robots.txt and stops on denial.
"""
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from core.http_source import HTTPSource, wait_request
from core.http_body import read_body
from zoneinfo import ZoneInfo
import httpx
from core.models import Channel, Programme, StopSource, TransientNetworkError, ScheduleUnavailable, ScheduleNotPublished

SOURCE_META=json.loads(Path(__file__).with_name('source.json').read_text(encoding='utf-8'))
HOST=SOURCE_META['host']
ENDPOINT=SOURCE_META['schedule_url']
PAGE_URL=SOURCE_META['page_url']
AGENT='ModularEPG/'+(Path(__file__).resolve().parents[2]/'VERSION').read_text().strip()
PAGE_SIZE=SOURCE_META['page_size']  # Observed page size of the public AJAX API.
MAX_PAGES=60
MAX_BYTES=2*1024*1024
ZONE=ZoneInfo('Europe/Moscow')
# Наблюдение live-данных (15–16.12.2026, регион Москва, 497 каналов): сутки сайта
# идут «от утра до утра» — сетка дня D покрывает [D 05:00 MSK, D+1 05:00 MSK) и
# дополнительно содержит ночной «хвост» дня D+1 (старты 00:00–04:59 MSK), которого
# нет на странице самого D+1. Якорь 05:00 наблюдался у всех каналов обоих дней.
MORNING_HOUR=5
RESIZER='https://resizer.mail.ru/p/'
LOGO_EXT={'png','jpg','jpeg','webp'}
CSRF=re.compile(r'name="csrf-token" content="([!-~]{8,512})"')
ISO_DATE=re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
UUID=re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
LOGO_KEY=re.compile(r'[A-Za-z0-9_-]{1,300}')
CHANNEL_PATH=re.compile(r'/[a-z0-9-]+/channel/[0-9]{1,10}/?')
EVENT_PATH=re.compile(r'/[a-z0-9-]+/event/[0-9]{1,12}/?')
# Live-наблюдение 15.12.2026: единственная страница события несёт текст в
# meta og:description (и в анонсе ArticleTeaserDescription, но с другим
# синтаксисом вёрстки); og-тег стабилен и не зависит от хешей CSS-классов.
OG_DESCRIPTION=re.compile(r'<meta property="og:description" content="([^"]*)"')
log=logging.getLogger(__name__)

def integer(value,label,maximum=4102444800):
    if type(value) is int:
        n=value
    elif isinstance(value,str) and re.fullmatch(r'[0-9]{1,10}',value):
        n=int(value)
    else:
        raise ValueError('Invalid '+label)
    if not 0<=n<=maximum: raise ValueError('Invalid '+label)
    return n

def text_field(value,label,max_length=10000,required=False):
    if not isinstance(value,str) or len(value)>max_length:
        raise ValueError('Invalid '+label)
    value=value.strip()
    if required and not value: raise ValueError('Empty '+label)
    return value

def event_url(row):
    """Build only the observed same-host event layout; never trust a payload URL.

    Live API отдаёт url с учётным query `?event_id=<id>`; сам сайт считает его
    мусорным параметром (robots.txt: Clean-param event_id /*/event/*/), поэтому
    каноничный адрес — путь без query. Прочие query и фрагменты отвергаются."""
    path=row.get('url')
    if not isinstance(path,str) or not path.startswith('/') or path.startswith('//') or '#' in path:
        return ''
    route,marker,query=path.partition('?')
    if marker and not re.fullmatch(r'event_id=[0-9]{1,12}',query): return ''
    p=urlsplit(urljoin(HOST,route))
    if (p.scheme=='https' and p.netloc==urlsplit(HOST).netloc
            and not p.query and not p.fragment and EVENT_PATH.fullmatch(p.path)):
        return HOST+p.path
    return ''

def event_description(response):
    """Read the announcement from a public event page (best effort, bounded)."""
    try:
        raw=response.content
    except httpx.ResponseNotRead:
        return ''
    try: text=raw.decode('utf-8')
    except UnicodeError: return ''
    found=OG_DESCRIPTION.search(text)
    if not found: return ''
    value=html.unescape(found.group(1)).strip()
    if len(value)>10000: return ''
    return value

def logo_url(picture):
    """Build only the documented resizer layout; never trust a payload URL."""
    if picture is None: return ''
    if not isinstance(picture,dict): raise ValueError('Invalid logo picture')
    uuid=text_field(picture.get('uuid'),'logo UUID',100,True)
    key=text_field(picture.get('key'),'logo key',300,True)
    if not UUID.fullmatch(uuid): raise ValueError('Invalid logo UUID')
    if not LOGO_KEY.fullmatch(key): raise ValueError('Invalid logo key')
    fmt=picture.get('fmt')
    ext='png'
    if isinstance(fmt,list) and fmt and isinstance(fmt[0],str) and fmt[0].lower() in LOGO_EXT:
        ext=fmt[0].lower()
    return f'{RESIZER}{uuid}/{key}.{ext}'

def parse_channel(row):
    if not isinstance(row,dict): raise ValueError('Invalid channel row')
    cid=str(integer(row.get('id'),'channel ID',999999999))
    name=text_field(row.get('name'),'channel name',300,True)
    path=text_field(row.get('url',''),'channel path',1024)
    url=''
    if path:
        p=urlsplit(urljoin(HOST,path))
        if (p.scheme=='https' and p.netloc==urlsplit(HOST).netloc
                and not p.query and not p.fragment and CHANNEL_PATH.fullmatch(p.path)):
            url=HOST+p.path
    return Channel(cid,name,url,logo_url(row.get('logo_picture')),True)

def parse_events(raw,day,descriptions=None):
    """Timestamps are absolute unix seconds; refuse any date shift silently.

    The broadcast day runs morning-to-morning (MORNING_HOUR MSK anchor): page D
    carries day D's daytime plus the overnight tail of day D+1 (starts 00:00 to
    MORNING_HOUR MSK), which never appears on page D+1 itself. Events starting
    before this day's anchor belong to the previous day and are refused.
    `descriptions` maps an event id to announcement text (None when the detail
    page was not read or carried none)."""
    if not isinstance(raw,list): raise ValueError('Invalid events list')
    if len(raw)>400: raise ValueError('Too many events for one day')
    if not raw: raise ScheduleNotPublished('No events in channel response')
    start=datetime(day.year,day.month,day.day,MORNING_HOUR,0,tzinfo=ZONE)
    end=start+timedelta(days=1)
    events=[]
    for row in raw:
        if not isinstance(row,dict): raise ValueError('Invalid event')
        title=text_field(row.get('name'),'programme title',1000,True)
        a=datetime.fromtimestamp(integer(row.get('start_ts'),'start timestamp'),timezone.utc)
        b=datetime.fromtimestamp(integer(row.get('stop_ts'),'stop timestamp'),timezone.utc)
        if b<=a: raise ValueError('Invalid event interval')
        if a<start or a>=end or b>end+timedelta(days=1):
            raise ValueError('Event outside the expected broadcast day; refusing date shift')
        eid=integer(row.get('id'),'event ID',999999999)
        events.append(Programme(a,title,b,description=(descriptions or {}).get(eid,'')))
    for x,y in zip(events,events[1:]):
        if x.start>=y.start or x.stop>y.start:
            raise ValueError('Duplicate, unordered or overlapping programmes')
    return events

class Source(HTTPSource):
    grouped=True
    def __init__(self,config,client=None):
        if config.get('timezone')!='Europe/Moscow':
            raise ValueError('Only the observed Moscow timezone is supported')
        region=integer(config.get('region',70),'region',999999)
        if region<1: raise ValueError('Invalid region')
        self.region=region
        # Описания — самый дорогой запрос сбора (страница события тяжёлая и
        # идёт с паузой delay). Лимит на канал за день ограничивает время
        # прогона; 0 отключает описания полностью, расписание не зависит.
        self.description_limit=integer(config.get('description_limit',8),'description limit',400)
        self.init_http(HOST,AGENT,max(1.0,float(config.get('delay',3))),client)
        self.cache={}
        self.descriptions={}
        self.csrf=''
        self.candidate_count=0
        self.last_channel_name=''
        self.last_channel_logo=''
    def close(self):
        super().close()
        log.info('tv.mail.ru timings: requests=%d throttle=%.2fs http=%.2fs',
                 self.request_count,self.wait_seconds,self.http_seconds)
    def _robots_text(self,url):
        try: return self.response(url,limit=64*1024).content.decode('utf-8-sig')
        except UnicodeError as exc: raise StopSource('Cannot verify robots.txt') from exc
    def _bootstrap(self,*,refresh=False):
        """Establish the session and read the CSRF token from the public page."""
        if self.csrf and not refresh: return
        self.require_allowed(PAGE_URL,self._robots_text)
        html=self.response(PAGE_URL,limit=MAX_BYTES).content.decode('utf-8','replace')
        found=CSRF.search(html)
        if not found: raise StopSource('No CSRF token on the site page; stopping source')
        self.csrf=found.group(1)
    def _post(self,body,*,retried=False):
        self.check_origin(ENDPOINT)
        self.wait_seconds+=wait_request(self,self.cancelled)
        self.request_count+=1
        headers={'X-CSRF-Token':self.csrf,
                 'Content-Type':'application/x-www-form-urlencoded',
                 'Accept':'application/json'}
        expired=False; parsed=None
        try:
            with self.client.stream('POST',ENDPOINT,content=body.encode('ascii'),
                                    headers=headers,follow_redirects=False) as r:
                self.check_origin(str(r.request.url))
                if r.status_code==403:
                    # Session or token rejected; never read the error body.
                    expired=True
                else:
                    self.check_status(str(r.request.url),r)
                    if 'json' not in r.headers.get('content-type','').lower():
                        raise StopSource('Unexpected content type; stopping source')
                    if self.cancelled(): raise StopSource('Collection stopped')
                    try:
                        raw=read_body(r,MAX_BYTES,cancelled=self.cancelled)
                    except ValueError as exc:
                        raise StopSource(f'Invalid response body: {exc}') from exc
                    if self.cancelled(): raise StopSource('Collection stopped')
                    try:
                        parsed=json.loads(raw.decode('utf-8'))
                    except (UnicodeError,json.JSONDecodeError) as exc:
                        raise StopSource(f'Unrecognized tv.mail.ru JSON: {exc}') from exc
        except (httpx.ConnectTimeout,httpx.ReadTimeout,httpx.ReadError) as exc:
            if self.cancelled(): raise StopSource('Collection stopped') from exc
            raise TransientNetworkError(f'Network interruption: {type(exc).__name__}') from exc
        except httpx.HTTPError as exc:
            raise StopSource(f'Network error: {exc}') from exc
        finally:
            self.http_seconds+=time.monotonic()-self.last
        if expired:
            if retried: raise StopSource('HTTP 403: stopping source (no bypass)')
            log.info('tv.mail.ru: schedule API returned 403; refreshing the CSRF token once')
            self._bootstrap(refresh=True)
            return self._post(body,retried=True)
        return parsed
    def _descriptions(self,events):
        """Fetch per-event announcements from the public detail pages.

        Best effort by design: a missing tag, a non-200 status or a malformed
        body simply leaves the programme without a description and never stops
        the schedule, which is the primary data. robots.txt applies to every
        page; the existing delay paces the requests."""
        wanted={}
        for row in events:
            if not isinstance(row,dict): continue
            try:
                eid=integer(row.get('id'),'event ID',999999999)
            except ValueError: continue
            url=event_url(row)
            if url and eid not in wanted: wanted[eid]=url
        todo=[(eid,url) for eid,url in wanted.items() if eid not in self.descriptions]
        todo=todo[:self.description_limit]
        # robots.txt проверяется один раз на весь канал; дальше троттлинг
        # wait_request сам держит паузу delay на каждый запрос.
        if todo and not self.robots: self.require_allowed(todo[0][1],self._robots_text)
        for eid,url in todo:
            try:
                response=self.response(url,limit=MAX_BYTES,expected_type='text/html')
            except StopSource:
                log.warning('tv.mail.ru: description page unreadable for event %d; continuing without it',eid)
                break  # robots denial or transport failure: skip the rest, keep the schedule
            self.descriptions[eid]=event_description(response)
            if self.descriptions[eid]: log.info('tv.mail.ru: description loaded for event %d',eid)
        return self.descriptions
    def _day(self,day):
        """Fetch one whole broadcast day; every channel of the day shares it."""
        if day in self.cache: return self.cache[day]
        self.require_allowed(PAGE_URL,self._robots_text)
        self._bootstrap()
        self.require_allowed(ENDPOINT,self._robots_text)
        found={}; page_keys=set()
        try:
            for number in range(1,MAX_PAGES+1):
                body=(f'region_id={self.region}&channel_type=all&date={day.isoformat()}'
                      f'&appearance=grid&period=all&page={number}')
                payload=self._post(body)
                data=payload.get('data') if isinstance(payload,dict) else None
                if not isinstance(data,dict): raise ValueError('Invalid JSON root')
                schedule=data.get('schedule')
                if not isinstance(schedule,dict): raise ValueError('Invalid schedule object')
                items=schedule.get('items')
                if not isinstance(items,list) or len(items)>PAGE_SIZE: raise ValueError('Invalid channel list')
                more=schedule.get('has_next_page')
                if type(more) is not bool: raise ValueError('Invalid pagination flag')
                form=data.get('form_data')
                if not isinstance(form,dict): raise ValueError('Invalid form_data')
                days=form.get('days')
                if not isinstance(days,list) or not days: raise ValueError('Invalid day window')
                window=set()
                for entry in days:
                    if not isinstance(entry,dict): raise ValueError('Invalid day window entry')
                    value=entry.get('date')
                    if not isinstance(value,str) or not ISO_DATE.fullmatch(value):
                        raise ValueError('Invalid day window date')
                    window.add(value)
                if day.isoformat() not in window:
                    raise ScheduleNotPublished(f'Day {day.isoformat()} is outside the site schedule window')
                if not items and more: raise ValueError('Empty page with pending pages')
                page_ids=[]
                for row in items:
                    ch=parse_channel(row)
                    page_ids.append(ch.id)
                    events=row.get('events')
                    if ch.id in found:
                        if found[ch.id]!=(ch,events):
                            raise StopSource(f'Conflicting repeated tv.mail.ru channel {ch.id}')
                        continue
                    found[ch.id]=(ch,events)
                signature=tuple(sorted(page_ids))
                if signature in page_keys:
                    raise StopSource('Repeated tv.mail.ru page; incomplete catalogue')
                page_keys.add(signature)
                log.info('tv.mail.ru day=%s page=%d channels=%d unique=%d',day,number,len(items),len(found))
                if not more:
                    self.cache[day]=found
                    return found
        except ScheduleNotPublished:
            raise
        except (ValueError,TypeError,OverflowError,OSError) as exc:
            raise StopSource(f'Unrecognized tv.mail.ru data for {day}: {exc}') from exc
        raise StopSource('tv.mail.ru pagination limit reached')
    def channels(self):
        today=datetime.now(ZONE).date()
        rows=self._day(today)
        if not rows: raise StopSource('Empty tv.mail.ru catalogue')
        self.candidate_count=len(rows)
        return [ch for ch,_ in rows.values()]
    def schedule(self,channel,day):
        self.last_channel_name=''; self.last_channel_logo=''
        row=self._day(day).get(channel.id)
        if row is None: raise ScheduleUnavailable('Channel absent from this broadcast day')
        ch,raw=row
        self.last_channel_name=ch.name; self.last_channel_logo=ch.logo
        # Описания подтягиваются лениво: только для событий этого канала,
        # один раз на запуск; ошибки страниц описаний расписание не рвут.
        self._descriptions(raw if isinstance(raw,list) else [])
        return parse_events(raw,day,self.descriptions)