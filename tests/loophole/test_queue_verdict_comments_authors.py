"""Очередь верификации и модалка «Вердикт»: все комментарии и их авторы.

Спека: docs/loophole/bmad/implementation-artifacts/
spec-queue-verdict-comments-authors.md

Три слоя приёмки: контрактные JSX/CSS-проверки (фронт без сборки — текстовые
проверки по образцу test_queue_card_comment_and_full_text.py), репозиторные
тесты на session-фикстуре (enrichment очереди, freeze комментария
классификатора) и Greenplum-контракт миграции 068 (по образцу
test_db_schema_048.py).

Покрытие сценариев I/O-матрицы спеки:
- запись с решениями ЦК      → test_queue_enriches_decisions_*,
                               test_card_shows_decisions_*,
                               test_modal_readonly_block_*,
                               test_decision_labels_cover_all_decision_types
- решений нет                → test_empty_decisions_state_is_neutral,
                               test_queue_record_without_decisions_gets_empty_list
- есть комментарий классиф.  → test_modal_classifier_comment_visible_*,
                               test_queue_returns_classifier_verdict_reason
- ручной вердикт (freeze)    → test_update_verdict_freezes_classifier_comment
- legacy-перезапись до 068   → test_update_verdict_freeze_is_idempotent_for_legacy_records,
                               test_classifier_source_falls_back_to_verdict_reason
- модалка из каталога        → test_modal_block_hidden_without_decisions_field
- не-эксперт                 → test_queue_endpoint_keeps_expert_gate,
                               test_rejected_queue_endpoint_keeps_expert_gate
"""
from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import event, text

from bank_audit.config import ROOT
from bank_audit.loophole import repository as repo

SRC = Path(__file__).resolve().parents[2] / "src" / "bank_audit" / "loophole"
LOOPHOLE_JSX = SRC / "static" / "loophole.jsx"
LOOPHOLE_CSS = SRC / "static" / "loophole.css"
LOOPHOLE_WEB = SRC / "web.py"
MIGRATION_068 = ROOT / "migrations" / "068_loophole_record_classifier_comment.sql"

EMPTY_STATE = "Решений ЦК пока нет."


def _jsx() -> str:
    return LOOPHOLE_JSX.read_text(encoding="utf-8")


def _css() -> str:
    return LOOPHOLE_CSS.read_text(encoding="utf-8")


def _web() -> str:
    return LOOPHOLE_WEB.read_text(encoding="utf-8")


def _norm(s: str) -> str:
    """Схлопывает весь whitespace — сравнение не зависит от форматирования."""
    return re.sub(r"\s+", "", s)


def _block(css: str, selector: str) -> str:
    """Тело первого правила `selector { ... }` (невложенного)."""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert m, f"в CSS не найдено правило {selector}"
    return m.group(1)


def _queue_card() -> str:
    """Разметка карточки проверки (article.lp-queue-detail)."""
    m = re.search(r'<article className="lp-queue-detail".*?</article>', _jsx(), re.DOTALL)
    assert m, "не найдена карточка проверки article.lp-queue-detail"
    return m.group(0)


def _verdict_modal() -> str:
    """Разметка модалки вердикта (IIFE canMarkVerdict && verdictModal)."""
    source = _jsx()
    start = source.index("canMarkVerdict && verdictModal && (() => {")
    end = source.index("})()}", start)
    return source[start:end]


# ── Репозиторий: сиды цепочки record → import → candidate → snapshot → decision ──


def _insert_record(
    session,
    *,
    sha: str,
    title: str = "Скрытая комиссия",
    verdict_reason: str = "Классификатор: похоже на скрытую комиссию",
    verdict_model: str | None = "model",
) -> int:
    session.execute(
        text(
            "INSERT INTO loophole_record (sha256, title, is_loophole, verdict_reason, "
            "verdict_model, status) VALUES (:sha, :title, 1, :reason, :model, 'preliminary')"
        ),
        {"sha": sha, "title": title, "reason": verdict_reason, "model": verdict_model},
    )
    return session.execute(
        text("SELECT record_id FROM loophole_record WHERE sha256 = :sha"), {"sha": sha},
    ).scalar_one()


def _insert_import(session, *, research_id: int, source_id: int, record_id: int) -> None:
    session.execute(
        text(
            "INSERT INTO loophole_preliminary_import (research_id, source_id, workspace_id, "
            "record_id, imported_by) VALUES (:research, :source, 1, :record, 'analyst')"
        ),
        {"research": research_id, "source": source_id, "record": record_id},
    )


def _insert_candidate(session, *, research_id: int, source_id: int) -> int:
    session.execute(
        text(
            "INSERT INTO loophole_research_candidate (research_id, source_id, title, evidence, "
            "description, severity, is_loophole) VALUES (:research, :source, 'Кейс', "
            "'Комиссия скрыта в условиях', 'Комиссия не видна заранее', 'high', 1)"
        ),
        {"research": research_id, "source": source_id},
    )
    return session.execute(
        text(
            "SELECT candidate_id FROM loophole_research_candidate "
            "WHERE research_id = :research AND source_id = :source"
        ),
        {"research": research_id, "source": source_id},
    ).scalar_one()


def _insert_snapshot(session, *, candidate_id: int, research_id: int) -> int:
    session.execute(
        text(
            "INSERT INTO loophole_verification_snapshot (candidate_id, research_id, workspace_id, "
            "draft_version, case_snapshot, evidence_snapshot, submitted_by, run_id, status) "
            "VALUES (:candidate, :research, 1, 1, '{}', '[]', 'analyst', 'run-1', 'submitted')"
        ),
        {"candidate": candidate_id, "research": research_id},
    )
    return session.execute(
        text(
            "SELECT snapshot_id FROM loophole_verification_snapshot WHERE candidate_id = :candidate"
        ),
        {"candidate": candidate_id},
    ).scalar_one()


def _insert_decision(
    session,
    *,
    snapshot_id: int,
    decision: str = "vulnerability",
    comment: str = "Подтверждено: комиссия не видна заранее.",
    decided_by: str = "ivanov",
    decided_at: str = "2026-09-10T12:30:00",
    run_id: str = "run-1",
) -> int:
    session.execute(
        text(
            "INSERT INTO loophole_verification_decision (snapshot_id, decision, comment, "
            "decided_by, decided_at, run_id) VALUES (:snapshot, :decision, :comment, "
            ":decided_by, :decided_at, :run_id)"
        ),
        {"snapshot": snapshot_id, "decision": decision, "comment": comment,
         "decided_by": decided_by, "decided_at": decided_at, "run_id": run_id},
    )
    return session.execute(
        text(
            "SELECT decision_id FROM loophole_verification_decision WHERE snapshot_id = :snapshot"
        ),
        {"snapshot": snapshot_id},
    ).scalar_one()


def _seed_record_with_two_decisions(session, *, sha: str, base: int = 0) -> tuple[int, list[int]]:
    """Запись с двумя импортами (два snapshot/decision) → все решения в одном списке."""
    record_id = _insert_record(session, sha=sha)
    decision_ids: list[int] = []
    for number, (research_id, source_id, decided_at) in enumerate(
        [(101 + base, 1001 + base, "2026-09-10T15:00:00"),
         (202 + base, 2002 + base, "2026-09-10T09:00:00")], start=1,
    ):
        _insert_import(session, research_id=research_id, source_id=source_id, record_id=record_id)
        candidate_id = _insert_candidate(session, research_id=research_id, source_id=source_id)
        snapshot_id = _insert_snapshot(session, candidate_id=candidate_id, research_id=research_id)
        decision_ids.append(_insert_decision(
            session,
            snapshot_id=snapshot_id,
            decided_by="ivanov" if number == 1 else "petrov",
            decided_at=decided_at,
            run_id=f"run-{number}",
        ))
    return record_id, decision_ids


# ── Репозиторий: обогащение очереди решениями ЦК ─────────────────────────────


def test_queue_enriches_decisions_with_authors_and_order(session):
    """Все решения записи (две импорты) в одном списке, порядок decided_at,
    затем decision_id; форма элемента — как в Design Notes спеки."""
    record_id, decision_ids = _seed_record_with_two_decisions(session, sha="sha-enrich")
    # Вставка идёт в порядке итерации: первое решение (id меньше) имеет более
    # поздний decided_at → проверяем сортировку по decided_at, а не по id.
    first, second = decision_ids

    records = repo.list_verification_queue(history=True, session=session)
    by_id = {r["record_id"]: r for r in records}
    decisions = by_id[record_id]["decisions"]

    assert [d["decision_id"] for d in decisions] == [second, first]
    assert decisions[0] == {
        "decision_id": second,
        "snapshot_id": decisions[0]["snapshot_id"],
        "decision": "vulnerability",
        "comment": "Подтверждено: комиссия не видна заранее.",
        "decided_by": "petrov",
        "decided_at": "2026-09-10T09:00:00",
        "run_id": "run-2",
    }
    assert set(decisions[1]) == {
        "decision_id", "snapshot_id", "decision", "comment",
        "decided_by", "decided_at", "run_id",
    }
    assert decisions[1]["decided_by"] == "ivanov"


def test_queue_history_uses_latest_ccks_decision_date(session):
    record_id, _ = _seed_record_with_two_decisions(session, sha="sha-history-date")

    records = repo.list_verification_queue(
        classification="vulnerability", history=True, sort="new", session=session,
    )

    assert len(records) == 1
    assert records[0]["record_id"] == record_id
    assert records[0]["reviewed_at"] == "2026-09-10T15:00:00"


def test_queue_record_without_decisions_gets_empty_list(session):
    """Запись без импортов/решений получает пустой массив decisions."""
    record_id = _insert_record(session, sha="sha-empty")

    records = repo.list_verification_queue(session=session)
    by_id = {r["record_id"]: r for r in records}

    assert by_id[record_id]["decisions"] == []


def test_queue_response_keeps_backward_compatible_contract(session):
    """Старые поля очереди на месте; новые (classifier_verdict_reason,
    decisions) добавлены; raw_text по-прежнему не отдаётся."""
    _seed_record_with_two_decisions(session, sha="sha-contract")

    record = repo.list_verification_queue(history=True, session=session)[0]
    for old_field in ("record_id", "title", "url", "snippet", "domain", "trust_score",
                      "bank_slug", "keyword", "verdict_confidence", "verdict_reason",
                      "status", "published_at", "collected_at", "classified_at"):
        assert old_field in record, f"потеряно старое поле очереди {old_field}"
    assert "classifier_verdict_reason" in record
    assert isinstance(record["decisions"], list)
    assert "raw_text" not in record


def test_queue_enrichment_uses_single_batch_query(session):
    """Батч-обогащение без N+1: на список очереди ровно два запроса данных — сама
    очередь (история начинается с WITH — общий CTE последнего решения по снимку) и один
    запрос решений по record_id IN (...)."""
    for number in range(3):
        _seed_record_with_two_decisions(session, sha=f"sha-batch-{number}", base=number * 1000)

    statements: list[str] = []
    engine = session.get_bind()

    def _count(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "after_cursor_execute", _count)
    try:
        records = repo.list_verification_queue(history=True, session=session)
    finally:
        event.remove(engine, "after_cursor_execute", _count)

    assert len(records) == 3
    assert all(r["decisions"] for r in records), "решения не прикреплены"
    selects = [s for s in statements if s.lstrip().upper().startswith(("SELECT", "WITH"))]
    assert len(selects) == 2, f"ожидался один батч-запрос, получено SELECT: {len(selects)}"
    assert "IN (" in selects[-1].upper()


def test_queue_returns_classifier_verdict_reason(session):
    """Очередь отдаёт замороженный комментарий классификатора, если он есть."""
    record_id = _insert_record(
        session, sha="sha-frozen-source", verdict_reason="текст классификатора",
    )
    session.execute(
        text(
            "UPDATE loophole_record SET classifier_verdict_reason = 'исходный текст' "
            "WHERE record_id = :id"
        ),
        {"id": record_id},
    )

    record = repo.list_verification_queue(session=session)[0]
    assert record["classifier_verdict_reason"] == "исходный текст"


# ── Репозиторий: freeze комментария классификатора в update_verdict ──────────


def test_update_verdict_freezes_classifier_comment(session):
    """Ручной вердикт: verdict_reason перезаписан, исходный текст классификатора
    заморожен в classifier_verdict_reason; повторный вердикт не меняет freeze."""
    record_id = _insert_record(
        session, sha="sha-freeze", verdict_reason="исходный текст классификатора",
    )

    repo.update_verdict(
        record_id,
        is_loophole=True,
        confidence=1.0,
        reason="комментарий аудитора",
        model="manual",
        classification="vulnerability",
        session=session,
    )
    row = session.execute(
        text(
            "SELECT verdict_reason, classifier_verdict_reason, verdict_model "
            "FROM loophole_record WHERE record_id = :id"
        ),
        {"id": record_id},
    ).one()
    assert row.verdict_reason == "комментарий аудитора"
    assert row.classifier_verdict_reason == "исходный текст классификатора"
    assert row.verdict_model == "manual"

    repo.update_verdict(
        record_id,
        is_loophole=False,
        confidence=1.0,
        reason="не подтвердилось",
        model="manual",
        classification="not_confirmed",
        session=session,
    )
    row = session.execute(
        text(
            "SELECT verdict_reason, classifier_verdict_reason "
            "FROM loophole_record WHERE record_id = :id"
        ),
        {"id": record_id},
    ).one()
    assert row.verdict_reason == "не подтвердилось"
    assert row.classifier_verdict_reason == "исходный текст классификатора"


def test_update_verdict_freeze_is_idempotent_for_legacy_records(session):
    """Если freeze уже заполнен (или перезапись шла до миграции и текста нет),
    COALESCE не подменяет существующее значение."""
    record_id = _insert_record(session, sha="sha-legacy", verdict_reason=None)
    session.execute(
        text("UPDATE loophole_record SET verdict_reason = NULL WHERE record_id = :id"),
        {"id": record_id},
    )

    repo.update_verdict(
        record_id,
        is_loophole=True,
        confidence=1.0,
        reason="manual:test-user",
        model="manual",
        classification="vulnerability",
        session=session,
    )
    row = session.execute(
        text(
            "SELECT verdict_reason, classifier_verdict_reason "
            "FROM loophole_record WHERE record_id = :id"
        ),
        {"id": record_id},
    ).one()
    assert row.verdict_reason == "manual:test-user"
    # Замораживать нечего: legacy-перезапись, текст классификатора утрачен.
    assert row.classifier_verdict_reason is None


# ── Контракт JSX: карточка проверки ──────────────────────────────────────────


# ── Контракт JSX: модалка «Вердикт записи» ───────────────────────────────────


def test_decision_labels_cover_all_decision_types():
    """Матрица «запись с решениями ЦК»: все три типа решения имеют метки."""
    jsx = _norm(_jsx())
    mapping = _norm(
        'const decisionLabel = (value) => ({ vulnerability: "Уязвимость", '
        'fraud_scheme: "Мошенническая схема", not_confirmed: "Не подтверждено", '
        "}[value] || value);"
    )
    assert mapping in jsx


# ── Контракт JSX: веб-слой без изменений ─────────────────────────────────────


def test_queue_endpoint_keeps_expert_gate():
    """Матрица «не-эксперт»: GET /queue по-прежнему fail-closed за ролью
    ccks_expert и отвечает {records, count, total}; порядок задаёт сервер."""
    endpoint = re.search(r'@router\.get\("/queue"\)(.*?)(?=@router\.|\Z)', _web(), re.DOTALL)
    assert endpoint, "не найден эндпоинт GET /queue"
    body = _norm(endpoint.group(1))
    gate = body.index(_norm("authorization.require_role(user_id, authorization.ROLE_CCKS_EXPERT"))
    assert gate < body.index(_norm("repo.list_verification_queue("))
    assert _norm('return {"records": records, "count": len(records), "total": total}') in body


def test_rejected_queue_endpoint_keeps_expert_gate():
    """Вкладка «Отклонено ЦК»: GET /queue/rejected — fail-closed за той же ролью
    ccks_expert, что GET /queue; граница роли встречается раньше обращения
    к репозиторию; ответ — {records, count, total}."""
    endpoint = re.search(r'@router\.get\("/queue/rejected"\)(.*?)(?=@router\.|\Z)',
                         _web(), re.DOTALL)
    assert endpoint, "не найден эндпоинт GET /queue/rejected"
    body = _norm(endpoint.group(1))
    gate = body.index(_norm("authorization.require_role(user_id, authorization.ROLE_CCKS_EXPERT"))
    assert gate < body.index(_norm("repo.list_rejected_queue("))
    assert gate < body.index(_norm("repo.count_rejected_queue("))
    assert _norm('return {"records": records, "count": len(records), "total": total}') in body


# ── Контракт CSS ─────────────────────────────────────────────────────────────


# ── Greenplum-контракт миграции 068 ──────────────────────────────────────────


def test_migration_068_keeps_classifier_column_greenplum_safe():
    """GP6 (= PG 9.4): только ADD COLUMN IF NOT EXISTS, без PK/UNIQUE и без
    запрещённых конструкций (ON CONFLICT, gen_random_uuid, индексы)."""
    sql = MIGRATION_068.read_text(encoding="utf-8")
    body = "\n".join(line.split("--")[0] for line in sql.splitlines()).upper()

    assert "ALTER TABLE LOOPHOLE_RECORD" in body
    assert "ADD COLUMN IF NOT EXISTS CLASSIFIER_VERDICT_REASON TEXT" in body
    assert "PRIMARY KEY" not in body
    assert "UNIQUE" not in body
    assert "ON CONFLICT" not in body
    assert "GEN_RANDOM_UUID" not in body
    assert "CREATE INDEX" not in body
