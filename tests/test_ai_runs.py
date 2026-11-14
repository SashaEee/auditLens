"""Прогон ИИ-помощника не зависит от соединения (web/ai_runs.py).

14.11.2026 отчёт с презентацией дважды оборвался через секунды после того, как
вкладка ушла в фон: ответ жил в одном соединении. Теперь прогон идёт отдельной
задачей, соединение только читает его буфер. Здесь проверяется: буфер и
повторное подключение с нужного места, явная остановка (её не спутать с
обрывом), предел без слушателя, один отчёт на человека, остановка сервиса.

Сети, моделей и базы нет: поток событий подставной, сохранение перехвачено.
"""
import asyncio
import json
import os

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from bank_audit.web import ai_runs as R  # noqa: E402

BODY = "Отчёт. " * 200


def _ev(**d):
    return json.dumps(d, ensure_ascii=False)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    R._runs.clear()
    monkeypatch.setattr(R, "WATCH_EVERY_S", 0.02)
    monkeypatch.setattr(R, "ACK_WAIT_S", 0.05)
    yield
    R._runs.clear()


@pytest.fixture
def store(monkeypatch):
    """Хранилище вместо базы: что записано в журнал событий, историю и отчёты."""
    from bank_audit.web import app as A
    from bank_audit.web import notices, userdata
    got = {"events": [], "messages": [], "reports": [], "notices": [], "read": []}
    monkeypatch.setattr(userdata, "log_event", lambda u, k, p=None: got["events"].append((k, p)))
    monkeypatch.setattr(userdata, "add_message",
                        lambda sid, role, body, meta=None: got["messages"].append((role, body, meta)) or 1)
    monkeypatch.setattr(userdata, "parse_query_signals", lambda q: {})
    monkeypatch.setattr(userdata, "update_interests_from_query", lambda u, q: {})
    monkeypatch.setattr(userdata, "touch_user", lambda *a, **k: None)
    monkeypatch.setattr(userdata, "get_or_create_session", lambda u, sid, q: sid or 41)
    monkeypatch.setattr(userdata, "save_report",
                        lambda *a, **k: got["reports"].append(k["payload"]) or 7)
    monkeypatch.setattr(userdata, "count_reports", lambda u: 1)
    monkeypatch.setattr(userdata, "title_session_from_report", lambda *a: None)
    monkeypatch.setattr(notices, "notify",
                        lambda users, kind, **k: got["notices"].append((kind, k.get("link"), k.get("ref"))) or 1)
    monkeypatch.setattr(notices, "mark_read", lambda u, **k: got["read"].append(k.get("link")) or 1)
    monkeypatch.setattr(A, "_title_later", lambda *a, **k: asyncio.sleep(0))
    return got


class Gate:
    """Поток событий, который идёт по команде теста: step(n) выпускает n событий."""

    def __init__(self, items):
        self.items = list(items)
        self._sem = asyncio.Semaphore(0)
        self.closed = False

    def step(self, n=1):
        for _ in range(n):
            self._sem.release()

    async def gen(self):
        try:
            for it in self.items:
                await self._sem.acquire()
                yield it if isinstance(it, str) else json.dumps(it, ensure_ascii=False)
        finally:
            self.closed = True


async def _settle(n=6):
    for _ in range(n):
        await asyncio.sleep(0)


async def _read(run, after=0, limit=None):
    """Прочитать события прогона как клиент; limit — оборвать связь после стольких."""
    out = []
    sub = R.subscribe(run, after)
    try:
        async for ev in sub:
            out.append(json.loads(ev))
            if limit is not None and len(out) >= limit:
                break
    finally:
        await sub.aclose()
    return out


REPORT = [{"type": "route", "value": "report", "by": "model"}, {"type": "mode", "value": "deep"},
          {"type": "phase", "value": "planning"},
          {"type": "stage_status", "stage": "conductor", "label": "Разбираю вопрос"},
          {"type": "phase", "value": "research"},
          {"type": "progress", "stage": "research", "pages": 12, "sites": 3,
           "hosts": [["bank-a.example", 9]]},
          {"type": "report_title", "title": "Эквайринг: жалобы"},
          {"type": "text", "chunk": BODY},
          {"type": "phase", "value": "done"}, {"type": "done", "timings": {"plan": 5}}]


def _run(route="report", sid=41, user="anna", **kw):
    return R.Run(run_id=kw.pop("run_id", "r1"), username=user, session_id=sid,
                 question="эквайринг: жалобы клиентов", route=route, **kw)


def test_stamp_adds_number_and_second_without_breaking_json():
    assert json.loads(R._stamp('{"type": "done"}', 3, 12.34)) == {"type": "done", "_i": 3, "_t": 12.3}
    assert json.loads(R._stamp("{}", 0, 0)) == {"_i": 0, "_t": 0.0}
    assert R._stamp("не json", 1, 1) == "не json"
    long = _ev(type="text", chunk="абв {} \"x\" " * 50)
    assert json.loads(R._stamp(long, 9, 1.0))["chunk"] == json.loads(long)["chunk"]


def test_run_survives_disconnect_and_is_saved(store):
    """Главное: связь оборвалась посреди отчёта — прогон дособирается и
    сохраняется как обычно (отчёт, сообщение, итог ok); вернувшийся клиент
    получает продолжение с того события, на котором остановился."""
    from bank_audit.web import app as A

    async def main():
        gate = Gate(REPORT)
        run = _run()
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        reader = asyncio.create_task(_read(run, limit=5))     # run + session + 3 события, и обрыв
        gate.step(3)
        first = await reader
        assert [e["type"] for e in first] == ["run", "session", "route", "mode", "phase"]
        assert first[0]["run_id"] == "r1" and first[0]["state"] == "running"
        assert [e["_i"] for e in first[1:]] == [0, 1, 2, 3]
        await _settle()
        assert run.listeners == 0 and run.running and not gate.closed   # обрыв прогон не тронул
        gate.step(len(REPORT))                                 # прогон идёт дальше без слушателя
        await run.task
        assert run.state == "done" and run.report_id == 7 and run.title == "Эквайринг: жалобы"
        # вернулся: продолжение после события № 3 и итог
        rest = await _read(run, after=4)
        kinds = [e["type"] for e in rest]
        assert kinds[0] == "run" and rest[0]["state"] == "done" and rest[0]["from"] == 4
        assert kinds[1:4] == ["stage_status", "phase", "progress"]
        assert kinds[-3:] == ["report_saved", "done", "run_end"]
        assert rest[1]["_i"] == 4 and rest[-1]["state"] == "done" and rest[-1]["report_id"] == 7
        # с начала — весь ход целиком, как при первом показе
        full = await _read(run)
        assert [e["_i"] for e in full[1:-1]] == list(range(run.n_events))
        return run

    run = asyncio.run(main())
    end = [p for k, p in store["events"] if k == "ai_run_end"][-1]
    assert end["status"] == "ok" and end["run_id"] == "r1" and end["unattended"] is True
    assert "why" not in end
    assert store["reports"][-1]["status"] == "ok" and store["reports"][-1]["stop_reason"] is None
    assert store["messages"][-1][0] == "assistant" and store["messages"][-1][1].startswith("Отчёт.")
    assert run.acked is False


def test_explicit_stop_is_not_a_disconnect(store):
    """«Остановить» — отдельный запрос: прогон прекращается, сохраняет, что
    успел, и пишет причину. Слушатель получает итог «остановлен вами»."""
    from bank_audit.web import app as A

    async def main():
        gate = Gate(REPORT)
        run = _run()
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        reader = asyncio.create_task(_read(run))
        gate.step(8)                                           # дошли до текста отчёта
        await _settle(12)
        assert await R.stop_and_wait(run, "user") is True
        seen = await reader
        assert seen[-1] == {"type": "run_end", "state": "stopped", "why": "user", "report_id": 7,
                            "session_id": 41, "age_s": seen[-1]["age_s"]}
        assert gate.closed and run.state == "stopped"
        assert await R.stop_and_wait(run, "user") is False      # повторная остановка — не ошибка
        return run

    asyncio.run(main())
    end = [p for k, p in store["events"] if k == "ai_run_end"][-1]
    assert end["status"] == "stopped" and end["why"] == "user" and "unattended" not in end
    assert store["reports"][-1]["status"] == "stopped" and store["reports"][-1]["stop_reason"] == "user"
    assert store["messages"][-1][2]["stop_reason"] == "user"
    assert store["notices"] == []                               # сам остановил — напоминать не о чем


def test_stop_before_the_task_began_still_writes_the_outcome(store):
    """Остановка сразу после запуска (задача ещё не исполнялась): итог прогона
    всё равно записан — иначе заказ остался бы в журнале без конца."""
    from bank_audit.web import app as A

    async def main():
        gate = Gate(REPORT)
        run = _run()
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        assert R.stop(run, "switch") is True                    # до первого шага задачи
        await asyncio.wait({run.task}, timeout=1)
        assert run.state == "stopped" and run.why == "switch"

    asyncio.run(main())
    ends = [p for k, p in store["events"] if k == "ai_run_end"]
    assert len(ends) == 1 and ends[0]["status"] == "stopped" and ends[0]["why"] == "switch"


def test_idle_limit_stops_a_run_nobody_listens_to(store, monkeypatch):
    """Никто не слушает дольше предела — прогон останавливается, а человеку
    уходит уведомление: он этого не выбирал."""
    from bank_audit.web import app as A
    monkeypatch.setitem(R.IDLE_MAX_S, "report", 0.08)

    async def main():
        gate = Gate(REPORT)
        run = _run()
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        gate.step(8)
        # пока слушатель есть — предел не идёт, сколько бы ни прошло
        reader = asyncio.create_task(_read(run))
        await asyncio.sleep(0.2)
        assert run.running
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await _settle()
        assert run.listeners == 0 and run.idle_since is not None
        await asyncio.wait({run.task}, timeout=2)
        assert run.state == "stopped" and run.why == "idle"
        await _settle()
        return run

    run = asyncio.run(main())
    end = [p for k, p in store["events"] if k == "ai_run_end"][-1]
    assert end["status"] == "stopped" and end["why"] == "idle" and end["unattended"] is True
    kind, link, ref = store["notices"][-1]
    assert kind == "ai_cut" and link == "report:7" and ref["why"] == "idle" and ref["saved"] is True
    assert R.active("anna")[0]["why"] == "idle"                 # и строка на стартовой
    assert R.idle_limit(_run(route="answer")) == R.IDLE_MAX_S["answer"]


def test_old_client_disconnect_still_stops(store):
    """Вкладка со старым клиентом заново не подключится, а её «Остановить» —
    это обрыв соединения: для неё всё остаётся как было."""
    from bank_audit.web import app as A

    async def main():
        gate = Gate(REPORT)
        run = _run(detach=False)
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        reader = asyncio.create_task(_read(run, limit=4))
        gate.step(3)
        await reader
        await asyncio.wait({run.task}, timeout=1)
        assert run.state == "stopped" and run.why == "disconnect" and run.acked
        await asyncio.sleep(0.1)

    asyncio.run(main())
    assert [p for k, p in store["events"] if k == "ai_run_end"][-1]["why"] == "disconnect"
    assert store["notices"] == [] and R.active("anna") == []


def test_deck_after_report_is_built_without_a_listener(store, monkeypatch):
    """Презентацию просили в самом вопросе: она рисуется в том же прогоне после
    отчёта. Связь оборвалась на шаге презентации — файл всё равно собран и
    привязан к отчёту, а человеку уходит «отчёт готов»."""
    from bank_audit.ai import agent_files
    from bank_audit.web import app as A
    monkeypatch.setattr(agent_files, "claim",
                        lambda ids, u, sid=None: [{"id": i, "name": "Презентация.html", "size": 9}
                                                  for i in ids])
    monkeypatch.setattr(agent_files, "replace_markers", lambda body, files: body.replace("[[FILE:f1]]", "«Презентация.html»"))
    items = REPORT[:8] + [
        {"type": "stage_status", "stage": "deck", "label": "Рисую презентацию по отчёту", "estimate_s": 150},
        {"type": "text", "chunk": "\n\n## Презентация\n\n12 слайдов.\n\n[[FILE:f1]]\n"},
        {"type": "files", "ids": ["f1"]},
        {"type": "phase", "value": "done"}, {"type": "done"}]

    async def main():
        gate = Gate(items)
        run = _run()
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        reader = asyncio.create_task(_read(run, limit=11))      # обрыв на шаге «Рисую презентацию»
        gate.step(9)
        seen = await reader
        assert seen[-1]["stage"] == "deck"
        gate.step(len(items))
        await run.task
        await asyncio.sleep(0.15)                               # подтверждения нет — уходит уведомление
        return run

    run = asyncio.run(main())
    assert run.state == "done"
    payload = store["reports"][-1]
    assert payload["files"] == [{"id": "f1", "name": "Презентация.html", "size": 9}]
    assert "«Презентация.html»" in store["messages"][-1][1]
    assert [k for k, _ in [(k, p) for k, p in store["events"] if k == "ai_run_end"]] == ["ai_run_end"]
    assert store["notices"] == [("ai_ready", "report:7", {"what": "report", "name": "Эквайринг: жалобы"})]


def test_ack_cancels_the_reminder_and_clears_the_start_page_row(store):
    """Клиент подтвердил, что итог показан: уведомления нет, строки «отчёт
    готов — открыть» нет. Не подтвердил — есть и то и другое; открыл позже —
    уведомление гасится."""
    from bank_audit.web import app as A

    async def one(ack_now):
        R._runs.clear()
        gate = Gate(REPORT)
        run = _run()
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        gate.step(len(REPORT))
        await run.task
        if ack_now:
            R.ack(run)
        await asyncio.sleep(0.15)
        return run

    run = asyncio.run(one(True))
    assert store["notices"] == [] and R.active("anna") == []
    run = asyncio.run(one(False))
    assert [n[0] for n in store["notices"]] == ["ai_ready"]
    row = R.active("anna")[0]
    assert row["state"] == "done" and row["report_id"] == 7 and row["run_id"] == "r1"
    R.ack(run)
    assert store["read"] == ["report:7"] and R.active("anna") == []


def test_short_answer_finishes_too_but_does_not_ring_the_bell(store):
    """Короткий ответ тоже переживает обрыв (вернулся — ответ на месте), но в
    колокольчик о нём не пишем: это секунды, а не минуты работы."""
    from bank_audit.web import app as A
    quick = [{"type": "route", "value": "answer", "by": "model"}, {"type": "mode", "value": "quick"},
             {"type": "tool_call", "name": "Сюжеты жалоб"}, {"type": "text", "chunk": "Коротко."},
             {"type": "done"}]

    async def main():
        gate = Gate(quick)
        run = _run(route=None)
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        reader = asyncio.create_task(_read(run, limit=3))
        gate.step(2)
        await reader
        gate.step(len(quick))
        await run.task
        await asyncio.sleep(0.15)
        return run

    run = asyncio.run(main())
    assert run.state == "done" and run.route == "answer"        # маршрут уточнён событием потока
    assert store["messages"][-1][1] == "Коротко." and store["notices"] == []
    assert R.active("anna")[0]["route"] == "answer"


def test_shutdown_marks_runs_as_cut_by_service_update(store):
    """Перезапуск сервиса прогон обрывает — честно: причина «restart» в итоге
    прогона и в сохранённом, уведомление «оборван обновлением сервиса»."""
    from bank_audit.web import app as A
    from bank_audit.web import notices

    async def main():
        gate = Gate(REPORT)
        run = _run()
        R.start(run, A._persisting_stream(gate.gen(), "anna", 41, "вопрос", run=run))
        gate.step(5)                                            # до текста не дошли
        await _settle(12)
        assert await R.shutdown(timeout=2) == 1
        await _settle()
        return run

    run = asyncio.run(main())
    assert run.state == "stopped" and run.why == "restart"
    end = [p for k, p in store["events"] if k == "ai_run_end"][-1]
    assert end["status"] == "stopped" and end["why"] == "restart" and end["body_len"] == 0
    kind, link, ref = store["notices"][-1]
    assert (kind, link) == ("ai_cut", "chat:41") and ref["why"] == "restart" and ref["saved"] is False
    title = notices.title_of(kind, ref)
    assert title == "Отчёт «эквайринг: жалобы клиентов» оборван обновлением сервиса — соберите его заново"


def test_notice_titles():
    from bank_audit.web import notices
    assert notices.title_of("ai_ready", {"what": "report", "name": "Эквайринг"}) == "Отчёт «Эквайринг» готов"
    assert notices.title_of("ai_ready", {"what": "deck", "name": "x"}) == "Презентация по отчёту готова"
    assert notices.title_of("ai_cut", {"what": "report", "name": "Э", "why": "idle", "minutes": 20}) == \
        "Отчёт «Э» остановлен: за ним никто не следил дольше 20 минут"
    assert notices.title_of("ai_cut", {"what": "report", "name": "Э", "why": "failed"}) == \
        "Отчёт «Э»: собрать не удалось — попробуйте ещё раз"
    assert notices.KIND_GROUP["ai_ready"] == "access" and {"ai_ready", "ai_cut"} <= notices.NO_MAIL


# ── адреса: один отчёт на человека, смена глубины, подключение, остановка ────

def _user(name="anna"):
    from bank_audit.web.auth import CurrentUser
    return CurrentUser(username=name, name=name, authenticated=True)


@pytest.fixture
def api(store, monkeypatch):
    """Приложение с подставным потоком ответа: gates[вопрос] управляет прогоном."""
    from bank_audit.web import app as A
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setattr(A, "is_demo_mode_active", lambda: False)
    gates = {}

    def fake(question, history, **kw):
        g = gates[question] = Gate(
            [{"type": "route", "value": kw.get("route") or "answer", "by": "user"}] + REPORT[1:])
        g.kw = kw
        return g.gen()
    monkeypatch.setattr(A, "stream_analysis", fake)

    async def no_router(*a, **k):
        raise AssertionError("маршрут пришёл с запросом — диспетчер звать незачем")
    monkeypatch.setattr(A, "resolve_route", no_router)
    A.gates = gates
    return A


async def _ask(A, question, user="anna", **kw):
    kw.setdefault("route", "report")
    kw.setdefault("detach", True)
    return await A.ai_analyze(A.ChatRequest(question=question, history=[], **kw), _user(user))


def test_one_running_report_per_person(api, store):
    """Второй отчёт того же человека, пока идёт первый, не запускается: в ответе —
    какой отчёт идёт. Короткий ответ и отчёт другого человека это не задевает."""
    A = api

    async def main():
        r1 = await _ask(A, "первый")
        assert r1.status_code == 200
        r2 = await _ask(A, "второй")
        assert r2.status_code == 409
        busy = json.loads(r2.body)["busy"]
        assert busy["question"] == "первый" and busy["state"] == "running" and busy["session_id"] == 41
        assert "второй" not in A.gates                          # до модели дело не дошло
        assert [p["question"] for k, p in store["events"] if k == "ai_query"] == ["первый"]
        assert (await _ask(A, "коротко", route="answer")).status_code == 200
        assert (await _ask(A, "отчёт коллеги", user="pavel")).status_code == 200
        # первый окончен — второй можно
        run = R.running_reports("anna")[0]
        A.gates["первый"].step(len(REPORT))
        await run.task
        assert (await _ask(A, "второй")).status_code == 200
        await R.shutdown(timeout=1)

    asyncio.run(main())


def test_new_request_in_the_same_talk_stops_the_previous_run(api, store):
    """Смена глубины на ходу и «Собрать заново» останавливают прежний прогон того
    же разговора — даже если запрос клиента «остановить» не дошёл."""
    A = api

    async def main():
        await _ask(A, "вопрос", session_id=41)
        first = R.running_in_session("anna", 41)[0]
        A.gates["вопрос"].step(4)
        await _settle(12)
        r = await _ask(A, "вопрос", session_id=41, route="answer", resend=True)   # «Хватит короткого ответа»
        assert r.status_code == 200 and first.state == "stopped" and first.why == "switch"
        second = R.running_in_session("anna", 41)[0]
        assert second is not first and second.route == "answer"
        await _ask(A, "вопрос", session_id=41, fresh=True)                          # «Собрать заново»
        assert second.state == "stopped" and second.why == "redo"
        third = R.running_in_session("anna", 41)[0]
        assert A.gates["вопрос"].kw["fresh"] is True
        await _ask(A, "другой вопрос", session_id=41, route="answer")               # новый вопрос в том же разговоре
        assert third.why == "superseded"
        await R.shutdown(timeout=1)

    asyncio.run(main())
    whys = [p.get("why") for k, p in store["events"] if k == "ai_run_end"]
    assert whys[:3] == ["switch", "redo", "superseded"]
    asked = [p for k, p in store["events"] if k == "ai_query"]
    assert all(p["run_id"] and p["node"] for p in asked) and asked[0]["route"] == "report"


def test_reconnect_stop_and_ack_endpoints(api, store):
    """Подключение к прогону только своему; остановка — отдельным запросом;
    о прогоне, которого сервис не помнит, сказано, чем он кончился."""
    A = api

    async def main():
        await _ask(A, "вопрос")
        run = R.running_reports("anna")[0]
        A.gates["вопрос"].step(3)
        await _settle(12)
        listed = (await A.ai_runs_list(None, _user()))["runs"]
        assert [r["run_id"] for r in listed] == [run.run_id] and listed[0]["state"] == "running"
        assert (await A.ai_runs_list(None, _user("pavel")))["runs"] == []
        # чужой прогон: ни подключиться, ни остановить
        gone = await A.ai_run_stream(run.run_id, 0, _user("pavel"))
        assert gone.status_code == 404
        with pytest.raises(A.HTTPException):
            await A.ai_run_stop(run.run_id, A.AiRunStopIn(why="user"), _user("pavel"))
        assert run.running
        # свой: подключение с места
        resp = await A.ai_run_stream(run.run_id, 2, _user())
        it = resp.body_iterator
        first = json.loads(await it.__anext__())
        assert first["type"] == "run" and first["from"] == 2
        assert json.loads(await it.__anext__())["_i"] == 2
        await it.aclose()
        out = await A.ai_run_stop(run.run_id, A.AiRunStopIn(why="user"), _user())
        assert out["stopped"] is True and out["state"] == "stopped" and out["why"] == "user"
        assert (await A.ai_runs_list(None, _user()))["runs"] == []

    asyncio.run(main())


def test_run_unknown_after_restart_is_reported_honestly(api, store, monkeypatch):
    """Сервис перезапускался и прогона не помнит: по журналу видно, окончился он
    или оборван, — клиент получает ответ, а не тишину."""
    A = api
    rows = [{"kind": "ai_query", "payload": {"run_id": "old1", "session_id": 9, "question": "вопрос",
                                             "route": "report"}, "ts": 1}]
    monkeypatch.setattr(A, "q", lambda sql, params=None: rows)

    async def main():
        lost = (await A.ai_runs_list("old1", _user()))["mark"]
        assert lost["state"] == "stopped" and lost["why"] == "restart" and lost["session_id"] == 9
        resp = await A.ai_run_stream("old1", 0, _user())
        assert resp.status_code == 410 and json.loads(resp.body)["run"]["why"] == "restart"
        rows.append({"kind": "ai_run_end", "payload": {"run_id": "old1", "status": "ok"}, "ts": 2})
        assert (await A.ai_runs_list("old1", _user()))["mark"]["state"] == "done"
        rows.clear()
        assert (await A.ai_runs_list("old1", _user()))["mark"] is None
        assert (await A.ai_run_stream("old1", 0, _user())).status_code == 404

    asyncio.run(main())


def test_reconcile_after_hard_restart(api, store, monkeypatch):
    """Процесс убит без остановки: при запуске оборванные им прогоны получают
    итог в журнале, а ждавший отчёт человек — уведомление. Короткий ответ — без
    уведомления; прогон, который идёт сейчас, не трогаем."""
    A = api
    R._runs["live"] = _run(run_id="live")
    rows = [{"username": "anna", "payload": {"run_id": "a1", "session_id": 9, "question": "вопрос",
                                             "route": "report", "node": A._ai_node()}},
            {"username": "anna", "payload": {"run_id": "a2", "session_id": 10, "question": "коротко",
                                             "route": "answer", "node": A._ai_node()}},
            {"username": "anna", "payload": {"run_id": "live", "session_id": 11, "route": "report"}}]
    seen = {}

    def fake_q(sql, params=None):
        seen.update(params or {})
        return rows
    monkeypatch.setattr(A, "q", fake_q)
    assert A._ai_reconcile_lost() == 2
    assert seen["node"] == A._ai_node()
    ends = [p for k, p in store["events"] if k == "ai_run_end"]
    assert [(p["run_id"], p["status"], p["why"], p["mode"]) for p in ends] == \
        [("a1", "stopped", "restart", "deep"), ("a2", "stopped", "restart", None)]
    assert store["notices"] == [("ai_cut", "chat:9", {"what": "report", "name": "вопрос",
                                                      "why": "restart", "saved": False})]
