# Новостные обзоры

Домен: `domain:news`; сценарий: `flow:news`.

## Назначение и вход

Новостные обзоры: опорный сценарий для проверки изменений. Вход: Фоновый цикл и HTTP GET /api/overview/digest.

## Правило

При отсутствии нового выпуска может быть показан последний доступный; это не свежий выпуск.

## Шаги и точки проверки

Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.

- **Организует генерацию выпуска.** [`src/bank_audit/digest/scheduler.py:60`](../../../src/bank_audit/digest/scheduler.py#L60); Graphify: `src_bank_audit_digest_scheduler_ensure_digest`; Understand: `step:news:stage-1`.

- **Выполняет секции с отдельными ограничениями времени.** [`src/bank_audit/digest/pipeline.py:68`](../../../src/bank_audit/digest/pipeline.py#L68); Graphify: `src_bank_audit_digest_pipeline_run_daily`; Understand: `step:news:stage-2`.

- **Сохраняет секции выпуска в БД.** [`src/bank_audit/digest/store.py:52`](../../../src/bank_audit/digest/store.py#L52); Graphify: `src_bank_audit_digest_store_upsert`; Understand: `step:news:stage-3`.

- **Выдаёт выпуск и может запустить генерацию в фоне.** [`src/bank_audit/web/app.py:1338`](../../../src/bank_audit/web/app.py#L1338); Graphify: `src_bank_audit_web_app_overview_digest`; Understand: `step:news:stage-4`.

- **Читает доступный выпуск по дате.** [`src/bank_audit/digest/store.py:184`](../../../src/bank_audit/digest/store.py#L184); Graphify: `src_bank_audit_digest_store_read_latest`; Understand: `step:news:stage-5`.

- **Обновляет отдельный поток новостей.** [`src/bank_audit/digest/newsflow.py:1058`](../../../src/bank_audit/digest/newsflow.py#L1058); Graphify: `src_bank_audit_digest_newsflow_tick`; Understand: `step:news:stage-6`.

## Ограничения и проверка

Проверять дату, статус секций и поведение при недоступности источника отдельно от наличия карточек в UI.
