# Аудит отзывов

Домен: `domain:reviews`; сценарий: `flow:reviews`.

## Назначение и вход

Аудит отзывов: опорный сценарий для проверки изменений. Вход: Фоновый цикл и HTTP GET /api/reviews/overview.

## Правило

Сохранять единое правило подсчёта: копии жалоб не должны увеличивать число независимых жалоб.

## Шаги и точки проверки

Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.

- **Координирует обновление корпуса.** [`src/bank_audit/digest/scheduler.py:705`](../../../src/bank_audit/digest/scheduler.py#L705); Graphify: `src_bank_audit_digest_scheduler_bankiru_fts_background_loop`; Understand: `step:reviews:stage-1`.

- **Синхронизирует отзывы с локальным индексом.** [`src/bank_audit/rag/bankiru_fts.py:226`](../../../src/bank_audit/rag/bankiru_fts.py#L226); Graphify: `src_bank_audit_rag_bankiru_fts_sync_local`; Understand: `step:reviews:stage-2`.

- **Размечает отзывы по кодификатору.** [`src/bank_audit/rag/review_annotate.py:676`](../../../src/bank_audit/rag/review_annotate.py#L676); Graphify: `src_bank_audit_rag_review_annotate_run`; Understand: `step:reviews:stage-3`.

- **Принимает параметры среза.** [`src/bank_audit/web/app.py:3344`](../../../src/bank_audit/web/app.py#L3344); Graphify: `src_bank_audit_web_app_reviews_overview`; Understand: `step:reviews:stage-4`.

- **Возвращает показатели среза.** [`src/bank_audit/rag/reviews_dash.py:518`](../../../src/bank_audit/rag/reviews_dash.py#L518); Graphify: `src_bank_audit_rag_reviews_dash_overview`; Understand: `step:reviews:stage-5`.

- **Выгружает отзывы с фильтрами интерфейса.** [`src/bank_audit/web/app.py:3709`](../../../src/bank_audit/web/app.py#L3709); Graphify: `src_bank_audit_web_app_reviews_export_xlsx`; Understand: `step:reviews:stage-6`.

## Ограничения и проверка

Граф не показывает свежесть корпуса и расхождения между площадками; проверять на фиксированной выборке.
