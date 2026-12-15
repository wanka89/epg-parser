import unittest, tempfile
from pathlib import Path
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from xml.etree import ElementTree as ET
from sources.yandex import discover, parse_schedule, CatalogueNotRecognized, parse_sitemap, discover_sitemaps, SITEMAP, Source as Yandex
from core.models import StopSource, ChannelUnavailable, ScheduleUnavailable, ScheduleNotPublished
from tests.live_yandex import probe
from unittest.mock import Mock, patch
import httpx
import warnings
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from sources.demo import Source
from core.store import Store
from tests.dbutil import open_db
from core.images import image_url
from core.models import Channel, Programme

class Tests(unittest.TestCase):
    def test_seven_day_archive_and_boundary_overlap(self):
        now=datetime(2026,12,12,15,tzinfo=timezone.utc)
        boundary=datetime(2026,12,5,tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/'archive.sqlite')
            ch=Channel('1','Archive')
            programmes=[
                Programme(boundary-timedelta(hours=3),'Old',boundary-timedelta(hours=2)),
                Programme(boundary-timedelta(hours=1),'Boundary',boundary+timedelta(hours=1)),
            ]
            store.put('demo',ch,(boundary-timedelta(days=1)).date(),programmes)
            store.put('demo',ch,boundary.date(),[
                Programme(boundary+timedelta(hours=1),'Seven days',boundary+timedelta(hours=2))])
            store.put('demo',ch,now.date(),[Programme(now,'Today',now+timedelta(hours=1))])
            expected={'Boundary','Seven days','Today'}
            self.assertEqual({r[3] for r in store.snapshot(7,now)[1]},expected)
            xml=ET.fromstring(store.xml({'demo'},archive_days=7,now=now))
            self.assertEqual({p.findtext('title') for p in xml.findall('programme')},expected)
            store.prune(7,now)
            with store.db() as db:
                self.assertEqual({r[0] for r in db.execute('SELECT title FROM programmes')},expected)
            self.assertEqual({r[3] for r in store.snapshot(7,now+timedelta(days=1))[1]},{'Today'})

    def test_discovery(self):
        html='<a href="/213/channel/example-123">Тест</a><a href="/213/channel/example-123">Дубль</a><a href="https://evil.example/213/channel/e-42">Other</a>'
        self.assertEqual(discover(html),[Channel('123','Тест','https://tv.yandex.ru/213/channel/example-123')])
    def test_region_filter(self):
        html='<a href="/213/channel/a-12">A</a><a href="/2/channel/b-13">B</a>'
        self.assertEqual([c.id for c in discover(html, region='213')], ['12'])
    def test_live_probe_catalogue_missing(self):
        source=Mock()
        source.zone=ZoneInfo('Europe/Moscow')
        source.channels.side_effect=CatalogueNotRecognized('no links')
        source.schedule.return_value=[Programme(datetime.now(timezone.utc),'Synthetic')]
        self.assertFalse(probe(source))
        source.schedule.assert_called_once()
    def test_live_probe_stops_on_denial(self):
        source=Mock()
        source.channels.side_effect=StopSource('HTTP 403')
        with self.assertRaises(StopSource): probe(source)
        source.schedule.assert_not_called()
    def test_sitemap_region_and_origin(self):
        xml = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + ''.join(
            f'<url><loc>{url}</loc></url>' for url in [
                'https://tv.yandex.ru/213/channel/example-123',
                'https://tv.yandex.ru/213/channel/example-123',
                'https://tv.yandex.ru/2/channel/other-13',
                'https://evil.example/213/channel/e-42',
                'https://tv.yandex.ru/213/program/show-10',
            ]) + '</urlset>'
        channels, children = parse_sitemap(xml, '213')
        self.assertEqual(channels, [Channel('123','example','https://tv.yandex.ru/213/channel/example-123')])
        self.assertEqual(children, [])
    def test_sitemap_index_limit_and_cycle(self):
        index = '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>https://tv.yandex.ru/sitemap.xml</loc></sitemap><sitemap><loc>https://tv.yandex.ru/channels.xml</loc></sitemap><sitemap><loc>https://evil.example/x.xml</loc></sitemap></sitemapindex>'
        leaf = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://tv.yandex.ru/213/channel/a-12</loc></url></urlset>'
        fetch = Mock(side_effect=[index, leaf])
        self.assertEqual([c.id for c in discover_sitemaps(fetch,SITEMAP,'213')], ['12'])
        self.assertEqual([x.args[0] for x in fetch.call_args_list],[SITEMAP,'https://tv.yandex.ru/channels.xml'])
        fetch = Mock(return_value=index)
        self.assertEqual(discover_sitemaps(fetch,SITEMAP,'213',limit=1),[])
        fetch.assert_called_once_with(SITEMAP)
    def test_sitemap_reject_invalid(self):
        for xml in ['<html>not XML sitemap</html>', '<urlset', '<!DOCTYPE urlset><urlset/>']:
            with self.subTest(xml=xml), self.assertRaises(CatalogueNotRecognized):
                parse_sitemap(xml,'213')
    def test_catalogue_fallback_and_denial(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        leaf='<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://tv.yandex.ru/213/channel/a-12</loc></url></urlset>'
        source._get=Mock(side_effect=['<html></html>',leaf])
        self.assertEqual([c.id for c in source.channels()],['12'])
        self.assertEqual([x.args[0] for x in source._get.call_args_list],['https://tv.yandex.ru/213',SITEMAP])
        source._get=Mock(side_effect=StopSource('HTTP 403'))
        with self.assertRaises(StopSource): source.channels()
        source._get.assert_called_once()
    def test_real_sitemap_canonical_paths(self):
        # URL shapes observed in the user's server diagnostic, not copied schedules.
        urls=['https://tv.yandex.ru/channel/2x2-29',
              'https://tv.yandex.ru/channel/11-kanal-164',
              'https://tv.yandex.ru/channel/2x2-29',
              'https://tv.yandex.ru/213/channel/2x2-29',
              'https://tv.yandex.ru/2/channel/other-13',
              'https://tv.yandex.ru/channel/8-kanal-1111',
              'https://tv.yandex.ru/channel/8-kanal-1197',
              'https://evil.example/channel/evil-42',
              'https://tv.yandex.ru/channel/2x2-29?date=2026-12-11']
        xml='<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'+''.join(f'<url><loc>{u}</loc></url>' for u in urls)+'</urlset>'
        channels,_=parse_sitemap(xml,'213')
        self.assertEqual([c.id for c in channels],['29','164','1111','1197'])
        self.assertEqual(channels[0].url,'https://tv.yandex.ru/213/channel/2x2-29')
        self.assertEqual(channels[1].url,'https://tv.yandex.ru/channel/11-kanal-164')
    def test_global_catalogue_single_channel_default(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        xml='<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://tv.yandex.ru/channel/2x2-29</loc></url><url><loc>https://tv.yandex.ru/channel/moskva-doverie-641</loc></url></urlset>'
        source._get=Mock(side_effect=['<html></html>',xml])
        self.assertEqual([c.id for c in source.channels()],['641'])
        source.all_channels=True
        source._get=Mock(side_effect=['<html></html>',xml])
        self.assertEqual([c.id for c in source.channels()],['29','641'])
    def test_limited_catalogue_selection_and_full_mode(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow','test_channel_limit':5})
        self.addCleanup(source.close)
        ids=['164','22','29','95','191','641','123']
        xml='<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'+''.join(
            f'<url><loc>https://tv.yandex.ru/channel/test-{cid}</loc></url>' for cid in ids)+'</urlset>'
        source._get=Mock(side_effect=['<html></html>',xml])
        self.assertEqual([ch.id for ch in source.channels()],['641','29','95','191','22'])
        self.assertEqual(source.candidate_count,7)
        source.all_channels=True
        source._get=Mock(side_effect=['<html></html>',xml])
        self.assertEqual([ch.id for ch in source.channels()],ids)
    def test_invalid_channel_limit(self):
        for limit in (0,51,True,'5'):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow','test_channel_limit':limit})
    def test_xml_response_does_not_use_html_parser(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        xml='<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"/>'
        source._request=Mock(side_effect=[
            httpx.Response(200,text='User-agent: *\nAllow: /',request=httpx.Request('GET','https://tv.yandex.ru/robots.txt')),
            httpx.Response(200,text=xml,headers={'content-type':'application/xml'},request=httpx.Request('GET',SITEMAP))])
        with warnings.catch_warnings():
            warnings.simplefilter('error', XMLParsedAsHTMLWarning)
            self.assertEqual(source._get(SITEMAP),xml)
    def test_yandex_schedule_parses_html_once_and_preserves_captcha_stop(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        day=date(2026,12,11)
        ch=Channel('641','Test','https://tv.yandex.ru/channel/moskva-doverie-641')
        url='https://tv.yandex.ru/213/channel/moskva-doverie-641?date=2026-12-11'
        html=('<title>Канал «Москва Доверие» — программа передач онлайн в Москве — Яндекс.Телепрограмма</title>'
              '<a href="/213/channel/moskva-doverie-641">Test<meta itemprop="logo" content="https://yastatic.net/logo.png"></a>'
              '<li>04:45<h3>Test A</h3></li><li>05:10<h3>Test B</h3></li>')
        def response(text, url):
            return httpx.Response(200,text=text,request=httpx.Request('GET',url))
        source._request=Mock(side_effect=[
            response('User-agent: *\nAllow: /','https://tv.yandex.ru/robots.txt'),
            response(html,url),response('<input name="rep">',url)])
        with patch('sources.yandex.parser.BeautifulSoup',wraps=BeautifulSoup) as parser:
            events=source.schedule(ch,day)
            self.assertEqual(parser.call_count,1)
            self.assertEqual([e.title for e in events],['Test A','Test B'])
            self.assertEqual(source.last_channel_name,'Москва Доверие')
            self.assertEqual(source.last_channel_logo,'https://yastatic.net/logo.png')
            with self.assertRaisesRegex(StopSource,'Possible CAPTCHA'):
                source.schedule(ch,day)
            self.assertEqual(parser.call_count,2)
            self.assertEqual(source.last_channel_name,'')
            self.assertEqual(source.last_channel_logo,'')
        self.assertEqual(source._request.call_count,3)

    def test_schedule_uses_regional_url(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        day=date(2026,12,11)
        source._get=Mock(return_value='<li>04:45<h3>Test A</h3></li><li>05:10<h3>Test B</h3></li>')
        expected='https://tv.yandex.ru/213/channel/moskva-doverie-641?date=2026-12-11'
        for url in ['https://tv.yandex.ru/channel/moskva-doverie-641',
                    'https://tv.yandex.ru/213/channel/moskva-doverie-641']:
            with self.subTest(url=url):
                source._get.reset_mock()
                events=source.schedule(Channel('641','Test',url),day)
                source._get.assert_called_once_with(expected)
                self.assertEqual(len(events),2)
                self.assertEqual(events[0].start.utcoffset(),timedelta(hours=3))
    def test_schedule_rejects_wrong_channel_or_origin(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        source._get=Mock()
        for url in ['https://evil.example/channel/test-641',
                    'https://tv.yandex.ru/2/channel/test-641',
                    'https://tv.yandex.ru/channel/test-642',
                    'https://tv.yandex.ru/channel/test-641?date=2026-12-11']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                source.schedule(Channel('641','Test',url),date(2026,12,11))
        source._get.assert_not_called()
    def test_only_exact_regional_home_redirect_skips_channel(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        url='https://tv.yandex.ru/213/channel/12-kanal-24?date=2026-12-10'
        source.delay=0
        response=Mock()
        source.client.close()
        source.client=httpx.Client(transport=httpx.MockTransport(response))
        cases=[
            (302,'/213?date=2026-12-10',ChannelUnavailable),
            (302,'https://tv.yandex.ru/213?date=2026-12-10',ChannelUnavailable),
            (302,'/213?date=2026-12-11',StopSource),
            (302,'/213?date=2026-12-10&captcha=1',StopSource),
            (302,'/2?date=2026-12-10',StopSource),
            (302,'/?date=2026-12-10',StopSource),
            (302,'https://evil.example/213?date=2026-12-10',StopSource),
            (302,'/captcha',StopSource),
            (301,'/213?date=2026-12-10',StopSource),
            (403,'/213?date=2026-12-10',StopSource),
            (429,'/213?date=2026-12-10',StopSource),
            (503,'/213?date=2026-12-10',StopSource),
        ]
        for status,location,expected in cases:
            with self.subTest(status=status,location=location):
                response.reset_mock()
                response.return_value=httpx.Response(status,headers={'location':location})
                with self.assertRaises(expected):
                    source._request(url)
                response.assert_called_once()
                self.assertEqual(str(response.call_args.args[0].url),url)
        with self.assertRaises(StopSource):
            source._request('https://tv.yandex.ru/213')
    def test_explicit_empty_schedule_is_local(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        ch=Channel('1326','Aiva','https://tv.yandex.ru/channel/aiva-1326')
        day=date(2026,12,14)
        source._get=Mock(return_value='<div class="channel-controller__schedule"><div class="channel-schedule__empty-splash">Информация о сеансах отсутствует</div></div>')
        with self.assertRaises(ScheduleNotPublished):
            source.schedule(ch,day)
        source._get.assert_called_once_with('https://tv.yandex.ru/213/channel/aiva-1326?date=2026-12-14')

    def test_empty_marker_requires_matching_text_and_no_events(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        ch=Channel('1326','Aiva','https://tv.yandex.ru/channel/aiva-1326')
        day=date(2026,12,14)
        for markup in ('<p>Информация о сеансах отсутствует</p>',
                       '<div class="channel-schedule__empty-splash">Unknown</div>',
                       '<div class="channel-schedule__empty-splash"></div>'):
            with self.subTest(markup=markup):
                source._get=Mock(return_value=markup)
                with self.assertRaises(StopSource):
                    source.schedule(ch,day)
        source._get=Mock(return_value='<div class="channel-schedule__empty-splash">Информация о сеансах отсутствует</div><div class="channel-schedule__event">12:00<h3>Test</h3></div>')
        self.assertEqual(len(source.schedule(ch,day)),1)

    def test_schedule_404_is_local(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        url='https://tv.yandex.ru/213/channel/12-kanal-24?date=2026-12-10'
        response=httpx.Response(404,request=httpx.Request('GET',url))
        source._get=Mock(side_effect=httpx.HTTPStatusError('404',request=response.request,response=response))
        with self.assertRaises(ScheduleUnavailable):
            source.schedule(Channel('24','Test','https://tv.yandex.ru/channel/12-kanal-24'),date(2026,12,10))
        source._get.assert_called_once_with(url)
    def test_schedule_does_not_follow_redirect(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        source._get=Mock(side_effect=StopSource('HTTP 302'))
        with self.assertRaises(StopSource):
            source.schedule(Channel('641','Test','https://tv.yandex.ru/channel/moskva-doverie-641'),date(2026,12,11))
        source._get.assert_called_once_with('https://tv.yandex.ru/213/channel/moskva-doverie-641?date=2026-12-11')
    def test_marked_extended_broadcast_day(self):
        day=date(2026,12,15)
        zone=ZoneInfo('Europe/Moscow')
        # All 37 clock values were observed in server diagnostics.
        # Synthetic titles keep the fixture independent of programme content.
        clocks=('00:00 06:00 06:10 06:35 07:05 07:30 08:00 08:45 08:55 '
                '10:30 11:25 12:20 13:15 14:05 14:55 15:10 15:35 16:25 '
                '16:55 17:35 18:45 19:55 20:00 21:05 22:15 22:50 23:40 '
                '00:30 00:35 01:20 02:10 02:55 03:25 03:55 04:05 04:15 04:45').split()
        html='<aside>01:00<h3>Unrelated</h3></aside>'+''.join(
            f'<div class="channel-schedule__event"><span>{clock}</span><h3>Test {i}</h3></div>'
            for i,clock in enumerate(clocks))
        events=parse_schedule(html,day,zone)
        self.assertEqual(len(events),37)
        self.assertEqual(events[0].start,datetime(2026,12,15,0,0,tzinfo=zone))
        self.assertEqual(events[27].start,datetime(2026,12,16,0,30,tzinfo=zone))
        self.assertEqual(events[-1].start,datetime(2026,12,16,4,45,tzinfo=zone))
        self.assertEqual(events[26].stop,events[27].start)
        self.assertIsNone(events[-1].stop)
    def test_marked_schedule_rejects_bad_rows_and_limits(self):
        def markup(clocks):
            return ''.join(f'<div class="channel-schedule__event">{clock}<h3>Test {i}</h3></div>'
                           for i,clock in enumerate(clocks))
        for clocks in [('00:00','23:40','00:30','08:01'),
                       ('23:40','00:30','23:40','00:30'),
                       ('12:00','11:59'),
                       ('12:00','not a clock')]:
            with self.subTest(clocks=clocks), self.assertRaises(ValueError):
                parse_schedule(markup(clocks),date(2026,12,15),ZoneInfo('Europe/Moscow'))
        with self.assertRaises(ValueError):
            parse_schedule('<li>00:00<h3>A</h3></li><li>23:40<h3>B</h3></li><li>04:45<h3>C</h3></li>',
                           date(2026,12,15),ZoneInfo('Europe/Moscow'))
    def test_invalid_schedule_is_local_but_unrecognized_stops(self):
        source=Yandex({'authorized':True,'region':'213','timezone':'Europe/Moscow'})
        self.addCleanup(source.close)
        channel=Channel('641','Test','https://tv.yandex.ru/channel/moskva-doverie-641')
        day=date(2026,12,15)
        source._get=Mock(return_value='<div class="channel-schedule__event">12:00<h3>A</h3></div><div class="channel-schedule__event">11:00<h3>B</h3></div>')
        with self.assertRaises(ValueError):
            source.schedule(channel,day)
        source._get=Mock(return_value='<html><h1>Unrecognized layout</h1></html>')
        with self.assertRaises(StopSource):
            source.schedule(channel,day)
    def test_midnight(self):
        html='<ul><li><span>23:00</span><h3>A</h3></li><li><span>00:30</span><h3>B</h3></li></ul>'
        events=parse_schedule(html,date(2026,12,11),ZoneInfo('Europe/Moscow'))
        self.assertEqual(events[1].start.day,12); self.assertEqual(events[0].stop,events[1].start); self.assertIsNone(events[1].stop)
    def test_empty(self):
        with self.assertRaises(ValueError): parse_schedule('<h3>Not a schedule</h3>',date.today(),ZoneInfo('UTC'))
    def test_storage(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'test.sqlite'); ch=Channel('1','A & B'); start=datetime.now(timezone.utc); today=start.date()
            store.put('demo',ch,today,[Programme(start,'<test>')])
            with self.assertRaises(ValueError): store.put('demo',ch,today,[])
            root=ET.fromstring(store.xml({'demo'})); self.assertEqual(root.find('channel/display-name').text,'A & B'); self.assertEqual(root.find('programme/title').text,'<test>')
            self.assertEqual(len(ET.fromstring(store.xml(set()))),0)
    def test_schedule_conflicting_and_reversed(self):
        for html in [
            '<li>12:00<h3>A</h3></li><li>12:00<h3>B</h3></li>',
            '<li>12:00<h3>A</h3></li><li>11:00<h3>B</h3></li>',
            '<li>23:00<h3>A</h3></li><li>00:00<h3>B</h3></li><li>23:00<h3>C</h3></li><li>00:00<h3>D</h3></li>',
        ]:
            with self.subTest(html=html), self.assertRaises(ValueError):
                parse_schedule(html,date.today(),ZoneInfo('UTC'))
    def test_schedule_duplicate_and_last_stop(self):
        html='<li>23:00<h3>A</h3></li><li>23:00<h3>A</h3></li><li>00:30<h3>B</h3></li>'
        events=parse_schedule(html,date.today(),ZoneInfo('Europe/Moscow'))
        self.assertEqual(len(events),2)
        self.assertEqual(events[0].stop,events[1].start)
        self.assertIsNone(events[-1].stop)
    def test_store_preserves_partial_yandex(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db'); ch=Channel('1','Test')
            start=datetime.now(timezone.utc).replace(minute=0,second=0,microsecond=0)
            events=[Programme(start+timedelta(hours=i),str(i)) for i in range(10)]
            store.put('yandex',ch,start.date(),events)
            for partial in [events[:3],events[3:],events[:7]]:
                with self.assertRaisesRegex(ValueError,'partial schedule'):
                    store.put('yandex',ch,start.date(),partial)
                self.assertEqual(len(store.snapshot()[1]),10)
            revised=[Programme(p.start,'Revised '+p.title) for p in events]
            store.put('yandex',ch,start.date(),revised)
            self.assertEqual(store.snapshot()[1][0][3],'Revised 0')
    def test_store_preserves_metadata_of_matching_broadcast(self):
        for source in ('yandex','tricolor'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as d:
                store=Store(Path(d)/'db'); ch=Channel('1','Test')
                start=datetime(2026,12,13,10,tzinfo=timezone.utc)
                end=start+timedelta(hours=1)
                day=start.date()
                scope='same-region'
                def save(event,scope=scope):
                    store.put(source,ch,day,[event],cache_scope=scope)
                    return store.snapshot(now=start)[1][0]
                original=Programme(start,'A',end,'Old description','News',episode='1')
                save(original)
                row=save(Programme(start,'A',end,episode='1'))
                self.assertEqual(row[4:6],('Old description','News'))
                self.assertEqual(ET.fromstring(store.xml({source},now=start)).find('programme').findtext('desc'),'Old description')
                row=save(Programme(start,'A',end,'Updated description','Updated category',episode='1'))
                self.assertEqual(row[4:6],('Updated description','Updated category'))
                for replacement in (
                    Programme(start,'Different title',end),
                    Programme(start,'A',end+timedelta(minutes=5)),
                    Programme(start,'A',end,episode='2'),
                ):
                    save(original)
                    self.assertEqual(save(replacement)[4:6],('',''))
                save(original)
                self.assertEqual(save(Programme(start,'A',end),'new-region')[4:6],('',''))

    def test_store_rejects_invalid_sequence(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db'); ch=Channel('1','Test')
            start=datetime.now(timezone.utc)
            good=Programme(start,'Good')
            store.put('demo',ch,start.date(),[good])
            for bad in [[Programme(start,' ')],[good,good],[Programme(start+timedelta(hours=1),'Later'),good]]:
                with self.assertRaises(ValueError): store.put('demo',ch,start.date(),bad)
                self.assertEqual(store.snapshot()[1][0][3],'Good')
    def test_store_cross_day_stop_and_large_gap(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db'); ch=Channel('1','Test')
            start=datetime.now(timezone.utc).replace(hour=23,minute=0,second=0,microsecond=0)
            next_start=start+timedelta(hours=2)
            store.put('demo',ch,start.date(),[Programme(start,'Night')])
            store.put('demo',ch,next_start.date(),[Programme(next_start,'Morning')])
            rows=store.snapshot()[1]
            self.assertEqual(rows[0][2],rows[1][1])
            self.assertIsNone(rows[1][2])
            self.assertIn('stop',ET.fromstring(store.xml({'demo'})).find('programme').attrib)
            far=start+timedelta(hours=10)
            store.put('demo',ch,far.date(),[Programme(far,'Late')])
            self.assertIsNone(store.snapshot()[1][0][2])
    def test_metadata_microdata(self):
        html = ('<ul><li><time>10:00</time><h3>A</h3>'
                '<meta itemprop="description" content="Описание &amp; детали">'
                '<span itemprop="genre">Новости</span>'
                '<meta itemprop="alternateName" content="Выпуск">'
                '<meta itemprop="episodeNumber" content="7">'
                '<span itemprop="contentRating">12+</span></li>'
                '<li>11:00<h3>B</h3></li></ul>')
        a,b = parse_schedule(html,date.today(),ZoneInfo('UTC'))
        self.assertEqual((a.description,a.category,a.subtitle,a.episode,a.rating),
                         ('Описание & детали','Новости','Выпуск','7','12+'))
        self.assertEqual(a.stop,b.start)
        self.assertEqual(b.description,'')
    def test_metadata_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db'); ch=Channel('1','Test')
            start=datetime.now(timezone.utc)
            event=Programme(start,'A',description='Desc & details',category='News',
                            subtitle='Part <1>',episode='7',rating='12+')
            store.put('demo',ch,start.date(),[event])
            row=store.snapshot()[1][0]
            self.assertEqual(row[4:],('Desc & details','News','Part <1>','7','12+',''))
            p=ET.fromstring(store.xml({'demo'})).find('programme')
            self.assertEqual(p.findtext('sub-title'),'Part <1>')
            self.assertEqual(p.findtext('desc'),'Desc & details')
            self.assertEqual(p.findtext('category'),'News')
            self.assertEqual(p.findtext('episode-num'),'7')
            self.assertEqual(p.find('episode-num').get('system'),'onscreen')
            self.assertEqual(p.findtext('rating/value'),'12+')
    def test_metadata_migration(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'db'
            start=datetime.now(timezone.utc)
            with open_db(path) as c:
                c.execute('CREATE TABLE channels(id TEXT PRIMARY KEY, source TEXT, name TEXT)')
                c.execute('CREATE TABLE programmes(channel TEXT, day TEXT, start TEXT, stop TEXT, title TEXT, description TEXT, category TEXT, PRIMARY KEY(channel,day,start))')
                c.execute('INSERT INTO channels VALUES (?,?,?)',('demo.1','demo','Test'))
                c.execute('INSERT INTO programmes VALUES (?,?,?,?,?,?,?)',('demo.1',start.date().isoformat(),start.isoformat(),None,'Old','Desc','News'))
            for _ in range(2):
                store=Store(path)
                row=store.snapshot()[1][0]
                self.assertEqual(row[3:],('Old','Desc','News','','','',''))
                self.assertIsNone(ET.fromstring(store.xml({'demo'})).find('programme/sub-title'))
    def test_image_url_validation(self):
        for invalid in ['javascript:alert(1)', 'data:image/svg+xml,x', 'http://example.org/a', 'https://u:p@example.org/a', 'https://example.org:444/a', 'https://localhost/a', 'https://example.org/a b']:
            self.assertEqual(image_url(invalid),'')
        self.assertEqual(image_url('//cdn.example.org/logo.png','https://tv.yandex.ru'),'https://cdn.example.org/logo.png')
        self.assertEqual(image_url('/poster.jpg','https://tv.yandex.ru'),'https://tv.yandex.ru/poster.jpg')
    def test_image_microdata(self):
        html='<a href="/213/channel/a-12" aria-label="A"><img itemprop="logo" src="//cdn.example.org/logo.png"></a>'
        self.assertEqual(discover(html,region='213')[0].logo,'https://cdn.example.org/logo.png')
        events=parse_schedule('<li>12:00<h3>A</h3><meta itemprop="image" content="/poster.jpg"></li>',date.today(),ZoneInfo('UTC'))
        self.assertEqual(events[0].image,'https://tv.yandex.ru/poster.jpg')
    def test_image_roundtrip_and_missing_logo(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db'); start=datetime.now(timezone.utc)
            logo='https://cdn.example.org/logo.png'
            poster='https://cdn.example.org/poster.jpg?a=1&b=2'
            event=Programme(start,'A',image=poster)
            store.put('demo',Channel('1','Test',logo=logo),start.date(),[event])
            store.put('demo',Channel('1','Test'),start.date(),[event])
            root=ET.fromstring(store.xml({'demo'}))
            self.assertEqual(root.find('channel/icon').get('src'),logo)
            self.assertEqual(root.find('programme/icon').get('src'),poster)
            self.assertEqual(store.snapshot()[0][0][3],logo)
            self.assertEqual(store.snapshot()[1][0][9],poster)
            store.put('demo',Channel('1','Test',logo='javascript:bad'),start.date(),[Programme(start,'B',image='javascript:bad')])
            self.assertIsNone(ET.fromstring(store.xml({'demo'})).find('programme/icon'))
            self.assertEqual(store.snapshot()[0][0][3],logo)
    def test_demo(self):
        source=Source({'timezone':'Europe/Moscow'}); self.assertEqual(len(source.schedule(source.channels()[0],date.today())),12)
if __name__=='__main__': unittest.main()
