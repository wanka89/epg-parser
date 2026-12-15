"""Live smoke test for tv.mail.ru; run as python -m tests.live_tv_mail_ru."""
import os
from datetime import datetime
from sources.tv_mail_ru import Source, ZONE
from core.models import StopSource, ScheduleUnavailable

def probe(source):
    day = datetime.now(ZONE).date()
    channels = source.channels()
    if not channels:
        raise ValueError('Empty catalogue')
    print(f'Каталог: {len(channels)} каналов (полнота не проверяется)', flush=True)
    logos = sum(1 for ch in channels if ch.logo.startswith('https://resizer.mail.ru/p/'))
    print(f'Логотипы: {logos}/{len(channels)} с валидным resizer-URL', flush=True)
    checked = 0
    for ch in channels[:10]:
        try:
            events = source.schedule(ch, day)
        except ScheduleUnavailable:
            continue
        if not events or not all(e.title and e.start.tzinfo is not None for e in events):
            raise ValueError(f'Неверное или пустое расписание: {ch.name}')
        if not all(a.start < b.start for a, b in zip(events, events[1:])):
            raise ValueError(f'Расписание не по порядку: {ch.name}')
        checked += 1
        print(f'{ch.name}: {len(events)} программ', flush=True)
        if checked == 3:
            break
    if not checked:
        raise ValueError('Ни один канал не вернул расписание')
    print(f'Проверено каналов: {checked}', flush=True)
    described = sum(1 for e in events if e.description)
    print(f'Описания: {described}/{len(events)} программ на последнем проверенном канале', flush=True)

def main():
    if os.environ.get('EPG_LIVE_AUTHORIZED') != 'true':
        raise SystemExit('Live-тест требует подтверждённого разрешения; установите EPG_LIVE_AUTHORIZED=true')
    source = Source({'timezone': 'Europe/Moscow', 'region': 70, 'delay': 3})
    try:
        probe(source)
    except StopSource as exc:
        raise SystemExit(f'Источник остановлен: {exc}') from exc
    finally:
        source.close()

if __name__ == '__main__':
    main()