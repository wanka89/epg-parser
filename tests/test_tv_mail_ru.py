"""Synthetic fixtures model the observed tv.mail.ru AJAX shape, not live HTML."""
import unittest
from datetime import date, datetime, timedelta, timezone, time
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo
from unittest.mock import patch
import httpx
import re
from core.models import StopSource, ScheduleNotPublished, ScheduleUnavailable
from sources.tv_mail_ru.parser import (
    Source, parse_events, parse_channel, logo_url, event_url, event_description,
    ZONE, RESIZER, PAGE_SIZE, OG_DESCRIPTION,
)

EVENT_RE = re.compile(r'/[a-z0-9-]+/event/[0-9]{1,12}/?')

DAY = date(2026, 12, 16)
TOKEN = 'SyntheticTestToken123'
PAGE_HTML = '<html><head><meta name="csrf-token" content="' + TOKEN + '"></head><body></body></html>'
ROBOTS = 'User-agent: *\nDisallow:\n'
LOGO = {
    'uuid': '831cc849-b8b9-52e6-8413-c770683e7498',
    'key': 'AAACB7O7vT2ok93EiWVBnChfSp82tqkA0DrZfwvrSZmohe8IcoszQ9xYWjIdH3nk6W5LSvUynWwOhbsGBlHvoGfZFHI',
    'width': 128, 'height': 128, 'fmt': ['png'],
    'baseURL': 'https://resizer.mail.ru/p/', 'source': {'id': 1, 'title': '', 'url': ''},
    'params': {'dpr': [200], 'scale': True}, 'title': '', 'error': 'NO_ERROR',
}


def ts(day, hour, minute=0):
    return int(datetime.combine(day, time(hour, minute), ZONE).timestamp())


def window(day=DAY):
    return [(day - timedelta(days=2) + timedelta(days=i)).isoformat() for i in range(8)]


def event(name='Synthetic programme', eid=1, day=DAY, sh=5, sm=0, eh=6, em=30):
    # Живой API отдаёт url с учётным query event_id (иной, чем id в пути);
    # парсер должен принять его и строить каноничный адрес без query.
    return {'id': eid, 'url': f'/moskva/event/{eid}/?event_id={1000000+eid}', 'name': name,
            'start': f'{sh:02d}:{sm:02d}', 'start_ts': ts(day, sh, sm),
            'stop_ts': ts(day, eh, em), 'category_id': 1, 'image': None}


def channel(cid=850, name='Test channel', url='/moskva/channel/850/', events=None, logo=LOGO):
    return {'id': cid, 'name': name, 'url': url, 'has_live': True,
            'logo_picture': logo, 'events': events if events is not None else []}


def payload(items=None, has_next=False, win=None):
    return {'data': {'schedule': {'items': items or [], 'has_next_page': has_next},
                     'form_data': {'days': [{'date': d} for d in (win or window())]}}}


def params_of(req):
    return {k: v[0] for k, v in parse_qs(req.content.decode()).items()}


def event_page(eid=1, description=''):
    """A minimal public event page carrying the announcement, as observed."""
    return ('<html><head><meta charset="utf-8">'
            '<meta property="og:description" content="' + description
            + '"></head><body></body></html>')


def make_handler(schedule_fn, robots=ROBOTS, page_html=PAGE_HTML, event_fn=None):
    def html(text, headers=None):
        # Явный content-type: у httpx.Response(content=...) его нет по умолчанию,
        # а парсер сверяет expected_type='text/html' (как у test_ostwest).
        return httpx.Response(200, headers={'content-type': 'text/html'},
                              content=text.encode('utf-8'))
    def handler(req):
        if req.url.path == '/robots.txt':
            return httpx.Response(200, text=robots)
        if req.url.path == '/moskva/':
            return html(page_html)
        if req.url.path == '/ajax/service/index/schedule/':
            return schedule_fn(req)
        if EVENT_RE.fullmatch(req.url.path):
            if event_fn: return event_fn(req.url.path)
            return html(event_page())
        return httpx.Response(404)
    return handler


class TvMailRuTests(unittest.TestCase):
    def source(self, handler, config=None):
        config = config or {'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}
        return Source(config, httpx.Client(transport=httpx.MockTransport(handler)))

    def test_parse_channel_and_logo(self):
        ch = parse_channel(channel())
        self.assertEqual(ch.id, '850')
        self.assertEqual(ch.name, 'Test channel')
        self.assertEqual(ch.url, 'https://tv.mail.ru/moskva/channel/850/')
        self.assertTrue(ch.name_verified)
        self.assertEqual(ch.logo, RESIZER + LOGO['uuid'] + '/' + LOGO['key'] + '.png')
        self.assertEqual(logo_url(None), '')
        self.assertEqual(logo_url(dict(LOGO, fmt=['jpg'])),
                         RESIZER + LOGO['uuid'] + '/' + LOGO['key'] + '.jpg')
        self.assertEqual(logo_url(dict(LOGO, fmt=[])),
                         RESIZER + LOGO['uuid'] + '/' + LOGO['key'] + '.png')
        with self.assertRaises(ValueError):
            logo_url(dict(LOGO, uuid='not-a-uuid'))
        with self.assertRaises(ValueError):
            logo_url(dict(LOGO, key='has space'))
        self.assertEqual(parse_channel(channel(url='https://evil.com/x')).url, '')
        self.assertEqual(parse_channel(channel(url='/search/foo')).url, '')
        with self.assertRaises(ValueError):
            parse_channel('not a dict')

    def test_parse_events_bounds(self):
        raw = [event('A', eid=1, sh=5, eh=6, em=0), event('B', eid=2, sh=6, eh=8)]
        events = parse_events(raw, DAY)
        self.assertEqual(events[0].start, datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(events[0].stop, datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc))
        self.assertEqual(events[1].title, 'B')
        # A programme crossing local midnight is kept.
        cross = [event('C', eid=3, sh=23, eh=0), ]
        cross[0]['stop_ts'] = ts(DAY + timedelta(days=1), 1, 0)
        self.assertEqual(len(parse_events(cross, DAY)), 1)
        with self.assertRaises(ScheduleNotPublished):
            parse_events([], DAY)
        with self.assertRaises(ValueError):
            parse_events([dict(event(), start_ts='abc')], DAY)
        with self.assertRaises(ValueError):  # stop not after start
            parse_events([event(sh=6, eh=5)], DAY)
        with self.assertRaises(ValueError):  # starts on the previous day
            parse_events([event(day=DAY - timedelta(days=1), sh=23, eh=23)], DAY)
        with self.assertRaises(ValueError):  # overlapping
            parse_events([event(sh=5, eh=7), event(eid=2, sh=6, eh=8)], DAY)
        with self.assertRaises(ValueError):  # unordered
            parse_events([event(eid=1, sh=6, eh=7), event(eid=2, sh=5, eh=6)], DAY)

    def test_parse_event_url_and_description(self):
        # Живой формат с query event_id: каноничный адрес — путь без query.
        self.assertEqual(event_url(event(eid=7)), 'https://tv.mail.ru/moskva/event/7/')
        self.assertEqual(event_url(dict(event(), url='/moskva/event/835404/?event_id=287660654')),
                         'https://tv.mail.ru/moskva/event/835404/')
        self.assertEqual(event_url(dict(event(), url='/moskva/event/7/?event_id=9999999999999')), '')
        self.assertEqual(event_url(dict(event(), url='')), '')
        self.assertEqual(event_url(dict(event(), url='//evil.com/x')), '')
        self.assertEqual(event_url(dict(event(), url='https://evil.com/moskva/event/7/')), '')
        self.assertEqual(event_url(dict(event(), url='/search/x')), '')
        self.assertEqual(event_url(dict(event(), url='/moskva/event/7/?x=1')), '')
        self.assertEqual(event_url(dict(event(), url='/moskva/event/7/?event_id=1#frag')), '')
        self.assertEqual(event_url(dict(event(), url=None)), '')
        self.assertEqual(event_description(httpx.Response(
            200, html=event_page(description='Анонс &amp; синопсис'))), 'Анонс &amp; синопсис'.replace('&amp;', '&'))
        self.assertEqual(event_description(httpx.Response(200, html='<html></html>')), '')
        self.assertEqual(event_description(httpx.Response(
            200, html=event_page(description='x' * 10001))), '')

    def test_schedule_fills_descriptions(self):
        fetched = []
        def schedule_fn(req):
            return httpx.Response(200, json=payload(items=[channel(events=[
                event('A'), event('B', eid=2, sh=7, eh=8)])], has_next=False))
        def event_fn(path):
            fetched.append(path)
            # content= вместо text=: MockTransport иначе перекодирует кириллицу
            # (cp1251); заголовок нужен сверке expected_type='text/html'.
            return httpx.Response(200, headers={'content-type': 'text/html'},
                                  content=event_page(description='Описание передачи').encode('utf-8'))
        with httpx.Client(transport=httpx.MockTransport(
                make_handler(schedule_fn, event_fn=event_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            ch = parse_channel(channel())
            events = s.schedule(ch, DAY)
            self.assertEqual([e.description for e in events], ['Описание передачи'] * 2)
            self.assertEqual(len(fetched), 2)  # one page per event of this channel
            events2 = s.schedule(ch, DAY)  # cached pages: descriptions reused, no new requests
            self.assertEqual([e.description for e in events2], ['Описание передачи'] * 2)
            self.assertEqual(len(fetched), 2)

    def test_description_limit_caps_fetches(self):
        # Описания — самая дорогая часть сбора: лимит ограничивает число
        # тяжёлых страниц на канал, расписание от него не зависит.
        fetched = []
        def schedule_fn(req):
            return httpx.Response(200, json=payload(items=[channel(events=[
                event('A'), event('B', eid=2, sh=7, eh=8), event('C', eid=3, sh=9, eh=10)])],
                has_next=False))
        def event_fn(path):
            fetched.append(path)
            return httpx.Response(200, headers={'content-type': 'text/html'},
                              content=event_page(description='Описание').encode('utf-8'))
        with httpx.Client(transport=httpx.MockTransport(
                make_handler(schedule_fn, event_fn=event_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2,
                        'description_limit': 2}, client)
            events = s.schedule(parse_channel(channel()), DAY)
            self.assertEqual(len(events), 3)  # расписание полное, без потерь
            self.assertEqual([e.description for e in events], ['Описание', 'Описание', ''])
            self.assertEqual(len(fetched), 2)  # limit respected, third event skipped
            # 0 отключает описания полностью.
            s2 = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2,
                         'description_limit': 0}, client)
            events2 = s2.schedule(parse_channel(channel()), DAY)
            self.assertEqual([e.description for e in events2], ['', '', ''])
            self.assertEqual(len(fetched), 2)  # no new page requests
            with self.assertRaises(ValueError):  # за границами поля формы
                Source({'timezone': 'Europe/Moscow', 'description_limit': 401}, client)

    def test_description_page_absent_keeps_schedule(self):
        def schedule_fn(req):
            return httpx.Response(200, json=payload(items=[channel(events=[event()])], has_next=False))
        def event_fn(path):
            return httpx.Response(404)
        with httpx.Client(transport=httpx.MockTransport(
                make_handler(schedule_fn, event_fn=event_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            events = s.schedule(parse_channel(channel()), DAY)
            self.assertEqual(events[0].title, 'Synthetic programme')
            self.assertEqual(events[0].description, '')  # schedule survives, no description
            self.assertNotIn(1, s.descriptions)  # nothing cached from a failed page

    def test_parse_events_descriptions(self):
        raw = [event('A'), event('B', eid=2, sh=7, eh=8)]
        events = parse_events(raw, DAY, descriptions={1: 'Текст A', 2: 'Текст B'})
        self.assertEqual([e.description for e in events], ['Текст A', 'Текст B'])
        self.assertEqual(parse_events(raw, DAY)[0].description, '')  # backwards compatible
        with self.assertRaises(ValueError):  # invalid event id is refused
            parse_events([dict(event(), id='oops')], DAY, descriptions={1: 'x'})

    def test_overnight_tail_and_morning_anchor(self):
        # Реальная форма данных (live-наблюдение 15–16.12.2026): страница дня D
        # содержит также ночной «хвост» дня D+1 — старты 00:00–04:59 MSK, — и его
        # нет на странице самого D+1, поэтому он принадлежит расписанию дня D.
        tail = event('Ночной эфир', eid=9, day=DAY + timedelta(days=1), sh=0, sm=30, eh=1, em=15)
        events = parse_events([event('A', eid=1), tail], DAY)
        self.assertEqual([e.title for e in events], ['A', 'Ночной эфир'])
        # Утренний марафон из хвоста может заканчиваться существенно позже якоря.
        marathon = event('Лови ритм', eid=10, day=DAY + timedelta(days=1), sh=4, sm=0, eh=11, em=0)
        self.assertEqual(len(parse_events([marathon], DAY)), 1)
        with self.assertRaises(ValueError):  # старт после утреннего якоря следующего дня
            parse_events([event(day=DAY + timedelta(days=1), sh=5, sm=30)], DAY)
        with self.assertRaises(ValueError):  # старт до якоря текущего дня (чужой день)
            parse_events([event(day=DAY, sh=4, sm=30)], DAY)

    def test_pagination_shared_by_channels(self):
        requests = []
        def schedule_fn(req):
            requests.append(req.url.path)
            page = params_of(req)['page']
            self.assertEqual(params_of(req)['date'], DAY.isoformat())
            self.assertEqual(params_of(req)['region_id'], '70')
            if page == '1':
                return httpx.Response(200, json=payload(
                    items=[channel(850, events=[event('A'), event('B', eid=2, sh=7, eh=8)])],
                    has_next=True))
            return httpx.Response(200, json=payload(
                items=[channel(851, name='Second', url='/moskva/channel/851/',
                               events=[event('C', eid=3)])], has_next=False))
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            rows = s._day(DAY)
            self.assertEqual(len(rows), 2)
            self.assertEqual(len(s.schedule(rows['850'][0], DAY)), 2)
            self.assertEqual(len(s.schedule(rows['851'][0], DAY)), 1)
            self.assertEqual(len(requests), 2)  # one POST per page of the day
            self.assertEqual(len(s._day(DAY)), 2)
            self.assertEqual(len(requests), 2)  # cached, no new requests

    def test_day_outside_window_is_not_published(self):
        requests = []
        def schedule_fn(req):
            requests.append(req.url.path)
            return httpx.Response(200, json=payload(items=[channel()]))
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            with self.assertRaises(ScheduleNotPublished):
                s._day(DAY + timedelta(days=6))  # beyond the 8-day site window
            self.assertNotIn(DAY + timedelta(days=6), s.cache)

    def test_channels_catalogue(self):
        today = datetime.now(ZONE).date()
        def schedule_fn(req):
            return httpx.Response(200, json=payload(
                items=[channel(850, events=[event()])],
                win=[(today - timedelta(days=2) + timedelta(days=i)).isoformat()
                     for i in range(8)]))
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            channels = s.channels()
            self.assertEqual([ch.id for ch in channels], ['850'])
            self.assertEqual(s.candidate_count, 1)

    def test_403_refreshes_token_once(self):
        seen = []
        def schedule_fn(req):
            seen.append(req.headers.get('x-csrf-token'))
            if len(seen) == 1:
                return httpx.Response(403)
            return httpx.Response(200, json=payload(items=[channel(events=[event()])]))
        fetches = []
        def handler(req):
            if req.url.path == '/moskva/':
                fetches.append(req.url.path)
                # Bootstrap page publishes a stale token; the refresh page the real one.
                return httpx.Response(200, text=PAGE_HTML if len(fetches) > 1
                                      else PAGE_HTML.replace(TOKEN, TOKEN + 'x'))
            return make_handler(schedule_fn)(req)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            rows = s._day(DAY)
            self.assertIn('850', rows)
            self.assertEqual(len(seen), 2)
            self.assertNotEqual(seen[0], seen[1])  # refreshed, not reused
            self.assertEqual(seen[1], TOKEN)
            self.assertEqual(len(fetches), 2)      # page re-fetched to refresh the token

    def test_403_again_stops_source(self):
        def schedule_fn(req):
            return httpx.Response(403)
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            with self.assertRaises(StopSource):
                s._day(DAY)

    def test_missing_token_stops_source(self):
        def schedule_fn(req):
            return httpx.Response(200, json=payload(items=[channel()]))
        with httpx.Client(transport=httpx.MockTransport(
                make_handler(schedule_fn, page_html='<html><body>no token</body></html>'))) \
                as client, patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            with self.assertRaises(StopSource):
                s._day(DAY)

    def test_robots_denial_stops_source(self):
        def schedule_fn(req):
            raise AssertionError('network must not be used')
        with httpx.Client(transport=httpx.MockTransport(
                make_handler(schedule_fn, robots='User-agent: *\nDisallow: /'))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            with self.assertRaises(StopSource):
                s._day(DAY)

    def test_malformed_json_stops_source(self):
        def schedule_fn(req):
            return httpx.Response(200, text='{not json', headers={'content-type': 'application/json'})
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            with self.assertRaises(StopSource):
                s._day(DAY)

    def test_wrong_content_type_stops_source(self):
        def schedule_fn(req):
            return httpx.Response(200, text='x', headers={'content-type': 'text/html'})
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            with self.assertRaises(StopSource):
                s._day(DAY)

    def test_repeated_page_stops_source(self):
        def schedule_fn(req):
            if params_of(req)['page'] == '2':
                return httpx.Response(200, json=payload(
                    items=[channel(850, events=[event()])], has_next=True))
            return httpx.Response(200, json=payload(
                items=[channel(850, events=[event()])], has_next=True))
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            with self.assertRaises(StopSource):
                s._day(DAY)

    def test_conflicting_duplicate_channel_stops_source(self):
        def schedule_fn(req):
            if params_of(req)['page'] == '1':
                return httpx.Response(200, json=payload(
                    items=[channel(850, 'One', '/moskva/channel/850/', events=[event()])],
                    has_next=True))
            return httpx.Response(200, json=payload(
                items=[channel(850, 'Different', '/moskva/channel/850/', events=[event()])],
                has_next=False))
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            with self.assertRaises(StopSource):
                s._day(DAY)

    def test_cancel_before_network(self):
        def schedule_fn(req):
            raise AssertionError('network must not be used')
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            s.cancelled = lambda: True
            with self.assertRaises(StopSource):
                s._day(DAY)

    def test_schedule_channel_absent(self):
        def schedule_fn(req):
            return httpx.Response(200, json=payload(
                items=[channel(850, events=[event()])], has_next=False))
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            s._day(DAY)
            ch = parse_channel(channel(999))
            with self.assertRaises(ScheduleUnavailable):
                s.schedule(ch, DAY)

    def test_config_validation(self):
        def schedule_fn(req):
            return httpx.Response(200, json=payload(items=[channel()]))
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            with self.assertRaises(ValueError):
                Source({'timezone': 'Europe/Kaliningrad'}, client)
            with self.assertRaises(ValueError):
                Source({'timezone': 'Europe/Moscow', 'region': 0}, client)
            s = Source({'timezone': 'Europe/Moscow'}, client)
            self.assertEqual(s.region, 70)  # default
            self.assertGreaterEqual(s.delay, 2)

    def test_close_logs_timings(self):
        def schedule_fn(req):
            return httpx.Response(200, json=payload(items=[channel()]))
        with httpx.Client(transport=httpx.MockTransport(make_handler(schedule_fn))) as client, \
                patch('sources.tv_mail_ru.time.sleep'):
            s = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 2}, client)
            s._day(DAY)
            self.assertGreater(s.request_count, 0)
            s.close()


if __name__ == '__main__':
    unittest.main()