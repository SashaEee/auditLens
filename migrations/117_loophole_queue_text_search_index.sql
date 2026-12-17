-- «Аудит уязвимостей»: живой поиск по тексту поста в очередях ЦК КС (q_text).
-- Стог содержания — полный текст, фрагмент и суть; выражение совпадает буква в
-- букву с loophole/repository._QUEUE_TEXT_HAY (без квалификатора record.) — иначе
-- планировщик индекс не возьмёт. Индекс 093 этот стог не покрывает: в нём нет
-- raw_text, из-за чего выдача и COUNT очереди с q_text шли по Seq Scan.
-- Разбор слов, морфологию, дефисы, поиск фразы целиком и состав результатов индекс
-- не меняет: LIKE остаётся тем же, ускоряется только его выполнение.
-- pg_trgm уже установлен миграцией 080 — новое расширение не требуется.
-- CONCURRENTLY: запускать psql -f БЕЗ -1 (вне транзакции); после — проверить
-- pg_index.indisvalid, при INVALID — DROP INDEX CONCURRENTLY и повторить.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_loophole_record_queue_text_trgm
    ON loophole_record USING gin ((REPLACE(REPLACE(LOWER(COALESCE(raw_text, '') || ' ' || COALESCE(snippet, '') || ' ' || COALESCE(summary, '')), 'ё', 'е'), 'э', 'е')) gin_trgm_ops);
