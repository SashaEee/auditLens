"""Актуальный вердикт записи в очередях, каталоге и журнале корректировки.

Спека: docs/loophole/openspec/changes/fix-verification-queue-consistency.
Тесты работают только с in-memory SQLite и TestClient, без сети и реальной БД.
"""
from __future__ import annotations

from sqlalchemy import event, text

from bank_audit.loophole import repository as repo
from tests.loophole import test_record_verdict_authorization as access
from tests.loophole.test_queue_filters_search import _expert, _ids, _record

session = access.session
client = access.client
API = "/api/loophole"


def _snapshot(
    session,
    sha: str,
    *,
    source: int,
    research_id: int,
    decision: str,
    decided_at: str,
    decided_by: str = "expert",
    record_id: int | None = None,
) -> int:
    """Добавляет решение по снимку к новой или уже существующей записи."""
    if record_id is None:
        record_id = _record(session, sha, verdict_model="research_preliminary")
    session.execute(text(
        "INSERT INTO loophole_preliminary_import (research_id, source_id, workspace_id, "
        "record_id, imported_by) VALUES (:research, :source, 1, :record, 'analyst')"
    ), {"research": research_id, "source": source, "record": record_id})
    session.execute(text(
        "INSERT INTO loophole_research_candidate (research_id, source_id, title, evidence, "
        "description, severity, is_loophole) VALUES (:research, :source, 'Кейс', 'доказательство', "
        "'описание', 'high', 1)"
    ), {"research": research_id, "source": source})
    candidate_id = session.execute(text(
        "SELECT candidate_id FROM loophole_research_candidate "
        "WHERE research_id = :research AND source_id = :source"
    ), {"research": research_id, "source": source}).scalar_one()
    session.execute(text(
        "INSERT INTO loophole_verification_snapshot (candidate_id, research_id, workspace_id, "
        "draft_version, case_snapshot, evidence_snapshot, submitted_by, run_id, status) "
        "VALUES (:candidate, :research, 1, 1, '{}', '[]', 'analyst', :run, 'decided')"
    ), {"candidate": candidate_id, "research": research_id, "run": f"run-{source}"})
    session.execute(text(
        "INSERT INTO loophole_verification_decision (snapshot_id, decision, comment, decided_by, "
        "decided_at, run_id) VALUES ((SELECT snapshot_id FROM loophole_verification_snapshot "
        "WHERE candidate_id = :candidate), :decision, 'решение эксперта', :by, :at, :run)"
    ), {
        "candidate": candidate_id,
        "decision": decision,
        "by": decided_by,
        "at": decided_at,
        "run": f"run-{source}",
    })
    return record_id


def test_positive_snapshot_uses_decision_type_not_preliminary_classification(session):
    """Предварительная vulnerability + fraud_scheme по снимку → только история схем."""
    record_id = _snapshot(
        session, "sha-positive", source=1, research_id=1,
        decision="fraud_scheme", decided_at="2026-09-11T10:00:00",
    )

    assert repo.list_verification_queue(session=session) == []
    assert repo.list_verification_queue(
        classification="vulnerability", history=True, session=session,
    ) == []
    history = repo.list_verification_queue(
        classification="fraud_scheme", history=True, session=session,
    )
    assert _ids(history) == [record_id]
    assert history[0]["classification"] == "fraud_scheme"
    assert history[0]["reviewed_at"] == "2026-09-11T10:00:00"
    assert repo.count_verification_queue(
        classification="fraud_scheme", history=True, session=session,
    ) == 1


def test_not_confirmed_snapshot_is_excluded_from_all_queue_views(session):
    """not_confirmed по снимку не является ожидающей, положительной историей или ручным reject."""
    _snapshot(
        session, "sha-negative", source=1, research_id=1,
        decision="not_confirmed", decided_at="2026-09-11T10:00:00",
    )

    assert repo.list_verification_queue(session=session) == []
    for kind in ("vulnerability", "fraud_scheme"):
        assert repo.list_verification_queue(classification=kind, history=True, session=session) == []
        assert repo.count_verification_queue(classification=kind, history=True, session=session) == 0
    assert repo.list_rejected_queue(session=session) == []
    assert repo.count_rejected_queue(session=session) == 0


def test_latest_snapshot_decision_wins_by_decided_at(session):
    """Более поздний decided_at определяет актуальные тип и reviewed_at."""
    record_id = _snapshot(
        session, "sha-latest-date", source=1, research_id=1,
        decision="vulnerability", decided_at="2026-09-11T10:00:00",
    )
    _snapshot(
        session, "sha-latest-date", source=2, research_id=2, record_id=record_id,
        decision="fraud_scheme", decided_at="2026-09-12T10:00:00",
    )

    assert repo.list_verification_queue(classification="vulnerability", history=True, session=session) == []
    history = repo.list_verification_queue(classification="fraud_scheme", history=True, session=session)
    assert _ids(history) == [record_id]
    assert history[0]["reviewed_at"] == "2026-09-12T10:00:00"


def test_latest_snapshot_decision_breaks_timestamp_ties_by_decision_id(session):
    """При одинаковом decided_at побеждает больший decision_id, а не порядок вставки таблиц."""
    record_id = _snapshot(
        session, "sha-latest-id", source=1, research_id=1,
        decision="vulnerability", decided_at="2026-09-12T10:00:00",
    )
    _snapshot(
        session, "sha-latest-id", source=2, research_id=2, record_id=record_id,
        decision="fraud_scheme", decided_at="2026-09-12T10:00:00",
    )

    assert repo.list_verification_queue(classification="vulnerability", history=True, session=session) == []
    history = repo.list_verification_queue(classification="fraud_scheme", history=True, session=session)
    assert _ids(history) == [record_id]
    assert history[0]["classification"] == "fraud_scheme"


def test_snapshot_decision_clears_awaiting_in_catalog_detail_and_summary(session):
    """Решение по снимку одновременно убирает awaiting из очереди, каталога и сводки."""
    record_id = _snapshot(
        session, "sha-catalog", source=1, research_id=1,
        decision="fraud_scheme", decided_at="2026-09-11T10:00:00",
    )

    catalog = repo.list_catalog_cases(session=session)
    assert _ids(catalog) == [record_id]
    assert catalog[0]["awaiting"] is False
    assert catalog[0]["reviewed"] is True
    detail = repo.get_record_detail(record_id, session=session)
    assert detail["awaiting"] is False
    assert detail["reviewed"] is True
    totals = repo.catalog_summary(session=session)["totals"]
    assert totals["awaiting"] == 0
    assert totals["awaiting_vulnerability"] == 0
    assert totals["awaiting_fraud_scheme"] == 0
    assert repo.count_verification_queue(session=session) == 0


def test_history_pages_and_total_use_effective_verdict_scope(session):
    """limit/offset режут историю фактического типа после исключения not_confirmed."""
    expected = []
    for index in range(3):
        expected.append(_snapshot(
            session, f"sha-page-{index}", source=index + 1, research_id=index + 1,
            decision="fraud_scheme", decided_at=f"2026-09-{11 + index:02d}T10:00:00",
        ))
    _snapshot(
        session, "sha-page-negative", source=4, research_id=4,
        decision="not_confirmed", decided_at="2026-09-14T10:00:00",
    )

    first = repo.list_verification_queue(
        classification="fraud_scheme", history=True, limit=2, offset=0, session=session,
    )
    second = repo.list_verification_queue(
        classification="fraud_scheme", history=True, limit=2, offset=2, session=session,
    )
    assert len(first) == 2
    assert _ids(second) == [expected[-1]]
    assert set(_ids(first + second)) == set(expected)
    assert repo.count_verification_queue(
        classification="fraud_scheme", history=True, session=session,
    ) == 3


def test_history_correction_journals_previous_snapshot_verdict(client, session):
    """Ручная корректировка после fraud_scheme по снимку хранит previous=fraud_scheme."""
    _expert(session)
    record_id = _snapshot(
        session, "sha-correction", source=1, research_id=1,
        decision="fraud_scheme", decided_at="2026-09-11T10:00:00",
    )
    session.commit()

    response = client.post(f"{API}/records/verdict", headers=access._HEADERS, json={
        "record_ids": [record_id],
        "classification": "vulnerability",
        "comment": "Ручная корректировка после снимка",
        "source": "history",
    })

    assert response.status_code == 200
    card = client.get(f"{API}/records/{record_id}/content", headers=access._HEADERS).json()
    assert card["expert_decisions"][-1]["previous"] == "fraud_scheme"
    assert card["expert_decisions"][-1]["decision"] == "vulnerability"
    assert card["expert_decisions"][-1]["source"] == "history"


# ── Единый набор актуальных решений истории ───────────────────────────────────
# Спека fix-verification-queue-review, требование «Единый набор актуальных решений
# истории»: страница истории и её total считают последнее решение по снимку через один
# общий набор строк (CTE latest_snapshot_decision с ROW_NUMBER), а не повторными
# скалярными подзапросами — при прежнем результате: ручной приоритет, пара
# decided_at, decision_id, класс записи, reviewed_at, порядок и total.

def _mixed_history(session) -> dict[str, int]:
    """История с ручным приоритетом, равными decided_at и not_confirmed по снимку."""
    manual = _record(session, "sha-hv-manual", verdict_model="manual", classification="fraud_scheme")
    session.execute(text(
        "UPDATE loophole_record SET classified_at = '2026-09-05T10:00:00' WHERE record_id = :id"
    ), {"id": manual})
    # Более позднее решение по снимку «уязвимость» не перекрывает ручной вердикт «схема».
    _snapshot(session, "sha-hv-manual", source=11, research_id=11, record_id=manual,
              decision="vulnerability", decided_at="2026-09-20T10:00:00")
    # Равные decided_at: побеждает больший decision_id — вставленное вторым «схема».
    tie = _snapshot(session, "sha-hv-tie", source=12, research_id=12,
                    decision="vulnerability", decided_at="2026-09-10T10:00:00")
    _snapshot(session, "sha-hv-tie", source=13, research_id=13, record_id=tie,
              decision="fraud_scheme", decided_at="2026-09-10T10:00:00")
    older = _snapshot(session, "sha-hv-older", source=14, research_id=14,
                      decision="vulnerability", decided_at="2026-09-01T10:00:00")
    _snapshot(session, "sha-hv-negative", source=15, research_id=15,
              decision="not_confirmed", decided_at="2026-09-25T10:00:00")
    return {"manual": manual, "tie": tie, "older": older}


def _sql_of(session, run) -> list[str]:
    """SQL-выражения (без параметров, с нормализованными пробелами), выполненные в run()."""
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(" ".join(statement.split()))

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        run()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    return statements


def test_history_page_and_total_follow_manual_priority_ties_class_and_sort(session):
    """Сценарий «План и результаты истории»: страница истории и total выводят актуальный
    вердикт одним правилом — ручной вердикт приоритетен над более поздним снимком, при
    равных decided_at побеждает больший decision_id; класс записи, reviewed_at, порядок
    new/old и total под фильтром класса согласованы между собой и со срезом страниц."""
    ids = _mixed_history(session)

    newest = repo.list_verification_queue(history=True, sort="new", session=session)
    oldest = repo.list_verification_queue(history=True, sort="old", session=session)
    assert _ids(newest) == [ids["tie"], ids["manual"], ids["older"]]
    assert _ids(oldest) == [ids["older"], ids["manual"], ids["tie"]]
    by_id = {row["record_id"]: row for row in newest}
    assert by_id[ids["manual"]]["classification"] == "fraud_scheme"       # ручной приоритет
    assert by_id[ids["manual"]]["reviewed_at"] == "2026-09-05T10:00:00"   # classified_at
    assert by_id[ids["tie"]]["classification"] == "fraud_scheme"          # больший decision_id
    assert by_id[ids["tie"]]["reviewed_at"] == "2026-09-10T10:00:00"
    assert by_id[ids["older"]]["classification"] == "vulnerability"
    assert repo.count_verification_queue(history=True, session=session) == 3
    for kind, expected in (("fraud_scheme", [ids["tie"], ids["manual"]]),
                           ("vulnerability", [ids["older"]])):
        history = repo.list_verification_queue(
            classification=kind, history=True, sort="new", session=session)
        assert _ids(history) == expected
        assert all(row["classification"] == kind for row in history)
        assert repo.count_verification_queue(
            classification=kind, history=True, session=session) == len(expected)
    # Страница и total согласованы под limit/offset: страницы режут тот же порядок.
    pages = [repo.list_verification_queue(history=True, sort="new", limit=2, offset=offset,
                                          session=session) for offset in (0, 2)]
    assert [_ids(page) for page in pages] == [[ids["tie"], ids["manual"]], [ids["older"]]]
    assert sum(len(page) for page in pages) == repo.count_verification_queue(
        history=True, session=session)


def test_history_api_page_and_total_agree_on_effective_verdict(client, session):
    """Страница истории и total одного ответа API следуют одному правилу: классы и
    reviewed_at записей согласованы с total под фильтром класса."""
    _expert(session)
    ids = _mixed_history(session)
    session.commit()

    data = client.get(f"{API}/queue", headers=access._HEADERS, params={
        "history": "true", "sort": "new", "classification": "fraud_scheme"}).json()
    assert [row["record_id"] for row in data["records"]] == [ids["tie"], ids["manual"]]
    assert [row["classification"] for row in data["records"]] == ["fraud_scheme"] * 2
    assert [row["reviewed_at"] for row in data["records"]] == [
        "2026-09-10T10:00:00", "2026-09-05T10:00:00"]
    assert data["count"] == data["total"] == 2
    whole = client.get(f"{API}/queue", headers=access._HEADERS,
                       params={"history": "true", "sort": "old"}).json()
    assert [row["record_id"] for row in whole["records"]] == [
        ids["older"], ids["manual"], ids["tie"]]
    assert whole["total"] == 3


def test_history_statements_read_latest_decision_through_one_shared_set(session):
    """По выполняемому SQL: страница истории и её total читают последнее решение по
    снимку из одного общего набора строк — CTE latest_snapshot_decision с ROW_NUMBER;
    в каждом таком запросе цепочка журнала решений встречается один раз, без повторных
    скалярных подзапросов «… LIMIT 1»."""
    _mixed_history(session)
    page = _sql_of(session, lambda: repo.list_verification_queue(
        history=True, sort="new", session=session))
    total = _sql_of(session, lambda: repo.count_verification_queue(
        history=True, session=session))
    mains = [sql for sql in page if sql.startswith("WITH latest_snapshot_decision AS")]
    assert len(mains) == 1                                  # выдача — один запрос среза
    assert len(total) == 1 and total[0].startswith("WITH latest_snapshot_decision AS")
    for sql in [*mains, *total]:
        assert "ROW_NUMBER() OVER (PARTITION BY verification_import.record_id " in sql
        assert sql.count("JOIN loophole_verification_decision AS decision") == 1
        assert "LIMIT 1)" not in sql
