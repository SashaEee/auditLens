# Сбор источников и витрина рынка

Домен: `domain:market`; сценарий: `flow:market`.

## Назначение и вход

Сбор источников и витрина рынка: опорный сценарий для проверки изменений. Вход: CLI auditlens ingest; фоновый цикл; GET /api/market.

## Правило

Повтор без изменений не создаёт новую версию оффера; неполный результат отмечается как partial.

## Шаги и точки проверки

Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.

- **Запускает сбор выбранного источника.** [`src/bank_audit/cli.py:20`](../../../src/bank_audit/cli.py#L20); Graphify: `src_bank_audit_cli_ingest`; Understand: `step:market:stage-1`.

- **Ведёт статус прогона и сохраняет снимок источника.** [`src/bank_audit/orchestrator/runner.py:55`](../../../src/bank_audit/orchestrator/runner.py#L55); Graphify: `src_bank_audit_orchestrator_runner_ingest`; Understand: `step:market:stage-2`.

- **Разрешает адаптер из конфигурации.** [`src/bank_audit/orchestrator/registry.py:6`](../../../src/bank_audit/orchestrator/registry.py#L6); Graphify: `src_bank_audit_orchestrator_registry_load_adapter`; Understand: `step:market:stage-3`.

- **Нормализует и версионирует офферы.** [`src/bank_audit/normalizer/offers.py:635`](../../../src/bank_audit/normalizer/offers.py#L635); Graphify: `src_bank_audit_normalizer_offers_normalize_batch`; Understand: `step:market:stage-4`.

- **Читает данные для витрины.** [`src/bank_audit/web/app.py:2002`](../../../src/bank_audit/web/app.py#L2002); Graphify: `src_bank_audit_web_app_market`; Understand: `step:market:stage-5`.

## Ограничения и проверка

Адаптеры загружаются по строкам в config/sources.yaml; отсутствие прямого ребра не означает, что адаптер не используется.
