import unittest
from datetime import datetime, timezone, timedelta
from core.registry import discover_modules, merged_config, apply_form, due_sources, migrate_common, migrate_legacy_flags

class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry=discover_modules(include_test=True)
        self.config=merged_config({'days_forward':4,'interval_hours':9,'sources':{'demo':{'module':'evil.module'},'yandex':{'enabled':True}}},self.registry)
    def test_package_metadata(self):
        from pathlib import Path
        for name,mode in [('yandex','independent'),('tricolor','grouped')]:
            module,meta=self.registry[name]
            self.assertEqual(meta['id'],name)
            self.assertEqual(meta['catalogue_mode'],mode)
            self.assertTrue(Path(module.__file__).with_name('source.json').is_file())
            self.assertTrue(Path(module.__file__).with_name('channels.json').is_file())
            self.assertTrue(Path(module.__file__).with_name('parser.py').is_file())

    def test_discovery_and_legacy_migration(self):
        self.assertIn('demo',self.registry)
        self.assertIn('yandex',self.registry)
        self.assertIn('tricolor',self.registry)
        self.assertNotIn('dzen',self.registry)
        self.assertNotIn('dzen',self.config['sources'])
        self.assertFalse(self.config['sources']['tricolor']['enabled'])
        self.assertNotIn('authorized',self.config['sources']['tricolor'])
        self.assertEqual(self.config['sources']['demo']['module'],'sources.demo')
        self.assertEqual(self.config['sources']['demo']['days_forward'],4)
        self.assertEqual(self.config['sources']['demo']['interval_hours'],9)
        self.assertTrue(self.config['sources']['yandex']['enabled'])
        self.assertFalse(self.config['sources']['yandex']['auto_picons'])
        self.assertNotIn('picons_authorized',self.config['sources']['yandex'])
    def test_common_migration_and_inheritance(self):
        raw={'days_forward':7,'interval_hours':6,'sources':{
            'yandex':{'days_forward':3,'interval_hours':6,'region':'47'},
            'tricolor':{'days_forward':3,'interval_hours':24}}}
        self.assertTrue(migrate_common(raw))
        self.assertFalse(migrate_common(raw))
        cfg=merged_config(raw,self.registry)
        self.assertEqual(cfg['archive_days'],7)
        self.assertEqual(cfg['interval_hours'],48)
        self.assertTrue(cfg['sources']['yandex']['inherit_interval'])
        self.assertFalse(cfg['sources']['yandex']['inherit_days_forward'])
        self.assertEqual(cfg['sources']['yandex']['interval_hours'],48)
        self.assertEqual(cfg['sources']['yandex']['region'],'47')
        self.assertFalse(cfg['sources']['tricolor']['inherit_interval'])
        self.assertEqual(cfg['sources']['tricolor']['interval_hours'],24)
        raw.update(days_forward=9,interval_hours=72)
        cfg=merged_config(raw,self.registry)
        self.assertEqual(cfg['sources']['yandex']['days_forward'],3)
        self.assertEqual(cfg['sources']['yandex']['interval_hours'],72)
        self.assertEqual(cfg['sources']['tricolor']['days_forward'],3)
        self.assertEqual(cfg['sources']['demo']['interval_hours'],72)
        self.assertEqual(cfg['sources']['demo']['days_forward'],9)

    def test_form_validation(self):
        cfg=self.config['sources']['yandex']
        meta=self.registry['yandex'][1]
        form={'enabled':['on'],'timezone':['Europe/Moscow'],'days_forward':['3'],'interval_hours':['12'],'region':['213'],'delay':['3'],'test_channel_limit':['5']}
        updated=apply_form(cfg,meta,form)
        self.assertTrue(updated['enabled'])
        self.assertEqual(updated['interval_hours'],12)
        self.assertEqual(updated['test_channel_limit'],5)
        form['test_channel_limit']=['51']
        with self.assertRaises(ValueError): apply_form(cfg,meta,form)
        form['test_channel_limit']=['5']
        form['delay']=['0']
        with self.assertRaises(ValueError): apply_form(cfg,meta,form)
    def test_independent_schedule(self):
        now=datetime.now(timezone.utc)
        self.config['sources']['yandex'].update(enabled=True,authorized=True,interval_hours=24)
        stats={k:{'last_run':(now-timedelta(hours=10)).isoformat()} for k in ['demo','yandex']}
        self.assertEqual(due_sources(self.config,self.registry,stats,now),['demo'])
        self.assertCountEqual(due_sources(self.config,self.registry,{},now),['demo','yandex'])

    def test_legacy_flags_removed_without_enabling_blocked_jobs(self):
        raw={'sources':{'yandex':{'enabled':True,'authorized':False,'auto_picons':True,'picons_authorized':False},
                        'tricolor':{'enabled':True,'authorized':True,'auto_picons':True,'picons_authorized':True}}}
        self.assertTrue(migrate_legacy_flags(raw))
        self.assertFalse(migrate_legacy_flags(raw))
        self.assertEqual(raw['sources']['yandex'],{'enabled':False,'auto_picons':False})
        self.assertEqual(raw['sources']['tricolor'],{'enabled':True,'auto_picons':True})
        cfg=merged_config(raw,self.registry)
        for name in ('yandex','tricolor'):
            self.assertNotIn('authorized',cfg['sources'][name])
            self.assertNotIn('picons_authorized',cfg['sources'][name])
            self.assertNotIn('authorized',self.registry[name][1]['fields'])
            self.assertNotIn('picons_authorized',self.registry[name][1]['fields'])

    def test_demo_hidden_in_production(self):
        self.assertNotIn('demo',discover_modules())
        self.assertIn('demo',discover_modules(include_test=True))


    def test_single_source_contract(self):
        from types import SimpleNamespace
        from core.models import Channel
        from core.registry import single_channels,is_single
        meta={'catalogue_mode':'single','channel_id':'1'}
        channel=Channel('1','Example')
        source=SimpleNamespace(channels=lambda:[channel])
        self.assertTrue(is_single(meta))
        self.assertFalse(is_single(self.registry['yandex'][1]))
        self.assertEqual(single_channels(source,meta),[channel])
        self.assertEqual(single_channels(source,meta,{'1'}),[channel])
        with self.assertRaises(ValueError): single_channels(source,meta,{'2'})
        for rows in ([],[channel,channel],[Channel('2','Example')]):
            with self.assertRaises(ValueError):
                single_channels(SimpleNamespace(channels=lambda:rows),meta)
        with self.assertRaises(ValueError): single_channels(source,{'catalogue_mode':'single'})
    
    def test_single_source_navigation_is_not_a_module(self):
        from webui import render_home
        modules=[(name,meta['title'],self.config['sources'][name]) for name,(_,meta) in self.registry.items()]
        modules.append(('example','Example TV',self.config['sources']['demo']))
        html=render_home('test','',500,self.config,modules,single_ids={'example'})
        top=html.split('id="source-module-list"',1)[1].split('</div>',1)[0]
        self.assertIn('data-module="yandex"',top)
        self.assertIn('data-module="tricolor"',top)
        self.assertIn('data-module="__single__"',top)
        self.assertNotIn('data-module="example"',top)
        nested=html.split('id="single-source-list"',1)[1].split('</div>',1)[0]
        self.assertIn('data-module="example"',nested)
        self.assertNotIn('data-module="yandex"',nested)
        self.assertNotIn('__single__',self.registry)


    def test_ostwest_registered_disabled(self):
        module,meta=self.registry['ostwest']
        self.assertEqual(meta['catalogue_mode'],'single')
        self.assertEqual(meta['channel_id'],'1')
        self.assertFalse(self.config['sources']['ostwest']['enabled'])
        self.assertEqual(module.Source(self.config['sources']['ostwest']).channels()[0].id,'1')


    def test_single_default_interval_respects_saved_settings(self):
        default=self.config['sources']['ostwest']
        self.assertEqual(default['interval_hours'],24)
        self.assertFalse(default['inherit_interval'])
        self.assertTrue(default['inherit_days_forward'])
        self.assertEqual(default['days_forward'],4)
        for previous,expected,inherit in [
            ({'interval_hours':12,'inherit_interval':False},12,False),
            ({'interval_hours':48,'inherit_interval':True},9,True),
            ({'interval_hours':9},9,True),
            ({'interval_hours':12},12,False),
        ]:
            cfg=merged_config({'interval_hours':9,'sources':{'ostwest':previous}},self.registry)['sources']['ostwest']
            self.assertEqual(cfg['interval_hours'],expected)
            self.assertEqual(cfg['inherit_interval'],inherit)

    def test_mailtv_settings_move_to_tv_mail_ru(self):
        # The bundled source shipped under a mistaken name; saved settings must
        # follow the rename without losing the user's flags.
        raw={'sources':{'mailtv':{'enabled':True,'region':70,'delay':5,'module':'sources.mailtv'},
                        'yandex':{'enabled':False}}}
        self.assertTrue(migrate_legacy_flags(raw))
        self.assertFalse(migrate_legacy_flags(raw))
        self.assertNotIn('mailtv',raw['sources'])
        self.assertEqual(raw['sources']['tv_mail_ru'],
                         {'enabled':True,'region':70,'delay':5,'module':'sources.tv_mail_ru'})
        cfg=merged_config(raw,self.registry)
        self.assertNotIn('mailtv',cfg['sources'])
        self.assertEqual(cfg['sources']['tv_mail_ru']['enabled'],True)
        self.assertEqual(cfg['sources']['tv_mail_ru']['region'],70)

    def test_tv_mail_ru_registered(self):
        module,meta=self.registry['tv_mail_ru']
        self.assertEqual(meta['id'],'tv_mail_ru')
        self.assertEqual(meta['catalogue_mode'],'grouped')
        self.assertFalse(self.config['sources']['tv_mail_ru']['enabled'])
