# Design

## Context

Мотивация — в `proposal.md` (Why). Здесь — только текущее состояние, которое определяет подход.

**Сервер.** Очередь ЦК КС — `GET /api/loophole/queue` в `src/bank_audit/loophole/web.py`; выборку готовят `list_verification_queue` и `count_verification_queue` в `src/bank_audit/loophole/repository.py` через общий предикат `_verification_queue_scope(classification, history)`:

- ожидающие — `_AWAITING_SQL`: `is_loophole = TRUE AND (verdict_model IS NULL OR verdict_model <> 'manual')`;
- история — `(_REVIEWED_SQL OR _ANY_DECISION_SQL) AND is_loophole = TRUE`;
- `classification` допускает только `all|vulnerability|fraud_scheme` (`not_confirmed` → `ValueError` → 422).

Вердикт сотрудника ЦК КС приходит двумя путями:

1. **Ручной вердикт** `POST /records/verdict` → `update_verdict(model='manual', classification=…)`: записывает `verdict_model = 'manual'`, `classification`, `is_loophole`, `classified_at = CURRENT_TIMESTAMP` и добавляет строку журнала в `loophole_record_decision`. Единственный путь, который использует интерфейс модуля (в `loophole.jsx` нет обращений к `/verification/snapshots`).
2. **Решение по снимку** `POST /verification/snapshots/{id}/decision` → строка в `loophole_verification_decision` (append-only). Классификацию самой записи не меняет: запись остаётся в истории своего типа, решение видно на карточке. В UI не используется.

**Интерфейс** (`src/bank_audit/loophole/static/loophole.jsx`, предсобирается в `loophole.js`): контекст `queue` из `GET /contexts` разворачивается в две вкладки (`tabContexts`: `queue`, `queue_schemes`), подписи — `TAB_LABELS`, счётчики — из `totals` сводки `GET /catalog/summary` (`awaiting_vulnerability`, `awaiting_fraud_scheme`). Общее состояние очереди: `queueRecords`, `queueFilterRef = {classification, history}`, `queueSortRef`, `queueHistory`; `loadQueue()` (useCallback с пустым списком зависимостей, читает refs), `openContext()`, `toggleQueueHistory()`, `recordBody(base, ctx)`, `queuePanel`, `isQueueView`. История очереди — режим только для чтения: без формы решения и клавиш `1/2/3`, с кнопкой «Скорректировать вердикт» (диалог, `source=history`).

**Ограничения.** `loophole/repository.py` — красная зона (`docs/specs/CONSTITUTION.md`). Тесты — без сети и реальной БД (in-memory SQLite), Postgres-специфику проверяют по тексту миграций. `loophole.js` пересобирается из `loophole.jsx` (`node scripts/build_loophole_js.mjs`), contract-тест сверяет sha256. Тексты интерфейса — по `DESIGN.md`, на русском.

## Goals / Non-Goals

**Goals:**

- Серверная выборка отклонённых записей с единым предикатом, который используют выдача, подсчёт и счётчик вкладки.
- Третье представление очереди, повторно использующее список, карточку, состояния ошибки/доступа и диалог корректировки.
- Нулевые изменения поведения `GET /queue` и его выборок.

**Non-Goals:**

- Учёт решений по снимкам в отклонённой очереди (см. Decisions, п. 2).
- Новый фильтр «отклонено ЦК» в общей базе (`/catalog`), экспорт и сводные карточки, кроме счётчика вкладки.
- Миграции и индексы БД; изменения ролей, `available_contexts` и контракта `GET /contexts`.
- Переработка общего состояния очереди в отдельные хуки.

## Decisions

### 1. Отдельный эндпоинт `GET /queue/rejected` вместо расширения `GET /queue`

Выбран отдельный маршрут с собственными функциями репозитория (`list_rejected_queue`, `count_rejected_queue`), тем же ответом `{records, count, total}` и той же границей роли.

Альтернативы:

- *`classification=not_confirmed` в `GET /queue`* — превращает проверяемый тестом ответ 422 в 200; параметр `history` теряет смысл для этого класса («ожидающих отклонённых» не существует); требует править `_verification_queue_scope`, который обслуживает обе действующие вкладки (красная зона), и переписывать действующий API-тест и фильтр заглушки в UI-тестах.
- *Новый параметр `verdict=rejected` в `GET /queue`* — та же проблема: ветвление внутри одной функции и риск для действующих срезов.

Статический путь `/queue/rejected` не конфликтует с `/queue`; в FastAPI порядок регистрации не важен.

### 2. Предикат выборки — текущий ручной вердикт, в одном месте

```python
_REJECTED_SQL = f"({_RECORD_TYPE_SQL} = 'not_confirmed' AND record.verdict_model = 'manual')"
```

Используется выдачей, подсчётом `total` и счётчиком сводки — по образцу `_AWAITING_SQL`. `_RECORD_TYPE_SQL` выводит тип через `COALESCE(classification, CASE is_loophole …)`, поэтому legacy-строки без `classification`, но с `is_loophole = FALSE` и ручным вердиктом тоже попадают в выборку.

Семантика — **текущее состояние записи**, а не «когда-либо отклонялась»: запись находится в очереди, пока её последний ручной вердикт — `not_confirmed`; после корректировки она переходит в историю нового типа. Это совпадает с поведением действующей истории (`test_expert_decision_is_journaled_with_previous_verdict`).

Альтернативы:

- *По журналу `loophole_record_decision` («хоть раз отклонена»)* — показала бы записи, которые сейчас являются подтверждёнными находками, одновременно с историей их нового типа.
- *Добавить решения по снимкам (`EXISTS … decision = 'not_confirmed'`)* — запись с `is_loophole = TRUE` и решением по снимку «не подтверждено» оказалась бы и в отклонённой очереди, и в истории «Очереди лазеек». Путь в интерфейсе не используется, поэтому вынесен в Non-Goals; при необходимости расширяется правкой одного предиката.

### 3. Порядок — по дате ручного вердикта

```python
_REJECTED_SORTS = {
    "new": "record.classified_at DESC, record.record_id DESC",
    "old": "record.classified_at ASC, record.record_id ASC",
}
```

Для ручного вердикта `classified_at` — время решения (`update_verdict` ставит `CURRENT_TIMESTAMP`), поэтому тяжёлый подзапрос `_QUEUE_REVIEWED_AT_SQL` (нужен только для решений по снимкам) не требуется. Неизвестный `sort` → `ValueError` → 422, как у `GET /queue`. В выдаче `reviewed_at` = `classified_at`.

### 4. Состав выдачи — как у истории очереди

Тот же список колонок SELECT, что в режиме истории (без `raw_text`), плюс `decisions` одним батч-запросом (`_verification_decisions_by_record`), `copy_ids` внутри среза (`_group_copies`) и `bank_inferred` как bool. Лимит по умолчанию — 500, как у действующей очереди. Одинаковая форма записи позволяет переиспользовать список и карточку без веток по полям.

### 5. Счётчик вкладки — в сводке `catalog_summary`

В `totals` добавляется `rejected = SUM(CASE WHEN _REJECTED_SQL THEN 1 ELSE 0 END)` — по всей базе без фильтров, как остальные `totals`. Ключ аддитивный: действующие тесты сверяют отдельные ключи `totals` и словарь `facets.types`, который не меняется.

Альтернатива — запрашивать `/queue/rejected` ради одного `total` при каждой загрузке контекстов: лишний привилегированный запрос и лишняя поверхность 403 на каждой странице.

### 6. Доступ — та же граница, без изменений в `/contexts`

`authorization.require_role(user_id, ROLE_CCKS_EXPERT, action="queue_access")` с тем же `detail`, что у `GET /queue`: отказ даёт 403 и пишется в `loophole_auth_audit`. `available_contexts` не меняется — вкладка, как и «Очередь схем», выводится на клиенте из контекста `queue`; серверный контракт `GET /contexts` остаётся прежним.

### 7. Интерфейс: представление `queue_rejected` и флаг «только чтение»

- `tabContexts`: контекст `queue` → `[queue, queue_schemes, queue_rejected]`; `TAB_LABELS.queue_rejected = "Отклонено ЦК"`; `isQueueView` включает `queue_rejected`. Порядок вкладок: База · Исследовать · Очередь лазеек · Очередь схем · Отклонено ЦК — последняя, поэтому `End` и wrap `ArrowLeft` с «Базы» теперь ведут на неё.
- В `queueFilterRef` добавляется флаг `rejected` (refs используются, потому что `loadQueue` — `useCallback` без зависимостей и не видит актуального `view`). `loadQueue` при `rejected` идёт в `/queue/rejected?sort=…`; `queueHistory` не трогает.
- Производный флаг `queueReadOnly = queueHistory || queueRejected` заменяет `queueHistory` в местах, где решается «только чтение»: карточка (`recordBody`: нет формы, есть «Скорректировать вердикт» при `can_mark_verdict`), панель (`queuePanel`: нет `decisionPanel`, подсказка «Решение выносит эксперт ЦК КС»), клавиатура (без `1/2/3` и `⌘/Ctrl+Enter`), подпись даты в списке («проверено …»), `queueCopies` (пусто). Сам переключатель «История» остаётся привязан к `queueHistory` и в отклонённой очереди не рендерится.
- У отклонённой очереди свой порядок (`rejectedSortRef`, по умолчанию `new` — «сначала новые»), отдельный от порядка ожидающих/истории: заход в неё и возврат не меняют порядок и режим истории «Очереди лазеек»/«Очередь схем» (правило из паспорта `docs/specs/queue_split_history.md`). Для ожидающих/истории `openContext` сохраняет защитную нормализацию (`old`, если текущая не `old/conf`; в истории — `new`, если текущая не `new/old`): сервер отвечает 422 на чужой `sort`. Решение согласовано владельцем 15.12.2026: буквальное правило «`new`, если текущая не `new/old`» оставляло `old` при заходе из ожидающих и противоречило тесту 3.1.- Корректировка — существующий диалог `setVerdictModal({record, source: "history"})`; `markVerdict` при `source === "history"` уже перезагружает очередь и сводку, поэтому запись уходит из списка, а счётчик уменьшается. Серверная часть вердикта не меняется: `source=history` уже разрешён паттерном `VerdictRequest`.

### 8. Тексты

Вкладка — «Отклонено ЦК», заголовок списка — «Отклонено ЦК КС», пустое состояние — «Нет отклонённых записей» с пояснением «Записи появятся здесь, когда эксперт ЦК КС отметит пост как „не лазейка и не схема“.», ошибка — «Не удалось загрузить отклонённые записи», порядок — «сначала новые»/«сначала старые». Формулировка вкладки — допущение (в запросе — «не лазейка и не схема»); меняется в `TAB_LABELS` и в трёх текстовых проверках тестов.

### 9. Без миграции и индекса

Единственный индекс по типу записи — частичный `idx_lr_loophole … WHERE is_loophole IS TRUE` (миграция 012); отклонённые записи имеют `is_loophole = FALSE`, выборка идёт последовательным сканированием — так же, как уже работают запросы истории. При замедлении индекс добавляется отдельной миграцией; заранее не закладывается.

## Risks / Trade-offs

- [Красная зона `repository.py`] → изменение аддитивное: новый предикат, две функции, одна колонка `SUM`; `_verification_queue_scope`, `_AWAITING_SQL`, `_catalog_where` не меняются. До реализации — отдельное согласование владельца (AGENTS.md, `CONSTITUTION.md`); после — полный прогон `tests/loophole`.
- [Фиксированный состав вкладок в тестах] → в том же изменении обновляются `test_head_tabs_and_access_follow_server_contexts`, `test_tabs_dates_and_internal_trust_match_final_contract`, навигация по tablist, проверка панелей и проверка отсутствия вкладок без роли.
- [Заглушки UI-тестов матчат `/queue` по подстроке] → `/queue/rejected` тоже попадает в ветку `url.includes("/queue")` и получает общий ответ очереди; для существующих сценариев это безвредно, но новые тесты требуют явной ветки `/queue/rejected` выше общей.
- [`totals.rejected` виден всем членам модуля] → это агрегат без данных записей, того же класса, что `awaiting_*`; сама выборка остаётся за ролью.
- [Статика без эндпоинта] → если пересобранный `loophole.js` попадёт на сервер раньше Python-части, вкладка покажет поверхность ошибки с «Повторить» (404), без потери данных. Развёртывание — вместе (см. Migration Plan).
- [Браузерные тесты требуют Chromium] → `playwright install chromium` по AGENTS.md; если запуск невозможен, это отмечается в отчёте как непроверенное.

## Migration Plan

- Миграция БД не нужна, данных не меняет.
- Развёртывание: Python-часть и пересобранный `loophole.js` поставляются вместе — ребилд образа либо hot-patch обоих файлов по `docs/ONBOARDING.md` §6.
- Откат: revert коммита; состояние БД не затронуто.
