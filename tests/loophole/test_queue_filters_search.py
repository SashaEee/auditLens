"""Фильтры, поиск и порядок по дате публикации в очередях ЦК КС.

Спека: docs/loophole/openspec/changes/add-queue-filters-search/
specs/verification-queue/spec.md

Три слоя приёмки: репозиторные тесты на in-memory SQLite (обе таблицы решений
уже в схеме conftest.py), параметры API через TestClient с реальной
авторизацией (фикстуры test_record_verdict_authorization: роль перечитывается
из БД) и статическая проверка границы роли нового эндпоинта по образцу
test_queue_verdict_comments_authors.py. Контрактные проверки JSX — секция UI.

Допущение SQLite, как у тестов каталога: LOWER/LIKE не меняют регистр кириллицы,
поэтому данные поиска — в нижнем регистре, как и основы search_terms.
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import text

from bank_audit.loophole import authorization
from bank_audit.loophole import repository as repo
from tests.loophole import test_record_verdict_authorization as access

session = access.session
client = access.client
API = "/api/loophole"

SRC = Path(__file__).resolve().parents[2] / "src" / "bank_audit" / "loophole"
LOOPHOLE_WEB = SRC / "web.py"


def _web() -> str:
    return LOOPHOLE_WEB.read_text(encoding="utf-8")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _ids(rows) -> list[int]:
    return [r["record_id"] for r in rows]


# ── Сиды ─────────────────────────────────────────────────────────────────────

def _record(session, sha, *, title="Запись", headline=None, snippet=None, summary=None,
            raw_text=None, published_at=None, collected_at=None, is_loophole=1,
            verdict_model="model", classification="vulnerability", conf=0.5) -> int:
    """Запись с явными полями поиска и датами (raw SQL: модель не несёт headline/summary)."""
    session.execute(text(
        "INSERT INTO loophole_record (sha256, title, headline, snippet, summary, raw_text, "
        "published_at, collected_at, is_loophole, verdict_model, classification, "
        "verdict_confidence, verdict_reason, status) VALUES (:sha, :title, :headline, :snippet, "
        ":summary, :raw, :pub, :col, :loophole, :model, :cls, :conf, 'причина', 'preliminary')"
    ), {"sha": sha, "title": title, "headline": headline, "snippet": snippet, "summary": summary,
        "raw": raw_text, "pub": published_at, "col": collected_at, "loophole": is_loophole,
        "model": verdict_model, "cls": classification, "conf": conf})
    return session.execute(text("SELECT record_id FROM loophole_record WHERE sha256 = :sha"),
                           {"sha": sha}).scalar_one()


def _rejected(session, sha, **fields) -> int:
    """Запись вкладки «Отклонено ЦК»: ручной вердикт «не подтверждено»."""
    return _record(session, sha, is_loophole=0, verdict_model="manual",
                   classification="not_confirmed", **fields)


def _manual(session, sha, *, decided_by, **fields) -> int:
    """Запись истории: ручной вердикт и строка журнала решений автора."""
    record_id = _record(session, sha, verdict_model="manual", **fields)
    repo.add_record_decision(record_id, decided_by=decided_by, previous=None,
                             decision="vulnerability", comment=None, source="queue",
                             session=session)
    return record_id


def _snapshot_decision(session, sha, *, decided_by, research_id, source: int = 1, **fields) -> int:
    """Запись истории только с решением по снимку исследования (цепочка
    record → import → candidate → snapshot → decision), без ручного вердикта.
    `source` — source_id импорта: в тестовой схеме он UNIQUE, поэтому несколько
    снимков в одном тесте требуют разных значений."""
    record_id = _record(session, sha, **fields)
    session.execute(text(
        "INSERT INTO loophole_preliminary_import (research_id, source_id, workspace_id, "
        "record_id, imported_by) VALUES (:research, :source, 1, :record, 'analyst')"
    ), {"research": research_id, "source": source, "record": record_id})
    session.execute(text(
        "INSERT INTO loophole_research_candidate (research_id, source_id, title, evidence, "
        "description, severity, is_loophole) VALUES (:research, :source, 'Кейс', 'комиссия скрыта', "
        "'описание', 'high', 1)"
    ), {"research": research_id, "source": source})
    candidate_id = session.execute(text(
        "SELECT candidate_id FROM loophole_research_candidate "
        "WHERE research_id = :research AND source_id = :source"
    ), {"research": research_id, "source": source}).scalar_one()
    session.execute(text(
        "INSERT INTO loophole_verification_snapshot (candidate_id, research_id, workspace_id, "
        "draft_version, case_snapshot, evidence_snapshot, submitted_by, run_id, status) "
        "VALUES (:candidate, :research, 1, 1, '{}', '[]', 'analyst', 'run-1', 'submitted')"
    ), {"candidate": candidate_id, "research": research_id})
    session.execute(text(
        "INSERT INTO loophole_verification_decision (snapshot_id, decision, comment, decided_by, "
        "decided_at, run_id) VALUES ((SELECT snapshot_id FROM loophole_verification_snapshot "
        "WHERE candidate_id = :candidate), 'vulnerability', 'подтверждено', :by, "
        "'2026-09-10T12:30:00', 'run-1')"
    ), {"candidate": candidate_id, "by": decided_by})
    return record_id


# ── Репозиторий: участник ЦК ─────────────────────────────────────────────────

def test_participant_finds_record_whose_decision_was_replaced(session):
    """Сценарий «Автор сменённого решения»: запись проверил А, затем Б поставил новый
    вердикт — в истории participant=А находит запись (любое из решений, не только
    последнее); Б находит ту же запись, третий участник — только свою."""
    replaced = _manual(session, "sha-replaced", decided_by="alpha")
    repo.add_record_decision(replaced, decided_by="beta", previous="vulnerability",
                             decision="fraud_scheme", comment=None, source="queue",
                             session=session)
    other = _manual(session, "sha-other", decided_by="gamma")

    assert _ids(repo.list_verification_queue(history=True, participant="alpha", session=session)) == [replaced]
    assert _ids(repo.list_verification_queue(history=True, participant="beta", session=session)) == [replaced]
    assert _ids(repo.list_verification_queue(history=True, participant="gamma", session=session)) == [other]
    assert repo.count_verification_queue(history=True, participant="alpha", session=session) == 1


def test_participant_finds_record_with_only_snapshot_decision(session):
    """Сценарий «Автор решения по снимку»: у записи только решение по снимку от А —
    participant=А в истории её находит; неизвестный участник — пустая выборка."""
    only_snapshot = _snapshot_decision(session, "sha-snapshot", decided_by="delta", research_id=7)
    _manual(session, "sha-unrelated", decided_by="omega")

    found = repo.list_verification_queue(history=True, participant="delta", session=session)
    assert _ids(found) == [only_snapshot]
    assert found[0]["decisions"][0]["decided_by"] == "delta"
    assert repo.list_verification_queue(history=True, participant="nobody", session=session) == []
    assert repo.count_verification_queue(history=True, participant="nobody", session=session) == 0


def test_participant_in_awaiting_queue_is_rejected(session):
    """Сценарий «Ожидающая очередь»: participant при history=False — ValueError
    (сервер отвечает 422) и у выдачи, и у подсчёта; пустая строка — фильтра нет."""
    _record(session, "sha-await", published_at="2026-12-05T10:00:00")
    with pytest.raises(ValueError):
        repo.list_verification_queue(participant="alpha", session=session)
    with pytest.raises(ValueError):
        repo.count_verification_queue(participant="alpha", session=session)
    assert _ids(repo.list_verification_queue(participant="", session=session)) == \
        _ids(repo.list_verification_queue(session=session))


# ── Репозиторий: поиск по наименованию и содержанию ──────────────────────────

def test_q_text_finds_word_only_in_raw_text_and_q_title_does_not(session):
    """Сценарий «Слово только в полном тексте»: q_text находит запись по raw_text,
    q_title её не находит (наименование не ищет по тексту поста); raw_text в ответе нет."""
    deep = _record(session, "sha-deep", title="обычный пост", snippet="фрагмент без слова",
                   raw_text="в полном тексте встречается зюкан")
    _record(session, "sha-plain", title="другой пост", snippet="фрагмент")

    by_text = repo.list_verification_queue(q_text="зюкан", session=session)
    assert _ids(by_text) == [deep]
    assert "raw_text" not in by_text[0]
    assert repo.list_verification_queue(q_title="зюкан", session=session) == []
    assert repo.count_verification_queue(q_text="зюкан", session=session) == 1


def test_q_title_matches_headline_and_title_with_stemming_and_dash(session):
    """Сценарии «Слово в другой форме», «Буква ё и дефис», «Все слова обязательные»,
    «Пустой запрос»: q_title ищет по headline и title; основы слов, ё/э → е,
    дефис — любой символ; каждое слово обязательно; пробельный запрос фильтр не добавляет."""
    zhku = _record(session, "sha-zhku", headline="лазейка в кэшбэке за жку")
    tbank = _record(session, "sha-tbank", title="т‑банк: кэшбэк")
    both = _record(session, "sha-both", headline="кэшбэк за переводы через сбп")
    cash_only = _record(session, "sha-cash-only", headline="кэшбэк на карту")

    # «Слово в другой форме»: «кэшбэк» находит и «кэшбэке» (предложный падеж).
    assert set(_ids(repo.list_verification_queue(q_title="кэшбэк", session=session))) == {
        zhku, tbank, both, cash_only}
    # «Буква ё и дефис»: «кешбек» (е) находит «кэшбэк» (ё); «т-банк» (ASCII) — «т‑банк» (U+2011).
    assert _ids(repo.list_verification_queue(q_title="кешбек т-банк", session=session)) == [tbank]
    # «Все слова обязательны»: «кэшбэк сбп» — только запись с обоими словами.
    assert _ids(repo.list_verification_queue(q_title="кэшбэк сбп", session=session)) == [both]
    blank = repo.list_verification_queue(q_title="   ", session=session)
    assert _ids(blank) == _ids(repo.list_verification_queue(session=session)) and len(blank) == 4


def test_q_text_and_q_title_combine_and_short_words_fall_back_to_phrase(session):
    """Сценарий «Сочетание с наименованием»: остаются записи, удовлетворяющие обоим
    параметрам; «Только короткие слова» — фраза целиком; «Нет совпадений» — пусто."""
    hit = _record(session, "sha-hit", headline="кэшбэк за жку", raw_text="механизм: зюкан")
    _record(session, "sha-no-title", headline="страховка", raw_text="зюкан в тексте")
    _record(session, "sha-no-text", headline="кэшбэк за переводы", raw_text="без слова")
    phrase = _record(session, "sha-phrase", headline="списание", raw_text="идёт по на карту")

    assert _ids(repo.list_verification_queue(q_title="кэшбэк", q_text="зюкан", session=session)) == [hit]
    assert repo.count_verification_queue(q_title="кэшбэк", q_text="зюкан", session=session) == 1
    assert _ids(repo.list_verification_queue(q_text="по на", session=session)) == [phrase]
    assert repo.list_verification_queue(q_text="несуществующееслово", session=session) == []
    assert repo.count_verification_queue(q_text="несуществующееслово", session=session) == 0


# ── Репозиторий: период публикации и сочетание фильтров ──────────────────────

def test_period_filters_by_published_at_and_excludes_records_without_date(session):
    """Сценарии «Диапазон публикации», «Только нижняя граница», «Границы
    пересекаются» (пусто, а не ошибка), «Запись без даты публикации»."""
    first = _record(session, "sha-d1", published_at="2026-12-01T00:00:00")
    mid = _record(session, "sha-d10", published_at="2026-12-10T23:59:00")
    late = _record(session, "sha-d11", published_at="2026-12-11T00:00:00")
    _record(session, "sha-undated", published_at=None)

    december = dict(period_from=date(2026, 12, 1), period_to=date(2026, 12, 10))
    assert sorted(_ids(repo.list_verification_queue(session=session, **december))) == sorted([first, mid])
    assert repo.count_verification_queue(session=session, **december) == 2
    only_from = repo.list_verification_queue(period_from=date(2026, 12, 10), session=session)
    assert sorted(_ids(only_from)) == sorted([mid, late])
    assert repo.count_verification_queue(period_from=date(2026, 12, 1), session=session) == 3
    crossed = repo.list_verification_queue(period_from=date(2026, 12, 11),
                                           period_to=date(2026, 12, 1), session=session)
    assert crossed == [] and len(crossed) == 0


def test_filters_combine_with_and_and_total_counts_whole_selection(session):
    """Сценарии «Фильтры складываются» и «Счётчики без лимита»: период, q_title и
    participant соединяются по И; total — все записи под фильтрами, при лимите
    меньше числа записей count меньше total."""
    a = _manual(session, "sha-a", decided_by="alpha", headline="кэшбэк за жку", published_at="2026-12-05")
    b = _manual(session, "sha-b", decided_by="alpha", headline="кэшбэк за переводы", published_at="2026-12-06")
    c = _manual(session, "sha-c", decided_by="alpha", headline="кэшбэк за сбп", published_at="2026-12-07")
    _manual(session, "sha-d", decided_by="alpha", headline="страховка", published_at="2026-12-08")
    _manual(session, "sha-e", decided_by="beta", headline="кэшбэк за овердрафт", published_at="2026-12-09")
    _manual(session, "sha-f", decided_by="alpha", headline="кэшбэк за ноябрь", published_at="2026-11-20")

    flt = dict(period_from=date(2026, 12, 1), q_title="кэшбэк", participant="alpha")
    assert sorted(_ids(repo.list_verification_queue(history=True, session=session, **flt))) == sorted([a, b, c])
    assert repo.count_verification_queue(history=True, session=session, **flt) == 3
    page = repo.list_verification_queue(history=True, limit=2, session=session, **flt)
    assert len(page) == 2 < repo.count_verification_queue(history=True, session=session, **flt)


# ── Репозиторий: порядок по дате публикации ──────────────────────────────────

def test_pub_sort_orders_by_publication_and_falls_back_to_collected_at(session):
    """Сценарий «Запись без даты публикации»: pub_new ставит её по collected_at,
    pub_old — обратный порядок; то же в истории и в отклонённых; прежние значения
    («сначала старые» по collected_at) не меняются."""
    old_pub = _record(session, "sha-p1", published_at="2026-12-01T10:00:00",
                      collected_at="2026-12-01T10:00:00")
    new_pub = _record(session, "sha-p2", published_at="2026-12-10T10:00:00",
                      collected_at="2026-12-02T10:00:00")
    undated = _record(session, "sha-p3", published_at=None, collected_at="2026-12-20T10:00:00")

    assert _ids(repo.list_verification_queue(sort="pub_new", session=session)) == [undated, new_pub, old_pub]
    assert _ids(repo.list_verification_queue(sort="pub_old", session=session)) == [old_pub, new_pub, undated]
    assert _ids(repo.list_verification_queue(sort="old", session=session)) == [old_pub, new_pub, undated]

    h_undated = _manual(session, "sha-h1", decided_by="x", published_at=None,
                        collected_at="2026-12-21T10:00:00")
    h_dated = _manual(session, "sha-h2", decided_by="x", published_at="2026-12-01T10:00:00",
                      collected_at="2026-12-01T10:00:00")
    assert _ids(repo.list_verification_queue(history=True, sort="pub_new", session=session)) == [h_undated, h_dated]
    assert _ids(repo.list_verification_queue(history=True, sort="pub_old", session=session)) == [h_dated, h_undated]

    r_undated = _rejected(session, "sha-r1", published_at=None, collected_at="2026-12-22T10:00:00")
    r_dated = _rejected(session, "sha-r2", published_at="2026-12-01T10:00:00",
                        collected_at="2026-12-01T10:00:00")
    assert _ids(repo.list_rejected_queue(sort="pub_new", session=session)) == [r_undated, r_dated]
    assert _ids(repo.list_rejected_queue(sort="pub_old", session=session)) == [r_dated, r_undated]


def test_unknown_sort_still_raises_for_all_three_queues(session):
    """Сценарий «Неизвестный порядок»: прежние ключи и новые — а всё прочее ValueError."""
    _record(session, "sha-s1")
    with pytest.raises(ValueError):
        repo.list_verification_queue(sort="random", session=session)
    with pytest.raises(ValueError):
        repo.list_verification_queue(history=True, sort="conf", session=session)
    with pytest.raises(ValueError):
        repo.list_rejected_queue(sort="random", session=session)


def test_response_without_filters_is_unchanged(session):
    """Сценарий «Запрос без фильтров отвечает как прежде»: None и пустые фильтры
    дают ту же выборку и порядок, что вызов без аргументов."""
    _record(session, "sha-u1", published_at="2026-12-01T10:00:00", collected_at="2026-12-01T10:00:00")
    _record(session, "sha-u2", published_at="2026-12-02T10:00:00", collected_at="2026-12-02T10:00:00")

    plain = repo.list_verification_queue(session=session)
    same = repo.list_verification_queue(period_from=None, period_to=None, q_title="",
                                        q_text="   ", participant="", session=session)
    assert _ids(plain) == _ids(same) == [1, 2]
    assert repo.count_verification_queue(session=session) == repo.count_verification_queue(
        q_title="", q_text="  ", participant="", session=session)
    assert _ids(repo.list_rejected_queue(session=session)) == _ids(
        repo.list_rejected_queue(q_title="", participant="", session=session)) == []


# ── Репозиторий: отклонённая очередь с фильтрами и список участников ─────────

def test_rejected_queue_accepts_filters_and_keeps_raw_text_out(session):
    """Отклонённая очередь: те же фильтры (participant разрешён — выборка read-only),
    total под ними, pub_new/pub_old работают, полный текст не отдаётся."""
    mine = _rejected(session, "sha-rj1", headline="кэшбэк за страховку", published_at="2026-12-05")
    repo.add_record_decision(mine, decided_by="alpha", previous="vulnerability",
                             decision="not_confirmed", comment=None, source="queue", session=session)
    theirs = _rejected(session, "sha-rj2", headline="кэшбэк за овердрафт",
                       published_at="2026-12-06", raw_text="полный текст отклонённой")
    repo.add_record_decision(theirs, decided_by="beta", previous=None,
                             decision="not_confirmed", comment=None, source="queue", session=session)

    flt = dict(q_title="кэшбэк", participant="alpha")
    assert _ids(repo.list_rejected_queue(session=session, **flt)) == [mine]
    assert repo.count_rejected_queue(session=session, **flt) == 1
    assert _ids(repo.list_rejected_queue(q_text="полный", session=session)) == [theirs]
    assert _ids(repo.list_rejected_queue(sort="pub_new", session=session)) == [theirs, mine]
    assert all("raw_text" not in r for r in repo.list_rejected_queue(session=session))


def test_list_queue_participants_distinct_from_both_journals_sorted(session):
    """Сценарий «Список из двух журналов»: А и Б из ручных вердиктов (дубль того же
    автора не удваивает), В — по снимку; ожидающая записи автора не добавляет; name —
    ФИО из loophole_principal или None."""
    session.execute(text("INSERT INTO loophole_principal (username, display_name) VALUES ('petrov', 'Петров Пётр')"))
    a = _manual(session, "sha-pa", decided_by="petrov")
    repo.add_record_decision(a, decided_by="petrov", previous="vulnerability",
                             decision="fraud_scheme", comment=None, source="queue", session=session)
    _manual(session, "sha-pb", decided_by="ivanov")
    _snapshot_decision(session, "sha-pc", decided_by="sidorov", research_id=11)
    _record(session, "sha-pd")

    assert repo.list_queue_participants(session=session) == [
        {"user_id": "ivanov", "name": None}, {"user_id": "petrov", "name": "Петров Пётр"},
        {"user_id": "sidorov", "name": None}]


def test_list_queue_participants_empty_without_decisions(session):
    """Сценарий «Нет решений»: ни одного решения в базе — пустой список."""
    _record(session, "sha-none")
    assert repo.list_queue_participants(session=session) == []


# ── API: параметры фильтров, 422 и total ────────────────────────────────────

def _expert(session, *, membership="active"):
    """Активная membership + роль эксперта: привилегированные эндпоинты требуют и того,
    и другого; после access._access(session) роль добавляется без второй membership."""
    access._access(session, membership=membership, role=authorization.ROLE_CCKS_EXPERT)


def test_queue_participant_in_awaiting_queue_gives_422(client, session):
    """Сценарий «Ожидающая очередь» на уровне API: history=false + participant → 422;
    в истории тот же параметр — 200."""
    _expert(session)
    _record(session, "sha-api1")
    session.commit()
    denied = client.get(f"{API}/queue", headers=access._HEADERS, params={"participant": "alpha"})
    assert denied.status_code == 422 and "records" not in denied.json()
    allowed = client.get(f"{API}/queue", headers=access._HEADERS,
                         params={"history": "true", "participant": "alpha"})
    assert allowed.status_code == 200 and allowed.json()["total"] == 0


def test_queue_invalid_date_and_unknown_sort_give_422(client, session):
    """Сценарий «Некорректная дата» и «Неизвестный порядок»: 422 у обеих очередей."""
    _expert(session)
    _record(session, "sha-api2")
    session.commit()
    bad_date = client.get(f"{API}/queue", headers=access._HEADERS, params={"period_from": "01.12.2026"})
    assert bad_date.status_code == 422
    assert client.get(f"{API}/queue", headers=access._HEADERS, params={"sort": "random"}).status_code == 422
    assert client.get(f"{API}/queue/rejected", headers=access._HEADERS,
                      params={"sort": "random"}).status_code == 422


def test_queue_filters_return_200_with_filtered_total(client, session):
    """Сценарии «Счётчик с учётом фильтров» и «Сочетание с наименованием» на API:
    под всеми фильтрами — одна запись, count = total = 1, raw_text в ответе нет."""
    _expert(session)
    hit = _manual(session, "sha-api3", decided_by="alpha", headline="кэшбэк за жку",
                  raw_text="механизм: зюкан", published_at="2026-12-05")
    _manual(session, "sha-api4", decided_by="alpha", headline="страховка",
            raw_text="зюкан", published_at="2026-12-06")            # нет кэшбэка в наименовании
    _manual(session, "sha-api5", decided_by="alpha", headline="кэшбэк за переводы",
            raw_text="без слова", published_at="2026-12-07")       # нет слова в тексте
    _manual(session, "sha-api6", decided_by="beta", headline="кэшбэк за сбп",
            raw_text="зюкан", published_at="2026-12-08")           # другой участник
    _manual(session, "sha-api7", decided_by="alpha", headline="кэшбэк за овердрафт",
            raw_text="зюкан", published_at="2026-11-30")           # вне периода
    session.commit()

    response = client.get(f"{API}/queue", headers=access._HEADERS, params={
        "history": "true", "period_from": "2026-12-01", "q_title": "кэшбэк",
        "q_text": "зюкан", "participant": "alpha"})
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"records", "count", "total"}
    assert [r["record_id"] for r in data["records"]] == [hit]
    assert data["count"] == data["total"] == 1
    assert all("raw_text" not in r for r in data["records"])
    # Каждый фильтр по отдельности тоже находит свою запись и не находит чужие.
    only_title = client.get(f"{API}/queue", headers=access._HEADERS,
                            params={"history": "true", "q_title": "страховка"}).json()
    assert only_title["total"] == 1 and only_title["records"][0]["record_id"] == hit + 1


def test_queue_without_filters_matches_repository(client, session):
    """Сценарий «Запрос без фильтров отвечает как прежде»: ответ без параметров
    совпадает с выборкой репозитория без фильтров по составу и total."""
    _expert(session)
    _record(session, "sha-api8", published_at="2026-12-03")
    _manual(session, "sha-api9", decided_by="alpha")
    _rejected(session, "sha-api10")
    session.commit()

    data = client.get(f"{API}/queue", headers=access._HEADERS).json()
    assert [r["record_id"] for r in data["records"]] == _ids(repo.list_verification_queue(session=session))
    assert data["total"] == data["count"] == repo.count_verification_queue(session=session) == 1
    rejected = client.get(f"{API}/queue/rejected", headers=access._HEADERS).json()
    assert [r["record_id"] for r in rejected["records"]] == _ids(repo.list_rejected_queue(session=session))
    assert rejected["total"] == repo.count_rejected_queue(session=session) == 1


def test_rejected_queue_accepts_filters_on_api(client, session):
    """Отклонённая очередь на API: q_title + participant + pub_old; pub_new — от
    свежей публикации к старой; полный текст не отдаётся."""
    _expert(session)
    mine = _rejected(session, "sha-api11", headline="кэшбэк за страховку", published_at="2026-12-05")
    repo.add_record_decision(mine, decided_by="alpha", previous=None, decision="not_confirmed",
                             comment=None, source="queue", session=session)
    theirs = _rejected(session, "sha-api12", headline="страховка", published_at="2026-12-06")
    repo.add_record_decision(theirs, decided_by="beta", previous=None, decision="not_confirmed",
                             comment=None, source="queue", session=session)
    session.commit()

    data = client.get(f"{API}/queue/rejected", headers=access._HEADERS,
                      params={"q_title": "кэшбэк", "participant": "alpha", "sort": "pub_old"}).json()
    assert [r["record_id"] for r in data["records"]] == [mine]
    assert data["count"] == data["total"] == 1
    newest = client.get(f"{API}/queue/rejected", headers=access._HEADERS, params={"sort": "pub_new"}).json()
    assert [r["record_id"] for r in newest["records"]] == [theirs, mine]
    assert all("raw_text" not in r for r in newest["records"])


# ── API: список участников ───────────────────────────────────────────────────

def test_queue_participants_requires_expert_and_lists_both_journals(client, session):
    """Сценарий «Запрос без роли эксперта» — 403 без идентификаторов в теле;
    «Список из двух журналов» — 200 с участниками по возрастанию."""
    _manual(session, "sha-pp1", decided_by="petrov")
    _manual(session, "sha-pp2", decided_by="ivanov")
    _snapshot_decision(session, "sha-pp3", decided_by="sidorov", research_id=13)
    session.commit()
    access._access(session)                              # член модуля без роли эксперта
    denied = client.get(f"{API}/queue/participants", headers=access._HEADERS)
    assert denied.status_code == 403
    assert not any(name in denied.text for name in ("petrov", "ivanov", "sidorov"))

    _expert(session, membership=None)                    # роль к уже выданной membership
    granted = client.get(f"{API}/queue/participants", headers=access._HEADERS)
    assert granted.status_code == 200
    assert granted.json() == {"participants": [
        {"user_id": "ivanov", "name": None}, {"user_id": "petrov", "name": None},
        {"user_id": "sidorov", "name": None}]}   # principal-строк нет — только логины


def test_queue_participants_endpoint_keeps_expert_gate():
    """Статическая проверка границы роли нового эндпоинта по образцу
    test_queue_verdict_comments_authors: require_role раньше обращения к репозиторию;
    ответ — {participants}; маршрут — статический путь /queue/participants."""
    endpoint = re.search(r'@router\.get\("/queue/participants"\)(.*?)(?=@router\.|\Z)',
                         _web(), re.DOTALL)
    assert endpoint, "не найден эндпоинт GET /queue/participants"
    body = _norm(endpoint.group(1))
    gate = body.index(_norm(
        'authorization.require_role(user_id, authorization.ROLE_CCKS_EXPERT, action="queue_access"'))
    assert gate < body.index(_norm("repo.list_queue_participants("))
    assert _norm('return {"participants":') in body


# ── Контракт JSX: loadQueue, панель фильтров, «Порядок», пустое состояние ──

LOOPHOLE_JSX = SRC / "static" / "loophole.jsx"


def _jsx() -> str:
    return LOOPHOLE_JSX.read_text(encoding="utf-8")


def _between(source: str, start_marker: str, end_marker: str) -> str:
    """Фрагмент источника от start_marker (включительно) до end_marker."""
    start = source.index(start_marker)
    return source[start: source.index(end_marker, start)]


def test_load_queue_passes_filters_to_url_search_params():
    """Контракт loadQueue: period_from/period_to/q_title/q_text/participant уходят в
    URLSearchParams обеих веток; participant — только в read-only режимах."""
    body = _norm(_between(_jsx(), "const loadQueue = useCallback(async () => {", "}, []);"))
    for key in ("period_from", "period_to", "q_text", "participant"):
        assert f'params.set("{key}"' in body, key
    # Поиска по наименованию в панели нет (правка по приёмке 16.12.2026): серверный параметр
    # остаётся, интерфейс его не отправляет.
    assert 'params.set("q_title"' not in body
    guard = body.index('params.set("participant"')
    assert "rejected||queueFilterRef.current.history" in body[:guard]


def test_queue_filter_panel_fields_and_visibility_rules():
    """Контракт панели: подписи «Наименование», «Текст», «с»/«по», «Участник ЦК»,
    «Все участники», anonymous → «Без авторизации»; участник — только при queueReadOnly;
    сброс — только при queueFiltersActive; панель над ветками queuePanel и скрыта
    только при queueDenied."""
    source = _jsx()
    raw = _between(source, "  // Сортировка по дате публикации", "const queuePanel = (")
    panel = _norm(raw)
    for label in ("Текст", "Дата публикации", ">с<", ">по<", "Участник ЦК",
                  "Все участники", 'aria-label="Фильтры очереди"'):
        assert _norm(label) in panel, label
    assert "Наименование" not in panel        # поиска по наименованию в панели нет
    assert '"Без авторизации" : (p.name || p.user_id)' in source      # anonymous в подписи участника
    # Панель собрана из компонентов фильтров DESIGN.md (§5), а не из собственных стилей.
    for component in ('className="lp-card lp-fhead lp-qfilter"', 'className="lp-srow"',
                      'className="lp-search"', 'className={"lp-frow" + (queueFiltersOpen ? " lp-frow-show" : "")}',
                      'className="lp-period"',
                      'className="lp-fchips"', 'className="lp-fchip"', 'className="lp-btn lp-fbtn"',
                      'className={"lp-dd" + (queueFilters.participant ? " lp-dd-on" : "")}',
                      'className={"lp-dd lp-qsortdate" + (pubSort ? " lp-dd-on" : "")}',
                      'data-pop-anchor="participant"', 'aria-controls="lp-participant-list"'):
        assert component in raw, component
    # Системных списков в панели нет: участник — поле с подсказками (поповер role=listbox
    # в popLayer), дата — икона.
    assert "<select" not in raw
    assert 'role="listbox" id="lp-participant-list"' in source
    body = _norm(_between(source, "const queueFilterPanel = (", "const queuePanel = ("))
    assert "{queueReadOnly&&(" in body and body.index("{queueReadOnly&&(") < body.index("УчастникЦК")
    # Чипы активных фильтров и сброс — только при активном фильтре.
    assert "{queueFilterChips.length>0&&(" in panel and "Сброситьфильтры" in panel
    head = _norm(source[source.index("const queuePanel = ("):][:400])
    assert head.index("{!queueDenied&&queueFilterPanel}") < head.index("{queueDenied?(")


def test_queue_empty_state_texts_follow_active_filters():
    """Контракт пустого состояния: при активных фильтрах — «Ничего не найдено по заданным
    фильтрам» и кнопка «Сбросить фильтры»; без фильтров — прежние тексты. При активной
    явной цели из каталога пустой список пустым состоянием не подменяется."""
    block = _norm(_between(_jsx(), ") : !queueList.length && !queueTarget ? (", ") : (\n        <div"))
    assert 'queueFiltersActive?"Ничегоненайденопозаданнымфильтрам"' in block
    assert "{queueFiltersActive&&<button" in block and "Сброситьфильтры" in block
    for text in ("Очередьлазеекразобрана", "Очередьсхемразобрана", "Историяпокапуста",
                 "Нетотклонённыхзаписей"):
        assert text in block, text


def test_queue_order_offers_publication_options_in_both_modes():
    """Контракт «Порядка» (правка по приёмке 15.12.2026): сегмент «Порядок» — прежние два
    варианта в каждом режиме, без pub-ключей; сортировка по дате публикации — икона в панели
    (lp-qsortdate, cyclePubSort: pub_new → pub_old → порядок режима); допустимые значения в
    openContext включают pub-ключи; сброс участника при переходе в ожидающий режим."""
    source = _jsx()
    order = _between(source, 'seg("Порядок", qSort, queueReadOnly', "pickQueueSort)}")
    for option in ('["new", "сначала новые"]', '["old", "сначала старые"]',
                   '["conf", "по вероятности"]'):
        assert option in order, option
    assert "pub_new" not in order and "pub_old" not in order
    panel = _between(source, "  // Сортировка по дате публикации", "const queuePanel = (")
    assert 'onClick={cyclePubSort}' in panel and 'aria-pressed={pubSort ? "true" : "false"}' in panel
    assert 'pickQueueSort(pubSort === "pub_new" ? "pub_old"' in panel
    ctx = _between(source, "const openContext = (id) => {", "const onContextTabKeyDown")
    assert '["new", "old", "pub_new", "pub_old"]' in ctx
    assert '["old", "conf", "pub_new", "pub_old"]' in ctx
    helper = _between(source, "const dropQueueParticipant = () => {", "const toggleQueueHistory = () => {")
    assert 'participant:""' in _norm(helper)
    assert "dropQueueParticipant()" in _between(source, "const toggleQueueHistory = () => {", "loadQueue();")
    assert "dropQueueParticipant()" in ctx and "loadQueueParticipants()" in ctx


# ── ФИО участников: loophole_principal из X-Authentik-Name ──────────────────

def _principal(user, name) -> authorization.CurrentUser:
    return authorization.CurrentUser(username=user, name=name, authenticated=True)


def test_touch_principal_inserts_once_and_updates_only_on_change(session):
    """Сценарии «Имя появляется после запроса» и «Имя изменилось»: строка создаётся при
    первом обращении, повторные с тем же именем её не трогают, новое имя обновляет."""
    repo.add_record_decision(_record(session, "sha-tp"), decided_by="ivanov", previous=None,
                             decision="vulnerability", comment=None, source="queue", session=session)
    authorization.touch_principal(_principal("ivanov", "Иванов Иван"), session=session)
    authorization.touch_principal(_principal("ivanov", "Иванов Иван"), session=session)
    row = session.execute(text("SELECT display_name, updated_at FROM loophole_principal "
                               "WHERE username = 'ivanov'")).one()
    assert row.display_name == "Иванов Иван" and row.updated_at is None      # без перезаписи
    authorization.touch_principal(_principal("ivanov", "Иванов И. И."), session=session)
    row = session.execute(text("SELECT display_name, updated_at FROM loophole_principal "
                               "WHERE username = 'ivanov'")).one()
    assert row.display_name == "Иванов И. И." and row.updated_at is not None
    assert [p["name"] for p in repo.list_queue_participants(session=session)] == ["Иванов И. И."]


def test_touch_principal_without_name_keeps_null_and_counts_one_row(session):
    """Без X-Authentik-Name хранится NULL (поиск по логину работает), дублей нет."""
    authorization.touch_principal(_principal("sidorov", None), session=session)
    authorization.touch_principal(_principal("sidorov", ""), session=session)
    rows = session.execute(text("SELECT COUNT(*) FROM loophole_principal WHERE username = 'sidorov'")).scalar_one()
    assert rows == 1


def test_api_request_records_display_name_from_trusted_header(client, session):
    """Любой эндпоинт модуля поддерживает loophole_principal: после запроса с
    X-Authentik-Name список участников отдаёт ФИО."""
    _manual(session, "sha-hdr", decided_by="status-user")
    session.commit()
    access._access(session)
    # Authentik кладёт имя UTF-8-байтами, Starlette декодирует заголовки как latin-1 —
    # web/auth._fix_header_encoding восстанавливает текст; в тесте шлём байты.
    client.get(f"{API}/contexts", headers={**access._HEADERS,
                                           "X-Authentik-Name": "Статусов С. С.".encode("utf-8")})
    assert [p for p in repo.list_queue_participants(session=session) if p["user_id"] == "status-user"] == [
        {"user_id": "status-user", "name": "Статусов С. С."}]


def test_api_request_without_name_header_keeps_stored_display_name(client, session):
    """Сценарий «Заголовок отсутствует после известного ФИО»
    (fix-verification-queue-review): запрос без X-Authentik-Name не заменяет
    сохранённое ФИО логином — fallback web/auth.py name=username не должен
    попадать в loophole_principal; строка не перезаписывается."""
    _manual(session, "sha-noname", decided_by="status-user")
    session.execute(text("INSERT INTO loophole_principal (username, display_name) "
                         "VALUES ('status-user', 'Иванов И. И.')"))
    _expert(session)
    session.commit()
    response = client.get(f"{API}/queue/participants", headers=access._HEADERS)
    assert response.status_code == 200
    row = session.execute(text("SELECT display_name, updated_at FROM loophole_principal "
                               "WHERE username = 'status-user'")).one()
    assert row.display_name == "Иванов И. И." and row.updated_at is None
    assert [p for p in response.json()["participants"] if p["user_id"] == "status-user"] == [
        {"user_id": "status-user", "name": "Иванов И. И."}]


def test_queue_text_field_is_live_from_three_chars():
    """Контракт живого поиска: «Текст» — контролируемое поле, фильтр от трёх символов
    через 350 мс после ввода; «Наименование» — по-прежнему Enter/blur."""
    source = _jsx()
    assert 'value={queueTextDraft} onChange={e => setQueueTextDraft(e.target.value)}' in source
    assert "typed.length >= 3 ? typed : \"\"" in source
    # Таймер отменяемый и с поколением: устаревший ввод не применяется (спека
    # «Отмена устаревшего живого поиска»); сброс и снятие чипа его отменяют.
    assert "if (generation !== queueTextGenRef.current) return;" in source
    assert "applyQueueFilters({q_text: next});" in source and "}, 350);" in source
    assert 'const resetQueueFilters = () => { cancelQueueTextSearch("");' in source
    assert 'if (key === "q_text") cancelQueueTextSearch("");' in source
    assert '<input ref={queueTextRef} type="search" value={queueTextDraft}' in source   # «/» ведёт в «Текст»


# ── Миграция: trigram-индекс стога содержания q_text ─────────────────────────
# Спека fix-verification-queue-review, требование «Индексированное выполнение поиска
# по содержанию». Postgres-специфика проверяется текстом миграции, без её выполнения.

def test_queue_text_search_migration_indexes_the_query_expression():
    """Миграция создаёт trigram GIN-индекс выражения, совпадающего с _QUEUE_TEXT_HAY
    буква в букву (без квалификатора record.) — иначе планировщик его не возьмёт;
    идемпотентный и без блокировки записи (CONCURRENTLY, накат вне транзакции);
    новое расширение не требуется: pg_trgm установлен миграцией 080."""
    files = sorted((SRC.parents[2] / "migrations").glob("*_loophole_queue_text_search_index.sql"))
    assert len(files) == 1, files
    sql = files[0].read_text(encoding="utf-8").lower()
    normalized = _norm(sql)
    assert "createindexconcurrentlyifnotexistsidx_loophole_record_queue_text_trgm" in normalized
    expression = _norm(repo._QUEUE_TEXT_HAY.replace("record.", "").lower())
    assert "usinggin((" + expression + ")gin_trgm_ops)" in normalized
    assert "create extension" not in sql
