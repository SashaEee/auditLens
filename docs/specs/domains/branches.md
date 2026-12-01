# Аудит сети ВСП

Домен: `domain:branches`; сценарий: `flow:branches`.

## Назначение и вход

Аудит сети ВСП: опорный сценарий для проверки изменений. Вход: CLI python -m bank_audit.vsp; HTTP GET /api/vsp/overview.

## Правило

Витрина читает завершённые расчёты; незавершённый прогон не считается опубликованным.

## Шаги и точки проверки

Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.

- **Координирует циклы сбора.** [`src/bank_audit/vsp/mass.py:550`](../../../src/bank_audit/vsp/mass.py#L550); Graphify: `src_bank_audit_vsp_mass_daemon`; Understand: `step:branches:stage-1`.

- **Обновляет отзывы по отделению.** [`src/bank_audit/vsp/sync.py:118`](../../../src/bank_audit/vsp/sync.py#L118); Graphify: `src_bank_audit_vsp_sync_sync_branch`; Understand: `step:branches:stage-2`.

- **Сохраняет результаты отдельным прогоном.** [`src/bank_audit/vsp/signals/run.py:508`](../../../src/bank_audit/vsp/signals/run.py#L508); Graphify: `src_bank_audit_vsp_signals_run_run`; Understand: `step:branches:stage-3`.

- **Читает сводку сети.** [`src/bank_audit/web/vsp_api.py:511`](../../../src/bank_audit/web/vsp_api.py#L511); Graphify: `src_bank_audit_web_vsp_api_overview`; Understand: `step:branches:stage-4`.

- **Выбирает последний завершённый прогон.** [`src/bank_audit/vsp/signals/run.py:558`](../../../src/bank_audit/vsp/signals/run.py#L558); Graphify: `src_bank_audit_vsp_signals_run_latest_run`; Understand: `step:branches:stage-5`.

## Ограничения и проверка

Сборщик хранит данные отдельно. Статический граф не устанавливает актуальность покрытия и данных.
