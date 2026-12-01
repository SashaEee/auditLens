# Аудиторские дела и доступ

Домен: `domain:cases`; сценарий: `flow:cases`.

## Назначение и вход

Аудиторские дела и доступ: опорный сценарий для проверки изменений. Вход: HTTP GET /api/cases.

## Правило

Проверять пользователя и доступ к делу на сервере, в том числе для выгрузок.

## Шаги и точки проверки

Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.

- **Определяет текущего пользователя для запроса.** [`src/bank_audit/web/auth.py:90`](../../../src/bank_audit/web/auth.py#L90); Graphify: `src_bank_audit_web_auth_get_current_user`; Understand: `step:cases:stage-1`.

- **Запрашивает дела от имени пользователя.** [`src/bank_audit/web/app.py:4980`](../../../src/bank_audit/web/app.py#L4980); Graphify: `src_bank_audit_web_app_cases_list`; Understand: `step:cases:stage-2`.

- **Получает список доступных дел.** [`src/bank_audit/web/userdata.py:1030`](../../../src/bank_audit/web/userdata.py#L1030); Graphify: `src_bank_audit_web_userdata_list_cases`; Understand: `step:cases:stage-3`.

- **Проверяет доступ при запросе конкретного дела.** [`src/bank_audit/web/app.py:5004`](../../../src/bank_audit/web/app.py#L5004); Graphify: `src_bank_audit_web_app_cases_get`; Understand: `step:cases:stage-4`.

- **Загружает дело с учётом роли пользователя.** [`src/bank_audit/web/userdata.py:1089`](../../../src/bank_audit/web/userdata.py#L1089); Graphify: `src_bank_audit_web_userdata_get_case`; Understand: `step:cases:stage-5`.

- **Выдаёт Word-выгрузку по правилам доступа к делу.** [`src/bank_audit/web/app.py:5518`](../../../src/bank_audit/web/app.py#L5518); Graphify: `src_bank_audit_web_app_cases_export_docx`; Understand: `step:cases:stage-6`.

## Ограничения и проверка

Статическая карта не подтверждает права на конкретное дело; нужна матрица ролей и проверка доступа к чужому объекту.
