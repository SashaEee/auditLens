# ИИ-помощник

Домен: `domain:assistant`; сценарий: `flow:assistant`.

## Назначение и вход

ИИ-помощник: опорный сценарий для проверки изменений. Вход: HTTP POST /api/ai/analyze.

## Правило

Не передавать заблокированный запрос в поиск или модель. После первого события отчёта не запускать резервный конвейер поверх уже отданного потока.

## Шаги и точки проверки

Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.

- **Принимает запрос и проверяет персональные данные.** [`src/bank_audit/web/app.py:5986`](../../../src/bank_audit/web/app.py#L5986); Graphify: `src_bank_audit_web_app_ai_analyze`; Understand: `step:assistant:stage-1`.

- **Отделяет выполнение от соединения с клиентом.** [`src/bank_audit/web/ai_runs.py:148`](../../../src/bank_audit/web/ai_runs.py#L148); Graphify: `src_bank_audit_web_ai_runs_start`; Understand: `step:assistant:stage-2`.

- **Выбирает ветку ответа или отчёта.** [`src/bank_audit/ai/analyst.py:1236`](../../../src/bank_audit/ai/analyst.py#L1236); Graphify: `src_bank_audit_ai_analyst_stream_analysis`; Understand: `step:assistant:stage-3`.

- **Оркестрирует сбор доказательств и отдачу отчёта.** [`src/bank_audit/research/gptr/stream.py:199`](../../../src/bank_audit/research/gptr/stream.py#L199); Graphify: `src_bank_audit_research_gptr_stream_stream_deep_research_gptr`; Understand: `step:assistant:stage-4`.

- **Сверяет числа отчёта с реестром фактов.** [`src/bank_audit/research/gptr/verify.py:24`](../../../src/bank_audit/research/gptr/verify.py#L24); Graphify: `src_bank_audit_research_gptr_verify_verify_report`; Understand: `step:assistant:stage-5`.

- **Даёт клиенту повторно подключиться к потоку по идентификатору прогона.** [`src/bank_audit/web/app.py:6201`](../../../src/bank_audit/web/app.py#L6201); Graphify: `src_bank_audit_web_app_ai_run_stream`; Understand: `step:assistant:stage-6`.

- **Читает буфер событий прогона.** [`src/bank_audit/web/ai_runs.py:235`](../../../src/bank_audit/web/ai_runs.py#L235); Graphify: `src_bank_audit_web_ai_runs_subscribe`; Understand: `step:assistant:stage-7`.

## Ограничения и проверка

Статический граф не проверяет поведение провайдера и переподключение к SSE.
