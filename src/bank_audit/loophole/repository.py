"""CRUD к loophole_* таблицам через db.session() и sqlalchemy.text().

Без ORM. Дедуп по sha256 — app-level (SELECT exists → skip), что универсально
работает и в Greenplum 6 (без UNIQUE-констрейнта), и в SQLite (тесты).
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import text

from .. import db
from . import db_schema as schema
from .models import LoopholeRecord
from .pii_mask import mask as pii_mask

log = logging.getLogger(__name__)


@contextmanager
def _session(s=None) -> Iterator:
    """Использует переданную сессию или открывает новую через db.session()."""
    if s is not None:
        yield s
        return
    with db.session() as s:
        yield s


# ── keywords ────────────────────────────────────────────────────────────────
def add_keyword(
    keyword: str,
    *,
    category: str = "manual",
    source: str | None = None,
    weight: float = 1.0,
    is_active: bool = True,
    session=None,
) -> int | None:
    """Добавляет ключевое слово. Дедуп по keyword (app-level)."""
    with _session(session) as s:
        existing = s.execute(
            text(f"SELECT keyword_id FROM {schema.T_KEYWORD} WHERE keyword = :kw"),
            {"kw": keyword},
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_KEYWORD} (keyword, category, source, weight, is_active) "
                "VALUES (:kw, :cat, :src, :w, :act) RETURNING keyword_id"
            ),
            {"kw": keyword, "cat": category, "src": source, "w": weight, "act": is_active},
        ).scalar_one()
        return row


def list_keywords(*, only_active: bool = False, session=None) -> list[dict]:
    with _session(session) as s:
        sql = f"SELECT keyword_id, keyword, category, source, weight, is_active FROM {schema.T_KEYWORD}"
        if only_active:
            sql += " WHERE is_active = TRUE"
        sql += " ORDER BY keyword_id"
        return [dict(r) for r in s.execute(text(sql)).mappings().all()]


def set_keyword_active(keyword_id: int, is_active: bool, *, session=None) -> None:
    with _session(session) as s:
        s.execute(
            text(f"UPDATE {schema.T_KEYWORD} SET is_active = :act WHERE keyword_id = :id"),
            {"act": is_active, "id": keyword_id},
        )


# ── records ─────────────────────────────────────────────────────────────────
def exists_sha256(sha256: str, *, session=None) -> bool:
    with _session(session) as s:
        return s.execute(
            text(f"SELECT 1 FROM {schema.T_RECORD} WHERE sha256 = :sha LIMIT 1"),
            {"sha": sha256},
        ).scalar_one_or_none() is not None


def exists_text_sha256(sha: str, *, session=None) -> bool:
    with _session(session) as s:
        return s.execute(
            text(f"SELECT 1 FROM {schema.T_RECORD} WHERE text_sha256 = :s LIMIT 1"),
            {"s": sha},
        ).scalar_one_or_none() is not None


def exists_url(url: str, *, session=None) -> bool:
    with _session(session) as s:
        return s.execute(
            text(f"SELECT 1 FROM {schema.T_RECORD} WHERE url = :u LIMIT 1"),
            {"u": url},
        ).scalar_one_or_none() is not None


def get_record_id_by_url(url: str, *, session=None) -> int | None:
    """Возвращает record_id по url, если запись существует."""
    with _session(session) as s:
        return s.execute(
            text(f"SELECT record_id FROM {schema.T_RECORD} WHERE url = :u LIMIT 1"),
            {"u": url},
        ).scalar_one_or_none()


def get_record_id_by_sha256(sha256: str, *, session=None) -> int | None:
    """Возвращает record_id по sha256, если запись существует."""
    with _session(session) as s:
        return s.execute(
            text(f"SELECT record_id FROM {schema.T_RECORD} WHERE sha256 = :sha LIMIT 1"),
            {"sha": sha256},
        ).scalar_one_or_none()


def insert_record(rec: LoopholeRecord, *, session=None) -> int | None:
    """Вставляет запись. Если sha256 уже есть — возвращает существующий record_id (дедуп)."""
    with _session(session) as s:
        existing = s.execute(
            text(f"SELECT record_id FROM {schema.T_RECORD} WHERE sha256 = :sha LIMIT 1"),
            {"sha": rec.sha256},
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_RECORD} "
                "(sha256, title, url, snippet, domain, trust_score, bank_slug, keyword, "
                "raw_text, status, is_loophole, parser_id, text_sha256, "
                "content_status, raw_text_len, raw_text_truncated, published_at, "
                "verdict_confidence, verdict_reason, verdict_model, classification) "
                "VALUES (:sha, :title, :url, :snip, :dom, :trust, :bank, :kw, :raw, "
                ":status, :loop, :pid, :tsha, :cs, :rlen, :rtrunc, :published, "
                ":confidence, :reason, :model, :classification) "
                "RETURNING record_id"
            ),
            {
                "sha": rec.sha256, "title": rec.title, "url": rec.url,
                "snip": rec.snippet, "dom": rec.domain, "trust": rec.trust_score,
                "bank": rec.bank_slug, "kw": rec.keyword, "raw": rec.raw_text,
                "status": rec.status, "loop": rec.is_loophole,
                "pid": rec.parser_id, "tsha": rec.text_sha256,
                "cs": rec.content_status, "rlen": rec.raw_text_len,
                "rtrunc": rec.raw_text_truncated,
                "published": rec.published_at,
                "confidence": rec.verdict_confidence,
                "reason": rec.verdict_reason,
                "model": rec.verdict_model,
                "classification": rec.classification,
            },
        ).scalar_one()
        return row


def update_verdict(
    record_id: int,
    *,
    is_loophole: bool,
    confidence: float,
    reason: str,
    model: str,
    classification: str | None = None,
    session=None,
) -> None:
    """Обновляет классификацию, сохраняя статус публикации записи.

    Первый классификаторский комментарий замораживается в
    classifier_verdict_reason (миграция 068): SET-выражения видят старые
    значения строки, поэтому COALESCE фиксирует текст до перезаписи
    verdict_reason ручным вердиктом; повторные вызовы ничего не меняют.
    """
    classification = classification or ("vulnerability" if is_loophole else "not_confirmed")
    if classification not in {"vulnerability", "fraud_scheme", "not_confirmed"}:
        raise ValueError("Неизвестный тип записи")
    if is_loophole != (classification != "not_confirmed"):
        raise ValueError("Тип записи противоречит признаку находки")
    with _session(session) as s:
        s.execute(
            text(
                f"UPDATE {schema.T_RECORD} SET is_loophole = :is_l, "
                "verdict_confidence = :conf, verdict_reason = :reason, "
                "classifier_verdict_reason = COALESCE(classifier_verdict_reason, verdict_reason), "
                "verdict_model = :model, classification = :classification, "
                "classified_at = CURRENT_TIMESTAMP "
                "WHERE record_id = :id"
            ),
            {"is_l": is_loophole, "conf": confidence, "reason": reason,
             "model": model, "id": record_id, "classification": classification},
        )


def update_content(
    record_id: int,
    *,
    raw_text: str | None,
    content_status: str,
    raw_text_len: int | None,
    truncated: bool,
    session=None,
) -> None:
    """Обновляет полный контент записи (backfill / догрузка).

    raw_text=None НЕ затирает сохранённый текст (COALESCE) — случай,
    когда повторный fetch снова упал, а сниппет терять нельзя.
    """
    with _session(session) as s:
        s.execute(
            text(
                f"UPDATE {schema.T_RECORD} SET "
                "raw_text = COALESCE(:raw, raw_text), "
                "content_status = :cs, raw_text_len = :rlen, "
                "raw_text_truncated = :tr, fetched_at = CURRENT_TIMESTAMP "
                "WHERE record_id = :id"
            ),
            {"raw": raw_text, "cs": content_status, "rlen": raw_text_len,
             "tr": truncated, "id": record_id},
        )
        # отметка «не о банках» ставилась по прежнему тексту: без неё запись
        # видна, а разметчик проверит её заново (аудит 03.10, УЯЗ-01)
        if raw_text is not None:
            s.execute(text("DELETE FROM loophole_record_topic WHERE record_id = :id"),
                      {"id": record_id})


_BACKFILL_WHERE = (
    "(content_status IN ('legacy', 'fetch_failed', 'empty') "
    "OR content_status IS NULL) AND url IS NOT NULL"
)


def list_records_needing_content(*, limit: int = 100, session=None) -> list[dict]:
    """Записи без полного контента — очередь backfill (свежие первыми)."""
    with _session(session) as s:
        sql = (
            f"SELECT record_id, url FROM {schema.T_RECORD} "
            f"WHERE {_BACKFILL_WHERE} "
            "ORDER BY collected_at DESC LIMIT :limit"
        )
        return [dict(r) for r in s.execute(text(sql), {"limit": limit}).mappings().all()]


def count_records_needing_content(*, session=None) -> int:
    """Сколько записей ещё ждут догрузки контента."""
    with _session(session) as s:
        return s.execute(
            text(f"SELECT COUNT(*) FROM {schema.T_RECORD} WHERE {_BACKFILL_WHERE}")
        ).scalar_one()


# Все содержательные поля записи. Служебные (search_tsv, embedding) сюда не
# входят намеренно — см. get_record.
_RECORD_FIELDS = (
    "record_id, title, url, snippet, domain, trust_score, bank_slug, keyword, "
    "is_loophole, classification, verdict_confidence, verdict_reason, verdict_model, status, "
    "published_at, collected_at, fetched_at, classified_at, content_status, "
    "raw_text, raw_text_len, raw_text_truncated, sha256, text_sha256, parser_id"
)


def _record_dict(row) -> dict:
    """Нормализует DB-типы записи для одинакового JSON в PostgreSQL и SQLite."""
    record = dict(row)
    if record.get("is_loophole") is not None:
        record["is_loophole"] = bool(record["is_loophole"])
    if not record.get("classification") and record.get("is_loophole") is not None:
        record["classification"] = (
            "vulnerability" if record["is_loophole"] else "not_confirmed"
        )
    return record


def get_record(record_id: int, *, session=None) -> dict | None:
    with _session(session) as s:
        row = s.execute(
            # Не «SELECT *»: в таблице теперь лежат служебные search_tsv и
            # embedding — в ответе API им делать нечего, а весят они больше
            # самой записи.
            text(f"SELECT {_RECORD_FIELDS} FROM {schema.T_RECORD} "
                 "WHERE record_id = :id"),
            {"id": record_id},
        ).mappings().first()
        return _record_dict(row) if row else None


def list_records(
    *,
    bank_slugs: list[str] | None = None,
    period_from: date | None = None,
    period_to: date | None = None,
    query_text: str | None = None,
    only_loophole: bool | None = None,
    status: str | None = None,
    limit: int = 500,
    offset: int = 0,
    include_content: bool = False,
    session=None,
) -> list[dict]:
    """Список записей loophole_record с фильтрами для таблицы в UI.

    Возвращает поля, нужные таблице + CSV-экспорту. Без only_loophole по
    умолчанию — показывает все записи (и лазейки, и не-лазейки), чтобы
    пользователь мог сам отфильтровать по вердикту.
    """
    with _session(session) as s:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if bank_slugs:
            placeholders = ", ".join(f":b{i}" for i in range(len(bank_slugs)))
            clauses.append(f"bank_slug IN ({placeholders})")
            for i, b in enumerate(bank_slugs):
                params[f"b{i}"] = b
        if period_from:
            clauses.append("published_at >= :pf")
            params["pf"] = period_from
        if period_to:
            clauses.append("published_at < :pt_exclusive")
            params["pt_exclusive"] = period_to + timedelta(days=1)
        if only_loophole is True:
            clauses.append("is_loophole = TRUE")
        elif only_loophole is False:
            clauses.append("is_loophole = FALSE")
        if status:
            clauses.append("status = :st")
            params["st"] = status
        # Условие запроса НЕ кладём в общие clauses: слияние строит свои ноги
        # поверх тех же фильтров, а текст запроса участвует внутри них.
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        columns = (
            "record_id, title, url, snippet, domain, trust_score, "
            "bank_slug, keyword, is_loophole, classification, verdict_confidence, "
            "verdict_reason, verdict_model, status, "
            "published_at, collected_at, classified_at, content_status, raw_text_len"
        )
        if include_content:
            columns += ", raw_text, raw_text_truncated"

        query_text = (query_text or "").strip()
        if query_text and _has_column(s, schema.T_RECORD, "search_tsv"):
            params["q"] = query_text
            params["pool"] = _POOL
            params["qvec"] = _query_vector(query_text)
            cols = ", ".join(f"r.{c.strip()}" for c in columns.split(","))
            sql = f"""
                WITH {_fusion_cte(where, with_vec=bool(params["qvec"]))}
                SELECT {cols}, rel.score AS relevance,
                       rel.via_txt, rel.via_vec, rel.in_claim
                  FROM rel JOIN {schema.T_RECORD} r ON r.record_id = rel.record_id
                 ORDER BY rel.in_claim DESC, rel.score DESC,
                          COALESCE(r.verdict_confidence, 0) DESC
                 LIMIT :limit OFFSET :offset
            """
            try:
                rows = [_record_dict(r) for r in
                        s.execute(text(sql), params).mappings().all()]
                return _mark_via(rows)
            except Exception as e:      # noqa: BLE001
                log.warning("лазейки: гибридный список упал (%s) — подстрока",
                            type(e).__name__)
                s.rollback()

        if query_text:
            clauses.append(
                "(LOWER(COALESCE(title,'')) LIKE :q "
                "OR LOWER(COALESCE(snippet,'')) LIKE :q "
                "OR LOWER(COALESCE(raw_text,'')) LIKE :q)"
            )
            params["q"] = f"%{query_text.lower()}%"
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.pop("pool", None)
        params.pop("qvec", None)
        sql = (
            f"SELECT {columns} "
            f"FROM {schema.T_RECORD}{where} "
            "ORDER BY COALESCE(verdict_confidence, 0) DESC, collected_at DESC "
            "LIMIT :limit OFFSET :offset"
        )
        return [_record_dict(r) for r in s.execute(text(sql), params).mappings().all()]


def list_published_cases(*, limit: int = 500, session=None) -> list[dict]:
    """Возвращает только финально опубликованные подтверждённые кейсы."""
    with _session(session) as s:
        rows = s.execute(
            text(
                f"SELECT record_id, title, url, snippet, domain, trust_score, bank_slug, "
                f"keyword, is_loophole, classification, verdict_confidence, verdict_reason, verdict_model, "
                f"status, published_at, collected_at, classified_at FROM {schema.T_RECORD} "
                "WHERE status = 'published' AND is_loophole = TRUE "
                "ORDER BY collected_at DESC, record_id DESC LIMIT :limit"
            ),
            {"limit": limit},
        ).mappings().all()
        return [_record_dict(row) for row in rows]


# Тип записи с учётом исторических строк без classification.
_RECORD_TYPE_SQL = (
    "COALESCE(record.classification, CASE WHEN record.is_loophole = TRUE "
    "THEN 'vulnerability' WHEN record.is_loophole = FALSE THEN 'not_confirmed' END)"
)
# Отклонено сотрудником ЦК КС — текущий ручной вердикт «не подтверждено»
# (не «когда-либо отклонялась»): запись в очереди, пока последний ручной вердикт —
# not_confirmed; после корректировки уходит в историю нового типа. Модельные
# not_confirmed без участия человека сюда не входят. Тип записи выводится через
# _RECORD_TYPE_SQL, поэтому legacy-строки без classification, но с is_loophole = FALSE
# и ручным вердиктом тоже попадают в выборку. Используется выдачей, подсчётом total
# и счётчиком сводки (catalog_summary) — как _AWAITING_SQL у действующей очереди.
_REJECTED_SQL = (
    f"({_RECORD_TYPE_SQL} = 'not_confirmed' AND record.verdict_model = 'manual')"
)
# Решение эксперта принято ручным вердиктом (POST /records/verdict).
_REVIEWED_SQL = "(record.verdict_model = 'manual')"
# Решение ЦК КС по снимку исследования (append-only, миграция 049).
_ANY_DECISION_SQL = (
    "EXISTS (SELECT 1 FROM loophole_preliminary_import AS verification_import "
    "JOIN loophole_research_candidate AS candidate "
    "ON candidate.research_id = verification_import.research_id "
    "AND candidate.source_id = verification_import.source_id "
    "JOIN loophole_verification_snapshot AS snapshot "
    "ON snapshot.candidate_id = candidate.candidate_id "
    "JOIN loophole_verification_decision AS decision "
    "ON decision.snapshot_id = snapshot.snapshot_id "
    "WHERE verification_import.record_id = record.record_id)"
)


def _latest_snapshot_decision_sql(column: str) -> str:
    """Скалярное значение последнего решения ЦК КС по снимку записи."""
    return (
        f"(SELECT decision.{column} FROM loophole_preliminary_import AS verification_import "
        "JOIN loophole_research_candidate AS candidate "
        "ON candidate.research_id = verification_import.research_id "
        "AND candidate.source_id = verification_import.source_id "
        "JOIN loophole_verification_snapshot AS snapshot "
        "ON snapshot.candidate_id = candidate.candidate_id "
        "JOIN loophole_verification_decision AS decision "
        "ON decision.snapshot_id = snapshot.snapshot_id "
        "WHERE verification_import.record_id = record.record_id "
        "ORDER BY decision.decided_at DESC, decision.decision_id DESC LIMIT 1)"
    )


# Актуальный вердикт: ручной приоритетен; иначе — последнее решение по снимку.
# Скалярная форма — только для одиночной записи (get_effective_verdict_type:
# корректировка из истории не горячая страница). Страница истории и её total читают
# последнее решение из общего набора строк — _LATEST_DECISION_CTE.
_EFFECTIVE_VERDICT_TYPE_SQL = (
    f"CASE WHEN record.verdict_model = 'manual' THEN {_RECORD_TYPE_SQL} "
    f"ELSE {_latest_snapshot_decision_sql('decision')} END"
)
# Ждёт решения эксперта: нет ни ручного вердикта, ни решения по снимку.
_AWAITING_SQL = (
    f"(record.is_loophole = TRUE "
    f"AND (record.verdict_model IS NULL OR record.verdict_model <> 'manual') "
    f"AND NOT {_ANY_DECISION_SQL})"
)
# «Сначала новые» — по дате публикации (как фильтр периода и плитка «новые за
# 7 дней»), а у записей без неё — по дате сбора. Индекс — миграция 080.
_CATALOG_SORTS = {
    "new": "COALESCE(record.published_at, record.collected_at) DESC, record.record_id DESC",
    "conf": "COALESCE(record.verdict_confidence, -1) DESC, "
            "COALESCE(record.published_at, record.collected_at) DESC, record.record_id DESC",
}


# ── Поиск по словам (аудит 03.10, УЯЗ-03) ────────────────────────────────────
# Запрос искался ОДНОЙ подстрокой по заголовку и фрагменту: «кэшбэк СБП»
# находил только точную фразу, а подсказка в поле предлагала именно такие
# запросы. Теперь — каждое слово (И), с отсечением окончаний, ё/э → е, по
# заголовку, фрагменту, заголовку модели и сути. Выражение склейки совпадает
# буква в букву с индексом migrations/093 — иначе поиск уйдёт в полный скан.
# свёрнуты так же, как слова запроса: «это» → «ето» (иначе стоп-слово
# становилось обязательным «ето»)
_STOP_WORDS = frozenset("и в во на по за с со к ко о об от до из у а но или для при без как "
                        "что ето не же ли бы".split())
_ENDINGS = tuple(sorted((
    # существительные и прилагательные
    "иями", "ями", "ами", "ией", "ого", "его", "ому", "ему", "ыми", "ими", "ия", "ий", "ой",
    "ей", "ая", "яя", "ое", "ее", "ые", "ие", "ый", "ым", "им", "ом", "ем", "ую", "юю", "ах",
    "ях", "ов", "ев", "ам", "ям", "а", "я", "о", "е", "ы", "и", "у", "ю", "ь", "й",
    # глаголы: «не начисляют» должно найти «не начислили». Только однозначно
    # глагольные окончания: «ат/ит/ла» срезали бы и существительные —
    # «банкомат» искался бы как «банком», «кредит» как «кред».
    "ировали", "ировать", "ывают", "ивают", "ают", "яют", "уют", "ют", "али", "или",
    "ть", "ешь", "ете"), key=len, reverse=True))
_WORD_RE = re.compile(r"[0-9a-zа-яё]+(?:-[0-9a-zа-яё]+)*")
_DASHES = str.maketrans({c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015"})


def _fold(value: str | None) -> str:
    return (value or "").translate(_DASHES).lower().replace("ё", "е").replace("э", "е")


def _stem(word: str) -> str:
    if len(word) < 5 or not re.search("[а-я]", word):
        return word
    for ending in _ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 4:
            return word[: -len(ending)]
    return word


def search_terms(query_text: str | None) -> list[list[str]]:
    """Слова запроса (как ввёл пользователь, в нижнем регистре) и их основы:
    [[«кэшбэк», «кешбек»], [«сбп», «сбп»]]."""
    out: list[list[str]] = []
    seen: set[str] = set()
    for word in _WORD_RE.findall((query_text or "").translate(_DASHES).lower()):
        folded = _fold(word)
        if folded in _STOP_WORDS or (len(folded) < 3 and not folded.isdigit()):
            continue
        term = _stem(folded)
        if term in seen:
            continue
        seen.add(term)
        out.append([word, term])
    return out[:8]


# Склейка полей поиска; без префикса record. — в индексе migrations/093
_HAY_SQL = ("REPLACE(REPLACE(LOWER(COALESCE({p}title, '') || ' ' || COALESCE({p}snippet, '') "
            "|| ' ' || COALESCE({p}headline, '') || ' ' || COALESCE({p}summary, '')), "
            "'ё', 'е'), 'э', 'е')")
_CATALOG_HAY = _HAY_SQL.format(p="record.")

# ── Записи не о банках (аудит 03.10, УЯЗ-01) ─────────────────────────────────
# Отметка хранится отдельной таблицей (migrations/092), а не колонкой: в
# горячую таблицу пишет внешний сборщик, массовый UPDATE переписал бы все её
# индексы. Скрываются только «не подтверждено» без ручного решения и не из
# исследований: находки и решения экспертов не прячутся никогда.
_OFFTOPIC_SQL = (
    "(EXISTS (SELECT 1 FROM loophole_record_topic AS topic "
    "WHERE topic.record_id = record.record_id AND topic.offtopic_reason IS NOT NULL) "
    f"AND {_RECORD_TYPE_SQL} = 'not_confirmed' "
    "AND COALESCE(record.verdict_model, '') <> 'manual' "
    "AND NOT EXISTS (SELECT 1 FROM loophole_preliminary_import AS topic_import "
    "WHERE topic_import.record_id = record.record_id))")


def _catalog_where(
    *,
    bank_slugs: list[str] | None,
    period_from: date | None,
    period_to: date | None,
    query_text: str | None,
    verification_status: str,
    classification: str,
    topic: str = "bank",
) -> tuple[list[str], dict[str, Any]]:
    """Общие WHERE-условия общей базы для выборки записей и их подсчёта.

    ``classification='all'`` не ограничивает тип записи (все три классификации),
    ``'confirmed'`` — только лазейки (vulnerability/fraud_scheme).

    ``verification_status``: ``verified``/``pending`` — по решениям снимков ЦК КС
    (как раньше); ``awaiting`` — ждёт решения эксперта по тому же правилу, что и
    очередь верификации; ``reviewed`` — решение эксперта есть (ручной вердикт
    или решение по снимку).
    """
    if verification_status not in {"all", "verified", "pending", "awaiting", "reviewed"}:
        raise ValueError("Неизвестный статус верификации")
    if classification not in {"all", "confirmed", "vulnerability", "fraud_scheme", "not_confirmed"}:
        raise ValueError("Неизвестный тип записи")
    record_type = (
        "COALESCE(record.classification, CASE WHEN record.is_loophole = TRUE "
        "THEN 'vulnerability' WHEN record.is_loophole = FALSE THEN 'not_confirmed' END)"
    )
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if classification == "confirmed":
        clauses.append(f"{record_type} IN ('vulnerability', 'fraud_scheme')")
    elif classification == "all":
        # «Все» — любая из трёх классификаций; полностью неразмеченные
        # legacy-строки (record_type IS NULL) в каталог не попадают.
        clauses.append(f"{record_type} IS NOT NULL")
    else:
        clauses.append(f"{record_type} = :classification")
        params["classification"] = classification
    positive_decision = (
        "EXISTS (SELECT 1 FROM loophole_preliminary_import AS verification_import "
        "JOIN loophole_research_candidate AS candidate "
        "ON candidate.research_id = verification_import.research_id "
        "AND candidate.source_id = verification_import.source_id "
        "JOIN loophole_verification_snapshot AS snapshot "
        "ON snapshot.candidate_id = candidate.candidate_id "
        "JOIN loophole_verification_decision AS decision "
        "ON decision.snapshot_id = snapshot.snapshot_id "
        "WHERE verification_import.record_id = record.record_id "
        "AND decision.decision IN ('vulnerability', 'fraud_scheme'))"
    )
    any_decision = (
        "EXISTS (SELECT 1 FROM loophole_preliminary_import AS verification_import "
        "JOIN loophole_research_candidate AS candidate "
        "ON candidate.research_id = verification_import.research_id "
        "AND candidate.source_id = verification_import.source_id "
        "JOIN loophole_verification_snapshot AS snapshot "
        "ON snapshot.candidate_id = candidate.candidate_id "
        "JOIN loophole_verification_decision AS decision "
        "ON decision.snapshot_id = snapshot.snapshot_id "
        "WHERE verification_import.record_id = record.record_id)"
    )
    if verification_status == "verified":
        clauses.append(positive_decision)
    elif verification_status == "pending":
        clauses.append("record.status = 'preliminary'")
        clauses.append(f"NOT {any_decision}")
    elif verification_status == "awaiting":
        clauses.append(_AWAITING_SQL)
    elif verification_status == "reviewed":
        clauses.append(f"({_REVIEWED_SQL} OR {any_decision})")
    if bank_slugs:
        placeholders = ", ".join(f":b{i}" for i in range(len(bank_slugs)))
        clauses.append(f"record.bank_slug IN ({placeholders})")
        params.update({f"b{i}": value for i, value in enumerate(bank_slugs)})
    if period_from:
        clauses.append("record.published_at >= :period_from")
        params["period_from"] = period_from
    if period_to:
        clauses.append("record.published_at < :period_to")
        params["period_to"] = period_to + timedelta(days=1)
    if topic not in {"bank", "offtopic", "all"}:
        raise ValueError("Неизвестный отбор записей не о банках")
    if topic == "bank":
        clauses.append(f"NOT {_OFFTOPIC_SQL}")
    elif topic == "offtopic":
        clauses.append(_OFFTOPIC_SQL)
    if query_text and query_text.strip():
        terms = search_terms(query_text)
        if terms:
            for i, (_word, term) in enumerate(terms):
                clauses.append(f"{_CATALOG_HAY} LIKE :qw{i}")
                # дефис — любой символ: в текстах «Т‑Банк» с неразрывным дефисом
                params[f"qw{i}"] = "%" + term.replace("-", "_") + "%"
        else:
            # одни короткие слова («по на») — ищем фразу целиком, как раньше
            phrase = re.sub(r"[%_\\]", " ", _fold(query_text)).strip()
            if phrase:
                clauses.append(f"{_CATALOG_HAY} LIKE :query")
                params["query"] = f"%{phrase}%"
    return clauses, params


def list_catalog_cases(
    *,
    bank_slugs: list[str] | None = None,
    period_from: date | None = None,
    period_to: date | None = None,
    query_text: str | None = None,
    verification_status: str = "all",
    classification: str = "all",
    limit: int = 50,
    offset: int = 0,
    sort: str = "new",
    topic: str = "bank",
    session=None,
) -> list[dict]:
    """Общая база: типы находок независимо от статуса публикации.

    ``verified`` показывает только записи с положительным append-only решением
    ЦК КС; ``pending`` — только предварительные записи без решения.
    """
    clauses, params = _catalog_where(
        bank_slugs=bank_slugs,
        period_from=period_from,
        period_to=period_to,
        query_text=query_text,
        verification_status=verification_status,
        classification=classification,
        topic=topic,
    )
    if sort not in _CATALOG_SORTS:
        raise ValueError("Неизвестная сортировка")
    params = {**params, "limit": limit, "offset": offset}
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with _session(session) as s:
        rows = s.execute(
            text(
                "SELECT record.record_id, record.title, record.url, record.snippet, record.domain, "
                "record.summary, record.headline, record.summary_doubt, record.bank_inferred, "
                f"CASE WHEN {_AWAITING_SQL} THEN 1 ELSE 0 END AS awaiting, "
                f"CASE WHEN {_REVIEWED_SQL} OR {_ANY_DECISION_SQL} THEN 1 ELSE 0 END AS reviewed, "
                "record.trust_score, record.bank_slug, record.keyword, record.is_loophole, "
                "record.classification, "
                "record.verdict_confidence, record.verdict_reason, record.verdict_model, record.status, "
                "record.published_at, record.collected_at, record.classified_at, "
                "record.content_status, record.raw_text_len, imported.research_id AS provenance_research_id, "
                f"CASE WHEN {_OFFTOPIC_SQL} THEN 1 ELSE 0 END AS offtopic, "
                "imported.source_id AS provenance_source_id, imported.imported_at AS provenance_imported_at "
                f"FROM {schema.T_RECORD} AS record "
                "LEFT JOIN loophole_preliminary_import AS imported ON imported.record_id = record.record_id "
                f"{where} "
                f"ORDER BY {_CATALOG_SORTS[sort]} LIMIT :limit OFFSET :offset"
            ),
            params,
        ).mappings().all()
        copies = _finding_copies(s)
        catalog: list[dict] = []
        for row in rows:
            record = _record_dict(row)
            record["awaiting"] = bool(record.get("awaiting"))
            record["reviewed"] = bool(record.get("reviewed"))
            record["bank_inferred"] = bool(record.get("bank_inferred"))
            record["copy_ids"] = copies.get(record["record_id"], [])
            research_id = record.pop("provenance_research_id", None)
            source_id = record.pop("provenance_source_id", None)
            imported_at = record.pop("provenance_imported_at", None)
            if research_id is not None:
                record["provenance"] = {
                    "research_id": research_id,
                    "source_id": source_id,
                    "imported_at": str(imported_at) if imported_at is not None else None,
                }
            else:
                record["provenance"] = None
            catalog.append(record)
        return catalog


def count_catalog_cases(
    *,
    bank_slugs: list[str] | None = None,
    period_from: date | None = None,
    period_to: date | None = None,
    query_text: str | None = None,
    verification_status: str = "all",
    classification: str = "all",
    topic: str = "bank",
    session=None,
) -> int:
    """Общее число записей общей базы по тем же фильтрам, что list_catalog_cases."""
    clauses, params = _catalog_where(
        bank_slugs=bank_slugs,
        period_from=period_from,
        period_to=period_to,
        query_text=query_text,
        verification_status=verification_status,
        classification=classification,
        topic=topic,
    )
    with _session(session) as s:
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return int(
            s.execute(
                text(
                    f"SELECT COUNT(*) FROM {schema.T_RECORD} AS record "
                    f"{where}"
                ),
                params,
            ).scalar_one()
        )


_POSITIVE_SQL = f"{_RECORD_TYPE_SQL} IN ('vulnerability', 'fraud_scheme')"


def catalog_summary(
    *,
    bank_slugs: list[str] | None = None,
    period_from: date | None = None,
    period_to: date | None = None,
    query_text: str | None = None,
    verification_status: str = "all",
    classification: str = "confirmed",
    topic: str = "bank",
    session=None,
) -> dict:
    """Сводка вкладки «Уязвимости».

    ``totals`` — карточки над базой, по всей базе без фильтров: сколько записей,
    сколько ждут решения эксперта, уязвимостей и схем, новых находок за неделю,
    сколько отклонено сотрудником ЦК КС (``rejected`` — цифра вкладки «Отклонено ЦК»).
    ``facets`` — счётчики фильтров по текущему срезу: каждый счётчик считается
    без собственного измерения (типы — без фильтра типа, банки — без фильтра
    банков, «ждут проверки» — без фильтра проверки), как в «Отзывах».
    """
    # «Новые находки за 7 дней» — по дате публикации и с теми же границами, что у
    # фильтра периода «7 дней»: нажатие на карточку показывает ровно эти записи.
    today = datetime.combine(datetime.utcnow().date(), datetime.min.time())
    since7, since14 = today - timedelta(days=7), today - timedelta(days=14)
    common = {
        "bank_slugs": bank_slugs, "period_from": period_from, "period_to": period_to,
        "query_text": query_text, "topic": topic,
    }
    with _session(session) as s:
        row = s.execute(
            text(
                "SELECT "
                f"SUM(CASE WHEN {_RECORD_TYPE_SQL} IS NOT NULL THEN 1 ELSE 0 END) AS total, "
                f"SUM(CASE WHEN {_RECORD_TYPE_SQL} = 'vulnerability' THEN 1 ELSE 0 END) AS vulnerability, "
                f"SUM(CASE WHEN {_RECORD_TYPE_SQL} = 'fraud_scheme' THEN 1 ELSE 0 END) AS fraud_scheme, "
                f"SUM(CASE WHEN {_RECORD_TYPE_SQL} = 'not_confirmed' THEN 1 ELSE 0 END) AS not_confirmed, "
                f"SUM(CASE WHEN {_AWAITING_SQL} THEN 1 ELSE 0 END) AS awaiting, "
                f"SUM(CASE WHEN {_AWAITING_SQL} AND {_RECORD_TYPE_SQL} = 'vulnerability' "
                "THEN 1 ELSE 0 END) AS awaiting_vulnerability, "
                f"SUM(CASE WHEN {_AWAITING_SQL} AND {_RECORD_TYPE_SQL} = 'fraud_scheme' "
                "THEN 1 ELSE 0 END) AS awaiting_fraud_scheme, "
                f"SUM(CASE WHEN {_REJECTED_SQL} THEN 1 ELSE 0 END) AS rejected, "
                f"SUM(CASE WHEN {_POSITIVE_SQL} AND record.published_at >= :since7 "
                "THEN 1 ELSE 0 END) AS new_7d, "
                f"SUM(CASE WHEN {_POSITIVE_SQL} AND record.published_at >= :since14 "
                "AND record.published_at < :since7 THEN 1 ELSE 0 END) AS new_prev_7d, "
                f"SUM(CASE WHEN {_OFFTOPIC_SQL} THEN 1 ELSE 0 END) AS offtopic "
                f"FROM {schema.T_RECORD} AS record"
            ),
            {"since7": since7, "since14": since14},
        ).mappings().first()
        totals = {key: int(value or 0) for key, value in dict(row or {}).items()}

        def _count(clauses: list[str], params: dict) -> int:
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            return int(s.execute(
                text(f"SELECT COUNT(*) FROM {schema.T_RECORD} AS record{where}"), params,
            ).scalar_one())

        clauses, params = _catalog_where(
            **common, verification_status=verification_status, classification="all",
        )
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        types = {"vulnerability": 0, "fraud_scheme": 0, "not_confirmed": 0}
        for kind, n in s.execute(
            text(
                f"SELECT {_RECORD_TYPE_SQL} AS kind, COUNT(*) AS n "
                f"FROM {schema.T_RECORD} AS record{where} GROUP BY 1"
            ),
            params,
        ).all():
            if kind in types:
                types[kind] = int(n)
        types["confirmed"] = types["vulnerability"] + types["fraud_scheme"]
        types["all"] = types["confirmed"] + types["not_confirmed"]

        awaiting = _count(*_catalog_where(
            **common, verification_status="awaiting", classification=classification,
        ))
        clauses, params = _catalog_where(
            **{**common, "bank_slugs": None},
            verification_status=verification_status, classification=classification,
        )
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        banks = [
            {"slug": slug, "count": int(n)}
            for slug, n in s.execute(
                text(
                    f"SELECT record.bank_slug, COUNT(*) AS n FROM {schema.T_RECORD} AS record"
                    f"{where} AND record.bank_slug IS NOT NULL "
                    "GROUP BY record.bank_slug ORDER BY 2 DESC"
                    if where else
                    f"SELECT record.bank_slug, COUNT(*) AS n FROM {schema.T_RECORD} AS record "
                    "WHERE record.bank_slug IS NOT NULL GROUP BY record.bank_slug ORDER BY 2 DESC"
                ),
                params,
            ).all()
        ]
        # Сколько записей «не о банках» скрыто в текущем срезе. Находки под
        # правило не попадают никогда, поэтому при типе «уязвимости и схемы»
        # счёт не нужен.
        offtopic = offtopic_all = 0
        if topic == "bank":
            offtopic_all = _count(*_catalog_where(
                **{**common, "topic": "offtopic"},
                verification_status=verification_status, classification="all",
            ))
            if classification in {"all", "not_confirmed"}:
                offtopic = offtopic_all
    # offtopic_all — скрытые при любом типе: при «уязвимости и схемы» пустая
    # выдача может прятать совпадения среди записей не о банках
    return {"totals": totals,
            "facets": {"types": types, "awaiting": awaiting, "banks": banks,
                       "offtopic": offtopic, "offtopic_all": offtopic_all}}


def get_record_detail(record_id: int, *, session=None) -> dict | None:
    """Карточка записи: поля записи, суть, первый комментарий классификатора,
    признаки проверки, происхождение из исследования и решения ЦК КС."""
    with _session(session) as s:
        row = s.execute(
            text(
                f"SELECT {_RECORD_FIELDS}, classifier_verdict_reason, summary, summary_model, "
                "summarized_at, headline, summary_doubt, bank_inferred, "
                f"CASE WHEN {_AWAITING_SQL} THEN 1 ELSE 0 END AS awaiting, "
                f"CASE WHEN {_REVIEWED_SQL} OR {_ANY_DECISION_SQL} THEN 1 ELSE 0 END AS reviewed "
                f"FROM {schema.T_RECORD} AS record WHERE record.record_id = :id"
            ),
            {"id": record_id},
        ).mappings().first()
        if row is None:
            return None
        record = _record_dict(row)
        record["awaiting"] = bool(record.get("awaiting"))
        record["reviewed"] = bool(record.get("reviewed"))
        provenance = s.execute(
            text(
                "SELECT research_id, workspace_id, imported_at "
                "FROM loophole_preliminary_import WHERE record_id = :id "
                "ORDER BY imported_at LIMIT 1"
            ),
            {"id": record_id},
        ).mappings().first()
        record["provenance"] = (
            {key: (str(value) if key == "imported_at" and value is not None else value)
             for key, value in dict(provenance).items()}
            if provenance else None
        )
        record["decisions"] = _verification_decisions_by_record(
            [record_id], session=s,
        ).get(record_id, [])
        record["bank_inferred"] = bool(record.get("bank_inferred"))
        record["expert_decisions"] = list_record_decisions(record_id, session=s)
        record["copy_ids"] = _finding_copies(s).get(record_id, [])
        return record


def list_workspace_findings(workspace_id: int, *, limit: int = 200, session=None) -> list[dict]:
    """Находки исследования: записи, попавшие в общую базу из его источников
    (loophole_preliminary_import), с признаками проверки и сутью."""
    with _session(session) as s:
        rows = s.execute(
            text(
                "SELECT record.record_id, record.title, record.url, record.snippet, "
                "record.domain, record.bank_slug, record.is_loophole, record.classification, "
                "record.verdict_confidence, record.verdict_reason, record.verdict_model, "
                "record.status, record.published_at, record.collected_at, record.summary, "
                "record.headline, record.summary_doubt, "
                "record.content_status, imported.research_id, imported.imported_at, "
                f"CASE WHEN {_AWAITING_SQL} THEN 1 ELSE 0 END AS awaiting, "
                f"CASE WHEN {_REVIEWED_SQL} OR {_ANY_DECISION_SQL} THEN 1 ELSE 0 END AS reviewed "
                "FROM loophole_preliminary_import AS imported "
                f"JOIN {schema.T_RECORD} AS record ON record.record_id = imported.record_id "
                "WHERE imported.workspace_id = :ws "
                "ORDER BY imported.imported_at DESC, record.record_id DESC LIMIT :limit"
            ),
            {"ws": workspace_id, "limit": limit},
        ).mappings().all()
        findings = []
        for row in rows:
            record = _record_dict(row)
            record["awaiting"] = bool(record.get("awaiting"))
            record["reviewed"] = bool(record.get("reviewed"))
            if record.get("imported_at") is not None:
                record["imported_at"] = str(record["imported_at"])
            findings.append(record)
        return findings


# Коды банка, которые сборщик ставит, когда банк не определил: их модель
# может заменить банком из текста (bank_inferred = TRUE).
_UNKNOWN_BANK_SQL = "(bank_slug IS NULL OR bank_slug IN ('', 'all', 'generic', 'other'))"


def set_record_summary(
    record_id: int, summary: str, model: str, *, headline: str | None = None,
    doubt: str | None = None, bank: str | None = None, session=None,
) -> None:
    """Сохраняет суть записи, заголовок находки и сомнение модели. Банк из
    текста ставится только туда, где сборщик банк не определил."""
    with _session(session) as s:
        s.execute(
            text(
                f"UPDATE {schema.T_RECORD} SET summary = :summary, summary_model = :model, "
                "headline = :headline, summary_doubt = :doubt, "
                f"bank_inferred = CASE WHEN CAST(:bank AS TEXT) IS NOT NULL AND {_UNKNOWN_BANK_SQL} "
                "THEN TRUE ELSE bank_inferred END, "
                f"bank_slug = CASE WHEN CAST(:bank AS TEXT) IS NOT NULL AND {_UNKNOWN_BANK_SQL} "
                "THEN CAST(:bank AS TEXT) ELSE bank_slug END, "
                "summarized_at = CURRENT_TIMESTAMP WHERE record_id = :id"
            ),
            {"summary": summary, "model": model, "headline": headline, "doubt": doubt,
             "bank": bank, "id": record_id},
        )


def list_records_needing_summary(
    *, limit: int = 100, refresh: bool = False, session=None,
) -> list[int]:
    """Находки (уязвимости и схемы) без сути — для разового прохода.
    refresh=True — ещё и составленные до заголовков (headline пуст)."""
    missing = "(record.summary IS NULL OR record.headline IS NULL)" if refresh \
        else "record.summary IS NULL"
    with _session(session) as s:
        return [
            int(r[0]) for r in s.execute(
                text(
                    f"SELECT record.record_id FROM {schema.T_RECORD} AS record "
                    f"WHERE {_POSITIVE_SQL} AND {missing} "
                    "ORDER BY record.collected_at DESC LIMIT :limit"
                ),
                {"limit": limit},
            ).all()
        ]


def _copy_key(snippet: str | None) -> str:
    return " ".join(str(snippet or "").lower().split())[:200]


def _finding_copies(s) -> dict[int, list[int]]:
    """Точные копии среди находок: одинаковый фрагмент (без регистра и
    пробелов). Одна ссылка — не копия: из одной статьи агент выделяет разные
    находки, а у веток форума общий адрес."""
    return _group_copies(s.execute(
        text(f"SELECT record.record_id, record.snippet FROM {schema.T_RECORD} AS record "
             f"WHERE {_POSITIVE_SQL}")
    ).all())


def _group_copies(pairs) -> dict[int, list[int]]:
    groups: dict[str, list[int]] = {}
    for record_id, snippet in pairs:
        key = _copy_key(snippet)
        if len(key) >= 20:
            groups.setdefault(key, []).append(int(record_id))
    copies: dict[int, list[int]] = {}
    for ids in groups.values():
        if len(ids) > 1:
            for record_id in ids:
                copies[record_id] = sorted(i for i in ids if i != record_id)
    return copies


def add_record_decision(
    record_id: int, *, decided_by: str, previous: str | None, decision: str,
    comment: str | None, source: str | None, session=None,
) -> None:
    """Журнал решений эксперта по записи: кто, когда, что было и что стало."""
    with _session(session) as s:
        s.execute(
            text(
                "INSERT INTO loophole_record_decision "
                "(record_id, decided_by, previous, decision, comment, source) "
                "VALUES (:id, :by, :prev, :dec, :comment, :source)"
            ),
            {"id": record_id, "by": decided_by, "prev": previous, "dec": decision,
             "comment": comment, "source": source},
        )


def list_record_decisions(record_id: int, *, session=None) -> list[dict]:
    with _session(session) as s:
        rows = s.execute(
            text(
                "SELECT decision_id, decided_by, decided_at, previous, decision, comment, source "
                "FROM loophole_record_decision WHERE record_id = :id "
                "ORDER BY decided_at, decision_id"
            ),
            {"id": record_id},
        ).mappings().all()
        return [{**dict(r), "decided_at": str(r["decided_at"]) if r["decided_at"] else None}
                for r in rows]


def list_bank_slugs(*, session=None) -> list[str]:
    """Список уникальных bank_slug из loophole_record — для фильтра в UI."""
    with _session(session) as s:
        rows = s.execute(
            text(
                f"SELECT DISTINCT bank_slug FROM {schema.T_RECORD} "
                "WHERE bank_slug IS NOT NULL ORDER BY bank_slug"
            )
        ).scalars().all()
        return list(rows)


def _has_column(s, table: str, column: str) -> bool:
    """Есть ли колонка. Нужно, чтобы поиск пережил и непринятую миграцию, и
    SQLite в тестах — там генерируемых tsvector-колонок нет и не будет."""
    try:
        s.execute(text(f"SELECT {column} FROM {table} LIMIT 0"))
        return True
    except Exception:      # noqa: BLE001
        return False


def _query_vector(query_text: str) -> str | None:
    """Вектор запроса или None, если эмбеддер недоступен.

    Молчаливый None, а не исключение: словесная нога самодостаточна, и терять
    из-за недоступной модели весь поиск нельзя.
    """
    try:
        from ..rag import embedder
        vec = embedder.embed_one(query_text)
        if not any(vec):
            return None
        return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"
    except Exception as e:      # noqa: BLE001
        log.info("лазейки: вектор запроса не получен (%s) — ищем словами",
                 type(e).__name__)
        return None


# Постоянная слияния RRF. Та же, что в поиске по базе знаний и по отзывам:
# смысл её в том, чтобы место в списке весило больше, чем несравнимые между
# собой абсолютные оценки двух разных движков.
_RRF_K = 60
_POOL = 60


def _fusion_cte(where: str, *, with_vec: bool) -> str:
    """SQL-фрагмент `rel(record_id, score, via_txt, via_vec)`.

    Один текст на оба пути поиска — карточный (search_relevant) и табличный
    (list_records). Две копии слияния неизбежно разъедутся, и вкладка начнёт
    противоречить сама себе: одна и та же запись окажется первой в одном
    списке и десятой в другом.
    """
    tsq = "websearch_to_tsquery(CAST('russian' AS regconfig), :q)"
    and_or_where = "AND" if where else "WHERE"
    vec = (f"""
            SELECT record_id,
                   row_number() OVER (ORDER BY embedding <=> CAST(:qvec AS vector)) rk
              FROM {schema.T_RECORD}{where}
               {and_or_where} embedding IS NOT NULL
             ORDER BY embedding <=> CAST(:qvec AS vector)
             LIMIT :pool
    """ if with_vec else
           "SELECT CAST(NULL AS bigint) record_id, CAST(NULL AS bigint) rk WHERE FALSE")
    # Веса ts_rank_cd идут в порядке D, C, B, A. Обнулив D, спрашиваем: попало
    # ли слово в САМУ запись — заголовок, изложение, довод, — или только в тело
    # статьи первоисточника. Замер на проде: по запросу «эскроу» все шесть
    # найденных записей — упоминания в теле, ни одна не про эскроу. Без этого
    # различия выдача выглядела уверенной, а была догадкой.
    claim = ("ts_rank_cd(CAST('{0,1,1,1}' AS float4[]), search_tsv, " + tsq + ") > 0")
    return f"""
        txt AS (
            SELECT record_id, {claim} AS in_claim,
                   row_number() OVER (
                       ORDER BY {claim} DESC,
                                ts_rank_cd(search_tsv, {tsq}) DESC) rk
              FROM {schema.T_RECORD}{where}
               {and_or_where} search_tsv @@ {tsq}
             LIMIT :pool
        ),
        vec AS ({vec}),
        rel AS (
            SELECT COALESCE(t.record_id, v.record_id) AS record_id,
                   COALESCE(1.0/({_RRF_K} + t.rk), 0)
                 + COALESCE(1.0/({_RRF_K} + v.rk), 0) AS score,
                   (t.record_id IS NOT NULL) AS via_txt,
                   COALESCE(t.in_claim, FALSE) AS in_claim,
                   (v.record_id IS NOT NULL) AS via_vec
              FROM txt t FULL OUTER JOIN vec v ON v.record_id = t.record_id
        )
    """


def _mark_via(rows: list[dict]) -> list[dict]:
    """Проставляет «слова / смысл / слова и смысл» и снимает дубли по заголовку.

    Аудитор должен видеть, дословное это попадание или догадка по смыслу:
    порога по косинусу здесь нет намеренно — в этом проекте абсолютный порог по
    векторному сходству трижды оказывался неработоспособным.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for r in rows:
        key = (r.get("title") or r.get("url") or "").strip().lower()
        if key and key in seen:
            continue
        seen.add(key)
        by_txt = bool(r.pop("via_txt", False))
        by_vec = bool(r.pop("via_vec", False))
        in_claim = bool(r.pop("in_claim", False))
        if by_txt and not in_claim:
            # Слово нашлось, но только в теле статьи первоисточника. Это не
            # запись про запрошенное — это запись, где оно упомянуто.
            r["via"] = "упоминание в статье"
        elif by_txt and by_vec:
            r["via"] = "слова и смысл"
        elif by_txt:
            r["via"] = "слова"
        else:
            r["via"] = "смысл"
        out.append(r)
    return out

_SEARCH_COLS = (
    "record_id, title, url, snippet, domain, trust_score, bank_slug, "
    "is_loophole, verdict_confidence, verdict_reason"
)


def search_relevant(
    query_text: str,
    *,
    bank_slugs: list[str] | None = None,
    period_from: date | None = None,
    period_to: date | None = None,
    only_loophole: bool = True,
    limit: int = 50,
    session=None,
) -> list[dict]:
    """Гибридный поиск по лазейкам: русский полнотекст + вектор, слияние RRF.

    Было: LOWER(title) LIKE '...' по трём полям и сортировка по уверенности
    классификатора. Два независимых изъяна, и второй хуже первого. Подстрока не
    знает словоформ, поэтому «вклад» не находил «вклады», а «эскроу» находил
    статью, где это слово стоит в проходной фразе. Но даже когда слово попадало,
    порядок задавала `verdict_confidence` — то есть выдачей управлял не запрос
    аудитора, а самоуверенность классификатора.

    Теперь ранг задаёт близость к запросу. Полнотекст учитывает, ГДЕ совпало
    (заголовок весит больше тела статьи), вектор добирает записи, где о том же
    сказано другими словами. Каждая запись несёт `via` — «слова», «смысл» или
    «слова и смысл»: аудитор должен видеть, дословное это попадание или
    догадка. Порога по косинусу нет намеренно — в этом проекте он трижды
    оказывался неработоспособным, потому что мера сходства не абсолютна.
    """
    with _session(session) as s:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit}
        if only_loophole:
            clauses.append("is_loophole = TRUE")
        if bank_slugs:
            placeholders = ", ".join(f":b{i}" for i in range(len(bank_slugs)))
            clauses.append(f"bank_slug IN ({placeholders})")
            for i, b in enumerate(bank_slugs):
                params[f"b{i}"] = b
        if period_from:
            clauses.append("published_at >= :pf")
            params["pf"] = period_from
        if period_to:
            clauses.append("published_at < :pt_exclusive")
            params["pt_exclusive"] = period_to + timedelta(days=1)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        # Пустой запрос — это не поиск, а «покажи всё»: так зовёт refine.
        if not query_text or not query_text.strip():
            sql = (f"SELECT {_SEARCH_COLS} FROM {schema.T_RECORD}{where} "
                   "ORDER BY verdict_confidence DESC, collected_at DESC LIMIT :limit")
            return [dict(r) for r in s.execute(text(sql), params).mappings().all()]

        query_text = query_text.strip()
        if not _has_column(s, schema.T_RECORD, "search_tsv"):
            return _search_like(s, query_text, where, params)

        params["q"] = query_text
        params["pool"] = _POOL
        qvec = _query_vector(query_text)
        params["qvec"] = qvec

        sql = f"""
            WITH {_fusion_cte(where, with_vec=bool(qvec))}
            SELECT r.record_id, r.title, r.url, r.snippet, r.domain, r.trust_score,
                   r.bank_slug, r.is_loophole, r.verdict_confidence, r.verdict_reason,
                   rel.score AS relevance, rel.via_txt, rel.via_vec, rel.in_claim
              FROM rel JOIN {schema.T_RECORD} r ON r.record_id = rel.record_id
             ORDER BY rel.in_claim DESC, rel.score DESC,
                      r.verdict_confidence DESC
             LIMIT :limit
        """
        try:
            rows = [dict(r) for r in s.execute(text(sql), params).mappings().all()]
        except Exception as e:      # noqa: BLE001
            log.warning("лазейки: гибридный поиск упал (%s) — подстрока",
                        type(e).__name__)
            s.rollback()
            return _search_like(s, query_text, where, params)
        return _mark_via(rows)


def _search_like(s, query_text: str, where: str, params: dict) -> list[dict]:
    """Запасной путь: подстрока. Остаётся для SQLite в тестах и для случая,
    когда миграция ещё не накачена."""
    p = {k: v for k, v in params.items() if k not in ("q", "qvec", "pool")}
    p["q_like"] = f"%{query_text.lower()}%"
    cond = ("(LOWER(COALESCE(title,'')) LIKE :q_like "
            "OR LOWER(COALESCE(snippet,'')) LIKE :q_like "
            "OR LOWER(COALESCE(raw_text,'')) LIKE :q_like)")
    w = f"{where} AND {cond}" if where else f" WHERE {cond}"
    sql = (f"SELECT {_SEARCH_COLS} FROM {schema.T_RECORD}{w} "
           "ORDER BY verdict_confidence DESC, collected_at DESC LIMIT :limit")
    return [dict(r) for r in s.execute(text(sql), p).mappings().all()]


# ── workspace ───────────────────────────────────────────────────────────────
def create_workspace(user_id: str, name: str | None = None, *, session=None) -> int:
    with _session(session) as s:
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_WORKSPACE} (user_id, name, last_active_at) "
                "VALUES (:u, :n, CURRENT_TIMESTAMP) RETURNING workspace_id"
            ),
            {"u": user_id, "n": name},
        ).scalar_one()
        return row


_WORKSPACE_SUMMARY_SQL = (
    "SELECT w.workspace_id, w.user_id, w.name, w.created_at, w.last_active_at, "
    "(SELECT m.content FROM loophole_chat_message m "
    "WHERE m.workspace_id = w.workspace_id AND m.role = 'user' "
    "ORDER BY m.message_id LIMIT 1) AS first_query "
    f"FROM {schema.T_WORKSPACE} w "
)


def _workspace_summary(row) -> dict:
    """Старые области с именем default получают заголовок из первого запроса."""
    result = dict(row)
    first_query = result.pop("first_query", None)
    # Пустое исследование (ни одного вопроса) не показывается в истории и
    # переиспользуется кнопкой «Новое исследование».
    result["has_messages"] = first_query is not None
    if not result["name"] or result["name"] == "default":
        result["name"] = " ".join(str(first_query or "Новое исследование").split())[:120]
    return result


def list_workspaces(user_id: str, *, session=None) -> list[dict]:
    with _session(session) as s:
        return [
            _workspace_summary(r) for r in s.execute(
                text(
                    _WORKSPACE_SUMMARY_SQL
                    + "WHERE w.user_id = :u AND w.deleted_at IS NULL "
                    "ORDER BY COALESCE(w.last_active_at, w.created_at) DESC, w.workspace_id DESC"
                ),
                {"u": user_id},
            ).mappings().all()
        ]


def get_workspace(workspace_id: int, *, session=None) -> dict | None:
    """Workspace по id — для server-side проверки ownership."""
    with _session(session) as s:
        row = s.execute(
            text(
                _WORKSPACE_SUMMARY_SQL
                + "WHERE w.workspace_id = :id AND w.deleted_at IS NULL"
            ),
            {"id": workspace_id},
        ).mappings().first()
        return _workspace_summary(row) if row else None


def _verification_decisions_by_record(
    record_ids: list[int], *, session,
) -> dict[int, list[dict]]:
    """Решения ЦК КС для записей одним батч-запросом (без N+1).

    Цепочка record → loophole_preliminary_import → loophole_research_candidate
    → loophole_verification_snapshot → loophole_verification_decision —
    каноническая, join-образец из _catalog_where. Запись может быть
    импортирована из нескольких исследований → несколько решений на один
    record_id; порядок — decided_at, затем decision_id.
    """
    if not record_ids:
        return {}
    placeholders = ", ".join(f":r{i}" for i in range(len(record_ids)))
    params = {f"r{i}": value for i, value in enumerate(record_ids)}
    rows = session.execute(
        text(
            "SELECT verification_import.record_id, "
            "decision.decision_id, decision.snapshot_id, decision.decision, "
            "decision.comment, decision.decided_by, decision.decided_at, "
            "decision.run_id "
            "FROM loophole_preliminary_import AS verification_import "
            "JOIN loophole_research_candidate AS candidate "
            "ON candidate.research_id = verification_import.research_id "
            "AND candidate.source_id = verification_import.source_id "
            "JOIN loophole_verification_snapshot AS snapshot "
            "ON snapshot.candidate_id = candidate.candidate_id "
            "JOIN loophole_verification_decision AS decision "
            "ON decision.snapshot_id = snapshot.snapshot_id "
            f"WHERE verification_import.record_id IN ({placeholders}) "
            "ORDER BY decision.decided_at, decision.decision_id"
        ),
        params,
    ).mappings().all()
    grouped: dict[int, list[dict]] = {}
    for row in rows:
        decision = {key: value for key, value in dict(row).items() if key != "record_id"}
        grouped.setdefault(row["record_id"], []).append(decision)
    return grouped


# Очередь — «сначала старые» (кто дольше ждёт решения) или по вероятности модели.
# pub_new/pub_old — по дате публикации (у записей без неё — по дате сбора), как
# «сначала новые» общей базы: COALESCE даёт одинаковый порядок в PostgreSQL и SQLite,
# tiebreaker — record_id.
_PUB_SORTS = {
    "pub_new": "COALESCE(record.published_at, record.collected_at) DESC, record.record_id DESC",
    "pub_old": "COALESCE(record.published_at, record.collected_at) ASC, record.record_id ASC",
}
_QUEUE_SORTS = {
    "old": "collected_at ASC, record_id ASC",
    "conf": "COALESCE(verdict_confidence, 0) DESC, collected_at ASC, record_id ASC",
    **_PUB_SORTS,
}
# ── Единый набор актуальных решений истории ──────────────────────────────────
# Страница истории и её total читают последнее решение по снимку из одного общего
# набора строк: цепочка join'ов (образец — _ANY_DECISION_SQL) выполняется один раз
# на запрос, ROW_NUMBER выбирает одну строку на запись (decided_at, затем decision_id —
# как у скалярной формы), LEFT JOIN с rn = 1 даёт решение и дату. Один и тот же набор
# работает в фильтре класса, вычисляемых полях и ORDER BY; COUNT получает собственный
# экземпляр набора. Прежние повторные скалярные подзапросы давали до четырёх
# независимых SubPlan на запрос. Ключ набора назван иначе, чем record.record_id:
# неограниченный record_id в SELECT выдачи иначе становился бы неоднозначным.
_LATEST_DECISION_CTE = (
    "WITH latest_snapshot_decision AS ("
    "SELECT verification_import.record_id AS source_record_id, decision.decision, "
    "decision.decided_at, "
    "ROW_NUMBER() OVER (PARTITION BY verification_import.record_id "
    "ORDER BY decision.decided_at DESC, decision.decision_id DESC) AS rn "
    "FROM loophole_preliminary_import AS verification_import "
    "JOIN loophole_research_candidate AS candidate "
    "ON candidate.research_id = verification_import.research_id "
    "AND candidate.source_id = verification_import.source_id "
    "JOIN loophole_verification_snapshot AS snapshot "
    "ON snapshot.candidate_id = candidate.candidate_id "
    "JOIN loophole_verification_decision AS decision "
    "ON decision.snapshot_id = snapshot.snapshot_id)"
)
_LATEST_DECISION_JOIN = (
    "LEFT JOIN latest_snapshot_decision AS latest "
    "ON latest.source_record_id = record.record_id AND latest.rn = 1"
)
# Актуальный вердикт в запросах с общим набором: ручной приоритетен; иначе — решение
# с rn = 1 (без решения по снимку — NULL, в положительную историю запись не попадает).
_HISTORY_TYPE_SQL = (
    f"CASE WHEN record.verdict_model = 'manual' THEN {_RECORD_TYPE_SQL} "
    "ELSE latest.decision END"
)
_HISTORY_REVIEWED_AT_SQL = (
    "CASE WHEN record.verdict_model = 'manual' THEN record.classified_at "
    "ELSE latest.decided_at END"
)
_QUEUE_HISTORY_SORTS = {
    "new": f"{_HISTORY_REVIEWED_AT_SQL} DESC, record_id DESC",
    "old": f"{_HISTORY_REVIEWED_AT_SQL} ASC, record_id ASC",
    **_PUB_SORTS,
}
# Отклонённая очередь — по дате ручного вердикта: для него classified_at — время
# решения (update_verdict ставит CURRENT_TIMESTAMP), общий набор последних решений
# по снимкам (нужен только истории — _LATEST_DECISION_CTE) не требуется.
_REJECTED_SORTS = {
    "new": "record.classified_at DESC, record.record_id DESC",
    "old": "record.classified_at ASC, record.record_id ASC",
    **_PUB_SORTS,
}
_QUEUE_CLASSIFICATIONS = {"all", "vulnerability", "fraud_scheme"}


def _queue_source(history: bool) -> tuple[str, str]:
    """Источник строк запроса очереди: (префикс до SELECT, FROM с join).

    История начинается с общего CTE последнего решения и присоединяет его к записям
    (запрос обязан начинаться с _queue_source — иначе ссылка на набор отсутствует);
    ожидающая очередь читает только record.
    """
    if not history:
        return "", f"FROM {schema.T_RECORD} AS record "
    return _LATEST_DECISION_CTE, f"FROM {schema.T_RECORD} AS record {_LATEST_DECISION_JOIN} "


def _verification_queue_scope(classification: str, history: bool) -> str:
    if classification not in _QUEUE_CLASSIFICATIONS:
        raise ValueError(f"unknown queue classification: {classification}")
    if history:
        clauses = [f"{_HISTORY_TYPE_SQL} IN ('vulnerability', 'fraud_scheme')"]
        type_sql = _HISTORY_TYPE_SQL
    else:
        clauses = [_AWAITING_SQL]
        type_sql = _RECORD_TYPE_SQL
    if classification != "all":
        clauses.append(f"{type_sql} = :classification")
    return "WHERE " + " AND ".join(clauses)


def get_effective_verdict_type(record_id: int, *, session=None) -> str | None:
    """Актуальный тип вердикта для журнала корректировки из истории."""
    with _session(session) as s:
        return s.execute(
            text(
                f"SELECT {_EFFECTIVE_VERDICT_TYPE_SQL} "
                f"FROM {schema.T_RECORD} AS record WHERE record.record_id = :id"
            ),
            {"id": record_id},
        ).scalar_one_or_none()


# ── Фильтры очереди: период публикации, поиск, участник ЦК ──────────────────
# Один сборщик условий для выдачи и подсчёта total обоих эндпоинтов — по образцу
# _catalog_where, чтобы правила не разошлись. Базовые предикаты (_AWAITING_SQL,
# история, _REJECTED_SQL) не меняются: условия добавляются через AND композитором
# _queue_where. Параметры поиска именуются qt*/qx*, чтобы термы q_title и q_text
# не пересекались; все термы обязательны (И), дефис — любой символ, как в каталоге.
# Стог наименования — то, что список показывает как заголовок карточки (headline ||
# title), без snippet/summary: они относятся к тексту поста.
_QUEUE_TITLE_HAY = (
    "REPLACE(REPLACE(LOWER(COALESCE(record.headline, '') || ' ' || "
    "COALESCE(record.title, '')), 'ё', 'е'), 'э', 'е')"
)
# Стог содержания — полный текст, фрагмент и суть. raw_text участвует только
# на сервере и в ответ не отдаётся; индекс 093 это выражение не покрывает.
_QUEUE_TEXT_HAY = (
    "REPLACE(REPLACE(LOWER(COALESCE(record.raw_text, '') || ' ' || "
    "COALESCE(record.snippet, '') || ' ' || COALESCE(record.summary, '')), "
    "'ё', 'е'), 'э', 'е')"
)
# Автор любого решения по записи — ручной вердикт (включая сменённые ранее)
# или решение по снимку исследования (цепочка как в _ANY_DECISION_SQL).
_PARTICIPANT_SQL = (
    "(EXISTS (SELECT 1 FROM loophole_record_decision AS md "
    "WHERE md.record_id = record.record_id AND md.decided_by = :participant) "
    "OR EXISTS (SELECT 1 FROM loophole_preliminary_import AS verification_import "
    "JOIN loophole_research_candidate AS candidate "
    "ON candidate.research_id = verification_import.research_id "
    "AND candidate.source_id = verification_import.source_id "
    "JOIN loophole_verification_snapshot AS snapshot "
    "ON snapshot.candidate_id = candidate.candidate_id "
    "JOIN loophole_verification_decision AS decision "
    "ON decision.snapshot_id = snapshot.snapshot_id "
    "WHERE verification_import.record_id = record.record_id "
    "AND decision.decided_by = :participant))"
)


def _queue_search_clauses(
    query: str | None, hay: str, prefix: str,
    clauses: list[str], params: dict[str, Any],
) -> None:
    """Условия поиска по стогу: каждый терм search_terms обязателен (И), дефис —
    любой символ; если из запроса не вышло ни одного слова («по на») — фраза
    целиком. Пустой или пробельный запрос фильтра не добавляет."""
    if not (query and query.strip()):
        return
    terms = search_terms(query)
    if terms:
        for i, (_word, term) in enumerate(terms):
            clauses.append(f"{hay} LIKE :{prefix}{i}")
            params[f"{prefix}{i}"] = "%" + term.replace("-", "_") + "%"
    else:
        phrase = re.sub(r"[%_\\]", " ", _fold(query)).strip()
        if phrase:
            clauses.append(f"{hay} LIKE :{prefix}q")
            params[f"{prefix}q"] = f"%{phrase}%"


def _queue_filters(
    *,
    period_from: date | None = None,
    period_to: date | None = None,
    q_title: str | None = None,
    q_text: str | None = None,
    participant: str | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Условия фильтров очереди — общие для выдачи и подсчёта total.

    Период — по published_at с семантикой общей базы (>= from, < to + 1 день):
    записи без даты публикации под заданную границу не попадают, from > to даёт
    пустую выборку, а не ошибку. Поиск — по наименованию (headline, title) и
    содержанию (raw_text, snippet, summary), термы складываются по «И».
    participant — автор любого решения; допустимость в ожидающем режиме проверяет
    вызывающая сторона (_queue_participant).
    """
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if period_from:
        clauses.append("record.published_at >= :period_from")
        params["period_from"] = period_from
    if period_to:
        clauses.append("record.published_at < :period_to")
        params["period_to"] = period_to + timedelta(days=1)
    _queue_search_clauses(q_title, _QUEUE_TITLE_HAY, "qt", clauses, params)
    _queue_search_clauses(q_text, _QUEUE_TEXT_HAY, "qx", clauses, params)
    if participant:
        clauses.append(_PARTICIPANT_SQL)
        params["participant"] = participant
    return clauses, params


def _queue_where(base_where: str, clauses: list[str]) -> str:
    """Базовый предикат очереди + условия фильтров через AND."""
    return base_where + (" AND " + " AND ".join(clauses) if clauses else "")


def _queue_participant(participant: str | None, *, history: bool) -> str | None:
    """Участник ЦК — фильтр только read-only выборок (история, отклонённые): у
    ожидающих записей решений нет, поэтому параметр отклоняется (ValueError →
    422), как classification=not_confirmed. Пустая строка — фильтра нет."""
    if participant and not history:
        raise ValueError("participant filter is only available in history mode")
    return participant or None


def _queue_slice_copies(where: str, params: dict[str, Any], *, session) -> dict[int, list[int]]:
    """Точные копии по всему отфильтрованному срезу ожидающей очереди — одним батч-запросом
    с теми же условиями, что у выдачи (WHERE до limit/offset). Читаются только record_id
    и snippet: без raw_text и без постраничного окна, поэтому копия с другой страницы
    тоже попадает в связи; записи вне среза и уже проверенные — нет. Правило
    нормализации и группировки — прежние _copy_key и _group_copies."""
    window_free = {key: value for key, value in params.items() if key not in ("limit", "offset")}
    rows = session.execute(text(
        f"SELECT record.record_id, record.snippet FROM {schema.T_RECORD} AS record {where}"
    ), window_free).all()
    return _group_copies(rows)


# Страница выдачи очередей ЦК КС — явный limit интерфейса (loophole.jsx) и дефолт
# отклонённой очереди; total по ней же считает фронт.
QUEUE_PAGE_SIZE = 30
# Legacy-предел GET /queue без limit — как до постраничной выдачи: прежний клиент, не
# знающий о пагинации, получает не одну страницу интерфейса, а весь срез до 500 записей.
QUEUE_LEGACY_LIMIT = 500


def list_verification_queue(
    *, limit: int = QUEUE_LEGACY_LIMIT, offset: int = 0, sort: str = "old", classification: str = "all",
    history: bool = False, session=None,
    period_from: date | None = None, period_to: date | None = None,
    q_title: str | None = None, q_text: str | None = None,
    participant: str | None = None,
) -> list[dict]:
    """Ожидающие решения или проверенные ЦК КС записи выбранного типа.

    Вызывается только после server-side проверки роли ccks_expert. raw_text
    не отдаётся (payload) — как и в list_records. Решения ЦК КС прикрепляются
    в rec["decisions"] одним батч-запросом. В ожидающих classification —
    предварительный тип, в истории — актуальный вердикт и reviewed_at.
    Фильтры (период публикации, q_title, q_text, participant) — те же условия,
    что у count_verification_queue: total не может разойтись с выдачей.
    participant — только в истории (иначе ValueError).
    Выдача постраничная: ``limit`` записей начиная с ``offset`` выбранного порядка
    (``total`` считает count_verification_queue — без лимита). Без ``limit`` —
    legacy-предел QUEUE_LEGACY_LIMIT (500); интерфейс передаёт QUEUE_PAGE_SIZE явно.
    В ожидающих copy_ids — точные копии по всему отфильтрованному срезу до limit/offset
    (копия с другой страницы доступна для массового решения), в истории — только внутри
    страницы: там массовое решение не применяется.
    """
    sorts = _QUEUE_HISTORY_SORTS if history else _QUEUE_SORTS
    if sort not in sorts:
        raise ValueError(f"unknown queue sort: {sort}")
    base_where = _verification_queue_scope(classification, history)
    clauses, params = _queue_filters(
        period_from=period_from, period_to=period_to, q_title=q_title, q_text=q_text,
        participant=_queue_participant(participant, history=history),
    )
    where = _queue_where(base_where, clauses)
    reviewed_at = f", {_HISTORY_REVIEWED_AT_SQL} AS reviewed_at" if history else ""
    classification_sql = f"{_HISTORY_TYPE_SQL} AS classification" if history else "classification"
    with_prefix, from_clause = _queue_source(history)
    with _session(session) as s:
        sql = (
            f"{with_prefix}"
            f"SELECT record_id, title, url, snippet, domain, trust_score, "
            "bank_slug, keyword, verdict_confidence, verdict_reason, status, "
            "published_at, collected_at, classified_at, classifier_verdict_reason, "
            f"{classification_sql}, is_loophole, verdict_model, summary, content_status, "
            "headline, summary_doubt, bank_inferred "
            f"{reviewed_at} "
            f"{from_clause}"
            f"{where} "
            f"ORDER BY {sorts[sort]} LIMIT :limit OFFSET :offset"
        )
        params["limit"] = limit
        params["offset"] = offset
        if classification != "all":
            params["classification"] = classification
        records = [dict(r) for r in s.execute(text(sql), params).mappings().all()]
        decisions = _verification_decisions_by_record(
            [rec["record_id"] for rec in records], session=s,
        )
        if history:
            # История не решает копии массово: связи только внутри страницы, без доп. запроса.
            copies = _group_copies((rec["record_id"], rec.get("snippet")) for rec in records)
        else:
            # Ожидающая очередь: копии — по всему отфильтрованному срезу до limit/offset,
            # одним батч-запросом: копия с другой страницы тоже доступна для массового решения.
            copies = _queue_slice_copies(where, params, session=s)
        for rec in records:
            rec["decisions"] = decisions.get(rec["record_id"], [])
            rec["bank_inferred"] = bool(rec.get("bank_inferred"))
            rec["copy_ids"] = copies.get(rec["record_id"], [])
        return records


def count_verification_queue(
    *, classification: str = "all", history: bool = False, session=None,
    period_from: date | None = None, period_to: date | None = None,
    q_title: str | None = None, q_text: str | None = None,
    participant: str | None = None,
) -> int:
    """Сколько записей в выбранной очереди или истории — без лимита выдачи,
    с теми же фильтрами, что у list_verification_queue."""
    base_where = _verification_queue_scope(classification, history)
    clauses, params = _queue_filters(
        period_from=period_from, period_to=period_to, q_title=q_title, q_text=q_text,
        participant=_queue_participant(participant, history=history),
    )
    if classification != "all":
        params["classification"] = classification
    with_prefix, from_clause = _queue_source(history)
    with _session(session) as s:
        return int(s.execute(
            text(f"{with_prefix}SELECT COUNT(*) {from_clause}"
                 f"{_queue_where(base_where, clauses)}"),
            params,
        ).scalar_one())


def list_rejected_queue(
    *, limit: int = QUEUE_PAGE_SIZE, offset: int = 0, sort: str = "new", session=None,
    period_from: date | None = None, period_to: date | None = None,
    q_title: str | None = None, q_text: str | None = None,
    participant: str | None = None,
) -> list[dict]:
    """Записи, отклонённые сотрудником ЦК КС, — очередь вкладки «Отклонено ЦК».

    Правило выборки — _REJECTED_SQL (ручной вердикт «не подтверждено»); вызывается
    только после server-side проверки роли ccks_expert. Порядок — по дате ручного
    вердикта (classified_at): new — сначала свежие, old — сначала старые; pub_new/
    pub_old — по дате публикации; неизвестный sort — ValueError. Выдача постраничная:
    ``limit`` записей с ``offset`` (``total`` — count_rejected_queue без лимита). Фильтры — период
    публикации, q_title, q_text и participant (разрешён: выборка read-only) — те же
    условия, что у count_rejected_queue. Состав выдачи — как у истории очереди: те же
    колонки без raw_text, reviewed_at = classified_at, decisions одним батч-запросом,
    copy_ids внутри страницы (массовое решение здесь не применяется), bank_inferred как bool.
    """
    if sort not in _REJECTED_SORTS:
        raise ValueError(f"unknown rejected queue sort: {sort}")
    clauses, params = _queue_filters(
        period_from=period_from, period_to=period_to, q_title=q_title, q_text=q_text,
        participant=participant or None,
    )
    where = _queue_where(f"WHERE {_REJECTED_SQL}", clauses)
    with _session(session) as s:
        sql = (
            "SELECT record_id, title, url, snippet, domain, trust_score, "
            "bank_slug, keyword, verdict_confidence, verdict_reason, status, "
            "published_at, collected_at, classified_at, classifier_verdict_reason, "
            "classification, is_loophole, verdict_model, summary, content_status, "
            "headline, summary_doubt, bank_inferred, "
            "record.classified_at AS reviewed_at "
            f"FROM {schema.T_RECORD} AS record "
            f"{where} "
            f"ORDER BY {_REJECTED_SORTS[sort]} LIMIT :limit OFFSET :offset"
        )
        params["limit"] = limit
        params["offset"] = offset
        records = [dict(r) for r in s.execute(text(sql), params).mappings().all()]
        decisions = _verification_decisions_by_record(
            [rec["record_id"] for rec in records], session=s,
        )
        # Копии — внутри страницы: отклонённая очередь не решает копии массово.
        copies = _group_copies((rec["record_id"], rec.get("snippet")) for rec in records)
        for rec in records:
            rec["decisions"] = decisions.get(rec["record_id"], [])
            rec["bank_inferred"] = bool(rec.get("bank_inferred"))
            rec["copy_ids"] = copies.get(rec["record_id"], [])
        return records


def count_rejected_queue(
    *, session=None, period_from: date | None = None, period_to: date | None = None,
    q_title: str | None = None, q_text: str | None = None,
    participant: str | None = None,
) -> int:
    """Сколько записей отклонено сотрудником ЦК КС — без лимита выдачи, с теми же
    фильтрами, что у list_rejected_queue."""
    clauses, params = _queue_filters(
        period_from=period_from, period_to=period_to, q_title=q_title, q_text=q_text,
        participant=participant or None,
    )
    where = _queue_where(f"WHERE {_REJECTED_SQL}", clauses)
    with _session(session) as s:
        return int(s.execute(
            text(f"SELECT COUNT(*) FROM {schema.T_RECORD} AS record {where}"),
            params,
        ).scalar_one())


def list_queue_participants(*, session=None) -> list[dict]:
    """Авторы решений ЦК КС для фильтра «Участник ЦК» — различные непустые
    идентификаторы из журнала ручных вердиктов и журнала решений по снимкам, по
    возрастанию; name — ФИО из loophole_principal.display_name (поддерживается
    authorization.touch_principal) или None, если оно не известно. Вызывается только
    после server-side проверки роли ccks_expert: список раскрывает логины экспертов."""
    with _session(session) as s:
        rows = s.execute(text(
            "SELECT d.decided_by AS user_id, ("
            "SELECT p.display_name FROM loophole_principal AS p "
            "WHERE p.username = d.decided_by "
            "ORDER BY p.updated_at DESC NULLS LAST, p.created_at DESC NULLS LAST, "
            "p.principal_id DESC LIMIT 1) AS name FROM ("
            "SELECT decided_by FROM loophole_record_decision "
            "WHERE decided_by IS NOT NULL AND decided_by <> '' "
            "UNION "
            "SELECT decided_by FROM loophole_verification_decision "
            "WHERE decided_by IS NOT NULL AND decided_by <> '') AS d "
            "ORDER BY 1"
        )).mappings().all()
        return [{"user_id": row["user_id"], "name": row["name"]} for row in rows]


def touch_workspace(workspace_id: int, *, session=None) -> None:
    with _session(session) as s:
        s.execute(
            text(
                f"UPDATE {schema.T_WORKSPACE} SET last_active_at = CURRENT_TIMESTAMP "
                "WHERE workspace_id = :id AND deleted_at IS NULL"
            ),
            {"id": workspace_id},
        )


# ── chat messages ───────────────────────────────────────────────────────────
def add_chat_message(
    workspace_id: int,
    role: str,
    content: str,
    *,
    tool_name: str | None = None,
    tool_args: dict | None = None,
    report_id: int | None = None,
    session=None,
) -> int:
    with _session(session) as s:
        args_json = json.dumps(tool_args, ensure_ascii=False) if tool_args else None
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_CHAT_MESSAGE} "
                "(workspace_id, role, content, tool_name, tool_args, report_id) "
                "VALUES (:ws, :role, :content, :tn, :ta, :report_id) RETURNING message_id"
            ),
            {"ws": workspace_id, "role": role, "content": content,
             "tn": tool_name, "ta": args_json, "report_id": report_id},
        ).scalar_one()
        touch_workspace(workspace_id, session=s)
        return row


def list_chat_history(workspace_id: int, *, limit: int | None = None, session=None) -> list[dict]:
    """Полная история в порядке записи; ограниченный контекст берётся с конца."""
    with _session(session) as s:
        rows = [
            dict(r) for r in s.execute(
                text(
                    f"SELECT message_id, workspace_id, role, content, tool_name, tool_args, "
                    f"created_at, report_id FROM {schema.T_CHAT_MESSAGE} "
                    "WHERE workspace_id = :ws ORDER BY message_id "
                    + ("DESC LIMIT :lim" if limit is not None else "ASC")
                ),
                {"ws": workspace_id, "lim": limit},
            ).mappings().all()
        ]
        return list(reversed(rows)) if limit is not None else rows


# ── results ─────────────────────────────────────────────────────────────────
def save_result(
    workspace_id: int,
    query_text: str,
    *,
    period_from: date | None = None,
    period_to: date | None = None,
    bank_slugs: list[str] | None = None,
    records: list[dict] | None = None,
    session=None,
) -> int:
    with _session(session) as s:
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_RESULT} "
                "(workspace_id, query_text, period_from, period_to, bank_slugs, records) "
                "VALUES (:ws, :q, :pf, :pt, :bs, :rec) RETURNING result_id"
            ),
            {
                "ws": workspace_id, "q": query_text, "pf": period_from, "pt": period_to,
                "bs": json.dumps(bank_slugs or [], ensure_ascii=False),
                "rec": json.dumps(records or [], ensure_ascii=False),
            },
        ).scalar_one()
        return row


# ── action log ──────────────────────────────────────────────────────────────
def log_action(
    user_id: str,
    action: str,
    *,
    workspace_id: int | None = None,
    detail: dict | None = None,
    ip: str | None = None,
    session=None,
) -> int:
    with _session(session) as s:
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_ACTION_LOG} "
                "(user_id, workspace_id, action, detail, ip) "
                "VALUES (:u, :ws, :act, :det, :ip) RETURNING log_id"
            ),
            {
                "u": user_id, "ws": workspace_id, "act": action,
                "det": json.dumps(detail or {}, ensure_ascii=False), "ip": ip,
            },
        ).scalar_one()
        return row


def create_parser_development_request(
    *,
    workspace_id: int,
    url: str,
    domain: str,
    description: str,
    user_id: str,
    session=None,
) -> int:
    """Сохраняет заявку на разработку парсера и её audit в одной транзакции."""
    with _session(session) as s:
        proposal_id = s.execute(
            text(
                "INSERT INTO source_proposal "
                "(purpose, url, domain, reason, proposed_by, status) "
                "VALUES (:purpose, :url, :domain, :reason, :user_id, :status) "
                "RETURNING proposal_id"
            ),
            {
                "purpose": "loophole_parser",
                "url": url,
                "domain": domain,
                "reason": description,
                "user_id": user_id,
                "status": "pending",
            },
        ).scalar_one()
        s.execute(
            text(
                f"INSERT INTO {schema.T_ACTION_LOG} "
                "(user_id, workspace_id, action, detail) "
                "VALUES (:user_id, :workspace_id, :action, :detail)"
            ),
            {
                "user_id": user_id,
                "workspace_id": workspace_id,
                "action": "parser_development_request_create",
                "detail": json.dumps(
                    {"proposal_id": proposal_id, "domain": domain}, ensure_ascii=False
                ),
            },
        )
        return proposal_id


_SECRET_VALUE = re.compile(
    r"""
    (?:
        ["']?authorization["']?\s*[:=]\s*["']?(?:bearer|basic)\s+[^"',;\s}]+["']?
        |["']?(?:bearer|jwt)["']?\s*[:=]\s*(?:"[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*'|[^,;\s}]+)
        |["']?(?:api[_-]?(?:key|token)|access[_-]?(?:key|token)|refresh[_-]?token)["']?
          \s*[:=]\s*(?:"[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*'|[^,;\s}]+)
        |["']?cloud[_-]?(?:access[_-]?)?(?:api[_-]?)?(?:key|token|secret)["']?
          \s*[:=]\s*(?:"[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*'|[^,;\s}]+)
        |["']?(?:client[_-]?secret|credential(?:s)?|password|secret|token|private[_-]?key)["']?
          \s*[:=]\s*(?:"[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*'|[^,;\s}]+)
        |eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+
        |(?:sk|rk|gsk|gh[pousr]|xox[baprs]|hf|AIza|ya29)[_-][A-Za-z0-9._~-]+
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _redact_audit_text(value: Any, *, limit: int = 2000) -> str:
    """Маскирует ПДн и типовые секреты перед записью в audit log."""
    masked, _ = pii_mask(str(value or ""))
    return _SECRET_VALUE.sub("[SECRET]", masked)[:limit]


def redact_audit_text(value: Any, *, limit: int = 200) -> str:
    """Публичный helper для redacted detail во всех audit sinks."""
    return _redact_audit_text(value, limit=limit)


def create_agent_audit(
    *,
    run_id: str,
    user_id: str,
    workspace_id: int | None,
    query: str,
    tools_used: list[str] | tuple[str, ...],
    duration_ms: int,
    result: str,
    status: str,
    error_code: str | None = None,
    session=None,
) -> int:
    """Сохраняет только redacted метаданные запуска управляемого агента."""
    names = [name for name in dict.fromkeys(tools_used) if isinstance(name, str)]
    with _session(session) as s:
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_AGENT_AUDIT_LOG} "
                "(run_id, user_id, workspace_id, query_redacted, tools_used, "
                "duration_ms, result_redacted, status, error_code) "
                "VALUES (:run, :user, :ws, :query, :tools, :duration, :result, :status, :error) "
                "RETURNING audit_id"
            ),
            {
                "run": run_id,
                "user": user_id,
                "ws": workspace_id,
                "query": _redact_audit_text(query),
                "tools": json.dumps(names, ensure_ascii=False),
                "duration": max(0, int(duration_ms)),
                "result": _redact_audit_text(result),
                "status": status,
                "error": error_code,
            },
        ).scalar_one()
        return row


def list_actions(user_id: str, *, limit: int = 100, session=None) -> list[dict]:
    with _session(session) as s:
        return [
            dict(r) for r in s.execute(
                text(
                    f"SELECT log_id, user_id, workspace_id, action, detail, ip, created_at "
                    f"FROM {schema.T_ACTION_LOG} WHERE user_id = :u "
                    "ORDER BY created_at DESC LIMIT :lim"
                ),
                {"u": user_id, "lim": limit},
            ).mappings().all()
        ]


# ── agent tasks ─────────────────────────────────────────────────────────────
def save_task(
    workspace_id: int,
    query_text: str,
    *,
    enriched_query: str | None = None,
    phase: str = "clarify",
    status: str = "running",
    subtasks: list | None = None,
    clarify_questions: list | None = None,
    session=None,
) -> int:
    """Создаёт агентную задачу, возвращает task_id."""
    with _session(session) as s:
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_AGENT_TASK} "
                "(workspace_id, query_text, enriched_query, phase, status, "
                "subtasks, clarify_questions, created_at, updated_at) "
                "VALUES (:ws, :q, :eq, :ph, :st, :st_sub, :cq, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) RETURNING task_id"
            ),
            {
                "ws": workspace_id, "q": query_text, "eq": enriched_query,
                "ph": phase, "st": status,
                "st_sub": json.dumps(subtasks, ensure_ascii=False) if subtasks is not None else None,
                "cq": json.dumps(clarify_questions, ensure_ascii=False)
                if clarify_questions is not None
                else None,
            },
        ).scalar_one()
        return row


def update_task(
    task_id: int,
    *,
    phase: str | None = None,
    status: str | None = None,
    subtasks: list | None = None,
    subtask_results: list | None = None,
    iterations: int | None = None,
    clarify_answers: list | None = None,
    enriched_query: str | None = None,
    session=None,
) -> None:
    """Точечно обновляет поля агентной задачи (только переданные)."""
    sets: list[str] = []
    params: dict[str, Any] = {"id": task_id}
    if phase is not None:
        sets.append("phase = :ph")
        params["ph"] = phase
    if status is not None:
        sets.append("status = :st")
        params["st"] = status
    if subtasks is not None:
        sets.append("subtasks = :st_sub")
        params["st_sub"] = json.dumps(subtasks, ensure_ascii=False)
    if subtask_results is not None:
        sets.append("subtask_results = :sr")
        params["sr"] = json.dumps(subtask_results, ensure_ascii=False)
    if iterations is not None:
        sets.append("iterations = :it")
        params["it"] = iterations
    if clarify_answers is not None:
        sets.append("clarify_answers = :ca")
        params["ca"] = json.dumps(clarify_answers, ensure_ascii=False)
    if enriched_query is not None:
        sets.append("enriched_query = :eq")
        params["eq"] = enriched_query
    if not sets:
        return
    sets.append("updated_at = CURRENT_TIMESTAMP")
    with _session(session) as s:
        s.execute(
            text(f"UPDATE {schema.T_AGENT_TASK} SET {', '.join(sets)} WHERE task_id = :id"),
            params,
        )


def get_task(task_id: int, *, session=None) -> dict | None:
    with _session(session) as s:
        row = s.execute(
            text(f"SELECT * FROM {schema.T_AGENT_TASK} WHERE task_id = :id"),
            {"id": task_id},
        ).mappings().first()
        return dict(row) if row else None


# ── knowledge base: examples ────────────────────────────────────────────────
def _embedding_to_pgvector(embedding: list[float] | None) -> str | None:
    """Сериализует list[float] в строковое представление pgvector: '[0.1,0.2,...]'."""
    if embedding is None:
        return None
    return "[" + ",".join(f"{float(x):.8f}" for x in embedding) + "]"


def save_kb_example(
    title: str,
    description: str,
    *,
    category: str | None = None,
    embedding: list[float] | None = None,
    record_id: int | None = None,
    session=None,
) -> int:
    """Сохраняет пример в KB. embedding — list[float], сериализуется для pgvector.

    record_id связывает пример с записью loophole_record (ручная маркировка:
    дедуп и откат). Без embedding колонка опускается — кросс-БД (SQLite-тесты
    не понимают каст CAST(... AS vector)).
    """
    with _session(session) as s:
        if embedding is None:
            row = s.execute(
                text(
                    f"INSERT INTO {schema.T_KB_EXAMPLE} "
                    "(title, description, category, record_id) "
                    "VALUES (:title, :desc, :cat, :rid) RETURNING example_id"
                ),
                {"title": title, "desc": description, "cat": category, "rid": record_id},
            ).scalar_one()
        else:
            row = s.execute(
                text(
                    f"INSERT INTO {schema.T_KB_EXAMPLE} "
                    "(title, description, category, embedding, record_id) "
                    "VALUES (:title, :desc, :cat, CAST(:emb AS vector), :rid) "
                    "RETURNING example_id"
                ),
                {
                    "title": title, "desc": description, "cat": category,
                    "emb": _embedding_to_pgvector(embedding), "rid": record_id,
                },
            ).scalar_one()
        return row


def get_kb_example_by_record(record_id: int, *, session=None) -> dict | None:
    """Пример KB, привязанный к записи (дедуп ручной маркировки)."""
    with _session(session) as s:
        row = s.execute(
            text(
                f"SELECT example_id, title, description, category, record_id, "
                f"created_at FROM {schema.T_KB_EXAMPLE} "
                "WHERE record_id = :rid LIMIT 1"
            ),
            {"rid": record_id},
        ).mappings().first()
        return dict(row) if row else None


def delete_kb_example_by_record(record_id: int, *, session=None) -> int:
    """Удаляет примеры KB записи (откат ручной маркировки). Возвращает число удалённых."""
    with _session(session) as s:
        result = s.execute(
            text(f"DELETE FROM {schema.T_KB_EXAMPLE} WHERE record_id = :rid"),
            {"rid": record_id},
        )
        return result.rowcount


def search_kb_similar(
    embedding: list[float],
    *,
    k: int = 5,
    session=None,
) -> list[dict]:
    """KNN-поиск по pgvector (cosine distance `<=>`).

    Если pgvector недоступен (тип vector не зарегистрирован / расширение не
    установлено) — graceful fallback: лог-предупреждение и пустой список.
    Альтернативный LIKE-поиск невозможен без текстового запроса, поэтому
    возвращаем [] — вызывающая сторона должна комбинировать с текстовым поиском.
    """
    emb_str = _embedding_to_pgvector(embedding)
    with _session(session) as s:
        try:
            rows = s.execute(
                text(
                    f"SELECT example_id, title, description, category, "
                    f"(embedding <=> CAST(:emb AS vector)) AS distance "
                    f"FROM {schema.T_KB_EXAMPLE} "
                    "WHERE embedding IS NOT NULL "
                    "ORDER BY embedding <=> CAST(:emb AS vector) LIMIT :k"
                ),
                {"emb": emb_str, "k": k},
            ).mappings().all()
            return [dict(r) for r in rows]
        except Exception as exc:
            # pgvector недоступен (тип не зарегистрирован, расширение не установлено,
            # или БД без поддержки vector). Graceful fallback — пустой список.
            log.warning("pgvector недоступен для search_kb_similar: %s", exc)
            return []


# ── parsers ─────────────────────────────────────────────────────────────────
_PARSER_COLS = (
    "parser_id, workspace_id, name, code_path, status, config, created_at, "
    "last_run_at, created_by, last_edited_by, cron_expr, auto_enabled, "
    "next_run_at, source_keys, heal_attempts"
)


def _dt_str(value: datetime | str | None) -> str | None:
    """datetime → ISO-строка для хранения (SQLite/PG-совместимо)."""
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def save_parser(
    workspace_id: int,
    name: str,
    code_path: str,
    *,
    config: dict | None = None,
    created_by: str | None = None,
    source_keys: list[str] | None = None,
    session=None,
) -> int:
    """Создаёт запись парсера, возвращает parser_id."""
    with _session(session) as s:
        row = s.execute(
            text(
                f"INSERT INTO {schema.T_PARSER} "
                "(workspace_id, name, code_path, status, config, created_by, source_keys) "
                "VALUES (:ws, :name, :path, 'created', :cfg, :cb, :sk) RETURNING parser_id"
            ),
            {
                "ws": workspace_id, "name": name, "path": code_path,
                "cfg": json.dumps(config, ensure_ascii=False) if config is not None else None,
                "cb": created_by,
                "sk": json.dumps(source_keys, ensure_ascii=False) if source_keys is not None else None,
            },
        ).scalar_one()
        return row


def update_parser_code_path(parser_id: int, code_path: str, *, session=None) -> None:
    """Обновляет путь к сгенерированному коду парсера."""
    with _session(session) as s:
        s.execute(
            text(f"UPDATE {schema.T_PARSER} SET code_path = :p WHERE parser_id = :id"),
            {"p": code_path, "id": parser_id},
        )


def update_parser_schedule(
    parser_id: int,
    *,
    cron_expr: str | None,
    auto_enabled: bool,
    next_run_at: datetime | str | None,
    last_edited_by: str,
    name: str | None = None,
    session=None,
) -> None:
    """Атомарный PATCH расписания/автозапуска (+опционально имени)."""
    sets = "cron_expr = :c, auto_enabled = :a, next_run_at = :n, last_edited_by = :u"
    params: dict = {
        "c": cron_expr, "a": auto_enabled, "n": _dt_str(next_run_at),
        "u": last_edited_by, "id": parser_id,
    }
    if name is not None:
        sets += ", name = :name"
        params["name"] = name
    with _session(session) as s:
        s.execute(
            text(f"UPDATE {schema.T_PARSER} SET {sets} WHERE parser_id = :id"),
            params,
        )


def update_parser_next_run(
    parser_id: int, next_run_at: datetime | str | None, *, session=None,
) -> None:
    """Обновляет next_run_at (None — сброс расписания)."""
    with _session(session) as s:
        s.execute(
            text(f"UPDATE {schema.T_PARSER} SET next_run_at = :n WHERE parser_id = :id"),
            {"n": _dt_str(next_run_at), "id": parser_id},
        )


def set_heal_attempts(parser_id: int, attempts: int, *, session=None) -> None:
    """Устанавливает счётчик попыток самовосстановления парсера."""
    with _session(session) as s:
        s.execute(
            text(f"UPDATE {schema.T_PARSER} SET heal_attempts = :n WHERE parser_id = :id"),
            {"n": attempts, "id": parser_id},
        )


def disable_auto(parser_id: int, *, session=None) -> None:
    """Отключает автозапуск парсера (auto_enabled = FALSE)."""
    with _session(session) as s:
        s.execute(
            text(f"UPDATE {schema.T_PARSER} SET auto_enabled = FALSE WHERE parser_id = :id"),
            {"id": parser_id},
        )


def update_parser_status(parser_id: int, status: str, *, session=None) -> None:
    """Обновляет статус парсера и last_run_at."""
    with _session(session) as s:
        s.execute(
            text(
                f"UPDATE {schema.T_PARSER} SET status = :st, "
                "last_run_at = CURRENT_TIMESTAMP WHERE parser_id = :id"
            ),
            {"st": status, "id": parser_id},
        )


def list_parsers(workspace_id: int, *, session=None) -> list[dict]:
    """Устаревший workspace-листинг (обратная совместимость)."""
    with _session(session) as s:
        return [
            dict(r) for r in s.execute(
                text(
                    f"SELECT {_PARSER_COLS} FROM {schema.T_PARSER} "
                    "WHERE workspace_id = :ws ORDER BY parser_id"
                ),
                {"ws": workspace_id},
            ).mappings().all()
        ]


def list_all_parsers(*, session=None) -> list[dict]:
    """Общий каталог: все парсеры без фильтра workspace."""
    with _session(session) as s:
        return [
            dict(r) for r in s.execute(
                text(f"SELECT {_PARSER_COLS} FROM {schema.T_PARSER} ORDER BY parser_id")
            ).mappings().all()
        ]


def list_parsers_with_source_keys(*, session=None) -> list[dict]:
    """Парсеры с заполненными source_keys (для карты ключей источников)."""
    with _session(session) as s:
        return [
            dict(r) for r in s.execute(
                text(
                    f"SELECT parser_id, name, source_keys FROM {schema.T_PARSER} "
                    "WHERE source_keys IS NOT NULL"
                )
            ).mappings().all()
        ]


def list_auto_parsers(*, session=None) -> list[dict]:
    """Парсеры с включённым автозапуском и заданным cron."""
    with _session(session) as s:
        return [
            dict(r) for r in s.execute(
                text(
                    f"SELECT {_PARSER_COLS} FROM {schema.T_PARSER} "
                    "WHERE auto_enabled = TRUE AND cron_expr IS NOT NULL AND status = 'ready'"
                )
            ).mappings().all()
        ]


def get_parser(parser_id: int, *, session=None) -> dict | None:
    with _session(session) as s:
        row = s.execute(
            text(
                f"SELECT {_PARSER_COLS} FROM {schema.T_PARSER} WHERE parser_id = :id"
            ),
            {"id": parser_id},
        ).mappings().first()
        return dict(row) if row else None


def count_records_by_parser(parser_id: int, *, session=None) -> int:
    """Количество записей, собранных данным парсером."""
    with _session(session) as s:
        return s.execute(
            text(f"SELECT count(*) FROM {schema.T_RECORD} WHERE parser_id = :id"),
            {"id": parser_id},
        ).scalar_one()


# ── parser runs ─────────────────────────────────────────────────────────────
def create_run(parser_id: int, trigger: str, *, session=None) -> int:
    """Открывает запись запуска (status='running'), возвращает run_id."""
    with _session(session) as s:
        return s.execute(
            text(
                f"INSERT INTO {schema.T_PARSER_RUN} (parser_id, run_trigger, status) "
                "VALUES (:p, :t, 'running') RETURNING run_id"
            ),
            {"p": parser_id, "t": trigger},
        ).scalar_one()


def finish_run(
    run_id: int,
    status: str,
    *,
    items_found: int = 0,
    items_new: int = 0,
    items_dup: int = 0,
    error_text: str | None = None,
    log_tail: str | None = None,
    heal_report: str | None = None,
    session=None,
) -> None:
    """Завершает запуск: статус, счётчики items, ошибка, хвост лога, heal-отчёт."""
    with _session(session) as s:
        s.execute(
            text(
                f"UPDATE {schema.T_PARSER_RUN} SET status = :st, "
                "finished_at = CURRENT_TIMESTAMP, items_found = :f, items_new = :n, "
                "items_dup = :d, error_text = :e, log_tail = :l, heal_report = :h "
                "WHERE run_id = :id"
            ),
            {"st": status, "f": items_found, "n": items_new, "d": items_dup,
             "e": error_text, "l": log_tail, "h": heal_report, "id": run_id},
        )


def get_run(run_id: int, *, session=None) -> dict | None:
    """Возвращает запуск по run_id или None."""
    with _session(session) as s:
        row = s.execute(
            text(f"SELECT * FROM {schema.T_PARSER_RUN} WHERE run_id = :id"),
            {"id": run_id},
        ).mappings().first()
        return dict(row) if row else None


def list_runs(parser_id: int, *, limit: int = 20, session=None) -> list[dict]:
    """История запусков парсера, новые первыми."""
    with _session(session) as s:
        return [
            dict(r) for r in s.execute(
                text(
                    f"SELECT * FROM {schema.T_PARSER_RUN} WHERE parser_id = :p "
                    "ORDER BY run_id DESC LIMIT :lim"
                ),
                {"p": parser_id, "lim": limit},
            ).mappings().all()
        ]


def last_run(parser_id: int, *, session=None) -> dict | None:
    """Последний запуск парсера или None, если запусков не было."""
    rows = list_runs(parser_id, limit=1, session=session)
    return rows[0] if rows else None


def reap_stale_runs(*, session=None) -> int:
    """При старте приложения: зависшие 'running' → 'error'. Возвращает кол-во."""
    with _session(session) as s:
        res = s.execute(
            text(
                f"UPDATE {schema.T_PARSER_RUN} SET status = 'error', "
                "error_text = 'server restart', finished_at = CURRENT_TIMESTAMP "
                "WHERE status = 'running'"
            )
        )
        return res.rowcount or 0
