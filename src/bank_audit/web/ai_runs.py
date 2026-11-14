"""Прогоны ИИ-помощника, которые не зависят от соединения.

ЗАЧЕМ. Ответ помощника жил в одном соединении: устройство уснуло, экран
заблокировался, телефон увёл браузер в фон, страницу перезагрузили — сервер
отменял генератор, и отчёт на четыре–семь минут пропадал (14.11.2026 так дважды
подряд оборвался отчёт с презентацией: через 92 и через 19 секунд).

КАК. Прогон идёт отдельной задачей и складывает события в буфер. Ответ на
запрос только читает буфер: с начала или с того события, на котором клиент
остановился. Разрыв соединения прогон не трогает; остановить его можно только
явно — запросом «Остановить», сменой глубины ответа, новым вопросом в том же
разговоре, сторожем (никто не слушает дольше предела) или остановкой сервиса.

Состояние прогона (`Run`) передаётся ЯВНО — в сохраняющий поток и в задачи
реестра. На contextvars здесь опираться нельзя: шаги генераторов исполняются с
копиями контекста (см. research/gptr/runstate.py).

Реестр живёт в памяти процесса: приложение — один процесс. Перезапуск обрывает
прогоны; `shutdown()` помечает их причиной «restart», чтобы человеку было честно
сказано, что отчёт оборван обновлением сервиса.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import AsyncIterator

log = logging.getLogger(__name__)


def _env_s(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.getenv(name, "") or default))
    except ValueError:
        return default


# Сколько прогон живёт без единого слушателя. Отчёт с презентацией в запросе
# обычно укладывается в 6–12 минут; двадцать — запас вдвое к обычному долгому
# прогону. Дольше — почти наверняка зависание, а ждать результат некому.
# Короткий ответ идёт меньше минуты: пяти минут хватает с запасом.
IDLE_MAX_S = {"report": _env_s("AI_RUN_IDLE_REPORT_S", 1200),
              "deck": _env_s("AI_RUN_IDLE_REPORT_S", 1200),
              "answer": _env_s("AI_RUN_IDLE_ANSWER_S", 300),
              "reply": _env_s("AI_RUN_IDLE_ANSWER_S", 300)}
WATCH_EVERY_S = 5.0          # как часто сторож смотрит на слушателей
ACK_WAIT_S = 30.0            # сколько ждём подтверждения «итог увидели» до уведомления
KEEP_BUFFER_S = 15 * 60      # готовый прогон отдаёт буфер ещё столько (быстрое возвращение)
KEEP_RECORD_S = 12 * 3600    # запись о прогоне без буфера: для строки «отчёт готов — открыть»
STOP_WAIT_S = 10.0           # сколько ждём, пока остановленный прогон сохранит, что успел
LONG_ROUTES = ("report", "deck")       # о таких итогах говорим в колокольчике
# причины остановки, о которых человеку надо сказать: он их не выбирал
UNASKED = ("idle", "restart")


@dataclass(eq=False)
class Run:
    """Один прогон. Всё, что о нём нужно знать реестру, потоку ответа и
    сохранению, лежит здесь и передаётся явно."""
    run_id: str
    username: str
    session_id: int | None
    question: str
    route: str | None = None           # чем отвечаем: уточняется событием route
    detach: bool = True                # клиент умеет подключаться заново (иначе обрыв = остановка)
    state: str = "running"             # running | done | stopped | failed
    why: str | None = None             # user | switch | redo | superseded | idle | restart | disconnect
    status: str | None = None          # итог сохранения: ok | stopped | failed
    report_id: int | None = None
    title: str | None = None
    events: list[str] = field(default_factory=list)
    n_events: int = 0                  # сколько событий было всего (буфер может быть сброшен)
    started: float = field(default_factory=time.monotonic)
    started_at: float = field(default_factory=time.time)
    ended: float | None = None
    listeners: int = 0
    idle_since: float | None = None    # с какого момента никто не слушает
    acked: bool = False                # клиент подтвердил, что итог увиден
    told: tuple | None = None          # уведомление, которое ушло в колокольчик: (вид, ссылка)
    task: asyncio.Task | None = field(default=None, repr=False)
    _tick: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _side: list = field(default_factory=list, repr=False)
    _begun: bool = field(default=False, repr=False)    # задача прогона уже исполняется
    _stop: bool = field(default=False, repr=False)     # остановить при первой возможности

    @property
    def running(self) -> bool:
        return self.state == "running"

    def age_s(self) -> float:
        return round((self.ended or time.monotonic()) - self.started, 1)

    def public(self) -> dict:
        """Что о прогоне знает клиент."""
        return {"run_id": self.run_id, "session_id": self.session_id, "question": self.question,
                "route": self.route, "state": self.state, "why": self.why,
                "age_s": self.age_s(), "report_id": self.report_id, "title": self.title,
                "started_at": round(self.started_at), "idle_max_s": int(idle_limit(self))}


_runs: dict[str, Run] = {}


def idle_limit(run: Run) -> float:
    return IDLE_MAX_S.get(run.route or "", IDLE_MAX_S["answer"])


def get(run_id: str, username: str | None = None) -> Run | None:
    """Прогон по номеру; чужой прогон не отдаём."""
    run = _runs.get(run_id or "")
    if run is None or (username is not None and run.username != username):
        return None
    return run


def _stamp(ev: str, i: int, t: float) -> str:
    """Дописать в событие его номер и секунду прогона. Клиент по номеру просит
    продолжение после обрыва, по секунде ставит шаги на место при повторном показе."""
    s = ev.rstrip()
    if not (s.startswith("{") and s.endswith("}")):
        return ev
    sep = "" if s[:-1].rstrip().endswith("{") else ","
    return f'{s[:-1]}{sep}"_i":{i},"_t":{t:.1f}}}'


def _push(run: Run, ev: str) -> None:
    if len(ev) < 600:                  # маршрут — короткое событие; длинные не разбираем
        try:
            d = json.loads(ev)
            if isinstance(d, dict) and d.get("type") == "route" and d.get("value"):
                run.route = str(d["value"])
        except ValueError:
            pass
    run.events.append(_stamp(ev, run.n_events, time.monotonic() - run.started))
    run.n_events += 1
    _wake(run)


def _wake(run: Run) -> None:
    tick, run._tick = run._tick, asyncio.Event()
    tick.set()


def start(run: Run, gen: AsyncIterator[str]) -> Run:
    """Запустить прогон отдельной задачей. gen — поток событий (строки JSON)."""
    prune()
    run.idle_since = time.monotonic()
    _runs[run.run_id] = run
    run.task = asyncio.create_task(_drive(run, gen), name=f"ai-run-{run.run_id}")
    run._side.append(asyncio.create_task(_watch(run), name=f"ai-run-watch-{run.run_id}"))
    return run


async def _drive(run: Run, gen: AsyncIterator[str]) -> None:
    """Исполняет прогон до конца, что бы ни происходило с соединениями."""
    run._begun = True
    try:
        async for ev in gen:
            _push(run, ev)
            if run._stop:              # остановили раньше, чем задача успела начаться
                raise asyncio.CancelledError()
        run.state = {"ok": "done", "failed": "failed", "stopped": "stopped"}.get(
            run.status or "ok", "done")
    except asyncio.CancelledError:
        # остановка: человек, сторож, новый вопрос, остановка сервиса. Причину
        # поставил тот, кто отменял; без причины отменяет только закрытие цикла.
        run.state = "stopped"
        run.why = run.why or "restart"
    except Exception:  # noqa: BLE001 — сбой прогона не должен уйти в никуда
        log.exception("[ai_runs] прогон %s упал", run.run_id)
        run.state = "failed"
    finally:
        try:
            # поток мог остаться на yield (остановка между событиями): закрываем,
            # чтобы он сохранил, что успел, и записал итог прогона
            await gen.aclose()
        except BaseException:  # noqa: BLE001
            log.debug("[ai_runs] закрытие потока %s", run.run_id, exc_info=True)
        run.ended = time.monotonic()
        if not run.detach:
            run.acked = True           # вкладка со старым клиентом итог не подтверждает
        _wake(run)
    log.info("[ai_runs] %s: %s%s за %.0f с, слушателей %d", run.run_id, run.state,
             f" ({run.why})" if run.why else "", run.age_s(), run.listeners)
    try:
        if run.state == "stopped" and run.why in UNASKED:
            await tell(run)                      # подтверждения ждать не от кого
        elif run.state in ("done", "failed"):
            run._side.append(asyncio.create_task(_tell_later(run)))
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001
        log.warning("[ai_runs] уведомление о прогоне %s не отправлено", run.run_id, exc_info=True)


async def _watch(run: Run) -> None:
    """Сторож: прогон, который никто не слушает дольше предела, останавливается."""
    while run.running:
        await asyncio.sleep(WATCH_EVERY_S)
        if (run.running and run.listeners == 0 and run.idle_since is not None
                and time.monotonic() - run.idle_since > idle_limit(run)):
            log.warning("[ai_runs] %s: никто не слушает %.0f с — останавливаю",
                        run.run_id, time.monotonic() - run.idle_since)
            stop(run, "idle")
            return


def stop(run: Run, why: str) -> bool:
    """Остановить прогон. Сохранение того, что успело прийти, делает сам поток
    (его finally). Возвращает False, если прогон уже окончен."""
    if not run.running or run.task is None or run.task.done():
        return False
    run.why = run.why or why
    run._stop = True
    # Задачу, которая ещё не начала исполняться, отменять нельзя: её тело не
    # выполнится вовсе, и итог прогона не запишется. Она остановится сама после
    # первого события.
    if run._begun:
        run.task.cancel()
    return True


async def stop_and_wait(run: Run, why: str, timeout: float | None = None) -> bool:
    """Остановить и дождаться, пока прогон сохранит, что успел."""
    stopped = stop(run, why)
    if run.task is not None and not run.task.done():
        await asyncio.wait({run.task}, timeout=STOP_WAIT_S if timeout is None else timeout)
    return stopped


async def subscribe(run: Run, after: int = 0) -> AsyncIterator[str]:
    """Читать события прогона, начиная с номера `after`: сначала накопленные,
    потом новые по мере появления. Обрыв чтения прогон не останавливает."""
    run.listeners += 1
    run.idle_since = None
    try:
        gone = run.n_events - len(run.events)      # сколько событий сброшено вместе с буфером
        i = max(0, int(after or 0))
        yield json.dumps({"type": "run", "run_id": run.run_id, "state": run.state,
                          "age_s": run.age_s(), "from": i, "route": run.route,
                          "session_id": run.session_id}, ensure_ascii=False)
        while True:
            tick = run._tick
            while i - gone < len(run.events):
                if i >= gone:
                    yield run.events[i - gone]
                i += 1
            if not run.running:
                yield json.dumps({"type": "run_end", "state": run.state, "why": run.why,
                                  "report_id": run.report_id, "session_id": run.session_id,
                                  "age_s": run.age_s()}, ensure_ascii=False)
                return
            await tick.wait()
    finally:
        run.listeners -= 1
        if run.listeners <= 0:
            run.listeners = 0
            run.idle_since = time.monotonic()
            # вкладка со старым клиентом заново не подключится: обрыв для неё — остановка
            if not run.detach and run.running:
                stop(run, "disconnect")


def running_reports(username: str) -> list[Run]:
    return [r for r in _runs.values()
            if r.username == username and r.running and r.route == "report"]


def running_in_session(username: str, session_id: int | None) -> list[Run]:
    if not session_id:
        return []
    return [r for r in _runs.values()
            if r.username == username and r.running and r.session_id == session_id]


def active(username: str) -> list[dict]:
    """Что показать человеку при возвращении: прогоны, которые ещё идут, и
    окончившиеся, итог которых он не видел (новые сверху)."""
    prune()
    rows = [r for r in _runs.values() if r.username == username
            and (r.running or (not r.acked and (r.state in ("done", "failed") or r.why in UNASKED)))]
    rows.sort(key=lambda r: r.started_at, reverse=True)
    return [r.public() for r in rows]


def ack(run: Run) -> None:
    """Клиент увидел итог: строка на стартовой и уведомление больше не нужны."""
    run.acked = True
    if run.told:
        told, run.told = run.told, None
        try:
            from . import notices
            notices.mark_read(run.username, link=told[1])
        except Exception:  # noqa: BLE001
            log.debug("[ai_runs] отметка уведомления", exc_info=True)


def prune() -> None:
    """Старые записи — прочь; у давно готовых прогонов освобождаем буфер."""
    now = time.monotonic()
    for rid, r in list(_runs.items()):
        if r.running or r.ended is None:
            continue
        if now - r.ended > KEEP_RECORD_S:
            _runs.pop(rid, None)
        elif r.events and r.listeners == 0 and now - r.ended > KEEP_BUFFER_S:
            r.events = []


# ── уведомление в колокольчик ───────────────────────────────────────────────

def notice_for(run: Run) -> tuple[str, str, dict] | None:
    """(вид, ссылка, данные) уведомления об итоге прогона или None, если
    говорить не о чем: короткие ответы и остановки по желанию человека."""
    if run.route not in LONG_ROUTES:
        return None
    what = "deck" if run.route == "deck" else "report"
    name = run.title or run.question
    link = f"report:{run.report_id}" if run.report_id else (
        f"chat:{run.session_id}" if run.session_id else None)
    if run.state == "done":
        return "ai_ready", link, {"what": what, "name": name}
    if run.state == "failed":
        return "ai_cut", link, {"what": what, "name": name, "why": "failed"}
    if run.state == "stopped" and run.why in UNASKED:
        return "ai_cut", link, {"what": what, "name": name, "why": run.why,
                                "minutes": int(idle_limit(run) // 60), "saved": bool(run.report_id)}
    return None


async def tell(run: Run) -> None:
    """Сказать в колокольчике, чем кончился прогон, которого человек не дождался."""
    if run.acked or run.told:
        return
    n = notice_for(run)
    if not n:
        return
    kind, link, ref = n
    from . import notices
    if await asyncio.to_thread(notices.notify, [run.username], kind, link=link, ref=ref):
        run.told = (kind, link)


async def _tell_later(run: Run) -> None:
    """Итог пришёл — ждём, не подтвердит ли клиент, что человек его видит.
    Подключённое соединение не довод: вкладка в фоне держит его, но не читает."""
    await asyncio.sleep(ACK_WAIT_S)
    await tell(run)


async def shutdown(timeout: float = 8.0) -> int:
    """Сервис останавливается: идущие прогоны сохраняют, что успели, с причиной
    «restart» — человеку будет сказано, что отчёт оборван обновлением сервиса."""
    live = [r for r in _runs.values() if r.running and r.task is not None]
    for r in live:
        stop(r, "restart")
    tasks = {r.task for r in live if r.task is not None and not r.task.done()}
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)
    for r in _runs.values():
        for t in r._side:
            if not t.done():
                t.cancel()
    return len(live)
