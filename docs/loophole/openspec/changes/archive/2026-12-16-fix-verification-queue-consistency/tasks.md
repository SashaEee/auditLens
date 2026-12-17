# Tasks

## 1. Актуальный вердикт и состав очередей

- [x] 1.1 Добавить в `tests/loophole/` репозиторные регрессии для `fraud_scheme` и `not_confirmed` по снимку, двух снимков с разными и равными датами, ручного вердикта после снимка, счётчиков каталога и страниц; проверить, что текущая реализация воспроизводит ошибочный состав.
- [x] 1.2 Реализовать в `repository.py` общие выражения актуального типа/даты и `AND NOT _ANY_DECISION_SQL` в `_AWAITING_SQL`, сохранив `limit`/`offset`; прогнать новые репозиторные тесты и `test_queue_pagination.py`.
- [x] 1.3 Проецировать актуальные `classification`/`reviewed_at` в истории и использовать то же правило для `previous` при `source=history` в `web.py`; обновить докстринги и прогнать API-тесты `test_vulnerabilities_redesign_api.py` и профильные тесты истории.
- [x] 1.4 Проверить единый срез `records`/`total` и взаимное исключение ожидающих/рассмотренных в `list_catalog_cases`, `get_record_detail`, `catalog_summary`; прогнать `test_queue_filters_search.py`, `test_catalog_classification.py` и `test_catalog_pagination.py`.

## 2. Карточка истории и переход из каталога

- [x] 2.1 Добавить браузерные регрессии: detail с предварительным типом не меняет актуальный вердикт истории; история → каталог → «Решить в очереди» даёт `history=false`, ожидающую запись и форму решения; обычные вкладки сохраняют историю.
- [x] 2.2 Изменить `loophole.jsx`: сохранять актуальные поля очереди поверх detail в read-only режиме и принудительно сбрасывать history ref/state только в обработчике «Решить в очереди»; прогнать новые и существующие тесты `test_vulnerabilities_redesign_ui.py`.
- [x] 2.3 Пересобрать `loophole.js` через `node scripts/build_loophole_js.mjs`; проверить SHA-256 через `test_vulnerabilities_redesign_contract.py::test_loophole_js_is_built_from_current_jsx` и отсутствие ошибок в браузере.

## 3. Атомарный principal и уникальные участники

- [x] 3.1 Добавить тесты конкурентной инициализации двумя независимыми сессиями, разных пользователей, non-SQLite advisory lock, видимости строки после commit и освобождения lock до завершения долгой бизнес-операции, старых дублей и обновления всех строк; зафиксировать воспроизведение дублей до исправления.
- [x] 3.2 Реализовать в `authorization.py` per-user `pg_advisory_xact_lock`, чтение/обновление всех строк и в `get_user_id()` ранний `session.commit()` до бизнес-операции; прогнать `test_queue_filters_search.py`, `test_admin_roles_audit.py` и новые concurrency/contract-тесты.
- [x] 3.3 Изменить `list_queue_participants()` на одного автора из `UNION` и канонический scalar-подзапрос имени; прогнать API/репозиторные тесты участников, включая `name: null` и отсутствие дублей `user_id`.

## 4. Интеграционная приёмка и область влияния

- [x] 4.1 Прогнать полный `tests/loophole` без сети и реальной БД, ruff изменённых Python-файлов и `git diff --check`; отделить исходные сбои окружения от регрессий и записать фактические результаты.
- [x] 4.2 Проверить сценарии истории, корректировки и прямого решения в браузере на 1440 и 390 px в обеих темах, включая поздние ответы и отсутствие горизонтального overflow; сохранить результаты проверки.
- [x] 4.3 Сверить diff с proposal/design, убедиться в сохранении чужой пагинации и неизменности `decide_snapshot()` и API-форм; обновить `docs/specs/domains/catalog.md` и повторить `bash scripts/sdd/refresh.sh` либо зафиксировать ограничение инструментария.

## Workflow follow-up

- После принятия реализации выполнить `openspec validate fix-verification-queue-consistency --strict --store auditlens-loophole` и архивировать изменение по проектному workflow.
- Проверить, что основная спецификация `verification-queue` после архивации содержит все добавленные требования без потери существующих.
