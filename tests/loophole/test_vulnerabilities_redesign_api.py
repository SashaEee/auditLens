"""Сервер новой вкладки «Уязвимости»: сводка, фильтр проверки, сортировка,
карточка записи, суть только для находок, находки исследования, Excel.

Реальные HTTP-запросы и SQLite, модель — подменённая: суть не должна вызывать
модель для «не подтверждено» и должна получать текст с замаскированными ПД.
"""
from __future__ import annotations

import io
import zipfile

import pytest
from sqlalchemy import text

from bank_audit.loophole import repository as repo
from bank_audit.loophole import summary as summary_mod
from bank_audit.loophole.models import LoopholeRecord
from tests.loophole import test_record_verdict_authorization as access
from tests.loophole.test_preliminary_research_source_import import _create_import_schema

session = access.session
client = access.client
API = "/api/loophole"


def _record(session, title, *, kind, bank="sberbank", conf=0.5, manual=False, raw=""):
    record_id = repo.insert_record(LoopholeRecord(
        sha256=f"sha-{title}", title=title, snippet=f"Фрагмент: {title}", bank_slug=bank,
        is_loophole=kind != "not_confirmed", classification=kind, status="preliminary",
        verdict_confidence=conf, verdict_reason=f"Комментарий классификатора: {title}",
        verdict_model="manual" if manual else "gpt", raw_text=raw or None,
        content_status="full" if raw else "legacy",
    ), session=session)
    return record_id


def _base(session):
    access._access(session)
    _create_import_schema(session)
    ids = {
        "vuln_wait": _record(session, "Кэшбэк за переводы", kind="vulnerability", conf=0.91),
        "vuln_done": _record(session, "Льготный период", kind="vulnerability", conf=0.6,
                             manual=True, bank="vtb"),
        "fraud_wait": _record(session, "Подмена QR-кода", kind="fraud_scheme", conf=0.86),
        "none_1": _record(session, "Списание за неактивность", kind="not_confirmed", conf=0.3),
        "none_2": _record(session, "Страховка", kind="not_confirmed", conf=0.4, bank="vtb"),
    }
    session.commit()
    return ids


def test_summary_counts_whole_base_and_facets_of_current_slice(client, session):
    _base(session)
    response = client.get(f"{API}/catalog/summary", headers=access._HEADERS,
                          params={"classification": "confirmed"})
    assert response.status_code == 200
    data = response.json()
    totals = data["totals"]
    assert totals["total"] == 5
    assert totals["vulnerability"] == 2 and totals["fraud_scheme"] == 1
    assert totals["not_confirmed"] == 2
    # «Ждут проверки» — правило очереди: находка модели без ручного вердикта.
    assert totals["awaiting"] == 2
    assert totals["awaiting_vulnerability"] == 1 and totals["awaiting_fraud_scheme"] == 1
    facets = data["facets"]
    assert facets["types"] == {"vulnerability": 2, "fraud_scheme": 1, "not_confirmed": 2,
                               "confirmed": 3, "all": 5}
    assert facets["awaiting"] == 2
    assert {b["slug"]: b["count"] for b in facets["banks"]} == {"sberbank": 2, "vtb": 1}

    only_vtb = client.get(f"{API}/catalog/summary", headers=access._HEADERS,
                          params={"classification": "confirmed", "bank_slugs": "vtb"}).json()
    assert only_vtb["facets"]["types"]["not_confirmed"] == 1
    assert only_vtb["totals"]["total"] == 5            # карточки — по всей базе


def test_summary_totals_count_rejected_manual_verdicts_only(client, session):
    """totals.rejected — цифра вкладки «Отклонено ЦК»: только ручные «не подтверждено»."""
    _base(session)                                   # none_1/none_2 — модельные, не считаются
    before = client.get(f"{API}/catalog/summary", headers=access._HEADERS,
                        params={"classification": "confirmed"}).json()["totals"]
    assert before["rejected"] == 0
    _record(session, "Отклонена экспертом", kind="not_confirmed", manual=True)
    session.commit()
    after = client.get(f"{API}/catalog/summary", headers=access._HEADERS,
                       params={"classification": "confirmed"}).json()["totals"]
    assert after["rejected"] == 1
    assert after["not_confirmed"] == 3               # общий счётчик типа не изменился


def test_verification_filter_follows_queue_rule_and_sort_by_confidence(client, session):
    ids = _base(session)
    awaiting = client.get(f"{API}/catalog", headers=access._HEADERS, params={
        "classification": "confirmed", "verification_status": "awaiting", "sort": "conf",
    }).json()["records"]
    assert [r["record_id"] for r in awaiting] == [ids["vuln_wait"], ids["fraud_wait"]]
    assert all(r["awaiting"] and not r["reviewed"] for r in awaiting)
    reviewed = client.get(f"{API}/catalog", headers=access._HEADERS, params={
        "classification": "confirmed", "verification_status": "reviewed",
    }).json()["records"]
    assert [r["record_id"] for r in reviewed] == [ids["vuln_done"]]
    assert reviewed[0]["reviewed"] is True
    bad = client.get(f"{API}/catalog", headers=access._HEADERS, params={"sort": "random"})
    assert bad.status_code == 422


def test_record_card_has_history_fields(client, session):
    ids = _base(session)
    data = client.get(f"{API}/records/{ids['vuln_done']}/content",
                      headers=access._HEADERS).json()
    for key in ("title", "classification", "verdict_model", "classifier_verdict_reason",
                "summary", "awaiting", "reviewed", "provenance", "decisions", "raw_text"):
        assert key in data
    assert data["reviewed"] is True and data["awaiting"] is False
    assert data["decisions"] == [] and data["provenance"] is None


class _FakeLLM:
    def __init__(self, answer="Переводы между своими картами проходят как покупки."):
        self.calls = []
        self.answer = answer

    async def ainvoke(self, messages):
        self.calls.append(messages)

        class _Response:
            content = self.answer
        return _Response()


def test_summary_only_for_findings_and_cached(client, session, monkeypatch):
    ids = _base(session)
    fake = _FakeLLM()
    monkeypatch.setattr(summary_mod, "_default_llm", lambda: fake)
    none = client.post(f"{API}/records/{ids['none_1']}/summary", headers=access._HEADERS)
    assert none.json() == {"summary": None, "headline": None, "doubt": None, "bank": None,
                           "generated": False, "reason": "not_finding"}
    assert fake.calls == []                      # «не подтверждено» — без вызова модели

    first = client.post(f"{API}/records/{ids['vuln_wait']}/summary", headers=access._HEADERS)
    assert first.json()["generated"] is True
    assert first.json()["summary"].startswith("Переводы между своими картами")
    second = client.post(f"{API}/records/{ids['vuln_wait']}/summary", headers=access._HEADERS)
    assert second.json()["generated"] is False
    assert len(fake.calls) == 1                  # суть составляется один раз
    card = client.get(f"{API}/records/{ids['vuln_wait']}/content", headers=access._HEADERS)
    assert card.json()["summary"] == first.json()["summary"]


def test_summary_masks_personal_data(client, session, monkeypatch):
    access._access(session)
    _create_import_schema(session)
    record_id = _record(session, "Звонки службы безопасности", kind="fraud_scheme",
                        raw="Звонили с номера +7 916 123-45-67, представились банком.")
    session.commit()
    fake = _FakeLLM()
    monkeypatch.setattr(summary_mod, "_default_llm", lambda: fake)
    client.post(f"{API}/records/{record_id}/summary", headers=access._HEADERS)
    sent = str(fake.calls[0])
    assert "916 123-45-67" not in sent


def test_catalog_xlsx_exports_visible_records_in_auditlens_style(client, session):
    ids = _base(session)
    response = client.post(f"{API}/export/catalog.xlsx", headers=access._HEADERS,
                           json={"classification": "confirmed"})
    assert response.status_code == 200
    assert "AuditLens_uyazvimosti_" in response.headers["content-disposition"]
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(response.content))
    assert book.sheetnames == ["Обзор", "Записи", "Сводки"]
    assert book.properties.creator == "AuditLens"
    cells = [str(c.value) for row in book["Записи"].iter_rows() for c in row if c.value]
    assert "Кэшбэк за переводы" in cells and "Подмена QR-кода" in cells
    assert "Страховка" not in cells              # «не подтверждено» вне фильтра
    assert any("Экспортировано из AuditLens" in c for c in cells)
    picked = client.post(f"{API}/export/catalog.xlsx", headers=access._HEADERS,
                         json={"record_ids": [ids["none_2"]]})
    names = [str(c.value) for row in load_workbook(io.BytesIO(picked.content))["Записи"]
             .iter_rows() for c in row if c.value]
    assert "Страховка" in names
    assert zipfile.is_zipfile(io.BytesIO(response.content))


def test_research_findings_follow_import_links(client, session):
    ids = _base(session)
    workspace_id = repo.create_workspace(access._USERNAME, "Кэшбэк", session=session)
    session.execute(text(
        "INSERT INTO loophole_preliminary_import "
        "(research_id, source_id, workspace_id, record_id, imported_by) "
        "VALUES (7, 11, :ws, :rid, :u)"
    ), {"ws": workspace_id, "rid": ids["vuln_wait"], "u": access._USERNAME})
    session.commit()
    findings = client.get(f"{API}/research/workspace/{workspace_id}/findings",
                          headers=access._HEADERS).json()["findings"]
    assert [f["record_id"] for f in findings] == [ids["vuln_wait"]]
    assert findings[0]["awaiting"] is True
    history = client.get(f"{API}/history/{workspace_id}", headers=access._HEADERS).json()
    assert [f["record_id"] for f in history["findings"]] == [ids["vuln_wait"]]
    foreign = repo.create_workspace("someone-else", "Чужое", session=session)
    session.commit()
    denied = client.get(f"{API}/research/workspace/{foreign}/findings", headers=access._HEADERS)
    assert denied.status_code in (403, 404)


def test_queue_shows_model_verdict_in_server_order_with_total(client, session):
    from bank_audit.loophole import authorization

    access._access(session, role=authorization.ROLE_CCKS_EXPERT)
    _create_import_schema(session)
    old = _record(session, "Старая схема", kind="fraud_scheme", conf=0.6)
    fresh = _record(session, "Свежая уязвимость", kind="vulnerability", conf=0.95)
    solved = _record(session, "Решённая", kind="vulnerability", conf=0.99, manual=True)
    solved_fraud = _record(session, "Проверенная схема", kind="fraud_scheme", conf=0.99,
                           manual=True)
    _record(session, "Отклонённая находка", kind="not_confirmed", conf=1.0, manual=True)
    _record(session, "Не подтверждено", kind="not_confirmed", conf=0.2)
    session.execute(text("UPDATE loophole_record SET collected_at = '2026-09-01T10:00:00' "
                         "WHERE record_id = :id"), {"id": old})
    session.execute(text("UPDATE loophole_record SET collected_at = '2026-09-20T10:00:00' "
                         "WHERE record_id = :id"), {"id": fresh})
    session.commit()

    by_age = client.get(f"{API}/queue", headers=access._HEADERS).json()
    assert [r["record_id"] for r in by_age["records"]] == [old, fresh]
    assert by_age["total"] == 2 and by_age["count"] == 2
    # Карточка очереди показывает, что предложила модель.
    assert by_age["records"][0]["classification"] == "fraud_scheme"
    assert by_age["records"][1]["verdict_model"] == "gpt"
    by_conf = client.get(f"{API}/queue", headers=access._HEADERS, params={"sort": "conf"}).json()
    assert [r["record_id"] for r in by_conf["records"]] == [fresh, old]

    vulnerabilities = client.get(f"{API}/queue", headers=access._HEADERS, params={
        "classification": "vulnerability", "history": "false",
    }).json()
    assert [r["record_id"] for r in vulnerabilities["records"]] == [fresh]
    assert vulnerabilities["total"] == 1
    schemes = client.get(f"{API}/queue", headers=access._HEADERS, params={
        "classification": "fraud_scheme", "history": "false",
    }).json()
    assert [r["record_id"] for r in schemes["records"]] == [old]
    assert schemes["total"] == 1

    vulnerability_history = client.get(f"{API}/queue", headers=access._HEADERS, params={
        "classification": "vulnerability", "history": "true", "sort": "new",
    }).json()
    assert [r["record_id"] for r in vulnerability_history["records"]] == [solved]
    scheme_history = client.get(f"{API}/queue", headers=access._HEADERS, params={
        "classification": "fraud_scheme", "history": "true", "sort": "new",
    }).json()
    assert [r["record_id"] for r in scheme_history["records"]] == [solved_fraud]
    all_history = client.get(f"{API}/queue", headers=access._HEADERS,
                             params={"history": "true", "sort": "new"}).json()
    assert {r["record_id"] for r in all_history["records"]} == {solved, solved_fraud}
    # Порядок по дате публикации (add-queue-filters-search): pub_new/pub_old —
    # COALESCE(published_at, collected_at); у записей теста published_at пуст, поэтому
    # порядок следует дате сбора (old — 01.09, fresh — 20.09); в истории тот же ключ.
    pub_new = client.get(f"{API}/queue", headers=access._HEADERS, params={"sort": "pub_new"}).json()
    assert [r["record_id"] for r in pub_new["records"]] == [fresh, old]
    pub_old = client.get(f"{API}/queue", headers=access._HEADERS, params={"sort": "pub_old"}).json()
    assert [r["record_id"] for r in pub_old["records"]] == [old, fresh]
    history_pub = client.get(f"{API}/queue", headers=access._HEADERS,
                             params={"history": "true", "sort": "pub_new"}).json()
    assert {r["record_id"] for r in history_pub["records"]} == {solved, solved_fraud}

    bad = client.get(f"{API}/queue", headers=access._HEADERS, params={"sort": "random"})
    assert bad.status_code == 422
    bad_kind = client.get(f"{API}/queue", headers=access._HEADERS,
                          params={"classification": "not_confirmed"})
    assert bad_kind.status_code == 422
    bad_history_sort = client.get(f"{API}/queue", headers=access._HEADERS,
                                  params={"history": "true", "sort": "conf"})
    assert bad_history_sort.status_code == 422


def test_rejected_queue_lists_only_manual_not_confirmed_verdicts(session):
    """Очередь «Отклонено ЦК»: в выборке только ручной вердикт «не подтверждено».

    Модельные not_confirmed, ручные vulnerability/fraud_scheme и ожидающие записи —
    вне выборки; порядок — по дате ручного вердикта; raw_text не отдаётся; legacy-строка
    без classification входит по is_loophole = FALSE; состав колонок — как у истории.
    """
    _create_import_schema(session)
    rejected_old = _record(session, "Отклонена давно", kind="not_confirmed", manual=True)
    rejected_new = _record(session, "Отклонена недавно", kind="not_confirmed", manual=True,
                           raw="Полный текст отклонённой записи")
    legacy = repo.insert_record(LoopholeRecord(
        sha256="sha-legacy-rejected", title="Устаревшая отклонённая",
        snippet="Фрагмент: устаревшая", bank_slug="sberbank", is_loophole=False,
        status="preliminary", verdict_confidence=1.0, verdict_reason="Ручной вердикт",
        verdict_model="manual",
    ), session=session)
    outside = {
        _record(session, "Модель не подтвердила", kind="not_confirmed", conf=0.2),
        _record(session, "Подтверждена экспертом", kind="vulnerability", manual=True),
        _record(session, "Схема подтверждена", kind="fraud_scheme", manual=True),
        _record(session, "Ждёт решения", kind="vulnerability", conf=0.9),
    }
    stamps = {rejected_old: "2026-09-01T10:00:00", legacy: "2026-09-10T10:00:00",
              rejected_new: "2026-09-20T10:00:00"}
    for record_id, stamp in stamps.items():
        session.execute(text("UPDATE loophole_record SET classified_at = :d "
                             "WHERE record_id = :id"), {"d": stamp, "id": record_id})
    session.commit()

    newest = repo.list_rejected_queue(session=session)
    assert [r["record_id"] for r in newest] == [rejected_new, legacy, rejected_old]
    oldest = repo.list_rejected_queue(session=session, sort="old")
    assert [r["record_id"] for r in oldest] == [rejected_old, legacy, rejected_new]
    assert repo.count_rejected_queue(session=session) == 3
    assert not ({r["record_id"] for r in newest} & outside)   # всё прочее — вне выборки
    assert all("raw_text" not in r for r in newest)
    for rec in newest:
        assert str(rec["reviewed_at"]) == stamps[rec["record_id"]]   # = дате вердикта
        assert rec["verdict_model"] == "manual" and not rec["is_loophole"]
        assert rec["decisions"] == [] and rec["copy_ids"] == [] and rec["bank_inferred"] is False
    # Legacy-строка входит по is_loophole = FALSE: колонка classification остаётся NULL
    # (тип выводит _RECORD_TYPE_SQL) — как у действующей истории очереди.
    assert newest[0]["classification"] == "not_confirmed"
    assert [r["classification"] for r in newest if r["record_id"] == legacy] == [None]
    [history_record] = repo.list_verification_queue(
        classification="vulnerability", history=True, session=session)
    assert set(newest[0]) == set(history_record)               # те же колонки, что у истории
    with pytest.raises(ValueError):
        repo.list_rejected_queue(session=session, sort="random")


def test_rejected_queue_endpoint_requires_expert_and_mirrors_repository(client, session):
    """GET /queue/rejected: 403 без роли эксперта и без записей; эксперту — та же
    выборка, что у репозитория; неизвестный порядок — 422."""
    from bank_audit.loophole import authorization

    access._access(session)                              # член модуля без роли эксперта
    _create_import_schema(session)
    _record(session, "Отклонена недавно", kind="not_confirmed", manual=True)
    _record(session, "Модель не подтвердила", kind="not_confirmed")
    session.commit()
    denied = client.get(f"{API}/queue/rejected", headers=access._HEADERS)
    assert denied.status_code == 403 and "records" not in denied.json()

    access._access(session, membership=None, role=authorization.ROLE_CCKS_EXPERT)
    granted = client.get(f"{API}/queue/rejected", headers=access._HEADERS)
    assert granted.status_code == 200
    data = granted.json()
    assert set(data) == {"records", "count", "total"}
    expected = repo.list_rejected_queue(session=session)
    assert [r["record_id"] for r in data["records"]] == [r["record_id"] for r in expected]
    assert data["count"] == data["total"] == 1
    assert data["records"][0]["verdict_model"] == "manual"
    assert all("raw_text" not in r for r in data["records"])
    # Новый порядок по дате публикации принимается отклонённой очередью.
    by_publication = client.get(f"{API}/queue/rejected", headers=access._HEADERS,
                                params={"sort": "pub_new"})
    assert by_publication.status_code == 200 and by_publication.json()["total"] == 1
    bad = client.get(f"{API}/queue/rejected", headers=access._HEADERS,
                     params={"sort": "random"})
    assert bad.status_code == 422


def test_rejected_record_moves_between_queue_and_rejected_queue(client, session):
    """Отклонённая запись уходит из ожидающих в «Отклонено ЦК»; корректировка из
    истории возвращает её в находки, счётчик уменьшается, журнал хранит оба решения."""
    from bank_audit.loophole import authorization

    access._access(session, role=authorization.ROLE_CCKS_EXPERT)
    _create_import_schema(session)
    record_id = _record(session, "Кэшбэк за переводы", kind="vulnerability", conf=0.9)
    session.commit()

    def queue(classification, history):
        return client.get(f"{API}/queue", headers=access._HEADERS, params={
            "classification": classification, "history": str(history).lower()}).json()

    def rejected():
        return client.get(f"{API}/queue/rejected", headers=access._HEADERS).json()

    def rejected_total():
        return client.get(f"{API}/catalog/summary", headers=access._HEADERS,
                           params={"classification": "confirmed"}).json()["totals"]["rejected"]

    assert [r["record_id"] for r in queue("vulnerability", False)["records"]] == [record_id]
    assert rejected()["total"] == 0 and rejected_total() == 0
    # Модельное «не подтверждено» по-прежнему не запрашивается через GET /queue.
    assert client.get(f"{API}/queue", headers=access._HEADERS,
                      params={"classification": "not_confirmed"}).status_code == 422

    dismissed = client.post(f"{API}/records/verdict", headers=access._HEADERS, json={
        "record_ids": [record_id], "classification": "not_confirmed",
        "comment": "Признаков лазейки нет", "source": "queue"})
    assert dismissed.status_code == 200
    [rejected_record] = rejected()["records"]
    assert rejected_record["record_id"] == record_id
    assert rejected_record["classification"] == "not_confirmed"
    assert rejected_record["reviewed_at"] == rejected_record["classified_at"]
    assert queue("vulnerability", False)["total"] == 0        # вне ожидающих
    assert queue("vulnerability", True)["total"] == 0         # вне истории «Очереди лазеек»
    assert queue("fraud_scheme", True)["total"] == 0          # и «Очереди схем»
    assert rejected_total() == 1

    restored = client.post(f"{API}/records/verdict", headers=access._HEADERS, json={
        "record_ids": [record_id], "classification": "vulnerability",
        "comment": "Механизм подтверждён", "source": "history"})
    assert restored.status_code == 200
    assert rejected()["total"] == 0 and rejected_total() == 0
    [history_record] = queue("vulnerability", True)["records"]
    assert history_record["record_id"] == record_id

    card = client.get(f"{API}/records/{record_id}/content", headers=access._HEADERS).json()
    first, second = card["expert_decisions"]
    assert (first["decision"], first["comment"], first["source"]) == (
        "not_confirmed", "Признаков лазейки нет", "queue")
    assert (second["decision"], second["comment"], second["source"]) == (
        "vulnerability", "Механизм подтверждён", "history")
    assert all(d["decided_by"] == access._USERNAME for d in card["expert_decisions"])


def test_new_findings_card_matches_the_seven_day_period_filter(client, session):
    from datetime import date, timedelta

    ids = _base(session)
    today = date.today()
    for key, days in (("vuln_wait", 2), ("fraud_wait", 10), ("none_1", 1)):
        session.execute(text("UPDATE loophole_record SET published_at = :d WHERE record_id = :id"),
                        {"d": (today - timedelta(days=days)).isoformat() + "T12:00:00", "id": ids[key]})
    session.commit()
    totals = client.get(f"{API}/catalog/summary", headers=access._HEADERS).json()["totals"]
    # «Не подтверждено» в новые находки не входит; прошлая неделя — отдельно.
    assert totals["new_7d"] == 1 and totals["new_prev_7d"] == 1
    listed = client.get(f"{API}/catalog", headers=access._HEADERS, params={
        "classification": "confirmed", "period_from": (today - timedelta(days=7)).isoformat(),
    }).json()
    assert listed["total"] == totals["new_7d"]


def test_expert_decision_is_journaled_with_previous_verdict(client, session):
    from bank_audit.loophole import authorization

    access._access(session, role=authorization.ROLE_CCKS_EXPERT)
    _create_import_schema(session)
    record_id = _record(session, "Кэшбэк за переводы", kind="vulnerability", conf=0.9)
    session.commit()
    response = client.post(f"{API}/records/verdict", headers=access._HEADERS, json={
        "record_ids": [record_id], "classification": "fraud_scheme",
        "comment": "Схема обмана", "source": "queue"})
    assert response.status_code == 200
    card = client.get(f"{API}/records/{record_id}/content", headers=access._HEADERS).json()
    [decision] = card["expert_decisions"]
    assert decision["decided_by"] == access._USERNAME
    assert (decision["previous"], decision["decision"]) == ("vulnerability", "fraud_scheme")
    assert decision["comment"] == "Схема обмана" and decision["source"] == "queue"

    correction = client.post(f"{API}/records/verdict", headers=access._HEADERS, json={
        "record_ids": [record_id], "classification": "not_confirmed",
        "comment": "После повторной проверки признаков нет", "source": "history",
    })
    assert correction.status_code == 200
    card = client.get(f"{API}/records/{record_id}/content", headers=access._HEADERS).json()
    first, second = card["expert_decisions"]
    assert first["comment"] == "Схема обмана" and first["source"] == "queue"
    assert second["decided_by"] == access._USERNAME and second["source"] == "history"
    assert (second["previous"], second["decision"]) == ("fraud_scheme", "not_confirmed")
    assert second["comment"] == "После повторной проверки признаков нет"
    for classification in ("vulnerability", "fraud_scheme"):
        history = client.get(f"{API}/queue", headers=access._HEADERS, params={
            "classification": classification, "history": "true",
        }).json()
        assert all(r["record_id"] != record_id for r in history["records"])

    restored = client.post(f"{API}/records/verdict", headers=access._HEADERS, json={
        "record_ids": [record_id], "classification": "vulnerability",
        "comment": "Механизм подтверждён дополнительными данными", "source": "history",
    })
    assert restored.status_code == 200
    card = client.get(f"{API}/records/{record_id}/content", headers=access._HEADERS).json()
    assert [d["comment"] for d in card["expert_decisions"]] == [
        "Схема обмана", "После повторной проверки признаков нет",
        "Механизм подтверждён дополнительными данными",
    ]
    assert [d["previous"] for d in card["expert_decisions"]] == [
        "vulnerability", "fraud_scheme", "not_confirmed",
    ]
    vulnerability_history = client.get(f"{API}/queue", headers=access._HEADERS, params={
        "classification": "vulnerability", "history": "true", "sort": "new",
    }).json()
    assert vulnerability_history["records"][0]["record_id"] == record_id

    bad = client.post(f"{API}/records/verdict", headers=access._HEADERS, json={
        "record_ids": [record_id], "classification": "not_confirmed", "source": "hack"})
    assert bad.status_code == 422


def test_summary_card_sets_headline_doubt_and_only_unknown_bank(client, session, monkeypatch):
    ids = _base(session)
    unknown = _record(session, "Промо-ставка", kind="vulnerability", bank=None)
    session.commit()
    answer = json_answer = (
        '```json\n{"headline": "Повторная промо-ставка через новый профиль.", '
        '"summary": "Клиент закрывает профиль и снова получает ставку для новых клиентов.", '
        '"bank": "Совкомбанк", "doubt": null}\n```')
    fake = _FakeLLM(answer=json_answer)
    monkeypatch.setattr(summary_mod, "_default_llm", lambda: fake)
    first = client.post(f"{API}/records/{unknown}/summary", headers=access._HEADERS).json()
    assert first["headline"] == "Повторная промо-ставка через новый профиль"
    assert first["bank"] == "sovcombank" and first["doubt"] is None
    card = client.get(f"{API}/records/{unknown}/content", headers=access._HEADERS).json()
    assert card["bank_slug"] == "sovcombank" and card["bank_inferred"] is True
    # Банк сборщика модель не перетирает; сомнение сохраняется.
    fake.answer = ('{"headline": "Реклама кредитки", "summary": "Реклама карты.", '
                   '"bank": "ВТБ", "doubt": "реклама карты по партнёрской ссылке"}')
    client.post(f"{API}/records/{ids['vuln_wait']}/summary", headers=access._HEADERS)
    card = client.get(f"{API}/records/{ids['vuln_wait']}/content", headers=access._HEADERS).json()
    assert card["bank_slug"] == "sberbank" and card["bank_inferred"] is False
    assert card["summary_doubt"] == "реклама карты по партнёрской ссылке"
    assert answer


def test_refresh_backfill_redoes_only_summaries_without_headline(session, monkeypatch):
    import asyncio

    ids = _base(session)
    repo.set_record_summary(ids["fraud_wait"], "Старая суть", "m", session=session)
    repo.set_record_summary(ids["vuln_wait"], "Новая суть", "m", headline="Есть", session=session)
    session.commit()
    fake = _FakeLLM(answer='{"headline": "Подмена QR", "summary": "Суть.", "bank": null, "doubt": null}')
    monkeypatch.setattr(summary_mod, "_default_llm", lambda: fake)
    plain = asyncio.run(summary_mod.backfill(10, session=session))
    assert plain["candidates"] == 1          # без --refresh — только запись вовсе без сути
    redo = asyncio.run(summary_mod.backfill(10, refresh=True, session=session))
    assert redo == {"candidates": 1, "generated": 1, "failed": 0}
    assert repo.get_record_detail(ids["fraud_wait"], session=session)["headline"] == "Подмена QR"


def test_copies_are_same_fragment_not_same_link(client, session):
    from bank_audit.loophole import authorization

    access._access(session, role=authorization.ROLE_CCKS_EXPERT)
    _create_import_schema(session)
    ids = []
    for n, (snippet, url) in enumerate([
        ("Гоняю деньги между своими картами, кэшбэк капает", "https://a.example/1"),
        ("  гоняю деньги между  своими картами, КЭШБЭК капает", "https://b.example/2"),
        ("Совсем другой приём из той же статьи про кэшбэк", "https://a.example/1"),
    ]):
        ids.append(repo.insert_record(LoopholeRecord(
            sha256=f"copy-{n}", title=f"Запись {n}", snippet=snippet, url=url,
            is_loophole=True, classification="vulnerability", status="preliminary",
            verdict_confidence=0.9, verdict_model="gpt"), session=session))
    session.commit()
    queue = {r["record_id"]: r for r in client.get(f"{API}/queue", headers=access._HEADERS).json()["records"]}
    assert queue[ids[0]]["copy_ids"] == [ids[1]] and queue[ids[2]]["copy_ids"] == []
    card = client.get(f"{API}/records/{ids[1]}/content", headers=access._HEADERS).json()
    assert card["copy_ids"] == [ids[0]]


def test_new_first_uses_publication_date_and_empty_research_is_marked(client, session):
    ids = _base(session)
    session.execute(text("UPDATE loophole_record SET published_at = '2020-06-18T10:00:00' "
                         "WHERE record_id = :id"), {"id": ids["vuln_wait"]})
    session.execute(text("UPDATE loophole_record SET published_at = '2026-09-26T10:00:00' "
                         "WHERE record_id = :id"), {"id": ids["fraud_wait"]})
    session.commit()
    order = [r["record_id"] for r in client.get(f"{API}/catalog", headers=access._HEADERS, params={
        "classification": "confirmed"}).json()["records"]]
    assert order.index(ids["fraud_wait"]) < order.index(ids["vuln_wait"])
    empty = repo.create_workspace(access._USERNAME, None, session=session)
    used = repo.create_workspace(access._USERNAME, None, session=session)
    repo.add_chat_message(used, "user", "Найди лазейки", session=session)
    session.commit()
    marks = {w["workspace_id"]: w["has_messages"]
             for w in client.get(f"{API}/workspaces", headers=access._HEADERS).json()["workspaces"]}
    assert marks[empty] is False and marks[used] is True


def test_bank_names_from_model_map_to_system_codes():
    assert summary_mod.normalize_bank("МТС") == "mtsbank"
    assert summary_mod.normalize_bank("«Т-Банк»") == "tbank"
    assert summary_mod.normalize_bank("Примсоцбанк") == "Примсоцбанк"   # неизвестный — названием
    assert summary_mod.normalize_bank("null") is None and summary_mod.normalize_bank("") is None
