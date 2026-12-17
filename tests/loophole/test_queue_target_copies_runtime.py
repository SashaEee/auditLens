"""Очередь ЦК КС на реальном JSX в Chromium: цель «Решить в очереди» из каталога,
копии между страницами и отмена устаревшего живого поиска.

Спека: docs/loophole/openspec/changes/fix-verification-queue-review — требования
«Неподменяемый идентификатор записи из каталога», «Точные копии независимо от
страницы» и «Отмена устаревшего живого поиска». API подменено заглушкой, которая
пишет каждый запрос в window.__calls: очередь постраничная (limit/offset по 30),
copy_ids заглушка считает по всему срезу, как сервер после исправления. Таймеры
приложения управляются часами Playwright (page.clock): debounce 350 мс и отложенное
решение 10 с продвигаются только командой теста.
"""
from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from tests.loophole import test_vulnerabilities_redesign_ui as ui

browser = ui.browser

CONTEXTS = [
    {"id": "catalog", "title": "Общая база"},
    {"id": "queue", "title": "Очередь лазеек"},
    {"id": "queue_schemes", "title": "Очередь схем"},
]
SUMMARY = {
    "totals": {"total": 40, "vulnerability": 35, "fraud_scheme": 0, "not_confirmed": 5,
               "awaiting": 31, "awaiting_vulnerability": 31, "awaiting_fraud_scheme": 0,
               "new_7d": 3, "new_prev_7d": 2, "rejected": 0},
    "facets": {"types": {"vulnerability": 35, "fraud_scheme": 0, "not_confirmed": 5,
                         "confirmed": 35, "all": 40},
               "awaiting": 31, "banks": [{"slug": "sberbank", "count": 35}]},
}

# Запись базы №1 — цель «Решить в очереди»; очередь — записи №2000+ (первые страницы).
# targetAt ставит запись №1 на указанное место очереди (null — вне среза очереди);
# copies — «номер строки очереди → номера строк-копий» (копия может быть на другой
# странице); content — ответ /records/{id}/content для цели: slow (ждёт
# window.__releaseContent()), network, 403, 404; иначе — «серверное» состояние
# window.__targetAwaiting.
STUB = r"""
window.__calls = [];
window.__cfg = %(cfg)s;
const CONTEXTS = %(contexts)s, SUMMARY = %(summary)s;
const J = (v, s = 200) => new Response(JSON.stringify(v), {status: s, headers: {"Content-Type": "application/json"}});
URL.createObjectURL = () => "blob:x"; URL.revokeObjectURL = () => {};
navigator.sendBeacon = (url) => { window.__calls.push({method: "BEACON", url}); return true; };
const BASE = {url: "https://forum.example/t/1", domain: "forum.example", bank_slug: "sberbank",
  classification: "vulnerability", is_loophole: true, verdict_confidence: 0.9,
  verdict_reason: "Комментарий классификатора", verdict_model: "gpt", status: "preliminary",
  content_status: "full", published_at: "2026-09-20T10:00:00+03:00",
  collected_at: "2026-09-20T12:00:00+03:00", awaiting: true, reviewed: false, copy_ids: []};
const TARGET = Object.assign({}, BASE, {record_id: 1, title: "Лазейка из базы",
  snippet: "Фрагмент обсуждения: Лазейка из базы", copy_ids: []});
(window.__cfg.targetCopies || []).forEach(n => TARGET.copy_ids.push(2000 + n));
const COUNT = window.__cfg.queueMany || 31;
const ROWS = Array.from({length: COUNT}, (_, i) => Object.assign({}, BASE, {record_id: 2000 + i,
  title: "Лазейка " + (i + 1), snippet: "Фрагмент обсуждения: Лазейка " + (i + 1), copy_ids: []}));
Object.keys(window.__cfg.copies || {}).forEach(k => {
  ROWS[+k].copy_ids = window.__cfg.copies[k].map(n => 2000 + n);
});
const QUEUE = window.__cfg.targetAt == null ? ROWS
  : ROWS.slice(0, window.__cfg.targetAt).concat([TARGET], ROWS.slice(window.__cfg.targetAt));
window.__targetAwaiting = window.__cfg.targetAwaiting !== false;
window.fetch = async (input, init = {}) => {
  const url = String(input), method = (init.method || "GET").toUpperCase();
  let body = null; try { body = init.body ? JSON.parse(init.body) : null; } catch (e) { body = init.body; }
  window.__calls.push({method, url, body});
  const cfg = window.__cfg;
  if (url.endsWith("/contexts")) return J({contexts: CONTEXTS, capabilities: {can_mark_verdict: true}});
  if (url.endsWith("/banks")) return J({banks: ["sberbank"]});
  if (url.includes("/catalog/summary")) return J(SUMMARY);
  if (url.includes("/api/loophole/catalog")) return J({records: [TARGET], total: 1});
  if (url.includes("/queue/participants")) return J({participants: []});
  if (url.includes("/queue")) {
    if (cfg.queueEmpty) return J({records: [], count: 0, total: 0});
    const q = new URLSearchParams(url.split("?")[1] || "");
    const qx = (q.get("q_text") || "").trim().toLowerCase();
    const rows = QUEUE.filter(r => !qx || (r.snippet || "").toLowerCase().includes(qx));
    const limit = +(q.get("limit") || 500), offset = +(q.get("offset") || 0);
    const page = rows.slice(offset, offset + limit);
    return J({records: page, count: page.length, total: rows.length});
  }
  const parts = url.split("/records/")[1];
  if (parts && parts.split("/")[1] === "content") {
    const id = +parts.split("/")[0];
    const mode = cfg.content && cfg.content[id];
    if (mode === "slow") await new Promise(resolve => { window.__releaseContent = resolve; });
    if (mode === "network") throw new TypeError("Failed to fetch");
    if (mode === 403 || mode === 404) return J({detail: "нет"}, mode);
    const row = QUEUE.find(r => r.record_id === id) || (id === 1 ? TARGET
      : Object.assign({}, BASE, {record_id: id, title: "Запись " + id}));
    // Запись №1: состояние — «серверное»; copy_ids общего detail шире очереди.
    // reviewOnSecondContent: пока эксперт открывал очередь, запись решили в другом окне
    // (первый запрос — карточка каталога, второй — цель «Решить в очереди»).
    if (cfg.reviewOnSecondContent && (window.__contentAsks = (window.__contentAsks || 0) + 1) >= 2) {
      window.__targetAwaiting = false;
    }
    const awaiting = id === 1 ? window.__targetAwaiting : true;
    return J(Object.assign({}, row, {awaiting, reviewed: !awaiting,
      copy_ids: id === 1 ? [cfg.detailCopy || 2001] : (row.copy_ids || []),
      raw_text: "Полный текст " + row.title, raw_text_len: 900,
      summary: null, provenance: null, decisions: [], expert_decisions: []}));
  }
  if (parts && parts.split("/")[1] === "summary") {
    return J({summary: "Суть записи: механизм и кто теряет.", generated: true});
  }
  if (url.endsWith("/records/verdict")) {
    return J({updated: (body.record_ids || []).length, skipped: []});
  }
  return J({});
};
"""


def _html(**cfg) -> str:
    stub = STUB % {"cfg": json.dumps(cfg, ensure_ascii=False),
                   "contexts": json.dumps(CONTEXTS, ensure_ascii=False),
                   "summary": json.dumps(SUMMARY, ensure_ascii=False)}
    vendor = "".join(
        f"<script>{(ui.VENDOR / name).read_text(encoding='utf-8')}</script>"
        for name in ("react.min.js", "react-dom.min.js", "babel.min.js"))
    # Корень React перехватываем, чтобы тест мог размонтировать приложение.
    hook = ("<script>window.__lpRoot = null; const hookedCreateRoot = ReactDOM.createRoot;"
            "ReactDOM.createRoot = (node) => (window.__lpRoot = hookedCreateRoot(node));</script>")
    app = f'<script type="text/babel">{(ui.STATIC / "loophole.jsx").read_text(encoding="utf-8")}</script>'
    return ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<style>{(ui.STATIC / 'loophole.css').read_text(encoding='utf-8')}</style></head>"
            f'<body><div id="loophole-root"></div>{vendor}<script>{stub}</script>{hook}{app}'
            "</body></html>")


def _open(browser, *, width=1440, **cfg):
    page = browser.new_page(viewport={"width": width, "height": 900},
                            timezone_id="Europe/Moscow", locale="ru-RU")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page._lp_errors = errors
    page.set_default_timeout(15_000)
    page.clock.install()
    page.set_content(_html(**cfg))
    page.locator(".lp-c").first.wait_for()
    return page


def _calls(page, needle, method=None):
    return [c for c in page.evaluate("window.__calls")
            if needle in c["url"] and (method is None or c["method"] == method)]


def _verdicts(page, *, wait: bool = False):
    """Тела POST /records/verdict; с wait — ждём отложенное решение (цепочка микрозадач
    после срабатывания таймера)."""
    for attempt in range(40 if wait else 1):
        bodies = [c["body"] for c in _calls(page, "/records/verdict", "POST")]
        if bodies or not wait:
            return bodies
        page.wait_for_timeout(50)
    return []


def _queue_gets(page):
    return [c["url"] for c in _calls(page, "/queue?", "GET")]


def _filters(page):
    return page.locator("#lp-panel-queue .lp-qfilter")


def _radiogroup(page):
    return page.get_by_role("radiogroup", name="Решение")


def _card_title(page):
    return page.locator("#lp-panel-queue .lp-qcard .lp-rd-title")


def _open_queue(page):
    page.get_by_role("tab", name="Очередь лазеек").click()
    page.locator("#lp-panel-queue .lp-qi").first.wait_for()


def _ensure_panel_open(page):
    """На узком экране панель решения свёрнута — раскрываем её, прежде чем искать галочку."""
    toggle = page.locator("#lp-panel-queue .lp-dec-toggle")
    if toggle.count() and toggle.get_attribute("aria-expanded") == "false":
        toggle.click()


def _reveal_filter_row(filters):
    """≤672 (DESIGN.md §5): строка контролов с датами уходит за кнопку «Фильтры»."""
    if not filters.get_by_label("Дата публикации — с").is_visible():
        filters.get_by_role("button", name="Фильтры").click()


def _solve_from_catalog(page):
    """Каталог → карточка записи №1 → «Решить в очереди»."""
    page.locator(".lp-c").first.click()
    expect(page.locator(".lp-rd .lp-rd-title")).to_have_text("Лазейка из базы")
    page.get_by_role("button", name="Решить в очереди").click()


def _decide(page, kind="Мошенническая схема", comment="Схема обмана, не лазейка"):
    page.get_by_role("radio", name=kind).click()
    page.get_by_label("Комментарий участника ЦК").fill(comment)
    page.get_by_role("button", name="Сохранить решение").click()


def _finish(page):
    """Отложенное решение (10 с) срабатывает и запрос уходит."""
    page.clock.run_for(10_500)
    return _verdicts(page, wait=True)


# ── Неподменяемый идентификатор записи из каталога ────────────────────────────

@pytest.mark.parametrize("width", [1440, 900, 390])
def test_target_beyond_first_page_keeps_its_own_record(browser, width):
    """Сценарий «Запись находится за первой страницей»: «Решить в очереди» для записи,
    стоящей на второй странице, открывает её карточку и форму; вердикт уходит только с
    её ID — первая запись страницы (№2000) её не подменяет. Раскладки 1440/900/390 px."""
    page = _open(browser, width=width, queueMany=31, targetAt=30)
    try:
        _solve_from_catalog(page)
        expect(_card_title(page)).to_have_text("Лазейка из базы")
        expect(_radiogroup(page)).to_be_visible()
        expect(page.locator("#lp-panel-queue .lp-qpager")).to_contain_text("Страница 1 из 2")
        expect(page.locator("#lp-qi-1")).to_have_count(0)       # цель — на второй странице
        expect(page.locator("#lp-panel-queue .lp-qi-on")).to_have_count(0)
        assert [_card_title(page).inner_text()] == ["Лазейка из базы"]
        _decide(page)
        assert [v["record_ids"] for v in _finish(page)] == [[1]]
        assert not page._lp_errors
    finally:
        page.close()


@pytest.mark.parametrize("slice", ["other-records", "empty"], ids=["other_records", "empty"])
def test_target_outside_the_queue_slice_opens_only_itself(browser, slice):
    """Сценарий «Запись исключена текущим фильтром»: цели нет в выборке очереди (в ней
    другие записи или пусто) — карточка и форма относятся только к цели, список не
    подставляет свою первую запись, вердикт уходит только с ID цели."""
    page = _open(browser, queueEmpty=slice == "empty")
    try:
        _solve_from_catalog(page)
        expect(_card_title(page)).to_have_text("Лазейка из базы")
        expect(_radiogroup(page)).to_be_visible()
        expect(page.locator("#lp-panel-queue .lp-qi")).to_have_count(0 if slice == "empty" else 30)
        expect(page.locator("#lp-panel-queue .lp-qi-on")).to_have_count(0)
        expect(page.get_by_text("Очередь лазеек разобрана")).to_have_count(0)
        _decide(page)
        assert [v["record_ids"] for v in _finish(page)] == [[1]]
        assert not page._lp_errors
    finally:
        page.close()


def test_late_target_response_does_not_replace_a_record_selected_meanwhile(browser):
    """Сценарий «поздний ответ»: пока карточка цели загружается, эксперт выбрал другую
    запись списка — поздний ответ цели не подменяет выбор, вердикт уходит только по
    выбранной записи."""
    page = _open(browser, queueMany=3, content={"1": "slow"})
    try:
        _solve_from_catalog(page)
        expect(page.locator("#lp-panel-queue .lp-qsplit").get_by_text("Загружаем запись…")).to_be_visible()
        page.locator("#lp-qi-2001").click()
        expect(_card_title(page)).to_have_text("Лазейка 2")
        page.evaluate("window.__releaseContent()")               # поздний ответ цели
        page.wait_for_timeout(200)
        expect(_card_title(page)).to_have_text("Лазейка 2")
        _decide(page)
        assert [v["record_ids"] for v in _finish(page)] == [[2001]]
        assert not page._lp_errors
    finally:
        page.close()


def test_target_already_reviewed_shows_record_without_decision_form(browser):
    """Сценарий «Запись уже проверена или недоступна»: запись решили, пока эксперт
    открывал её из каталога, — карточка цели показана в состоянии «Проверено», формы
    решения нет, вердикт не отправляется."""
    page = _open(browser, queueMany=3, reviewOnSecondContent=True)
    try:
        _solve_from_catalog(page)
        expect(_card_title(page)).to_have_text("Лазейка из базы")
        expect(page.locator("#lp-panel-queue .lp-qcard")).to_contain_text("Проверено экспертом")
        expect(_radiogroup(page)).to_have_count(0)
        page.clock.run_for(10_500)
        assert _verdicts(page, wait=True) == []
        assert not page._lp_errors
    finally:
        page.close()


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("mode, heading", [(404, "Запись не найдена"), (403, "Нет доступа к записи")],
                         ids=["deleted", "forbidden"])
def test_target_unavailable_shows_state_without_substitution(browser, mode, heading, width):
    """Цель удалена (404) или закрыта ролью (403): показано соответствующее состояние,
    карточка другой записи не подставляется, формы решения нет. На телефоне карточка
    состояния закрывает список — кнопка «Очередь» возвращает к нему."""
    page = _open(browser, width=width, queueMany=3, content={"1": mode})
    try:
        _solve_from_catalog(page)
        state = page.locator("#lp-panel-queue").get_by_text(heading)
        expect(state).to_be_visible()
        expect(_radiogroup(page)).to_have_count(0)
        expect(page.locator("#lp-panel-queue .lp-qcard .lp-rd-title")).to_have_count(0)
        expect(page.locator("#lp-panel-queue .lp-qi-on")).to_have_count(0)
        if width < 900:
            page.locator("#lp-panel-queue .lp-qcard .lp-rd-back").click()
            expect(page.locator("#lp-qi-2000")).to_be_visible()
            expect(state).to_be_hidden()
        assert not page._lp_errors
    finally:
        page.close()


def test_target_network_error_shows_retry_and_then_opens_the_record(browser):
    """Сетевая ошибка загрузки цели — состояние с «Повторить»; после повтора открывается
    именно цель с формой решения, вердикт уходит только с её ID."""
    page = _open(browser, queueMany=3, content={"1": "network"})
    try:
        _solve_from_catalog(page)
        alert = page.locator("#lp-panel-queue").get_by_role("alert")
        expect(alert).to_contain_text("Не удалось загрузить запись")
        expect(_radiogroup(page)).to_have_count(0)
        page.evaluate("window.__cfg.content = {}")
        alert.get_by_role("button", name="Повторить").click()
        expect(_card_title(page)).to_have_text("Лазейка из базы")
        expect(_radiogroup(page)).to_be_visible()
        _decide(page)
        assert [v["record_ids"] for v in _finish(page)] == [[1]]
        assert not page._lp_errors
    finally:
        page.close()


def test_target_is_rechecked_before_the_deferred_verdict_is_sent(browser):
    """Перед отложенным сохранением цель проверяется повторно: если за 10 секунд её
    решил другой эксперт, вердикт не отправляется, форма решения закрывается."""
    page = _open(browser, queueMany=3)
    try:
        _solve_from_catalog(page)
        _decide(page)
        page.evaluate("window.__targetAwaiting = false")         # запись решили в другом окне
        page.clock.run_for(10_500)
        page.wait_for_timeout(300)
        assert _verdicts(page) == []
        assert len(_calls(page, "/records/1/content")) >= 2     # повторная проверка перед отправкой
        expect(_radiogroup(page)).to_have_count(0)
        assert not page._lp_errors
    finally:
        page.close()


# ── Копии: цель вне страницы и массовое решение через границу страниц ─────────

def test_off_slice_target_offers_no_copies_from_the_general_detail(browser):
    """Для цели вне страницы copy_ids общего detail (они шире очереди) не предлагаются:
    доступно только одиночное решение, в запросе нет посторонних ID."""
    page = _open(browser, queueMany=3, detailCopy=2001)
    try:
        _solve_from_catalog(page)
        expect(_radiogroup(page)).to_be_visible()
        expect(page.locator("#lp-apply-copies")).to_have_count(0)
        _decide(page)
        assert [v["record_ids"] for v in _finish(page)] == [[1]]
        assert not page._lp_errors
    finally:
        page.close()


def test_on_slice_target_applies_copies_computed_for_the_queue_slice(browser):
    """Цель, стоящая в срезе очереди, решается вместе с копиями, вычисленными для этого
    среза, как только загружена её страница (строка очереди несёт copy_ids среза и
    подсвечена как цель); пока страница с целью не загружена — только одиночное
    решение, копии общего detail не предлагаются."""
    page = _open(browser, queueMany=31, targetAt=30, targetCopies=[5])
    try:
        _solve_from_catalog(page)
        expect(_card_title(page)).to_have_text("Лазейка из базы")
        expect(_radiogroup(page)).to_be_visible()
        expect(page.locator("#lp-apply-copies")).to_have_count(0)      # строка цели ещё не загружена
        page.locator("#lp-panel-queue .lp-qpager").get_by_role("button", name="Далее").click()
        expect(page.locator("#lp-qi-1")).to_have_attribute("aria-current", "true")
        expect(page.get_by_text("Применить и к 1 копии")).to_be_visible()
        _decide(page)
        assert [v["record_ids"] for v in _finish(page)] == [[1, 2005]]
        assert not page._lp_errors
    finally:
        page.close()


@pytest.mark.parametrize("width", [1440, 900, 390])
@pytest.mark.parametrize("apply_copies", [True, False], ids=["with_copy", "unchecked"])
def test_bulk_verdict_reaches_a_copy_from_the_next_page(browser, apply_copies, width):
    """Сценарий «Массовое решение через границу страниц»: у записи первой страницы есть
    точная копия на второй — галочка «Применить и к копии» видна, запрос содержит
    исходный ID и ID копии с другой страницы; снятая галочка оставляет одиночное решение.
    Раскладки 1440/900/390 px."""
    page = _open(browser, width=width, queueMany=31, copies={"0": [30]})
    try:
        _open_queue(page)
        page.locator("#lp-qi-2000").click()
        _ensure_panel_open(page)
        checkbox = page.locator("#lp-apply-copies")
        expect(checkbox).to_be_visible()
        expect(checkbox).to_be_checked()
        if not apply_copies:
            checkbox.uncheck()
        _decide(page)
        assert [v["record_ids"] for v in _finish(page)] == ([[2000, 2030]] if apply_copies else [[2000]])
        assert not page._lp_errors
    finally:
        page.close()


# ── Отмена устаревшего живого поиска ──────────────────────────────────────────

@pytest.mark.parametrize("width", [1440, 390], ids=["desktop", "phone"])
def test_reset_before_debounce_keeps_the_field_empty_and_sends_no_q_text(browser, width):
    """Сценарий «Сброс до истечения debounce»: ввод менее 350 мс назад, «Сбросить
    фильтры» и ожидание более 350 мс — поле остаётся пустым, последний запрос очереди
    без q_text. На телефоне (390) строка дат скрыта за кнопкой «Фильтры», чипы и сброс
    остаются на виду."""
    page = _open(browser, width=width, queueMany=3)
    try:
        _open_queue(page)
        filters = _filters(page)
        _reveal_filter_row(filters)
        filters.get_by_label("Дата публикации — с").fill("2026-09-01")     # активный фильтр → виден сброс
        reset = filters.get_by_role("button", name="Сбросить фильтры")
        expect(reset).to_be_visible()
        text = filters.get_by_label("Текст")
        text.fill("кэшбэк")
        page.clock.run_for(100)                                             # менее 350 мс
        reset.click()
        page.clock.run_for(1000)
        expect(text).to_have_value("")
        last = _queue_gets(page)[-1]
        assert "q_text=" not in last and "period_from=" not in last
        assert not page._lp_errors
    finally:
        page.close()


def test_stale_debounce_does_not_reapply_after_the_filter_chip_is_removed(browser):
    """Сценарий «Устаревший ввод после снятия фильтра»: применён q_text, начат новый
    ввод, фильтр снят чипом до истечения debounce — устаревший ввод не применяется
    повторно: после снятия уходит ровно один запрос очереди, последний — без q_text."""
    page = _open(browser, queueMany=3)
    try:
        _open_queue(page)
        filters = _filters(page)
        text = filters.get_by_label("Текст")
        text.fill("кэшбэк")
        page.clock.run_for(400)                                             # фильтр применён
        expect(filters.get_by_text("«кэшбэк»")).to_be_visible()
        text.fill("кэ")                                                     # новый ввод, меньше трёх символов
        page.clock.run_for(100)
        before = len(_queue_gets(page))
        filters.get_by_role("button", name="Убрать фильтр «кэшбэк»").click()
        page.clock.run_for(1000)
        expect(text).to_have_value("")
        gets = _queue_gets(page)
        assert len(gets) == before + 1                                      # только запрос снятия фильтра
        assert "q_text=" not in gets[-1]
        assert not page._lp_errors
    finally:
        page.close()


def test_unmount_cancels_a_pending_debounce(browser):
    """Размонтирование приложения очищает таймер живого поиска: отложенный запрос
    очереди после него не уходит."""
    page = _open(browser, queueMany=3)
    try:
        _open_queue(page)
        _filters(page).get_by_label("Текст").fill("кэшбэк")
        page.clock.run_for(100)
        page.evaluate("window.__lpRoot.unmount()")
        before = len(_queue_gets(page))
        page.clock.run_for(1000)
        assert len(_queue_gets(page)) == before
        assert not page._lp_errors
    finally:
        page.close()
