# Индексация документов

Домен: `domain:knowledge`; сценарий: `flow:knowledge`.

## Назначение и вход

Индексация документов: опорный сценарий для проверки изменений. Вход: HTTP POST /api/rag/ingest-url и фоновые потребители.

## Правило

Не подменять содержимое документа поисковым фрагментом; проверять совместимость размерности векторов при изменении модели.

## Шаги и точки проверки

Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.

- **Принимает URL для индексации.** [`src/bank_audit/web/app.py:4432`](../../../src/bank_audit/web/app.py#L4432); Graphify: `src_bank_audit_web_app_rag_ingest_url`; Understand: `step:knowledge:stage-1`.

- **Принимает задачу в фоновую очередь.** [`src/bank_audit/rag/ingest_queue.py:76`](../../../src/bank_audit/rag/ingest_queue.py#L76); Graphify: `src_bank_audit_rag_ingest_queue_submit`; Understand: `step:knowledge:stage-2`.

- **Обрабатывает отложенную задачу.** [`src/bank_audit/rag/ingest_queue.py:166`](../../../src/bank_audit/rag/ingest_queue.py#L166); Graphify: `src_bank_audit_rag_ingest_queue_worker`; Understand: `step:knowledge:stage-3`.

- **Получает и индексирует документ.** [`src/bank_audit/rag/indexer.py:135`](../../../src/bank_audit/rag/indexer.py#L135); Graphify: `src_bank_audit_rag_indexer_ingest_document_from_url`; Understand: `step:knowledge:stage-4`.

## Ограничения и проверка

Прямой HTTP-вход и фоновая очередь не обязательно идут одним маршрутом; нельзя считать успешное помещение в очередь завершённой индексацией.
