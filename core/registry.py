"""Discover trusted, locally installed source modules. No imports from user input."""
import importlib
import pkgutil
import re
from zoneinfo import ZoneInfo
import sources
from core.models import Channel

def discover_modules(include_test=False):
    result = {}
    for entry in pkgutil.iter_modules(sources.__path__):
        if not re.fullmatch(r'[a-z][a-z0-9_]*', entry.name):
            continue
        module = importlib.import_module(f'sources.{entry.name}')
        meta = getattr(module, 'SOURCE_META', None)
        if isinstance(meta, dict) and callable(getattr(module, 'Source', None)):
            if meta.get('test_only') and not include_test: continue
            result[entry.name] = (module, meta)
    return result

def is_single(meta):
    return meta.get('catalogue_mode')=='single'


def single_channels(source,meta,targets=()):
    """A single-channel adapter has a fixed local ID, not a mutable catalogue."""
    expected=meta.get('channel_id')
    if not isinstance(expected,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',expected):
        raise ValueError('Invalid single-source channel ID')
    rows=source.channels()
    if (not isinstance(rows,list) or len(rows)!=1 or not isinstance(rows[0],Channel)
            or rows[0].id!=expected or not isinstance(rows[0].name,str)
            or not rows[0].name.strip() or len(rows[0].name)>300):
        raise ValueError('Single source must return exactly its declared channel')
    if targets and expected not in targets:
        raise ValueError('Requested channel does not belong to this single source')
    return rows


def migrate_common(raw):
    """One-time migration: inherit former shared values, preserve explicit differences."""
    if raw.get('common_settings_version')==1:
        return False
    old_days=raw.get('days_forward',7)
    old_interval=raw.get('interval_hours',6)
    for cfg in raw.get('sources',{}).values():
        cfg.setdefault('inherit_days_forward',cfg.get('days_forward',old_days)==old_days)
        cfg.setdefault('inherit_interval',cfg.get('interval_hours',old_interval)==old_interval)
        cfg.setdefault('days_forward',old_days)
        cfg.setdefault('interval_hours',old_interval)
    raw.setdefault('archive_days',7)
    raw.setdefault('days_forward',7)
    if old_interval==6:
        raw['interval_hours']=48
    else:
        raw['interval_hours']=old_interval
    raw['common_settings_version']=1
    return True


def migrate_legacy_flags(raw):
    """Remove obsolete switches without silently enabling a previously blocked job."""
    changed=False
    # The source was added under a mistaken name; move its saved settings over.
    entry=raw.get('sources',{}).get('mailtv')
    if entry is not None and 'tv_mail_ru' not in raw.get('sources',{}):
        raw['sources'].pop('mailtv')
        entry['module']='sources.tv_mail_ru'
        raw['sources']['tv_mail_ru']=entry
        changed=True
    for cfg in raw.get('sources',{}).values():
        if 'authorized' in cfg:
            if cfg['authorized'] is not True:
                cfg['enabled']=False
            del cfg['authorized']
            changed=True
        if 'picons_authorized' in cfg:
            if cfg['picons_authorized'] is not True:
                cfg['auto_picons']=False
            del cfg['picons_authorized']
            changed=True
    return changed

def merged_config(raw, registry):
    result = dict(raw)
    result.setdefault('days_forward', 7)
    result.setdefault('interval_hours', 48)
    result.setdefault('archive_days', 7)
    saved = {name:dict(cfg) for name,cfg in raw.get('sources',{}).items()}
    migrate_legacy_flags({'sources':saved})
    result['sources'] = dict(saved)
    for name, (_, meta) in registry.items():
        cfg = {'enabled': False, 'timezone': 'UTC',
               'days_forward': result['days_forward'],
               'interval_hours': result['interval_hours']}
        cfg.update(meta.get('defaults', {}))
        previous=saved.get(name,{})
        cfg.update(previous)
        for field,flag in (('days_forward','inherit_days_forward'),('interval_hours','inherit_interval')):
            inherited=previous[field]==result[field] if field in previous else meta.get('defaults',{}).get(flag,True)
            cfg[flag]=previous.get(flag,inherited) is True
            if cfg[flag]:
                cfg[field]=result[field]
        cfg['module'] = f'sources.{name}'
        result['sources'][name] = cfg
    return result

def fields_for(meta):
    return {
        'enabled': {'label': 'Включён', 'type': 'bool'},
        'timezone': {'label': 'Часовой пояс', 'type': 'zone'},
        'inherit_days_forward': {'label': 'Использовать общий горизонт вперёд', 'type': 'bool'},
        'days_forward': {'label': 'Дней вперёд (если свои настройки)', 'type': 'int', 'min': 1, 'max': 14},
        'inherit_interval': {'label': 'Использовать общий интервал', 'type': 'bool'},
        'interval_hours': {'label': 'Интервал, часов (если свои настройки)', 'type': 'int', 'min': 1, 'max': 168},
        **meta.get('fields', {}),
    }

def apply_form(cfg, meta, form):
    result = dict(cfg)
    for key, spec in fields_for(meta).items():
        typ = spec['type']
        if typ == 'bool':
            result[key] = key in form
            continue
        if key not in form or len(form[key]) != 1:
            raise ValueError(f'Missing or repeated field: {key}')
        value = form[key][0].strip()
        if typ == 'int':
            value = int(value)
            if not spec['min'] <= value <= spec['max']:
                raise ValueError(f'Out of range: {key}')
        elif typ == 'zone':
            ZoneInfo(value)
        elif typ == 'region':
            if not re.fullmatch(r'[0-9]{1,8}', value):
                raise ValueError('Invalid region')
        elif typ == 'text':
            if len(value) > 1024:
                raise ValueError('Text too long')
        else:
            raise ValueError(f'Unsupported field: {key}')
        result[key] = value
    return result

def due_sources(config, registry, stats, now, recovery=None):
    from datetime import datetime
    names = []
    for name in registry:
        cfg = config['sources'][name]
        if not cfg.get('enabled'):
            continue
        pending=(recovery or {}).get(name)
        if pending:
            if not pending['blocked'] and pending['retry_at'] and now>=datetime.fromisoformat(pending['retry_at']):
                names.append(name)
            continue
        last = stats.get(name, {}).get('last_run')
        if not last or (now - datetime.fromisoformat(last)).total_seconds() >= cfg['interval_hours'] * 3600:
            names.append(name)
    return names
