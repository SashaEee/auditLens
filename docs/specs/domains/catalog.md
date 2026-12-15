# Каталог находок

Домен: `domain:catalog`; сценарий: `flow:catalog`.

## Назначение и вход

Каталог находок: опорный сценарий для проверки изменений. Вход: HTTP GET /api/loophole/records.

## Правило

Проверять права на сервере; сохранять маскирование персональных данных.
Очередь ЦК КС (`GET /api/loophole/queue`) разделяется серверным параметром
`classification` на `vulnerability` и `fraud_scheme`. Параметр `history=true`
возвращает проверенные записи того же типа; запрос без новых параметров сохраняет
прежнюю общую выборку ожидающих решений. Оба режима требуют роль эксперта ЦК КС.
Отклонённые записи (`GET /api/loophole/queue/rejected`) — отдельная очередь вкладки
«Отклонено ЦК»: только записи с ручным вердиктом сотрудника ЦК КС «не подтверждено»
(`verdict_model = 'manual'` и тип `not_confirmed`, включая legacy-строки без
`classification` с `is_loophole = FALSE`); модельные «не подтверждено» в неё не входят.
Параметр `sort=new|old` задаёт порядок по дате ручного вердикта; ответ — та же форма
`{records, count, total}`, что у `/queue`, без `raw_text`. Цифра вкладки —
`totals.rejected` сводки `GET /api/loophole/catalog/summary` (по всей базе, без фильтров).
Доступ — та же роль эксперта ЦК КС; корректировка из этой очереди — тот же
`POST /records/verdict` с `source=history`, после неё запись переходит в историю нового типа.
Корректировка из истории использует `POST /records/verdict` с `source=history`;
каждое решение добавляется в `loophole_record_decision` вместе с автором, временем,
прежним/новым вердиктом и комментарием, не изменяя прежние записи журнала.

## Шаги и точки проверки

Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.

- **Обрабатывает запрос списка записей.** [`src/bank_audit/loophole/web.py:396`](../../../src/bank_audit/loophole/web.py#L396); Graphify: `src_bank_audit_loophole_web_list_records`; Understand: `step:catalog:stage-1`.

- **Читает сохранённые записи каталога.** [`src/bank_audit/loophole/repository.py:293`](../../../src/bank_audit/loophole/repository.py#L293); Graphify: `src_bank_audit_loophole_repository_list_records`; Understand: `step:catalog:stage-2`.

- **Проверяет доступ к разделу.** [`src/bank_audit/loophole/authorization.py:121`](../../../src/bank_audit/loophole/authorization.py#L121); Graphify: `src_bank_audit_loophole_authorization_require_member`; Understand: `step:catalog:stage-3`.

- **Маскирует персональные данные в предусмотренных путях.** [`src/bank_audit/loophole/pii_mask.py:120`](../../../src/bank_audit/loophole/pii_mask.py#L120); Graphify: `src_bank_audit_loophole_pii_mask_mask`; Understand: `step:catalog:stage-4`.

## Ограничения и проверка

Паспорт ограничен доступом к каталогу и хранением; не описывает автоматизацию исследований.
