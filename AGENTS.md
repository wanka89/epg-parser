# AGENTS.md — путеводитель по проекту epg_parser

Этот файл заменяет полное исследование кода: здесь карта проекта, ключевые контракты и правила, чтобы агент мог сразу приступить к задаче.

## Что НЕ читать целиком (экономия токенов)

- `README.md` (566 строк) — пересказ истории версий (132 секции), дублирует CHANGELOG; целиком не читать.
- `main.py` (~2100 строк) — ищи нужную функцию по имени (`grep -n 'def collect'`), не открывай файл целиком.
- `CHANGELOG.md` — только последние 10 версий; старые в `docs/changelog/archive.md`, ищи по `^## 0\.0\.1\.NNN`.
- `webui/static/app.js` (213 КБ) — только через поиск по имени функции/строки.
- `sources/*/channels.json`, `regions.json`, `picon_220x132/` — это данные и картинки, не код; в контекст не нужны.
- `data/` (если существует) — рантайм-данные SQLite.
- Тесты `tests/docker_*.py` — читаются только когда задача про Docker.

Правило: сначала `grep` по имени символа → потом чтение 50–100 строк вокруг совпадения, а не весь файл.

## Что это

**Modular EPG** (v0.0.1.156, см. `VERSION`) — EPG-сервер: FastAPI + SQLite + Docker Compose.
Собирает телепрограммы с внешних источников, хранит в SQLite, выдаёт XMLTV (общий и по
профилям) и gzip. Интерфейс — SPA без фреймворка.

Стек: Python 3.12, `fastapi`, `uvicorn`, `httpx`, `beautifulsoup4`, `Pillow` (`requirements.txt`).
UI-сообщения и комментарии во многих местах на русском — так же и пиши новые пользовательские сообщения.

## Карта проекта

```
main.py                 # всё приложение: сбор, планировщик, все HTTP-эндпоинты (~2100 строк)
core/                   # ~50 модулей доменной логики
sources/                # модули источников (плагинаются реестром)
webui/                  # index.html + static/app.js + app.css (SPA)
picon_220x132/          # встроенная коллекция ~5600 PNG-логотипов (read-only в образе)
tests/                  # ~40 тестовых модулей + docker smoke/production
Dockerfile              # двухэтапная сборка, пользователь epg, volume /data
compose.yaml            # локальный запуск; compose.ghcr.yaml — из GHCR
config.json             # стартовый конфиг (копируется в $EPG_DATA/config.json)
CHANGELOG.md            # последние 10 версий; старые — docs/changelog/archive.md (только поиск!)
```

### core/ — по подсистемам

- **Хранилище**: `store.py` (SQLite, XMLTV-сборка `store.xml`, prune архива), `models.py`
  (`Channel`, `StopSource`, `TransientNetworkError`, `ChannelUnavailable`,
  `ScheduleUnavailable`, `ScheduleNotPublished`).
- **Источники/реестр**: `registry.py` — `discover_modules()` импортирует только локальные
  `sources.<name>` с `SOURCE_META`; `merged_config`, `due_sources` (планировщик),
  `is_single`/`single_channels` (одиночные источники с фиксированным `channel_id`).
- **Сбор**: `progress.py` (очередь, свежесть дней, `save_diagnostic`), `diagnostics.py`
  (`new_result`/`mark`/`finish` — статусы дней: cached/saved/not_published/unavailable/error),
  `recovery.py` (backoff и блокировка источника после ошибок), `http_source.py`
  (`wait_request`, троттлинг).
- **Группы каналов** (один логический канал = участники из разных источников):
  `channel_groups.py`, `auto_merge.py` (автообъединение дубликатов), `channel_duplicates.py`,
  `group_audit.py`, `group_routing.py` (маршрутизация по качеству), `group_quality.py`,
  `quality_history.py`, `merge_competition.py`, `merge_statistics.py`.
- **Алиасы**: `alias_library.py`, `alias_transfer.py`, `alias_export.py`, `channel_lookup.py`.
- **Пиконы (логотипы)** — большой блок: `picons.py` (провайдерские auto PNG, CDN),
  `picon_library.py` (индекс коллекции, SHA-256-дедупликация), `picon_matching.py`
  (подбор), `picon_assignments.py` (назначения/батчи), `picon_health.py` (аудит),
  `picon_processing.py` (профили обработки фона/edge_matte), `picon_output.py`
  (глобальный размер выдачи, LRU-кэш), `picon_storage.py` (оптимизация), `picon_import.py`
  (загрузка PNG/ZIP), `picon_bundle.py` (сборка в Docker).
- **EPG-профили** (индивидуальная выдача): `standalone_epg.py`, `iptv_playlists.py`,
  `iptv_matches.py`, `iptv_epg.py`, `profile_import.py`, `profile_collection.py`,
  `export_selection.py`, `export_cache.py` (LRU 8 выдач / 32 МиБ).
- **Регионы** (Яндекс): `channel_regions.py` (`Regions`, `CITIES`, `effective`,
  `channel_link`), `channel_time_versions.py`, `catalogues.py`.
- **Качество/покрытие**: `quality.py`, `schedule_quality.py`, `schedule_evidence.py`,
  `schedule_fingerprints.py`, `overview.py`, `images.py`, `text_entities.py`,
  `test_cleanup.py` (`remove_demo_data`).

### sources/ — контракт модуля

Каждый источник — пакет `sources/<name>/` с `__init__.py`, экспортирующий:

- `SOURCE_META: dict` — ключи: `catalogue_mode` (`independent` | `grouped` | `single`),
  `channel_id` (для `single`), `defaults`, `fields`, `test_only`.
- `Source(cfg)` — класс с методами `channels()`, `schedule(channel, day)`, `close()`.
  Для ротации: `collection_candidates()`, атрибуты `grouped`, `all_channels`,
  `test_channel_limit`, `last_channel_name`, `last_channel_logo`.
- Опционально `validate_catalogue_channel`, `cancel` (проверка отмены).

Существующие: `yandex` (самый большой; `channels.json` ~170 КБ, `regions.json`,
`VERIFIED_REGIONS`), `tricolor` (группированные батчи, `AGENT`), `ostwest`
(экспериментальный одиночный, `catalogue_mode=single`, часовой пояс Europe/Berlin
пока не подтверждён), `demo.py`. Имена папок должны проходить `[a-z][a-z0-9_]*`.

### main.py — что где

- Глобальное состояние: `state`, `picon_state`, `settings()`/`save()` (конфиг под
  `config_lock`), события `lock`, `stop`, `cancel`, `paused`, `duplicate_scan_lock`.
- `collect(names, target, manual)` — весь цикл сбора: очередь источников,
  по каналам по дням (`delta` от -1 до `days_forward-1`), свежий кэш из SQLite
  (`progress.fresh_days` → reused), inline-пиконы (`InlinePicons`), статистика `stat`.
- Планировщик `scheduler()` каждые 10 с: `due_sources` → `launch`; в простое —
  `idle_auto_merge`, `idle_quality`, `idle_aliases`.
- Эндпоинты: `/epg.xml`, `/epg.xml.gz`, `/api/status`, `/api/channels`,
  `/api/channel-groups/...` (audit, duplicates, merge-plan, merge-batch, undo,
  exclusions, lookup, quality-history), `/api/epg/profiles...`, `/api/picon-library/...`,
  `/api/sources`, `/api/picon-output` и др.

## Правила и конвенции (важно)

1. **Безопасность**: никакого импорта/выполнения кода из пользовательского ввода;
   dangerous POST требуют заголовок `X-EPG-Upload: 1`; robots.txt для провайдерских CDN;
   жёсткие лимиты на загрузки (PNG 2 МиБ, ZIP 64 МиБ, M3U 4 МиБ, тело профиля 2 МиБ).
2. **Conservative-политика**: массовые операции (назначение пиконов, автообъединение)
   только при единственных точных совпадениях; конфликты и неоднозначности требуют
   ручного подтверждения. Не ослабляй проверки в тестах.
3. **Ошибки хранилища**: `sqlite3.DatabaseError`, `OSError`, `StorageFailure` →
   `paused.set()` и остановка; сетевые — `TransientNetworkError`/`StopSource` → recovery
   с backoff. Сохраняй эту семантику при правках `collect()` и обработчиков.
4. **Данные переживают пересборку контейнера** — volume `/data` (`EPG_DATA`).
   Никаких миграций «на лету» без явного сценария; старые конфиги мигрируются
   (`migrate_common`, `migrate_legacy_flags` в `registry.py`).
5. **Версии**: файл `VERSION` (формат `0.0.1.NNN`), запись в `CHANGELOG.md` (русский,
   подробный) и коммит вида `0.0.1.NNN: <summary>` — одна версия на одну логическую задачу.
6. **Тесты синтетические**: HTML-фикстуры в тестах не подтверждают реальные сайты;
   live-проверки — отдельные workflow (`.github/workflows/live-yandex.yml`).

## Команды

```powershell
# Тесты — каноничная команда CI (EPG_TEST_MODE=1 включает test_only источники):
$env:EPG_TEST_MODE='1'; python -m unittest discover -s tests -q
# (pytest тоже работает, если установлен; в requirements.txt его нет)

# Перед коммитом — тот же набор, что гоняет CI:
python -m compileall -q core sources tests main.py
node --check webui/static/app.js
node tests/test_ui_lists.cjs

# Запуск приложения локально (данные в ./data)
uvicorn main:app --host 127.0.0.1 --port 8000

# Docker
docker compose up --build        # compose.yaml
```

CI: `.github/workflows/ci.yml` (тесты), `live-yandex.yml` (live-проверка Яндекса).

**Шум тестов на Windows**: исторически прогон выводил ~250 «ERROR» вида
`PermissionError [WinError 32]` при удалении временных каталогов — причина
(незакрытые соединения SQLite в `Store.db()` и в тестах) устранена в
0.0.1.160/0.0.1.161; для сырых `sqlite3.connect` в тестах используй хелпер
`tests/dbutil.py: open_db()`. Осталось два чисто виндовых отклонения:
`WinError 1314` (тест симлинков требует прав разработчика) и
`test_picon_matching` (0 != 1, воспроизводится без локальных правок).
В CI (Linux) прогон зелёный (~448 тестов, ~30 с). Реальную поломку ищи по
трейсбеку вне cleanup и вне этих двух известных отклонений.

## Где смотреть, если что-то конкретно

- «Как собирается расписание» → `main.py: collect()`, `core/progress.py`, `core/store.py`.
- «Новый источник» → скопировать паттерн `sources/ostwest/` (самый маленький полный пример),
  зарегистрировать через `SOURCE_META`, добавить тест по образцу `tests/test_ostwest.py`.
- «Выдача XMLTV / профилей» → `prepare_export`, `store.xml`, `core/standalone_epg.py`.
- «Пиконы» → `core/picon_*.py` + поиск в `docs/changelog/archive.md` по `^## 0\.0\.1\.14[2-9]`.
- «UI» → `webui/static/app.js` (весь фронт, но только grep!), тест `tests/test_ui_lists.cjs` (node).
- «Автообъединение/дубликаты» → `core/auto_merge.py`, `core/group_audit.py`, `core/channel_duplicates.py`.
- «Планировщик/очередь» → `core/registry.py: due_sources`, `core/progress.py`, `core/recovery.py`.
- «Ошибки сети при сборе» → `core/models.py` (классы исключений), `core/recovery.py`, `core/http_source.py`.
- «Экспорт XMLTV» → `main.py: prepare_export`, `core/store.py: xml`, `core/export_cache.py`, `core/export_selection.py`.
- «Кэш свежести расписаний» → `core/progress.py: fresh_days/fresh_snapshot`, `core/store.py`.
- «Docker/развёртывание» → `Dockerfile`, `compose*.yaml`, `tests/docker_*.py`.

При спорной семантике фичи читай запись её версии в CHANGELOG.md (последние) или
`docs/changelog/archive.md` (старые) — поиск по `^## 0\.0\.1\.NNN`, не весь файл.
