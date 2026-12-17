"""Постраничная выдача очередей ЦК КС: limit/offset у GET /queue и GET /queue/rejected.

Контракт (fix-verification-queue-review, «Legacy-лимит очереди без параметров»):
интерфейс явно запрашивает страницу QUEUE_PAGE_SIZE (30) записей; GET /queue без
``limit`` сохраняет legacy-предел 500, GET /queue/rejected без ``limit`` — 30;
``total`` — весь срез под теми же фильтрами без лимита, форма ответа прежняя.
Слои приёмки те же, что в test_queue_filters_search: репозиторий на in-memory SQLite,
параметры API через TestClient с реальной авторизацией (роль перечитывается из БД),
статическая проверка границы роли эндпоинтов. Контракт JSX — секция UI.
"""
from __future__ import annotations

import re
from datetime import date

from sqlalchemy import text

from bank_audit.loophole import repository as repo
from tests.loophole import test_record_verdict_authorization as access
from tests.loophole.test_queue_effective_verdict import _sql_of
from tests.loophole.test_queue_filters_search import (
    SRC,
    _between,
    _expert,
    _ids,
    _jsx,
    _manual,
    _norm,
    _record,
    _rejected,
    _snapshot_decision,
    _web,
)

session = access.session
client = access.client
API = "/api/loophole"
N = repo.QUEUE_PAGE_SIZE + 5            # 35: полная страница и хвост
LEGACY_LIMIT = 500                       # предел GET /queue без limit (до постраничной выдачи)
BIG = LEGACY_LIMIT + 5                   # 505: хвост за legacy-пределом


def _awaiting(session, n, *, headline="Запись", conf=None) -> list[int]:
    """n ожидающих записей подряд; record_id растёт — порядок «old» детерминирован."""
    return [_record(session, f"sha-pg-{i}", headline=headline,
                    conf=(0.5 + i / 1000 if conf == "distinct" else conf))
            for i in range(n)]


# ── Репозиторий: страница по умолчанию, разрезание порядка, total ─────────────

def test_explicit_page_limit_is_page_size_and_total_counts_whole_queue(session):
    """Явный limit=QUEUE_PAGE_SIZE (его передаёт интерфейс) — ровно 30 записей с начала
    порядка; total без лимита. Дефолт без limit — legacy-предел 500 (секция ниже)."""
    ids = _awaiting(session, N)
    page = repo.list_verification_queue(limit=repo.QUEUE_PAGE_SIZE, session=session)
    assert len(page) == repo.QUEUE_PAGE_SIZE == 30
    assert _ids(page) == ids[:repo.QUEUE_PAGE_SIZE]
    assert repo.count_verification_queue(session=session) == N
    assert len(repo.list_verification_queue(limit=1000, session=session)) == N


def test_pages_partition_server_order_without_gaps_or_overlaps(session):
    """Страницы подряд — разрезание выбранного порядка: склейка равна всей выборке
    под тем же порядком, пересечений нет; то же для сортировки по вероятности."""
    ids = _awaiting(session, N, conf="distinct")
    # «old» при пустом collected_at — по record_id; «conf» — выше вероятность (растёт с i).
    for sort, expected in (("old", ids), ("conf", ids[::-1])):
        whole = _ids(repo.list_verification_queue(sort=sort, limit=1000, session=session))
        pages = [_ids(repo.list_verification_queue(sort=sort, limit=10, offset=o, session=session))
                 for o in (0, 10, 20, 30)]
        assert [i for p in pages for i in p] == whole == expected
        assert [len(p) for p in pages] == [10, 10, 10, 5]


def test_offset_beyond_total_gives_empty_page_not_error(session):
    """Offset за концом выборки — пустая страница, total прежний; история и отклонённые
    режутся тем же способом."""
    _awaiting(session, 12)
    assert repo.list_verification_queue(offset=100, session=session) == []
    assert repo.count_verification_queue(session=session) == 12
    for i in range(7):
        _snapshot_decision(session, f"sha-pg-h{i}", decided_by="alpha",
                           research_id=100 + i, source=200 + i)
        _rejected(session, f"sha-pg-r{i}")
    history = repo.list_verification_queue(history=True, limit=4, offset=4, session=session)
    assert len(history) == 3 and repo.count_verification_queue(history=True, session=session) == 7
    # Решения по снимкам прикрепляются батчем к записям любой страницы, не только первой.
    assert all([d["decided_by"] for d in r["decisions"]] == ["alpha"] for r in history)
    rejected = repo.list_rejected_queue(limit=4, offset=4, session=session)
    assert len(rejected) == 3 and repo.count_rejected_queue(session=session) == 7
    assert repo.list_rejected_queue(offset=100, session=session) == []
    assert all(r["verdict_model"] == "manual" for r in rejected)


def test_filters_and_pages_compose_and_total_is_under_filters(session):
    """Страница режет уже отфильтрованную выборку; total — под фильтрами, а не по всей очереди."""
    for i in range(N):
        _record(session, f"sha-pg-c{i}", headline="кэшбэк за переводы")
    for i in range(7):
        _record(session, f"sha-pg-s{i}", headline="страховка")
    tail = repo.list_verification_queue(q_title="страховка", limit=4, offset=4, session=session)
    assert len(tail) == 3 and all("страховка" in r["headline"] for r in tail)
    assert repo.count_verification_queue(q_title="страховка", session=session) == 7
    assert len(repo.list_verification_queue(q_title="страховка", offset=7, session=session)) == 0
    assert repo.count_verification_queue(q_title="кэшбэк", session=session) == N


# ── API: GET /queue ───────────────────────────────────────────────────────────

def test_queue_api_explicit_page_and_explicit_window(client, session):
    """Страница интерфейса (limit=30) — 30 записей, total 35; явное окно — его хвост;
    offset за концом — пустая страница с прежним total; форма ответа прежняя."""
    _expert(session)
    ids = _awaiting(session, N)
    session.commit()
    data = client.get(f"{API}/queue", headers=access._HEADERS,
                      params={"limit": repo.QUEUE_PAGE_SIZE}).json()
    assert set(data) == {"records", "count", "total"}
    assert data["count"] == len(data["records"]) == 30 and data["total"] == N
    assert [r["record_id"] for r in data["records"]] == ids[:30]
    window = client.get(f"{API}/queue", headers=access._HEADERS,
                        params={"limit": 10, "offset": 30}).json()
    assert [r["record_id"] for r in window["records"]] == ids[30:]
    assert window["count"] == 5 and window["total"] == N
    beyond = client.get(f"{API}/queue", headers=access._HEADERS, params={"offset": 100}).json()
    assert beyond["records"] == [] and beyond["count"] == 0 and beyond["total"] == N
    whole = client.get(f"{API}/queue", headers=access._HEADERS,
                       params={"limit": 500, "sort": "old"}).json()
    assert [r["record_id"] for r in whole["records"]] == ids      # верхняя граница разрешена


def test_queue_api_pages_each_tab_with_filters(client, session):
    """Все четыре вкладки режутся одним параметром: «Очередь схем» (classification),
    «История проверки» (history) и фильтр периода — страница и total в своих срезах."""
    _expert(session)
    schemes = [_record(session, f"sha-pg-f{i}", classification="fraud_scheme", conf=0.9)
               for i in range(33)]
    for i in range(31):
        _manual(session, f"sha-pg-m{i}", decided_by="alpha", published_at="2026-12-10")
    session.commit()
    page2 = client.get(f"{API}/queue", headers=access._HEADERS,
                       params={"classification": "fraud_scheme", "limit": 30, "offset": 30}).json()
    assert [r["record_id"] for r in page2["records"]] == schemes[30:] and page2["total"] == 33
    hist = client.get(f"{API}/queue", headers=access._HEADERS,
                      params={"history": "true", "limit": 5, "offset": 29,
                              "period_from": "2026-12-01"}).json()
    assert len(hist["records"]) == 2 and hist["total"] == 31
    assert all(r["verdict_model"] == "manual" for r in hist["records"])   # проверенные, не ожидающие


def test_queue_api_rejects_out_of_range_limit_and_offset(client, session):
    """limit < 1, limit > 500 и отрицательный offset — 422 у обеих очередей, без records."""
    _expert(session)
    _awaiting(session, 3)
    _rejected(session, "sha-pg-x")
    session.commit()
    for path in ("/queue", "/queue/rejected"):
        for params in ({"limit": 0}, {"limit": 501}, {"offset": -1}, {"limit": "abc"}):
            denied = client.get(f"{API}{path}", headers=access._HEADERS, params=params)
            assert denied.status_code == 422, (path, params)
            assert "records" not in denied.json()
        ok = client.get(f"{API}{path}", headers=access._HEADERS, params={"limit": 500, "offset": 0})
        assert ok.status_code == 200


# ── Legacy-лимит GET /queue без limit: 500 записей, полный total ──────────────
# Спека fix-verification-queue-review, требование «Legacy-лимит очереди без параметров»:
# прежний клиент, не знающий о пагинации, получает до 500 записей (как до PR №18), а не
# одну страницу интерфейса; явный limit остаётся в границах 1–500.

def _bulk_awaiting(session, n, prefix="sha-legacy") -> list[int]:
    """n ожидающих записей одним executemany; record_id растёт с номером — порядок
    «old» детерминирован, как у _awaiting."""
    session.execute(text(
        "INSERT INTO loophole_record (sha256, title, is_loophole, verdict_model, classification, "
        "verdict_confidence, verdict_reason, status) VALUES (:sha, 'Запись', 1, 'model', "
        "'vulnerability', 0.5, 'причина', 'preliminary')"
    ), [{"sha": f"{prefix}-{i}"} for i in range(n)])
    ids = session.execute(text(
        "SELECT record_id FROM loophole_record WHERE sha256 LIKE :pattern ORDER BY record_id"
    ), {"pattern": f"{prefix}-%"}).scalars().all()
    assert len(ids) == n
    return ids


def test_repository_legacy_default_limit_is_500_and_explicit_limit_is_a_page(session):
    """Сценарии «Запрос прежнего клиента» и «Постраничный интерфейс» на уровне репозитория:
    без limit — 500 записей legacy-предела, а не страница; total полный; явный limit=30 —
    страница (хвост за 500 — на следующей); границы 1 и 500 отдают ровно столько."""
    ids = _bulk_awaiting(session, BIG)
    legacy = repo.list_verification_queue(session=session)
    assert len(legacy) == LEGACY_LIMIT and _ids(legacy) == ids[:LEGACY_LIMIT]
    assert repo.count_verification_queue(session=session) == BIG
    assert _ids(repo.list_verification_queue(limit=30, session=session)) == ids[:30]
    tail = repo.list_verification_queue(limit=30, offset=LEGACY_LIMIT, session=session)
    assert _ids(tail) == ids[LEGACY_LIMIT:]
    assert len(repo.list_verification_queue(limit=1, session=session)) == 1
    assert _ids(repo.list_verification_queue(limit=LEGACY_LIMIT, session=session)) == ids[:LEGACY_LIMIT]


def test_queue_api_legacy_client_without_limit_gets_500_of_505(client, session):
    """Сценарий «Запрос прежнего клиента»: GET /queue без limit при 505 записях — count=500,
    total=505, порядок и поля записей те же, что у явного limit=500; интерфейс с limit=30
    получает страницу при полном total; границы явного limit — 1 и 500, 501 — 422."""
    _expert(session)
    ids = _bulk_awaiting(session, BIG)
    session.commit()
    data = client.get(f"{API}/queue", headers=access._HEADERS).json()
    assert set(data) == {"records", "count", "total"}
    assert data["count"] == LEGACY_LIMIT and data["total"] == BIG
    assert [r["record_id"] for r in data["records"]] == ids[:LEGACY_LIMIT]
    assert all("raw_text" not in r for r in data["records"])
    explicit = client.get(f"{API}/queue", headers=access._HEADERS,
                          params={"limit": LEGACY_LIMIT}).json()
    assert explicit["records"] == data["records"] and explicit["total"] == BIG
    first = client.get(f"{API}/queue", headers=access._HEADERS, params={"limit": 30}).json()
    assert first["count"] == 30 and first["total"] == BIG
    assert [r["record_id"] for r in first["records"]] == ids[:30]
    assert client.get(f"{API}/queue", headers=access._HEADERS,
                      params={"limit": 1}).json()["count"] == 1
    assert client.get(f"{API}/queue", headers=access._HEADERS,
                      params={"limit": 501}).status_code == 422


# ── Копии между страницами: copy_ids по всему срезу ожидающей очереди ────────
# Спека fix-verification-queue-review, требование «Точные копии независимо от
# страницы»: связи считаются до limit/offset, поэтому копия с другой страницы
# доступна для массового решения; записи вне среза и уже проверенные — нет.

COPY = "Фрагмент текста записи, одинаковый у всех копий"      # ≥ 20 символов после нормализации


def _copies(session, n, prefix="sha-copy", **fields) -> list[int]:
    return [_record(session, f"{prefix}-{i}", snippet=COPY, **fields) for i in range(n)]


def _copy_links(ids) -> dict[int, list[int]]:
    """Ожидаемые связи: каждая запись среза ссылается на все остальные."""
    return {record_id: sorted(x for x in ids if x != record_id) for record_id in ids}


def test_awaiting_copies_link_across_the_page_boundary(session):
    """Сценарий «Копия на следующей странице»: у 31 ожидающей записи одного класса
    одинаковый фрагмент; страницы по 30 содержат связи друг с другом, включая границу
    30/31 — тридцатая ссылается на 31-ю, та — на все первые тридцать."""
    ids = _copies(session, 31)
    first = repo.list_verification_queue(limit=30, session=session)
    second = repo.list_verification_queue(limit=30, offset=30, session=session)
    assert _ids(first) == ids[:30] and _ids(second) == [ids[30]]
    expected = _copy_links(ids)
    for row in first + second:
        assert sorted(row["copy_ids"]) == expected[row["record_id"]]
    assert ids[30] in first[29]["copy_ids"] and ids[29] in second[0]["copy_ids"]


def test_copies_outside_the_filtered_slice_are_not_offered(session):
    """Сценарий «Копия не входит в фильтр»: тот же фрагмент у записи другого класса, вне
    фильтра периода и у уже проверенной записи не попадает в copy_ids ожидающей
    выборки; копия другого класса входит в связи, когда класс не фильтруется."""
    inside = _copies(session, 3, "sha-copy-in", published_at="2026-12-10")
    other_class = _record(session, "sha-copy-class", snippet=COPY, classification="fraud_scheme",
                          published_at="2026-12-10")
    _record(session, "sha-copy-outside", snippet=COPY, published_at="2026-11-01")   # вне периода
    _manual(session, "sha-copy-done", decided_by="alpha", snippet=COPY,
            published_at="2026-12-10")                                              # уже проверена
    window = {"limit": 30, "period_from": date(2026, 12, 1)}

    rows = repo.list_verification_queue(classification="vulnerability", session=session, **window)
    assert _ids(rows) == inside
    for row in rows:
        assert sorted(row["copy_ids"]) == _copy_links(inside)[row["record_id"]]
    whole = repo.list_verification_queue(session=session, **window)
    assert _ids(whole) == inside + [other_class]
    for row in whole:
        assert sorted(row["copy_ids"]) == _copy_links(inside + [other_class])[row["record_id"]]


def test_awaiting_copies_come_from_one_batch_query_and_only_for_the_awaiting_queue(session):
    """Копии ожидающей очереди — один батч-запрос полного отфильтрованного среза: тот же
    WHERE, что у выдачи, без LIMIT/OFFSET и без raw_text; история и отклонённые
    массового решения не делают и запроса копий не выполняют."""
    _copies(session, 3)
    _manual(session, "sha-copy-h", decided_by="alpha", snippet=COPY)
    _rejected(session, "sha-copy-r", snippet=COPY)
    copies_query = "SELECT record.record_id, record.snippet FROM"

    statements = _sql_of(session, lambda: repo.list_verification_queue(limit=30, session=session))
    copies = [statement for statement in statements if copies_query in statement]
    assert len(copies) == 1
    assert "LIMIT" not in copies[0] and "OFFSET" not in copies[0] and "raw_text" not in copies[0]
    assert "record.is_loophole = TRUE" in copies[0]            # срез ожидающей очереди

    filtered = _sql_of(session, lambda: repo.list_verification_queue(
        limit=30, classification="fraud_scheme", period_from=date(2026, 12, 1), session=session))
    copies = [statement for statement in filtered if copies_query in statement]
    assert len(copies) == 1
    # Те же условия, что у выдачи: период и тип записи (параметры — ? в qmark-стиле SQLite).
    assert "record.published_at >=" in copies[0] and "THEN 'not_confirmed' END) = ?" in copies[0]

    for call in (lambda: repo.list_verification_queue(history=True, session=session),
                 lambda: repo.list_rejected_queue(session=session)):
        assert not [statement for statement in _sql_of(session, call)
                    if "record.record_id, record.snippet" in statement]


# ── API: GET /queue/rejected ──────────────────────────────────────────────────

def test_rejected_queue_api_pages(client, session):
    """«Отклонено ЦК»: по умолчанию 30 из 35, окно — хвост, порядок pub_old режется так же."""
    _expert(session)
    rejected = [_rejected(session, f"sha-pg-j{i}", published_at=f"2026-12-{(i % 28) + 1:02d}")
                for i in range(N)]
    session.commit()
    data = client.get(f"{API}/queue/rejected", headers=access._HEADERS).json()
    assert set(data) == {"records", "count", "total"}
    assert data["count"] == 30 and data["total"] == N
    whole = client.get(f"{API}/queue/rejected", headers=access._HEADERS,
                       params={"sort": "pub_old", "limit": 100}).json()
    pages = [client.get(f"{API}/queue/rejected", headers=access._HEADERS,
                        params={"sort": "pub_old", "limit": 30, "offset": o}).json() for o in (0, 30)]
    assert [r["record_id"] for p in pages for r in p["records"]] == [r["record_id"] for r in whole["records"]]
    assert [p["count"] for p in pages] == [30, 5] and set(rejected) == {r["record_id"] for r in whole["records"]}
    assert all("raw_text" not in r for p in pages for r in p["records"])


# ── Граница роли: параметры страницы не обходят require_role ───────────────────

def test_queue_endpoints_pass_limit_and_offset_after_role_gate():
    """Статически: в обоих эндпоинтах require_role стоит раньше обращения к репозиторию,
    а limit/offset уходят в репозиторий именованными аргументами."""
    source = _web()
    for route, call in (("/queue", "repo.list_verification_queue("), ("/queue/rejected", "repo.list_rejected_queue(")):
        m = re.search(r'@router\.get\("' + re.escape(route) + r'"\)(.*?)(?=@router\.|\Z)', source, re.DOTALL)
        assert m, route
        body = re.sub(r"\s+", "", m.group(1))
        gate = body.index('authorization.require_role(user_id,authorization.ROLE_CCKS_EXPERT')
        assert gate < body.index(call), route
        after_call = body[body.index(call):]
        assert "limit=limit,offset=offset" in after_call[:200], route

# ── Контракт JSX: страница в loadQueue, сброс, опустевшая страница, листалка ──

LOOPHOLE_CSS = SRC / "static" / "loophole.css"


def test_load_queue_sends_one_page_with_offset_by_current_page():
    """loadQueue запрашивает одну страницу: limit = QUEUE_PAGE_SIZE (30, как у
    репозитория), offset — по текущей странице из ref; окно добавляется после
    фильтров, сигнатура и зависимости callback прежние."""
    source = _jsx()
    assert "const QUEUE_PAGE_SIZE = 30;" in source and repo.QUEUE_PAGE_SIZE == 30
    body = _norm(_between(source, "const loadQueue = useCallback(async () => {", "}, []);"))
    assert 'params.set("limit",String(QUEUE_PAGE_SIZE));' in body
    assert 'params.set("offset",String(queuePageRef.current*QUEUE_PAGE_SIZE));' in body
    assert body.index('params.set("participant"') < body.index('params.set("limit"')


def test_empty_page_beyond_total_steps_back_to_last_non_empty():
    """Страница за концом выборки (решили последнюю запись последней страницы) не
    показывается как «разобрана» посреди очереди: уходим на последнюю непустую
    и перечитываем; пустая первая страница остаётся честным пустым состоянием."""
    body = _norm(_between(_jsx(), "const loadQueue = useCallback(async () => {", "}, []);"))
    last = _norm("const lastPage = Math.max(0, Math.ceil(nextTotal / QUEUE_PAGE_SIZE) - 1);")
    guard = "if(!nextRecords.length&&lastPage<queuePageRef.current){"
    assert last in body and guard in body
    assert body.index(last) < body.index(guard) < body.index("setQueueRecords(nextRecords);")
    tail = body[body.index(guard):][:300]
    assert "queuePageRef.current=lastPage;setQueuePage(lastPage);loadQueue();return;" in tail
    # Защита от цикла: перезапрос только на страницу строго раньше текущей — при
    # разошедшихся подсчёте и выдаче (total непустой, окно пустое) запросов больше нет.
    assert "lastPage<queuePageRef.current" in guard


def test_page_resets_when_selection_changes_but_not_after_decision():
    """Смена выборки — фильтры, режим истории, вкладка, порядок — начинается с первой
    страницы; решение по записи перечитывает текущую страницу, не сбрасывая её."""
    source = _jsx()
    assert "const resetQueuePage = () => { queuePageRef.current = 0; setQueuePage(0); };" in source
    for start, end in (
        ("const applyQueueFilters = (patch) => {", "const resetQueueFilters = "),
        ("const toggleQueueHistory = () => {", "const openContext = (id) => {"),
        ("const pickQueueSort = (value) => {", "const queuePages = "),
    ):
        assert "resetQueuePage();loadQueue();" in _norm(_between(source, start, end)), start
    ctx = _norm(_between(source, "const openContext = (id) => {", 'if (id === "admin") {'))
    assert "setView(id);resetQueuePage();loadQueue();return;" in ctx
    commit = _norm(_between(source, "const commit = async () => {", "const timer = setTimeout("))
    assert "loadQueue();" in commit and "resetQueuePage" not in commit


def test_queue_pager_is_under_list_and_clamps_to_pages():
    """Листалка: под списком в lp-qlist, только когда страниц больше одной; «Назад»
    заблокирован на первой, «Далее» — на последней и во время загрузки; переход
    ограничен числом страниц и открывает первую запись новой страницы; CSS прижимает
    её к низу прокручиваемого списка."""
    source = _jsx()
    raw = _between(source, 'className="lp-card lp-qlist"', "</section>")
    assert "queuePages > 1 && (" in raw
    assert raw.index("queueList.map(r => {") < raw.index("<nav") < raw.index("</nav>")   # после списка
    pager = _between(raw, "<nav", "</nav>")
    for fragment in ('className="lp-qpager"', 'aria-label="Страницы очереди"', ">Назад</button>",
                     ">Далее</button>", "Загружаем…",
                     "Страница ${fmtInt(queuePage + 1)} из ${fmtInt(queuePages)}",
                     'disabled={queueLoading || queuePage === 0}',
                     'disabled={queueLoading || queuePage >= queuePages - 1}',
                     "onClick={() => goQueuePage(queuePage - 1)}",
                     "onClick={() => goQueuePage(queuePage + 1)}", 'aria-live="polite"'):
        assert fragment in pager, fragment
    assert _norm("const queuePages = Math.max(1, Math.ceil(queueTotal / QUEUE_PAGE_SIZE));") in _norm(source)
    go = _norm(_between(source, "const goQueuePage = (page) => {", "const queueTargetRow = "))
    assert "Math.max(0,Math.min(queuePages-1,page))" in go
    assert "queuePageRef.current=next;setQueuePage(next);setQueueSelectedId(null);loadQueue();" in go
    css = LOOPHOLE_CSS.read_text(encoding="utf-8")
    assert re.search(r"\.lp-qpager\s*\{[^}]*position:\s*sticky;[^}]*bottom:\s*0;", css)
