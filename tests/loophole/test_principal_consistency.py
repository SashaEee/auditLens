"""Согласованность principal и участников ЦК при гонках и старых дублях.

Спека: docs/loophole/openspec/changes/fix-verification-queue-consistency.
PostgreSQL advisory lock проверяется узкой тестовой сессией; данные — реальные SQLite.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from bank_audit.loophole import authorization
from bank_audit.loophole import repository as repo
from bank_audit.loophole.web import get_user_id
from tests.loophole import test_record_verdict_authorization as access
from tests.loophole.conftest import SCHEMA_SQL
from tests.loophole.test_queue_filters_search import _principal, _record

session = access.session
client = access.client


def _engine(path, *, autocommit=False):
    kwargs = {"connect_args": {"check_same_thread": False}}
    if autocommit:
        kwargs["isolation_level"] = "AUTOCOMMIT"
    engine = create_engine(f"sqlite:///{path}", **kwargs)
    with engine.connect() as connection:
        connection.connection.executescript(SCHEMA_SQL)
        connection.commit()
    return engine


def test_concurrent_first_requests_create_one_principal(tmp_path, monkeypatch):
    """Два первых запроса одного username не создают две строки principal."""
    engine = _engine(tmp_path / "race.db", autocommit=True)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    barrier = threading.Barrier(2)
    mutex = threading.Lock()
    lock_called = False
    errors = []

    @contextmanager
    def synchronized_lock(_session, _username):
        nonlocal lock_called
        with mutex:
            lock_called = True
            yield

    class GatedSession:
        """До введения lock оба запроса гарантированно читают до первой вставки."""
        def __init__(self, session):
            self.session = session

        def execute(self, statement, params=None):
            result = self.session.execute(statement, params)
            if "SELECT display_name FROM loophole_principal" in str(statement) and not lock_called:
                barrier.wait(timeout=10)
            return result

    monkeypatch.setattr(authorization, "_principal_write_lock", synchronized_lock, raising=False)

    def worker():
        try:
            current = GatedSession(Session())
            authorization.touch_principal(
                _principal("expert", "Эксперт"), session=current,
            )
            current.session.close()
        except Exception as exc:  # pragma: no cover - диагностика гонки
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    check = Session()
    count = check.execute(text(
        "SELECT COUNT(*) FROM loophole_principal WHERE username = 'expert'"
    )).scalar_one()
    check.close()
    engine.dispose()

    assert not errors
    assert count == 1


def test_principal_lock_is_per_user_and_precedes_read():
    """Advisory lock вызывается до чтения principal и различается по username."""
    calls = []

    class Result:
        def first(self):
            return None

        def all(self):
            return []

    class Dialect:
        name = "postgresql"

    class Bind:
        dialect = Dialect()

    class FakeSession:
        bind = Bind()

        def execute(self, statement, params=None):
            calls.append((str(statement), params or {}))
            return Result()

    authorization.touch_principal(_principal("ivanov", "Иванов"), session=FakeSession())
    authorization.touch_principal(_principal("petrov", "Петров"), session=FakeSession())

    lock_calls = [(sql, params) for sql, params in calls if "pg_advisory_xact_lock" in sql]
    assert len(lock_calls) == 2
    first_sql = lock_calls[0][0]
    first_select = next(sql for sql, _ in calls if "FROM loophole_principal" in sql)
    assert calls.index((first_sql, lock_calls[0][1])) < calls.index(
        (first_select, next(params for sql, params in calls if sql == first_select))
    )
    assert lock_calls[0][1]["namespace"] == lock_calls[1][1]["namespace"]
    assert lock_calls[0][1]["key"] != lock_calls[1][1]["key"]


def test_get_user_id_commits_principal_before_business_work(tmp_path):
    """Вторая сессия видит principal, пока первая продолжает долгую бизнес-операцию."""
    engine = _engine(tmp_path / "early-commit.db")
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    first = Session()
    second = Session()

    get_user_id(_principal("expert", "Эксперт"), session=first)
    count = second.execute(text(
        "SELECT COUNT(*) FROM loophole_principal WHERE username = 'expert'"
    )).scalar_one()

    first.close()
    second.close()
    engine.dispose()
    assert count == 1


def test_existing_duplicates_return_one_canonical_participant(session):
    """Старые дубли не дублируют участника; каноническое имя — самое свежее."""
    record_id = _record(session, "sha-duplicates")
    repo.add_record_decision(
        record_id, decided_by="expert", previous=None,
        decision="vulnerability", comment=None, source="queue", session=session,
    )
    session.execute(text(
        "INSERT INTO loophole_principal (username, display_name, created_at, updated_at) "
        "VALUES ('expert', 'Старое имя', '2026-01-01', '2026-01-02'), "
        "('expert', 'Новое имя', '2026-01-03', '2026-01-04')"
    ))

    assert repo.list_queue_participants(session=session) == [
        {"user_id": "expert", "name": "Новое имя"}
    ]

    authorization.touch_principal(_principal("expert", "Актуальное имя"), session=session)
    names = session.execute(text(
        "SELECT display_name FROM loophole_principal WHERE username = 'expert'"
    )).scalars().all()
    assert names == ["Актуальное имя", "Актуальное имя"]
    assert repo.list_queue_participants(session=session) == [
        {"user_id": "expert", "name": "Актуальное имя"}
    ]


# ── Отсутствие X-Authentik-Name: реальный HTTP-запрос ─────────────────────────
# Спека fix-verification-queue-review, требование «Отсутствие имени не затирает ФИО».
# access._HEADERS передают только X-Authentik-Username; web/auth.py в этом случае
# подставляет в CurrentUser.name логин — для principal это не имя.

def _display_names(session, username):
    return session.execute(text(
        "SELECT display_name FROM loophole_principal WHERE username = :u"
    ), {"u": username}).scalars().all()


def test_request_without_name_header_creates_principal_with_null_name(client, session):
    """Сценарий «Первый запрос без имени»: новый principal получает одну строку с
    display_name=NULL, а не с логином; повторный запрос дубль не создаёт; участник
    находится по логину."""
    access._access(session)
    repo.add_record_decision(_record(session, "sha-first-noname"), decided_by=access._USERNAME,
                             previous=None, decision="vulnerability", comment=None,
                             source="queue", session=session)
    session.commit()

    for _ in range(2):
        assert client.get("/api/loophole/contexts", headers=access._HEADERS).status_code == 200

    assert _display_names(session, access._USERNAME) == [None]
    assert [p for p in repo.list_queue_participants(session=session)
            if p["user_id"] == access._USERNAME] == [{"user_id": access._USERNAME, "name": None}]


def test_request_without_name_header_keeps_existing_display_name(client, session):
    """Сценарий «Заголовок отсутствует после известного ФИО»: сохранённое ФИО не
    заменяется логином, строка не перезаписывается (updated_at не меняется)."""
    access._access(session)
    session.execute(text(
        "INSERT INTO loophole_principal (username, display_name) VALUES (:u, 'Иванов И. И.')"
    ), {"u": access._USERNAME})
    session.commit()

    assert client.get("/api/loophole/contexts", headers=access._HEADERS).status_code == 200

    row = session.execute(text(
        "SELECT display_name, updated_at FROM loophole_principal WHERE username = :u"
    ), {"u": access._USERNAME}).one()
    assert row.display_name == "Иванов И. И." and row.updated_at is None
