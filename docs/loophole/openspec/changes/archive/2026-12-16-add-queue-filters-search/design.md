# Design

## Context

Мотивация — в `proposal.md` (Why). Здесь — только текущее состояние, которое определяет подход.

**Сервер.** Очередь ЦК КС — `GET /api/loophole/queue` (`src/bank_audit/loophole/web.py`): параметры `sort` (`old`/`conf`; в истории `new`/`old`), `classification`, `history`; выборку готовят `list_verification_queue` и `count_verification_queue` (`repository.py`) через общий предикат `_verification_queue_scope(classification, history) -> str` — строка `WHERE …` без параметров, `classification` подмешивается отдельно. Отклонённая очередь — `GET /queue/rejected` → `list_rejected_queue(sort)` / `count_rejected_queue()` с предикатом `_REJECTED_SQL`. Порядки: `_QUEUE_SORTS` (`collected_at`), `_QUEUE_HISTORY_SORTS` (`_QUEUE_REVIEWED_AT_SQL`), `_REJECTED_SORTS` (`classified_at`). Ответ обоих эндпоинтов — `{records, count, total}`; `raw_text` в SELECT нет.

**Поиск в общей базе** (`_catalog_where`): `search_terms(query_text) -> [[слово, основа]]` — не более 8 термов, стоп-слова и слова короче трёх символов (кроме цифр) отбрасываются, `_fold` приравнивает «ё»/«э» к «е», дефис превращается в `_` (любой символ); каждый терм — `hay LIKE :qw{i}`; если термов не осталось — фраза целиком. «Стог» `_HAY_SQL` — `title + snippet + headline + summary` с `LOWER/REPLACE`; на это же выражение построен триграммный индекс `migrations/093` (без `record.`, совпадение буква в букву). Период — `period_from`/`period_to` по `published_at` (`>= from`, `< to + 1 день`).

**Решения.** Ручной вердикт `POST /records/verdict` в одном запросе вызывает `update_verdict` и `add_record_decision(decided_by=user_id, previous, decision, comment, source)` — журнал `loophole_record_decision (record_id, decided_by, decided_at, decision, …)`, индекс `(record_id, decided_at)`. Решения по снимкам — `loophole_verification_decision (decided_by, decided_at)` по канонической цепочке import → candidate → snapshot → decision (`_ANY_DECISION_SQL`, `_verification_decisions_by_record`). Предикат истории — `(_REVIEWED_SQL OR _ANY_DECISION_SQL) AND is_loophole = TRUE`.

**Интерфейс** (`src/bank_audit/loophole/static/loophole.jsx`, предсобирается в `loophole.js`): `queueFilterRef = {classification, history, rejected}`, `queueSortRef`, `rejectedSortRef`, `loadQueue()` (useCallback без зависимостей, читает refs, защита `queueRequestRef` от поздних ответов), `toggleQueueHistory()`, `openContext()` (нормализация sort), `pickQueueSort()`, `queuePanel` (`lp-qhead`: заголовок, `queueCount`, переключатель «История», `seg("Порядок", …)`), пустые состояния по веткам `queueRejected / queueHistory`. В общей базе есть панель фильтров с `lp-search` и `fFrom/fTo → period_from/period_to`.

**Ограничения.** `loophole/repository.py` — красная зона (`docs/specs/CONSTITUTION.md`, «состав выборки и правила подсчёта»). Тесты — без сети и реальной БД (in-memory SQLite); в `tests/loophole/conftest.py` уже есть `loophole_record_decision`, `loophole_verification_decision`, candidate/snapshot/import. `loophole.js` пересобирается (`node scripts/build_loophole_js.mjs`), contract-тест сверяет sha256. Тексты и раскладка — по `DESIGN.md`, на русском.

## Goals / Non-Goals

**Goals:**

- Один сборщик условий фильтров для выдачи, подсчёта `total` обоих эндпоинтов — по образцу `_catalog_where`, чтобы правила не разошлись.
- Нулевые изменения ответа без фильтров и прежних значений `sort`.
- Одна панель и одно состояние фильтров на три представления; повторное использование `loadQueue` с её защитой от поздних ответов.
- Покрытие на in-memory SQLite без новых таблиц в `conftest.py`.

**Non-Goals:**

- Индекс под поиск по `raw_text`; подсветка совпадений (`terms`); пагинация; экспорт выборки.
- Фильтры в общей базе (`/catalog`) и модалке вердикта; изменения `catalog_summary`, `totals.*`, ролей и `GET /contexts`.
- Отображаемые имена участников (ФИО): ~~список отдаёт идентификаторы, как карточка сегодня.~~ Снято 15.12.2026: `X-Authentik-Name` уже приходит в `CurrentUser.name`, а `loophole_principal(username, display_name)` есть в схеме (миграция 042) и никем не заполнялась — `authorization.touch_principal` поддерживает её при запросах (запись только при отсутствии/изменении), `list_queue_participants` отдаёт `{user_id, name}` через LEFT JOIN; участники без строки отдаются с `name: null` и находятся по логину. Новых таблиц и миграций нет.

## Decisions

### 1. Сборщик фильтров `_queue_filters(…)`, общий для выдачи и подсчёта

Новая функция `_queue_filters(*, period_from, period_to, q_title, q_text, participant) -> tuple[list[str], dict]` возвращает условия и параметры; композитор `_queue_where(base_where, clauses)` добавляет их через `AND` к строке базового предиката. `list_verification_queue` / `count_verification_queue` и `list_rejected_queue` / `count_rejected_queue` принимают одинаковые именованные аргументы фильтров и вызывают сборщик — выдача и `total` не могут разойтись.

Альтернативы:
- *Расширить сигнатуру `_verification_queue_scope`* — он остаётся «базовым предикатом», который переиспользует `_AWAITING_SQL` и на который опираются статические тесты; отдельный сборщик меньше трогает красную зону.
- *Считать `total` только по выдаче (`len(records)`)* — теряет смысл при лимите 500; существующий сценарий «Счётчики без лимита» требует полного подсчёта.

### 2. Период — `period_from`/`period_to` по `published_at`, как в общей базе

Те же имена, тип `date` (FastAPI даёт 422 на неверный формат) и границы (`>= :period_from`, `< :period_to + timedelta(days=1)`), что у `GET /catalog`: интерфейс переиспользует форматирование `fFrom/fTo`, а поведение «`from > to` → пусто, а не ошибка» совпадает. Записи с пустым `published_at` под диапазон не попадают — так же, как в каталоге.

Альтернативы:
- *`collected_at` для ожидающих и `reviewed_at` для истории/отклонённых* — фильтр совпадал бы с датой в списке, но владелец выбрал дату публикации (15.12.2026): искать в истории нужно по дате поста, а не по дате проверки.
- *Два диапазона* — отвергнуты как избыточные для задачи.

### 3. Порядок по публикации — новые ключи `pub_new`/`pub_old` по `COALESCE(published_at, collected_at)`

Ключи добавляются во все три словаря порядка (`_QUEUE_SORTS`, `_QUEUE_HISTORY_SORTS`, `_REJECTED_SORTS`), существующие ключи не меняются. Записи без даты публикации упорядочиваются по дате сбора — `COALESCE` даёт одинаковый результат в PostgreSQL и SQLite, в отличие от `NULLS LAST`, который зависит от СУБД и направления. Tiebreaker — `record_id`.

Альтернативы:
- *Сменить смысл `new`/`old` на дату публикации* — **BREAKING** для клиентов и противоречит только что согласованному порядку «по дате вердикта» (архив `2026-12-15-add-rejected-queue`, решение владельца 15.12.2026) и умолчанию «кто дольше ждёт».
- *Два управления: поле сортировки + направление* — больше состояний и ширины при 390 px без выигрыша.

### 4. Поиск по наименованию — отдельный «стог» `headline + title`

`_QUEUE_TITLE_HAY` — то же `LOWER/REPLACE`-выражение, что в `_HAY_SQL`, но только по `record.headline` и `record.title`; каждый терм `search_terms(q_title)` → `hay LIKE :t{i}` (`%основа%`, дефис → `_`), без термов — фраза целиком. Значение поля — то, что список показывает как наименование (`headline || title || snippet`), минус `snippet`, который относится к тексту поста.

Альтернативы:
- *Переиспользовать индексированный `_CATALOG_HAY`* — включает `snippet` и `summary`, стирая различие «наименование / текст», которое запрос задаёт явно; выборка и так сужена предикатом режима до сотен строк, последовательный перебор по двум коротким полям дешев.
- *Свой триграммный индекс на стог наименования* — не закладывается; при замедлении добавляется отдельной миграцией (см. Risks).

### 5. Поиск по содержанию — «стог» `raw_text + snippet + summary`

`_QUEUE_TEXT_HAY` — `raw_text || snippet || summary` с тем же приведением; тот же цикл термов и тот же запасной вариант с фразой; термы `q_title` и `q_text` складываются по «И». `raw_text` в ответ по-прежнему не отдаётся — поиск идёт только на сервере. Индекс 093 `raw_text` не покрывает: добавить его в индексированное выражение нельзя без пересборки `CONCURRENTLY` и побайтового совпадения SQL и миграции.

Альтернативы:
- *`search_tsv` (гибридный путь `list_records`)* — колонка есть не всегда (`_has_column`), в SQLite-тестах отсутствует, русская конфигурация не даёт folds «ё»/«э», который обеспечивает `_fold`; LIKE сохраняет семантику каталога и детерминизм тестов.
- *Искать только по `snippet + summary` (индексированный стог)* — не покрывает «поиск по содержанию в тексте»: ключевые слова часто есть только в полном тексте.

### 6. Участник ЦК — `EXISTS` по двум журналам, «любое из решений»

```python
_PARTICIPANT_SQL = (
    "(EXISTS (SELECT 1 FROM loophole_record_decision AS md "
    "WHERE md.record_id = record.record_id AND md.decided_by = :participant) "
    "OR EXISTS (SELECT 1 FROM loophole_preliminary_import AS verification_import "
    "JOIN loophole_research_candidate AS candidate "
    "ON candidate.research_id = verification_import.research_id "
    "AND candidate.source_id = verification_import.source_id "
    "JOIN loophole_verification_snapshot AS snapshot "
    "ON snapshot.candidate_id = candidate.candidate_id "
    "JOIN loophole_verification_decision AS decision "
    "ON decision.snapshot_id = snapshot.snapshot_id "
    "WHERE verification_import.record_id = record.record_id "
    "AND decision.decided_by = :participant))"
)
```

Смысл «автор хотя бы одного решения, включая сменённые» выбран владельцем (15.12.2026). Второй `EXISTS` повторяет каноническую цепочку `_ANY_DECISION_SQL`: в историю входят записи только с решением по снимку, и их проверяющий должен находиться фильтром. `participant` при `history=false` → `ValueError` → 422 — тот же путь, что у `classification=not_confirmed`.

Альтернативы:
- *Только автор последнего решения* — отвергнут владельцем; запись, проверенная А и переигранная Б, не находилась бы по А.
- *Только журнал ручных вердиктов* — записи истории с одним решением по снимку остались бы видимыми, но не находились бы по своему проверяющему.

### 7. Список участников — `GET /queue/participants` за той же ролью

`SELECT DISTINCT decided_by … FROM loophole_record_decision WHERE decided_by IS NOT NULL AND decided_by <> '' UNION SELECT DISTINCT decided_by … FROM loophole_verification_decision WHERE … ORDER BY 1` → `{participants: [{user_id}]}`. Граница — `authorization.require_role(user_id, ROLE_CCKS_EXPERT, action="queue_access")` с тем же `detail`, что у `GET /queue`: список раскрывает логины экспертов, отказ → 401/403 и запись в `loophole_auth_audit`. Статический путь не конфликтует с `/queue` и `/queue/rejected`.

Альтернативы:
- *Отдавать `participants` внутри `GET /queue` при `history=true`* — список пересчитывался бы на каждое изменение фильтра и был бы привязан к выборке; отдельный эндпоинт загружается один раз за сессию.
- *Взять список из админки ролей (story 1.5)* — она доступна только администраторам и показывает действующих экспертов, а не всех, кто когда-либо решал.

### 8. Веб-слой — аддитивные параметры, 422 на недопустимые сочетания

`GET /queue` и `GET /queue/rejected` получают `period_from: date | None`, `period_to`, `q_title: str | None`, `q_text`, `participant: str | None`; все передаются в репозиторий, `ValueError` → 422 по действующему шаблону. Форма ответа не меняется; `total` считается с теми же фильтрами.

### 9. Интерфейс — общее состояние фильтров, панель, пустое состояние

- `queueFiltersRef = useRef({period_from: "", period_to: "", q_title: "", q_text: "", participant: ""})` — источник для `loadQueue` (refs, потому что `loadQueue` — useCallback без зависимостей); `queueFilters` в `useState` — для отрисовки; `queueFiltersActive` — производный флаг.
- `loadQueue` добавляет параметры фильтра в обе ветки (`/queue` и `/queue/rejected`); `participant` уходит только в read-only режимах (`history || rejected`). `applyQueueFilters(patch)` пишет ref и state, сбрасывает выбор и вызывает `loadQueue()`. «Наименование» держит локальное значение и фиксируется по Enter или blur только при изменении. «Текст» (правка по приёмке 16.12.2026) — живой поиск: контролируемое поле, от трёх символов фильтр применяется через 350 мс после ввода (антидребезг только при наборе — как в каталоге, DESIGN.md §7), короче трёх символов — без фильтра; внешние изменения фильтра (сброс, чип) синхронизируют поле, набор текста — нет. Дата — сразу при изменении.
- `toggleQueueHistory` и `openContext` фильтры сохраняют; при переходе в ожидающий режим (`history=false`, не `rejected`) `participant` сбрасывается. `resetQueueFilters()` очищает всё и перезагружает.
- Панель `queueFilterPanel` рендерится в `queuePanel` над ветками списка/пустого состояния/ошибки и скрывается только при `queueDenied`: иначе при пустой выборке пользователь не смог бы изменить фильтр. Пустое состояние при активных фильтрах — прежняя поверхность с изменённым заголовком «Ничего не найдено по заданным фильтрам» и кнопкой «Сбросить фильтры» перед прежними действиями.
- «Порядок»: ожидающие — `old` «сначала старые», `conf` «по вероятности»; read-only — `new`/`old` — прежний сегмент без pub-вариантов. Сортировка по дате публикации (правка по приёмке 15.12.2026, вместо системного списка `select`) — отдельная кнопка-иконка в панели фильтров у поля «Дата публикации»: клик перебирает `pub_new` → `pub_old` → порядок режима (`pickQueueSort`), состояние видно подсветкой `lp-dd-on`, стрелкой `up`/`down` и `title`/`aria-label`; выбор в сегменте снимает её. Списки допустимых значений в `openContext` включают `pub_new`/`pub_old`.
- «Участник ЦК» (правка по приёмке 15.12.2026, вместо системного списка) — поле в виде `.lp-dd` с поповером `.lp-pop`/`.lp-pi` по образцу банков каталога: ввод фильтрует участников по логину и ФИО без учёта регистра, стрелки и Enter выбирают, Esc и клик мимо закрывают; очистка поля снимает фильтр. Пункт показывает ФИО (или логин, если имени нет) и логин рядом.
- `queueParticipants` — состояние, загружается при первом входе в read-only представление и кэшируется; значение `anonymous` подписывается «Без авторизации», как на карточке. При сбое загрузки список пуст, выбор «Все участники» остаётся, доступом управляет ответ самой очереди.
- Тексты: подписи «Наименование», «Текст», «с» / «по», «Участник ЦК», опция «Все участники», кнопка «Сбросить фильтры» — по `DESIGN.md`.
- **Приведение к `DESIGN.md` (15.12.2026, после браузерной проверки).** Панель собрана из компонентов фильтров `DESIGN.md` §5/§6, а не из собственных стилей: контейнер `.lp-card.lp-fhead`; ряд `.lp-srow` с двумя `.lp-search` (40 px, иконка, «/» в «Наименовании» — §7 «/ — поиск»); строка контролов `.lp-frow` с `.lp-period` («Дата публикации», «с» / «по») и `<select class="lp-dd">` «Участник ЦК» (с `lp-dd-on` при выбранном значении — §2 «активный фильтр»), которая на ≤672 уходит за кнопку `.lp-fbtn` «Фильтры · N»; активные фильтры — чипы `.lp-fchip` с крестиком и `.lp-btn-text` «Сбросить фильтры» (текст спеки вместо «Сбросить все» каталога), чипы на телефоне видны без раскрытия. Подписи полей — типографика `.lp-period` (12 px, `--ink-3`), не надстрочник. «Порядок» — `<select class="lp-dd">`. Собственные правила сведены к `.lp-qfilter` (отступ), `.lp-qf`/`.lp-qf-l` (обёртка поля с подписью), `.lp-qsort` и `max-width`/`background: transparent` для `select.lp-dd`. Поведение (фиксация по Enter/blur) не менялось — её задаёт это решение, а не дебаунс 350 мс поиска каталога.

### 10. Тесты

- Репозиторий (SQLite): записи с `published_at`/`headline`/`title`/`raw_text` и решениями в обоих журналах → `participant` находит запись со сменённым решением и запись только с решением по снимку; `count_*` совпадает с `len`; фильтры складываются; `pub_new`/`pub_old` включая запись без `published_at`; наименование не ищет по тексту, содержание находит только по `raw_text`; запасная фраза.
- API (`TestClient`): 422 для `participant` в ожидающей очереди, неверной даты, неизвестного `sort`; `/queue/participants` — 403 без роли; статическая проверка границы роли нового эндпоинта по образцу `test_queue_verdict_comments_authors.py`.
- UI: контрактные проверки JSX (`_jsx()`) — поля панели, выбор участника только в read-only, кнопка сброса, текст пустого состояния, варианты «Порядка»; в runtime-тестах — явная ветка заглушки `/queue/participants` выше общей `/queue`.
- Пересборка `loophole.js`; sha256-тест.

## Risks / Trade-offs

- [Красная зона `repository.py`] → изменение аддитивное: сборщик, два ключа порядка, новые аргументы; `_verification_queue_scope`, `_AWAITING_SQL`, `_REJECTED_SQL`, `_catalog_where`, `catalog_summary` не меняются. До реализации — согласование владельца (AGENTS.md, `CONSTITUTION.md`); после — полный прогон `tests/loophole`.
- [`q_text` — LIKE по `raw_text`] → выражение считается только на строках, уже отобранных предикатом режима, но и подсчёт `total` платит ту же цену. Замерить на прод-данных; при замедлении — отдельная миграция с триграммным индексом на выражение стога (побайтовое совпадение с SQL) либо исключение `raw_text` из стога.
- [SQLite и PostgreSQL LIKE] → стог явно приводится `LOWER`, основы из `search_terms` в нижнем регистре; те же допущения, что у действующих тестов каталога на SQLite.
- [Пустой `published_at`] → под диапазон запись не попадает (как в каталоге), в порядке `pub_*` встаёт по `collected_at` — зафиксировано в спеке.
- [Список участников раскрывает логины] → та же граница роли, что у очереди, отказ пишется в аудит авторизации.
- [Заглушки UI-тестов матчат `/queue` по подстроке] → `/queue/participants` попадает в общую ветку и получает ответ очереди; новые и обновляемые тесты требуют явной ветки выше общей (та же грабля, что у `/queue/rejected`).
- [ФИО из `loophole_principal` (правка по приёмке 15.12.2026)] → имя появляется только у пользователей, обратившихся к модулю после развёртывания (строка пишется при первом запросе с `X-Authentik-Name`); остальные участники отдаются с `name: null` и находятся по логину. Запись идёт в request-сессию (как аудит успешных операций — `test_admin_roles_audit` запрещает успешному запросу открывать отдельную сессию) и только при отсутствии/изменении имени; отдельная best-effort сессия — запасной путь. `authorization.py` не в красных зонах; решение об доступе не меняется.
- [Икона сортировки по дате вместо системного списка] → три состояния в одной кнопке (выкл → свежие → старые): состояние видно подсветкой `lp-dd-on`, стрелкой и `title`/`aria-label`; в сегменте «Порядок» при этом ни один вариант не нажат. Выбор в сегменте снимает икону.
- [Поле «Участник ЦК» с поповером] → как у банков каталога: `.lp-pop` закрывается кликом мимо, прокруткой и Esc; ввод без выбора на blur возвращает подпись выбранного; при сбое `/queue/participants` список пуст и поле показывает «Список участников недоступен».
- [Статика раньше эндпоинта] → пересобранный `loophole.js` без Python-части получит 404 на `/queue/participants`: список пуст, выбор отключён, очередь работает; развёртывание — вместе.
- [Ширина 390 px] → четыре варианта «Порядка» и панель фильтров: проверить scrollWidth/scrollHeight на 1440 и 390 (AGENTS.md); при переполнении сегмента — заменить «Порядок» на `select` в том же изменении.
  - **Проверено 15.12.2026** (Playwright Chromium, 1440 / 1180 / 390, скриншоты шести состояний: ожидающая очередь, активный фильтр, история с «Участником ЦК», «Отклонено ЦК», пустое состояние под фильтром, пустая история под фильтром). Панель фильтров, заголовок списка и корень не выходят за контейнер; на 390 поля переносятся (наименование и текст — во всю строку, «с»/«по» — пополам, участник — во всю строку), тексты без обрезания, ошибок страницы нет. Сегмент «Порядок» с четырьмя вариантами **обрезался уже при 1440** (колонка списка 280–360 px, четвёртый вариант скрыт в полосе без видимой прокрутки) — по этой же оговорке «Порядок» заменён на `select` (`.lp-qsort`): значения, смысл и `pickQueueSort` прежние, все четыре варианта доступны без прокрутки. Замечаний, кроме этого, нет. Повторная проверка после приведения панели к `DESIGN.md` (1440 / 1180 / 390, светлая и тёмная тема, 20 снимков): `documentElement.scrollWidth == clientWidth` на всех ширинах, на 390 строка контролов за кнопкой «Фильтры · N», чипы и сброс видны, ошибок страницы нет.

## Migration Plan

- Миграция БД не нужна, данных не меняет.
- Развёртывание: Python-часть и пересобранный `loophole.js` поставляются вместе — ребилд образа либо hot-patch обоих файлов по `docs/ONBOARDING.md` §6.
- Откат: revert коммита; состояние БД не затронуто.
- После реализации: пересобрать графы (`bash scripts/sdd/refresh.sh`), актуализировать паспорта `docs/specs/domains/catalog.md` и `docs/specs/queue_split_history.md` по `docs/specs/WORKFLOW.md`.
- [2026-12-15] Полный прогон `tests/loophole`: 1140 passed, 3 skipped, 5 failed — все пять вне области изменения и воспроизводятся изолированно: версия nanobot-SDK на машине (`'AgentLoop' object has no attribute '_schedule_background'`, `OpenAICompatProvider._build_kwargs() got an unexpected keyword argument 'provider_context'` → `model_error`, системный промпт SDK с чужим профилем) в `test_research_completion.py`, `test_research_recovery.py`, `test_subagent_failure_causes.py`; Windows-путь `\\tmp` (`PermissionError [WinError 5]`) в `test_parsers_healer.py::test_heal_reinstalls_requirements` — использует только parser/workspace-функции репозитория, не очереди.
- [2026-12-16] Полный прогон после правок по приёмке (икона даты, поле участника, `touch_principal` в request-сессии): 1147 passed, 3 skipped, 5 failed — те же пять средовых (nanobot-SDK, Windows `\tmp`); новых падений нет. Промежуточный прогон выявил падение `test_admin_roles_audit::test_successful_revoke_and_admin_audit_use_request_session` (отдельная сессия в успешном запросе) — исправлено передачей request-сессии.
- [2026-12-15, до реализации] Пересборка графов недоступна на машине реализации: CLI `graphify` и `~/.understand-anything-plugin` отсутствуют, локальных `graphify-out/graph.json` и `.ua/domain-graph.json` нет. Ручная сверка входов и потребителей (grep по `src` и `tests`): `_verification_queue_scope` вызывается только из `list_verification_queue` / `count_verification_queue`; те — только из `web.py` (`GET /queue`, `GET /queue/rejected`); `loadQueue` — 9 вхождений в `loophole.jsx`. Расхождений с Design нет; пересборка переносится на этап после реализации.

## Open Questions

- Подписи участников: сейчас `user_id`, как на карточке. Если в `loophole_principal` есть читаемое имя, интерфейс сможет показать его, не меняя API (`user_id` остаётся значением фильтра).
- Раскладка панели (одна строка или две, порядок полей) — по `DESIGN.md` при реализации; спека фиксирует только набор органов.
