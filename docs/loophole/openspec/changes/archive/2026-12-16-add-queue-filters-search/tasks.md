# Tasks

## 1. Согласование и подготовка

- [x] 1.1 Согласовать с владельцем изменение `src/bank_audit/loophole/repository.py` (красная зона `docs/specs/CONSTITUTION.md`: сборщик фильтров, новые аргументы `list_verification_queue` / `count_verification_queue` / `list_rejected_queue` / `count_rejected_queue`, ключи порядка `pub_new`/`pub_old`, список участников) и записать решение в `proposal.md` → проверка: в `proposal.md` есть ссылка или запись о согласовании.
- [x] 1.2 Пересобрать графы `bash scripts/sdd/refresh.sh` (AGENTS.md, `docs/specs/WORKFLOW.md`) и сверить входы и потребителей `_verification_queue_scope`, `list_verification_queue`, `list_rejected_queue`, `loadQueue` с указанными в `design.md` → проверка: `graphify-out/graph.json` и `.ua/domain-graph.json` существуют и расхождений нет, либо недоступность инструментария зафиксирована в `design.md`.

## 2. Репозиторий: сборщик фильтров и порядок

- [x] 2.1 Добавить в `repository.py` сборщик `_queue_filters(period_from, period_to, q_title, q_text, participant)` и композитор `_queue_where`: период по `published_at` (`>= from`, `< to + 1 день`), стоги `_QUEUE_TITLE_HAY` (`headline`, `title`) и `_QUEUE_TEXT_HAY` (`raw_text`, `snippet`, `summary`) с `LOWER/REPLACE` как в `_HAY_SQL`, цикл термов `search_terms` и запасная фраза, `_PARTICIPANT_SQL` (`EXISTS` по `loophole_record_decision` и цепочке решений по снимку) → проверка: новые репозиторные тесты `tests/loophole/test_queue_filters_search.py` (in-memory SQLite) проходят — запись со сменённым решением и запись только с решением по снимку находятся по `participant`; слово только в `raw_text` находится по `q_text` и не находится по `q_title`.
- [x] 2.2 Подключить фильтры к `list_verification_queue` / `count_verification_queue` (`participant` при `history=False` → `ValueError`) и к `list_rejected_queue` / `count_rejected_queue`; выдача и подсчёт идут через один сборщик → проверка: тесты — `total` равен числу записей под всеми фильтрами, при лимите меньше числа записей `count` меньше `total`; `participant` в ожидающем режиме → `ValueError`; без фильтров ответ прежний (действующие тесты очереди зелёные).
- [x] 2.3 Добавить ключи `pub_new`/`pub_old` (`COALESCE(published_at, collected_at)` + `record_id`) в `_QUEUE_SORTS`, `_QUEUE_HISTORY_SORTS`, `_REJECTED_SORTS` → проверка: тест порядка с записью без `published_at`; неизвестный `sort` по-прежнему даёт `ValueError`.
- [x] 2.4 Добавить `list_queue_participants()` — DISTINCT `decided_by` из двух журналов, непустые, по возрастанию → проверка: тест с участниками в обоих журналах (без дублей) и с пустой базой.
- [x] 2.5 Прогнать `python -m pytest tests/loophole/test_queue_filters_search.py tests/loophole/test_repository.py tests/loophole/test_queue_verdict_comments_authors.py -q` и `ruff check src/bank_audit/loophole/repository.py` → проверка: тесты зелёные, ruff чистый.

## 3. API

- [x] 3.1 В `web.py` добавить параметры `period_from`, `period_to`, `q_title`, `q_text`, `participant` в `GET /queue` и `GET /queue/rejected`, передать в репозиторий, `ValueError` → 422, обновить докстринги → проверка: API-тесты в `test_queue_filters_search.py` (`TestClient`): 422 для `participant` при `history=false`, 422 для неверной даты, 422 для неизвестного `sort`, 200 с `total` под фильтрами; ответ без фильтров совпадает с прежним.
- [x] 3.2 Добавить `GET /queue/participants` с `authorization.require_role(user_id, ROLE_CCKS_EXPERT, action="queue_access", …)` и ответом `{participants: [{user_id}]}` → проверка: тест 403 без роли (тело без идентификаторов) и 200 со списком; статическая проверка границы роли по образцу `test_queue_verdict_comments_authors.py`.
- [x] 3.3 Обновить действующие API-тесты `test_vulnerabilities_redesign_api.py` (варианты `sort`, отсутствие регрессий) → проверка: `python -m pytest tests/loophole/test_vulnerabilities_redesign_api.py tests/loophole/test_verdict_authorization_runtime.py -q` зелёные; `ruff check src/bank_audit/loophole/web.py` чистый.

## 4. Интерфейс

- [x] 4.1 В `loophole.jsx` добавить `queueFiltersRef`, `queueFilters`, `queueFiltersActive`, `applyQueueFilters`, `resetQueueFilters`; расширить `loadQueue` параметрами фильтра в обеих ветках (`participant` только в read-only) → проверка: контрактный тест JSX — `loadQueue` кладёт `period_from`/`q_title`/`q_text`/`participant` в `URLSearchParams`; runtime-тест — фильтр применяется, поздний ответ прежней выборки на экран не попадает.
- [x] 4.2 Сохранять фильтры в `toggleQueueHistory` / `openContext`, сбрасывать `participant` при переходе в ожидающий режим, расширить списки допустимых `sort` в `openContext` → проверка: тест — после «История» запрос содержит прежний период, после «К текущей очереди» — без `participant`.
- [x] 4.3 Добавить `queueFilterPanel` («Наименование», «Текст», период «с»/«по», «Участник ЦК» в read-only, «Сбросить фильтры» при активном) над ветками `queuePanel`, скрывать только при `queueDenied`; текстовые поля фиксируются по Enter/blur → проверка: контрактный тест — поля и подписи присутствуют, выбор участника только при `queueReadOnly`, кнопка сброса только при `queueFiltersActive`.
- [x] 4.4 Загружать `queueParticipants` при входе в read-only представление, `anonymous` → «Без авторизации», при сбое — пустой список → проверка: runtime-тест с заглушкой `/queue/participants` (явная ветка выше общей `/queue`) — варианты в select; при 404/500 — выбор «Все участники», очередь работает.
- [x] 4.5 Расширить «Порядок» вариантами «свежие публикации» / «старые публикации» → проверка: тест — четыре варианта в ожидающей и read-only очередях, `sort=pub_new` уходит в запрос; браузерная проверка scrollWidth панели и сегмента «Порядок» на 1440 и 390 не превышает контейнер (иначе — `select` по design.md).
- [x] 4.6 Пустое состояние при активных фильтрах — «Ничего не найдено по заданным фильтрам» и «Сбросить фильтры»; без фильтров прежние тексты → проверка: контрактный тест текстов; после сброса показывается прежнее пустое состояние.
- [x] 4.7 Стили панели в `loophole.css` по `DESIGN.md`; пересобрать `node scripts/build_loophole_js.mjs` → проверка: sha256-тест `loophole.js` проходит; `test_vulnerabilities_redesign_ui.py`, `test_final_layout_runtime.py`, `test_vulnerabilities_redesign_contract.py` обновлены и зелёные.

## 5. Интеграционная проверка

- [x] 5.1 Полный прогон `python -m pytest tests/loophole -q` и `ruff check src` → проверка: без регрессий.
- [x] 5.2 Браузерная проверка под экспертом ЦК КС на 1440 и 390: фильтры в трёх вкладках, «История», «Отклонено ЦК», переключение, сброс, пустые состояния → проверка: замечания записаны в отчёте; если Chromium недоступен — отмечено как непроверенное.
- [x] 5.3 Сверить diff с зоной влияния: `_verification_queue_scope`, `_AWAITING_SQL`, `_REJECTED_SQL`, `_catalog_where`, `catalog_summary` не менялись → проверка: `git diff --stat` и просмотр diff.

## 6. Правки по приёмке (15.12.2026)

- [x] 6.1 Икона сортировки по дате публикации в блоке фильтров (у «Дата публикации»): клик перебирает `pub_new` → `pub_old` → порядок режима; «Порядок» — прежний сегмент без pub-вариантов → проверка: UI-тест цикла и снятия при выборе в «Порядке»; контрактный тест.
- [x] 6.2 `loophole_principal.display_name` поддерживается из `X-Authentik-Name` (`authorization.touch_principal` из `get_user_id`, запись только при отсутствии/изменении); `GET /queue/participants` отдаёт `{user_id, name}` → проверка: репозиторный тест с именем и без, API-тест, тест `touch_principal`.
- [x] 6.3 Поле «Участник ЦК» с поиском по логину и ФИО (`.lp-dd`-поле + поповер `.lp-pop`/`.lp-pi`, стрелки/Enter/Esc) вместо системного списка → проверка: UI-тесты — фильтр по ФИО и по логину, выбор применяет `participant`, очистка снимает, при сбое `/queue/participants` поле показывает «Список участников недоступен», очередь работает.
- [x] 6.4 Пересборка `loophole.js`, скриншоты 1440/1180/390 + тёмная тема, полный прогон `tests/loophole`.

- [x] 6.5 «Текст» — живой поиск от 3 символов (дебаунс 350 мс, короче — без фильтра), «Наименование» — по-прежнему Enter/blur → проверка: UI-тест (2 символа — без запроса, 3 — запрос с q_text, возврат к 2 — фильтр снят), пересборка, скриншот.

## Workflow follow-up

- Обновить паспорта `docs/specs/domains/catalog.md` и `docs/specs/queue_split_history.md` по `docs/specs/WORKFLOW.md`, при необходимости — `bash scripts/sdd/refresh.sh --update-passports`.
- Архивировать change после приёмки (`openspec archive`) и проверить результат.
