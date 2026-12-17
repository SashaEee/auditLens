"""Интерфейс вкладки «Уязвимости» в системе AuditLens (макет 27.09).

Страница собирается из настоящих loophole.jsx / loophole.css и vendor-React;
API подменено заглушкой, которая записывает каждый запрос в window.__calls.
Проверяется поведение, а не разметка: какие запросы уходят, что видит
пользователь, как работают отмена решения, дозагрузка, суть только для
находок и фиксация записей исследования в базе.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote

import pytest
from playwright.sync_api import Browser, expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "bank_audit" / "loophole" / "static"
VENDOR = ROOT / "src" / "bank_audit" / "web" / "static" / "vendor"

CONTEXTS = [
    {"id": "catalog", "title": "Общая база"},
    {"id": "ai_research", "title": "AI-исследования"},
    {"id": "queue", "title": "Очередь верификации"},
    {"id": "admin", "title": "Управление доступом"},
]
AUDITOR = CONTEXTS[:2]


def _rec(rid, title, kind, *, bank="sberbank", conf=0.8, manual=False, day=20):
    return {
        "record_id": rid, "title": title, "url": f"https://forum.example/t/{rid}",
        "domain": "forum.example", "bank_slug": bank, "classification": kind,
        "is_loophole": kind != "not_confirmed", "verdict_confidence": 1.0 if manual else conf,
        "verdict_reason": f"Комментарий классификатора: {title}",
        "verdict_model": "manual" if manual else "gpt", "status": "preliminary",
        "content_status": "full", "snippet": f"Фрагмент обсуждения: {title}",
        "published_at": f"2026-09-{day:02d}T10:00:00+03:00",
        "collected_at": f"2026-09-{day:02d}T12:00:00+03:00",
        "awaiting": kind != "not_confirmed" and not manual, "reviewed": manual,
    }


RECORDS = [
    _rec(1, "Кэшбэк за переводы между своими картами", "vulnerability", conf=0.91, day=26),
    _rec(2, "Подмена QR-кода на кассе", "fraud_scheme", conf=0.86, day=25),
    _rec(3, "Льготный период при частичном погашении", "vulnerability", bank="vtb",
         manual=True, day=24),
    _rec(4, "Списание за неактивность", "not_confirmed", conf=0.3, day=23),
]
SUMMARY = {
    "totals": {"total": 78616, "vulnerability": 312, "fraud_scheme": 131, "not_confirmed": 78173,
               "awaiting": 291, "awaiting_vulnerability": 204, "awaiting_fraud_scheme": 87,
               "new_7d": 38, "new_prev_7d": 29, "rejected": 1},
    "facets": {"types": {"vulnerability": 2, "fraud_scheme": 1, "not_confirmed": 1,
                         "confirmed": 3, "all": 4},
               "awaiting": 2,
               "banks": [{"slug": "sberbank", "count": 3}, {"slug": "vtb", "count": 1}]},
}

STUB = r"""
window.__calls = [];
window.__verdictHistory = [];
window.__cfg = %(cfg)s;
const RECS = %(records)s, SUMMARY = %(summary)s;
if (window.__cfg.rich) {
  Object.assign(RECS[1], {headline: "Подмена QR-кода поверх кода магазина",
    summary_doubt: "похоже на новость без описания приёма.", copy_ids: [1]});
  Object.assign(RECS[0], {copy_ids: [6]});
}
const REVIEWED_SCHEME = Object.assign({}, RECS[1], {
  record_id: 5, title: "Проверенная схема с переводом", verdict_model: "manual",
  awaiting: false, reviewed: true, copy_ids: [],
});
const DUPLICATE_VULNERABILITY = Object.assign({}, RECS[0], {
  record_id: 6, title: "Копия лазейки с кэшбэком", copy_ids: [1],
});
const REJECTED_RECORD = Object.assign({}, RECS[3], {
  record_id: 7, title: "Отклонённая экспертом запись", classification: "not_confirmed",
  is_loophole: false, verdict_model: "manual", verdict_confidence: 1.0, awaiting: false, reviewed: true,
  copy_ids: [], classified_at: "2026-09-26T10:00:00+03:00",
});
const SNAPSHOT_SCHEME = Object.assign({}, RECS[0], {
  record_id: 8, title: "Схема подтверждена по снимку", classification: "fraud_scheme",
  verdict_model: "research_preliminary", awaiting: false, reviewed: true, copy_ids: [],
  reviewed_at: "2026-09-27T10:00:00+03:00",
});
const QUEUE_ROWS = RECS.concat([REVIEWED_SCHEME], window.__cfg.rich ? [DUPLICATE_VULNERABILITY] : []);
const ALL_ROWS = QUEUE_ROWS.concat([REJECTED_RECORD, SNAPSHOT_SCHEME]);
const J = (v, s = 200) => new Response(JSON.stringify(v), {status: s, headers: {"Content-Type": "application/json"}});
const SSE = events => new Response(events.map(([n, d]) => "event: " + n + "\ndata: " + JSON.stringify(d)).join("\n\n") + "\n\n",
  {status: 200, headers: {"Content-Type": "text/event-stream"}});
URL.createObjectURL = () => "blob:x"; URL.revokeObjectURL = () => {};
HTMLAnchorElement.prototype.click = function () { window.__calls.push({method: "DOWNLOAD", url: this.download}); };
navigator.sendBeacon = (url, blob) => { window.__calls.push({method: "BEACON", url}); return true; };
window.fetch = async (input, init = {}) => {
  const url = String(input), method = (init.method || "GET").toUpperCase();
  let body = null; try { body = init.body ? JSON.parse(init.body) : null; } catch (e) { body = init.body; }
  window.__calls.push({method, url, body});
  const cfg = window.__cfg;
  if (url.endsWith("/contexts")) {
    if (cfg.authz === "deny") return J({detail: "no"}, 403);
    if (cfg.authz === "error") throw new TypeError("network");
    const canMark = cfg.canMark != null ? cfg.canMark : cfg.contexts.some(c => c.id === "queue");
    return J({contexts: cfg.contexts, capabilities: {can_mark_verdict: canMark}});
  }
  if (url.endsWith("/banks")) return J({banks: ["sber", "sberbank", "vtb"]});
  if (url.includes("/catalog/summary")) return J(SUMMARY);
  if (url.includes("/api/loophole/catalog") && cfg.catalogFails && !window.__catalogRecovered) return J({detail: "boom"}, 500);
  if (url.includes("/api/loophole/catalog") && cfg.empty) return J({records: [], total: 0});
  if (url.includes("/api/loophole/catalog")) {
    const q = new URLSearchParams(url.split("?")[1] || "");
    const cls = q.get("classification"), offset = +(q.get("offset") || 0);
    if (cfg.many) {
      const all = Array.from({length: 60}, (_, i) => Object.assign({}, RECS[0], {record_id: 1000 + i, title: "Запись " + (i + 1)}));
      return J({records: all.slice(offset, offset + 50), total: 60});
    }
    let rows = RECS.filter(r => cls === "all" || (cls === "confirmed" ? r.classification !== "not_confirmed" : r.classification === cls));
    return J({records: rows, total: rows.length});
  }
  let m = url.match(/\/records\/(\d+)\/content/);
  if (m) {
    const r = ALL_ROWS.find(x => x.record_id === +m[1]) || Object.assign({}, RECS[0], {record_id: +m[1]});
    // У снимка очередь отдаёт актуальный тип, а detail — исходный предварительный.
    const detail = r.record_id === 8 ? Object.assign({}, r, {classification: "vulnerability"}) : r;
    const failed = cfg.contentFailed && r.record_id === 2;
    return J(Object.assign({}, detail, {raw_text: failed ? null : "Полный текст " + r.title, raw_text_len: failed ? 0 : 900,
      content_status: failed ? "fetch_failed" : r.content_status,
      classifier_verdict_reason: r.record_id === 3 ? "Исходный комментарий модели" : (r.record_id === 2 ? null : r.verdict_reason),
      verdict_reason: r.record_id === 3 ? "Подтверждено экспертом" : r.verdict_reason,
      summary: null, provenance: null,
      decisions: r.verdict_model === "manual" ? [{decision_id: 9, decision: r.classification,
        decided_by: "expert.ivanova", decided_at: "2026-09-25T10:00:00+03:00", comment: "Подтверждено"}] : [],
      expert_decisions: [...(cfg.rich && r.verdict_model === "manual" ? [{decision_id: 1, decided_by: "expert.petrov",
        decided_at: "2026-09-26T12:00:00+03:00", previous: "not_confirmed", decision: r.classification,
        comment: "Перепроверил: механизм работает", source: "base"}] : []),
        ...window.__verdictHistory.filter(d => d.record_id === r.record_id).map(({record_id, ...d}) => d)]}));
  }
  m = url.match(/\/records\/(\d+)\/summary/);
  if (m) return J({summary: "Суть записи " + m[1] + ": механизм и кто теряет.", generated: true});
  if (url.includes("/export/catalog.xlsx") && cfg.exportFails) throw new TypeError("Failed to fetch");
  if (url.includes("/export/catalog.xlsx")) return new Response("xlsx", {status: 200, headers: {
    "Content-Disposition": 'attachment; filename="AuditLens_uyazvimosti_2026-09-27.xlsx"'}});
  if (url.endsWith("/api/cases") && method === "GET") return J({cases: [{case_id: 7, title: "СБП и кэшбэк", items: 2}]});
  if (/\/api\/cases\/\d+\/items/.test(url)) return J({item_id: 1});
  // Явная ветка выше общей /queue: иначе список участников получил бы ответ очереди.
  if (url.includes("/queue/participants")) {
    if (cfg.participantsFail) return J({detail: "boom"}, cfg.participantsFail);
    return J({participants: cfg.participants || [
      {user_id: "anonymous", name: null},
      {user_id: "expert.ivanova", name: "Иванова И. И."},
      {user_id: "expert.petrov", name: "Петров П. П."}]});
  }
  if (url.includes("/queue/rejected")) {
    if (cfg.rejectedFails === "network") throw new TypeError("Failed to fetch");
    if (cfg.rejectedFails) return J({detail: "boom"}, cfg.rejectedFails);
    if (cfg.rejectedDenied || window.__rejectQueue) return J({detail: "no"}, 403);
    if (cfg.rejectedEmpty) return J({records: [], count: 0, total: 0});
    const rq = new URLSearchParams(url.split("?")[1] || "");
    const rqt = (rq.get("q_title") || "").trim().toLowerCase(), rpart = rq.get("participant");
    const rows = ALL_ROWS.filter(r => r.verdict_model === "manual" && r.classification === "not_confirmed"
      && (!rqt || r.title.toLowerCase().includes(rqt))
      && (!rpart || rpart === "expert.ivanova"))
      .map(r => Object.assign({}, r, {decisions: [], reviewed_at: r.classified_at}));
    return J({records: rows, count: rows.length, total: rows.length});
  }
  if (url.includes("/queue")) {
    if (cfg.slowQueue) await new Promise(resolve => setTimeout(resolve, 600));
    const q = new URLSearchParams(url.split("?")[1] || "");
    const history = q.get("history") === "true", cls = q.get("classification");
    // Постраничная выдача (queueMany): N ожидающих лазеек, окно limit/offset, total = N.
    const limit = +(q.get("limit") || 0) || 500, offset = +(q.get("offset") || 0);
    // queueManyShrink: со второго запроса последней страницы её записи уже решил
    // кто-то другой — total падает до 30, окно offset=30 пустое.
    // queueManyLie: последняя страница пуста, а total всё ещё 31 — несогласованные
    // подсчёт и выдача; интерфейс не должен перезапрашивать её бесконечно.
    if (cfg.queueManyLie && offset >= 30) return J({records: [], count: 0, total: 31});
    const many = cfg.queueManyShrink && window.__manyAsked ? 30 : cfg.queueMany;
    if (cfg.queueMany && !history && cls === "vulnerability") {
      window.__manyAsked = true;
      const all = Array.from({length: many}, (_, i) => Object.assign({}, RECS[0],
        {record_id: 2000 + i, title: "Лазейка " + (i + 1), copy_ids: []}));
      const window_ = all.slice(offset, offset + limit);
      return J({records: window_, count: window_.length, total: all.length});
    }
    // Фильтры очереди: наименование — по title, текст — по snippet, период — по
    // published_at, участник — записи с ручным вердиктом (у них есть автор).
    const qt = (q.get("q_title") || "").trim().toLowerCase(), qx = (q.get("q_text") || "").trim().toLowerCase();
    const pf = q.get("period_from"), pt = q.get("period_to"), part = q.get("participant");
    const day = r => (r.published_at || "").slice(0, 10);
    const rows = ALL_ROWS.filter(r => (history ? r.reviewed : r.awaiting)
      && (!cls || cls === "all" || r.classification === cls)
      && (!qt || r.title.toLowerCase().includes(qt))
      && (!qx || (r.snippet || "").toLowerCase().includes(qx))
      && (!pf || day(r) >= pf) && (!pt || day(r) <= pt)
      && (!part || r.verdict_model === "manual" && part === "expert.ivanova"))
      .map(r => Object.assign({}, r, {decisions: [],
        reviewed_at: r.record_id === 3 ? "2026-09-25T10:00:00+03:00"
          : (r.reviewed_at || r.classified_at || r.collected_at)}));
    if (url.includes("sort=conf")) rows.sort((a, b) => b.verdict_confidence - a.verdict_confidence);
    return J({records: rows, count: rows.length, total: rows.length});
  }
  if (url.endsWith("/records/verdict")) {
    const updated = [];
    (body.record_ids || []).forEach(id => {
      const r = ALL_ROWS.find(x => x.record_id === id);
      if (!r) return;
      const previous = r.classification;
      Object.assign(r, {classification: body.classification,
        is_loophole: body.classification !== "not_confirmed", verdict_model: "manual",
        awaiting: false, reviewed: true});
      window.__verdictHistory.push({record_id: id, decision_id: 100 + window.__verdictHistory.length,
        decided_by: "expert.ivanova", decided_at: "2026-09-27T10:00:00+03:00",
        previous, decision: body.classification, comment: body.comment, source: body.source});
      updated.push(id);
    });
    return J({updated: updated.length, skipped: []});
  }
  if (url.endsWith("/admin/roles")) return J({roles: [{username: "expert.ivanova", status: "active",
    created_at: "2026-09-01T10:00:00+03:00"}], active_experts: 1, max_experts: 5});
  if (url.endsWith("/admin/audit")) return J({events: []});
  if (url.endsWith("/admin/roles/revoke")) return J({ok: true});
  if (url.endsWith("/workspaces")) return J({workspaces: [
    {workspace_id: 1, name: "Новое исследование", created_at: "2026-09-27T09:00:00+03:00"},
    {workspace_id: 2, name: "Кэшбэк за переводы", created_at: "2026-09-26T09:00:00+03:00"}]});
  if (url.endsWith("/history/1")) return J({workspace: {workspace_id: 1, name: "Новое исследование", user_id: "u"},
    messages: [], reports: [], findings: [], read_only: false});
  if (url.endsWith("/history/2")) return J({workspace: {workspace_id: 2, name: "Кэшбэк за переводы", user_id: "u"},
    messages: [{message_id: 1, role: "user", content: "Найди лазейки в кэшбэке"},
               {message_id: 2, role: "assistant", content: "Нашёл механизм.", report_id: 5}],
    reports: [], findings: [RECS[0]], read_only: false});
  if (url.includes("/findings")) return J({findings: [RECS[1]]});
  if (url.endsWith("/workspace")) return J({workspace_id: 1});
  if (url.endsWith("/chat") && method === "POST") {
    if (!body.clarify_token) return SSE([["phase", {phase: "clarify"}], ["phase", {phase: "await_clarify"}],
      ["question", {clarification_token: "t1", questions: [{id: "banks", question: "Какие банки смотреть?", type: "multi",
        allow_other: false, options: [{value: "sber", label: "Сбербанк"}, {value: "all", label: "Все банки"}]}]}]]);
    return SSE([["phase", {phase: "execute"}], ["tool_call", {name: "audit_web_search"}],
      ["records", {records: [{record_id: 999, title: "Запись агента"}]}],
      ["token", "Итог исследования"], ["done", {}]]);
  }
  if (url.endsWith("/clarify/answer")) return J({enriched_question: "кэшбэк (Сбербанк)", execution_token: "e1", answer_message: "Сбербанк"});
  return J({});
};
"""


def _html(**cfg) -> str:
    cfg = {"contexts": CONTEXTS, "authz": "ok", "many": False, "catalogFails": False,
           "empty": False, "exportFails": False, "contentFailed": False, "rich": False, **cfg}
    compiled = cfg.pop("compiled", False)
    stub = STUB % {"cfg": json.dumps(cfg, ensure_ascii=False),
                   "records": json.dumps(RECORDS, ensure_ascii=False),
                   "summary": json.dumps(SUMMARY, ensure_ascii=False)}
    names = ("react.min.js", "react-dom.min.js") + (() if compiled else ("babel.min.js",))
    vendor = "".join(f"<script>{(VENDOR / name).read_text(encoding='utf-8')}</script>" for name in names)
    app = (f"<script>{(STATIC / 'loophole.js').read_text(encoding='utf-8')}</script>" if compiled
           else f'<script type="text/babel">{(STATIC / "loophole.jsx").read_text(encoding="utf-8")}</script>')
    return ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<style>{(STATIC / 'loophole.css').read_text(encoding='utf-8')}</style></head>"
            f'<body><div id="loophole-root"></div>{vendor}<script>{stub}</script>{app}'
            "</body></html>")


@pytest.fixture(scope="module")
def browser() -> Browser:
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(headless=True)
        yield instance
        instance.close()


def _open(browser, *, width=1280, height=900, clock=False, wait_list=True, **cfg):
    page = browser.new_page(viewport={"width": width, "height": height},
                            timezone_id="Europe/Moscow", locale="ru-RU")
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page._lp_errors = errors
    if clock:
        page.clock.install()
    page.set_content(_html(**cfg))
    if wait_list:
        page.locator(".lp-c").first.wait_for(timeout=15000)
    return page


def _calls(page, pattern, method=None):
    return [c for c in page.evaluate("window.__calls")
            if re.search(pattern, c["url"]) and (method is None or c["method"] == method)]


def _last_catalog(page):
    urls = [c["url"] for c in page.evaluate("window.__calls")
            if "/api/loophole/catalog?" in c["url"] and "/summary" not in c["url"]]
    return urls[-1]


# ── Шапка, вкладки, доступ ───────────────────────────────────────────────────


def test_head_tabs_and_access_follow_server_contexts(browser):
    page = _open(browser)
    expect(page.get_by_role("heading", name="Аудит уязвимостей", level=1)).to_be_visible()
    tabs = page.get_by_role("tab")
    expect(tabs).to_have_count(5)
    assert [t.inner_text().split("\n")[0].strip() for t in tabs.all()] == [
        "База", "Исследовать", "Очередь лазеек", "Очередь схем", "Отклонено ЦК",
    ]
    expect(page.get_by_role("button", name="Доступ")).to_be_visible()
    expect(page.get_by_role("tab", name="Добавить источник")).to_have_count(0)
    page.close()

    auditor = _open(browser, contexts=AUDITOR)
    expect(auditor.get_by_role("tab")).to_have_count(2)
    expect(auditor.get_by_role("button", name="Доступ")).to_have_count(0)
    assert not auditor._lp_errors
    auditor.close()


def test_fail_closed_surfaces_show_no_data(browser):
    denied = _open(browser, authz="deny", wait_list=False)
    expect(denied.get_by_role("heading", name="Нет доступа к разделу «Аудит уязвимостей»")).to_be_visible()
    assert not _calls(denied, r"/catalog")
    denied.close()
    broken = _open(browser, authz="error", wait_list=False)
    expect(broken.get_by_role("heading", name="Сервис недоступен")).to_be_visible()
    expect(broken.get_by_role("button", name="Повторить")).to_be_visible()
    broken.close()


# ── База: сводка, фильтры, сортировка ────────────────────────────────────────


def test_summary_cards_and_filters_drive_catalog_requests(browser):
    page = _open(browser)
    cards = page.locator(".lp-kpi")
    expect(cards).to_have_count(4)
    expect(cards.nth(0)).to_contain_text("291")
    expect(cards.nth(2)).to_contain_text("312")
    assert "classification=confirmed" in _last_catalog(page)

    cards.nth(0).click()
    expect(cards.nth(0)).to_have_attribute("aria-pressed", "true")
    page.wait_for_timeout(500)
    assert "verification_status=awaiting" in _last_catalog(page)

    page.get_by_role("button", name="по вероятности").click()
    page.wait_for_timeout(500)
    assert "sort=conf" in _last_catalog(page)

    page.get_by_role("button", name="Все банки").click()
    options = page.locator(".lp-pop .lp-pi")
    # Коды-синонимы (sber / sberbank) — одна строка, со счётчиком среза.
    expect(options).to_have_count(2)
    expect(options.nth(0)).to_contain_text("Сбербанк")
    expect(options.nth(0)).to_contain_text("3")
    options.nth(1).click()
    page.get_by_role("button", name="Готово").click()
    page.wait_for_timeout(500)
    assert "bank_slugs=vtb" in _last_catalog(page)
    expect(page.locator(".lp-fchip", has_text="ВТБ")).to_be_visible()
    page.get_by_role("button", name="Сбросить все").click()
    page.wait_for_timeout(500)
    assert "bank_slugs" not in _last_catalog(page)
    page.close()


def test_records_without_finding_are_hidden_by_default_with_a_way_back(browser):
    page = _open(browser)
    expect(page.locator(".lp-c")).to_have_count(3)
    banner = page.locator(".lp-hid")
    expect(banner).to_contain_text("Ещё 1 запись без находки скрыты")
    banner.get_by_role("button", name="Показать все").click()
    expect(page.locator(".lp-c")).to_have_count(4)
    assert "classification=all" in _last_catalog(page)
    page.close()


# ── База: карточка записи ───────────────────────────────────────────────────


def test_reader_opens_record_and_keyboard_moves_through_list(browser):
    page = _open(browser)
    reader = page.locator(".lp-rd")
    expect(reader.locator(".lp-rd-title")).to_have_text("Кэшбэк за переводы между своими картами")
    page.locator(".lp-c").nth(1).click()
    expect(reader.locator(".lp-rd-title")).to_have_text("Подмена QR-кода на кассе")
    expect(page.locator(".lp-c-title").nth(1)).to_have_attribute("aria-current", "true")
    page.locator("body").click(position={"x": 5, "y": 5})
    page.keyboard.press("j")
    expect(reader.locator(".lp-rd-title")).to_have_text("Льготный период при частичном погашении")
    expect(reader).to_contain_text("Проверено экспертом")
    expect(reader.locator(".lp-tl")).to_contain_text("expert.ivanova")
    page.keyboard.press("k")
    expect(reader.locator(".lp-rd-title")).to_have_text("Подмена QR-кода на кассе")
    page.keyboard.press("/")
    expect(page.locator("#lp-filter-text")).to_be_focused()
    page.close()


def test_summary_is_generated_only_for_vulnerabilities_and_schemes(browser):
    page = _open(browser)
    expect(page.locator(".lp-rd")).to_contain_text("Суть записи 1: механизм и кто теряет.")
    page.locator(".lp-hid").get_by_role("button", name="Показать все").click()
    page.locator(".lp-c", has_text="Списание за неактивность").click()
    reader = page.locator(".lp-rd")
    expect(reader.locator(".lp-rd-title")).to_have_text("Списание за неактивность")
    expect(reader).to_contain_text("Комментарий классификатора")
    page.wait_for_timeout(300)
    posted = [c["url"] for c in _calls(page, r"/summary$", "POST")]
    assert any(u.endswith("/records/1/summary") for u in posted)
    assert not any(u.endswith("/records/4/summary") for u in posted)
    page.close()


def test_show_more_appends_page_and_keeps_selection(browser):
    page = _open(browser, many=True)
    expect(page.locator(".lp-c")).to_have_count(50)
    page.get_by_role("button", name="Выбрать", exact=True).click()
    page.locator("#lp-select-record-1000").check()
    expect(page.locator(".lp-selbar")).to_contain_text("Выбрано 1")
    page.get_by_role("button", name="Показать ещё 10").click()
    expect(page.locator(".lp-c")).to_have_count(60)
    assert "offset=50" in _last_catalog(page)
    expect(page.locator(".lp-selbar")).to_contain_text("Выбрано 1")
    page.close()


def test_excel_export_sends_filters_or_marked_records(browser):
    page = _open(browser)
    page.get_by_role("button", name="Excel").click()
    expect(page.locator(".lp-toast")).to_contain_text("Excel сформирован")
    first = _calls(page, r"/export/catalog\.xlsx", "POST")[-1]["body"]
    assert first["classification"] == "confirmed" and "record_ids" not in first
    assert page.evaluate("window.__calls").count(
        {"method": "DOWNLOAD", "url": "AuditLens_uyazvimosti_2026-09-27.xlsx"}) == 1
    page.get_by_role("button", name="Выбрать", exact=True).click()
    page.locator("#lp-select-record-2").check()
    page.get_by_role("button", name="Excel · 1").click()
    page.wait_for_timeout(300)
    assert _calls(page, r"/export/catalog\.xlsx", "POST")[-1]["body"] == {"record_ids": [2]}
    page.close()


def test_record_goes_to_audit_case_as_document(browser):
    page = _open(browser)
    page.locator(".lp-rd").get_by_role("button", name="Добавить в аудит-дело").click()
    page.locator(".lp-pop").get_by_role("button", name=re.compile("СБП и кэшбэк")).click()
    expect(page.locator(".lp-toast")).to_contain_text("Добавлено в дело «СБП и кэшбэк»")
    item = _calls(page, r"/api/cases/7/items", "POST")[-1]["body"]
    assert item["kind"] == "document" and item["url"] == "https://forum.example/t/1"
    assert item["title"] == "Кэшбэк за переводы между своими картами"
    assert "Уязвимость" in item["note"]
    page.close()


def test_catalog_error_is_not_masked_as_empty_and_can_be_retried(browser):
    page = _open(browser, catalogFails=True, wait_list=False)
    expect(page.get_by_role("alert")).to_contain_text("Не удалось загрузить записи")
    expect(page.get_by_text("Ничего не нашлось")).to_have_count(0)
    page.evaluate("window.__catalogRecovered = true")
    page.get_by_role("alert").get_by_role("button", name="Повторить").click()
    expect(page.locator(".lp-c")).to_have_count(3)
    page.close()


def test_empty_selection_offers_reset_and_research(browser):
    page = _open(browser, empty=True, wait_list=False)
    expect(page.get_by_text("Ничего не нашлось")).to_be_visible()
    expect(page.get_by_role("button", name="Сбросить фильтры")).to_be_visible()
    expect(page.get_by_role("button", name="Исследовать", exact=True)).to_be_visible()
    page.close()


def test_export_network_failure_is_an_error_toast(browser):
    page = _open(browser, exportFails=True)
    page.get_by_role("button", name="Excel").click()
    toast = page.get_by_role("alert")
    expect(toast).to_contain_text("Не удалось сформировать Excel")
    expect(page.locator(".lp-toast-error")).to_have_count(1)
    page.close()


def test_record_text_is_cached_and_failed_text_keeps_card_usable(browser):
    page = _open(browser, contentFailed=True)
    items = page.locator(".lp-c")
    items.nth(1).click()
    reader = page.locator(".lp-rd")
    expect(reader).to_contain_text("Полный контент не удалось загрузить; показан сохранённый фрагмент.")
    expect(reader.locator(".lp-quote")).to_contain_text("Фрагмент обсуждения: Подмена QR-кода")
    expect(reader.get_by_role("button", name=re.compile("Полный текст"))).to_have_count(0)
    items.nth(0).click()
    reader.get_by_role("button", name=re.compile("Полный текст")).click()
    expect(reader.locator(".lp-fulltext")).to_have_text("Полный текст Кэшбэк за переводы между своими картами")
    items.nth(1).click()
    items.nth(0).click()
    assert len(_calls(page, r"/records/1/content$")) == 1
    assert len(_calls(page, r"/records/2/content$")) == 1
    page.close()


def test_history_shows_frozen_classifier_comment_and_expert_decisions(browser):
    page = _open(browser)
    page.locator(".lp-c", has_text="Льготный период").click()
    timeline = page.locator(".lp-rd .lp-tl")
    # Комментарий модели — замороженный classifier_verdict_reason, а не решение эксперта.
    expect(timeline).to_contain_text("«Исходный комментарий модели»")
    expect(timeline).to_contain_text("Решение ЦК КС (expert.ivanova): уязвимость")
    expect(timeline).to_contain_text("«Подтверждено»")
    expect(timeline).to_contain_text("25.09.2026")
    # Без замороженного комментария — запасной verdict_reason записи.
    page.locator(".lp-c", has_text="Подмена QR-кода").click()
    page.get_by_role("tab", name="Очередь схем").click()
    page.locator(".lp-qi", has_text="Подмена QR-кода").click()
    expect(page.locator(".lp-qcard .lp-tl")).to_contain_text(
        "«Комментарий классификатора: Подмена QR-кода на кассе»")
    page.close()


# ── Очередь: решение на карточке, отмена ────────────────────────────────────


def test_queue_decision_requires_comment_and_can_be_undone(browser):
    page = _open(browser, clock=True)
    page.get_by_role("tab", name="Очередь лазеек").click()
    items = page.locator(".lp-qi")
    expect(items).to_have_count(1)
    save = page.get_by_role("button", name="Сохранить решение")
    page.get_by_role("radio", name=re.compile("Мошенническая схема")).click()
    expect(save).to_be_disabled()
    page.get_by_label("Комментарий участника ЦК").fill("Подтверждаю по трём обсуждениям")
    expect(save).to_be_enabled()
    save.click()
    expect(items).to_have_count(0)
    toast = page.locator(".lp-toast")
    expect(toast).to_contain_text("запишется через 10 секунд")
    toast.get_by_role("button", name="Отменить").click()
    expect(items).to_have_count(1)
    assert not _calls(page, r"/records/verdict$", "POST")
    # Черновик вернулся вместе с записью — повторное сохранение в один клик.
    expect(page.get_by_label("Комментарий участника ЦК")).to_have_value("Подтверждаю по трём обсуждениям")
    save.click()
    page.clock.run_for(10_500)
    page.wait_for_timeout(200)
    sent = _calls(page, r"/records/verdict$", "POST")
    assert len(sent) == 1
    assert sent[0]["body"]["classification"] == "fraud_scheme"
    assert sent[0]["body"]["comment"] == "Подтверждаю по трём обсуждениям"
    page.close()


def test_queue_order_comes_from_server(browser):
    page = _open(browser)
    page.get_by_role("tab", name="Очередь лазеек").click()
    expect(page.locator(".lp-qi")).to_have_count(1)
    page.get_by_role("button", name="по вероятности").click()
    page.wait_for_timeout(300)
    assert any("/queue?sort=conf" in c["url"] for c in page.evaluate("window.__calls"))
    page.close()


def test_queue_pages_by_30_with_classic_pager(browser):
    """Классическая листалка (30 записей на страницу): первая страница — 30 из 35,
    «Страница 1 из 2», «Назад» заблокирована; «Далее» — запрос limit=30&offset=30,
    остаток 5 записей, «Страница 2 из 2», «Далее» заблокирована, открыта первая запись
    страницы; «Назад» возвращает на первую страницу. Одностраничная выборка — без листалки."""
    page = _open(browser, queueMany=35)
    page.get_by_role("tab", name="Очередь лазеек").click()
    panel = page.locator("#lp-panel-queue")
    expect(panel.locator(".lp-qi")).to_have_count(30)
    pager = panel.get_by_role("navigation", name="Страницы очереди")
    expect(pager).to_contain_text("Страница 1 из 2")
    expect(pager.get_by_role("button", name="Назад")).to_be_disabled()
    first_url = _calls(page, r"/queue\?")[-1]["url"]
    assert "limit=30" in first_url and "offset=0" in first_url
    pager.get_by_role("button", name="Далее").click()
    expect(panel.locator(".lp-qi")).to_have_count(5)
    expect(pager).to_contain_text("Страница 2 из 2")
    expect(pager.get_by_role("button", name="Далее")).to_be_disabled()
    expect(pager.get_by_role("button", name="Назад")).to_be_enabled()
    second_url = _calls(page, r"/queue\?")[-1]["url"]
    assert "limit=30" in second_url and "offset=30" in second_url
    expect(panel.locator(".lp-qi").first).to_have_attribute("aria-current", "true")   # первая запись страницы
    pager.get_by_role("button", name="Назад").click()
    expect(panel.locator(".lp-qi")).to_have_count(30)
    expect(pager).to_contain_text("Страница 1 из 2")
    assert not page._lp_errors
    page.close()
    single = _open(browser)
    single.get_by_role("tab", name="Очередь лазеек").click()
    expect(single.locator("#lp-panel-queue .lp-qi")).to_have_count(1)
    expect(single.locator("#lp-panel-queue").get_by_role("navigation", name="Страницы очереди")).to_have_count(0)
    single.close()


def test_queue_steps_back_when_page_beyond_total_is_empty(browser):
    """Страница за концом выборки (между запросами её записи решил другой эксперт):
    «Далее» получает пустое окно при total=30 и возвращается на последнюю непустую —
    30 записей без листалки, повторный запрос с offset=0; не поверхность ошибки."""
    page = _open(browser, queueMany=31, queueManyShrink=True)
    page.get_by_role("tab", name="Очередь лазеек").click()
    panel = page.locator("#lp-panel-queue")
    pager = panel.get_by_role("navigation", name="Страницы очереди")
    expect(panel.locator(".lp-qi")).to_have_count(30)
    expect(pager).to_contain_text("Страница 1 из 2")
    pager.get_by_role("button", name="Далее").click()
    expect(panel.locator(".lp-qi")).to_have_count(30)
    expect(pager).to_have_count(0)                              # одна страница — листалка не нужна
    expect(panel.locator(".lp-qi").first).to_have_attribute("aria-current", "true")
    urls = [c["url"] for c in _calls(page, r"/queue\?")]
    assert urls[-2].endswith("limit=30&offset=30") and urls[-1].endswith("limit=30&offset=0"), urls
    assert not page._lp_errors
    page.close()


def test_queue_does_not_loop_when_last_page_is_empty_but_total_stays(browser):
    """Несогласованные подсчёт и выдача (последняя страница пуста, total = 31):
    пустое состояние без повторных запросов — ровно два /queue?, иначе был бы цикл."""
    page = _open(browser, queueMany=31, queueManyLie=True)
    page.get_by_role("tab", name="Очередь лазеек").click()
    panel = page.locator("#lp-panel-queue")
    expect(panel.locator(".lp-qi")).to_have_count(30)
    panel.get_by_role("navigation", name="Страницы очереди").get_by_role("button", name="Далее").click()
    expect(panel.locator(".lp-state-t")).to_have_text("Очередь лазеек разобрана")
    page.wait_for_timeout(800)
    assert len(_calls(page, r"/queue\?")) == 2
    assert not page._lp_errors
    page.close()


def test_queue_pager_fits_narrow_width(browser):
    """Листалка на 390 px: видна под списком, подпись «Страница 1 из 2», без
    горизонтальной прокрутки страницы и самой листалки (DESIGN.md §7)."""
    page = _open(browser, queueMany=35, width=390)
    page.get_by_role("tab", name="Очередь лазеек").click()
    expect(page.locator("#lp-panel-queue .lp-qi")).to_have_count(30)
    pager = page.locator("#lp-panel-queue .lp-qpager")
    expect(pager).to_contain_text("Страница 1 из 2")
    metrics = pager.evaluate("""n => ({root: document.documentElement.scrollWidth - window.innerWidth,
      self: n.scrollWidth - n.clientWidth, width: n.getBoundingClientRect().width})""")
    assert metrics["root"] <= 0 and metrics["self"] <= 0 and 0 < metrics["width"] <= 390, metrics
    assert not page._lp_errors
    page.close()


def test_queue_types_and_history_show_only_the_selected_scope(browser):
    page = _open(browser)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    expect(page.locator(".lp-qi")).to_have_count(1)
    expect(page.locator(".lp-qi")).to_contain_text("Кэшбэк за переводы")
    expect(page.locator(".lp-qi")).not_to_contain_text("Подмена QR-кода")

    page.get_by_role("button", name="История проверенных записей").click()
    expect(page.locator(".lp-qh1")).to_contain_text("Проверено ЦК КС")
    expect(page.locator(".lp-qi")).to_have_count(1)
    expect(page.locator(".lp-qi")).to_contain_text("Льготный период")
    expect(page.get_by_role("radiogroup", name="Решение")).to_have_count(0)
    expect(page.get_by_role("button", name="Сохранить решение")).to_have_count(0)

    page.get_by_role("tab", name=re.compile("Очередь схем")).click()
    expect(page.locator(".lp-qi")).to_have_count(2)
    expect(page.locator(".lp-qi").first).to_contain_text("Проверенная схема с переводом")
    expect(page.locator(".lp-qi").nth(1)).to_contain_text("Схема подтверждена по снимку")
    assert all("Льготный период" not in text for text in page.locator(".lp-qi").all_inner_texts())
    expect(page.get_by_role("radiogroup", name="Решение")).to_have_count(0)

    page.get_by_role("button", name="Вернуться к текущей очереди").click()
    expect(page.locator(".lp-qi")).to_have_count(1)
    expect(page.locator(".lp-qi")).to_contain_text("Подмена QR-кода")
    expect(page.locator(".lp-qi")).not_to_contain_text("Кэшбэк за переводы")
    expect(page.get_by_role("radiogroup", name="Решение")).to_be_visible()

    urls = [c["url"] for c in page.evaluate("window.__calls") if "/queue?" in c["url"]]
    assert any("classification=vulnerability" in url and "history=true" in url for url in urls)
    assert any("classification=fraud_scheme" in url and "history=true" in url for url in urls)
    assert any("classification=fraud_scheme" in url and "history=false" in url for url in urls)
    page.close()


def test_history_card_keeps_effective_verdict_when_detail_has_preliminary_type(browser):
    """Detail с исходной vulnerability не заменяет fraud_scheme из ответа истории."""
    page = _open(browser)
    page.get_by_role("tab", name="Очередь схем").click()
    page.get_by_role("button", name="История проверенных записей").click()
    page.locator(".lp-qi", has_text="Схема подтверждена по снимку").click()
    page.wait_for_timeout(250)

    expect(page.locator(".lp-qcard .lp-kind")).to_have_text("Мошенническая схема")
    expect(page.locator(".lp-qcard .lp-tl")).to_contain_text("Модель: уязвимость")
    expect(page.locator(".lp-qcard .lp-st-done")).to_contain_text("27.09.2026")
    assert not page._lp_errors
    page.close()


def test_solve_from_catalog_after_history_opens_awaiting_record(browser):
    """История → каталог → «Решить в очереди»: history=false и форма решения;
    обычные вкладки при этом сохраняют режим истории."""
    page = _open(browser)
    page.get_by_role("tab", name="Очередь лазеек").click()
    page.get_by_role("button", name="История проверенных записей").click()
    page.locator("#lp-panel-queue .lp-qi").first.wait_for()
    page.get_by_role("tab", name="База").click()
    page.locator(".lp-c").first.click()
    page.get_by_role("button", name="Решить в очереди").click()
    page.locator("#lp-panel-queue .lp-qi").first.wait_for()

    assert "history=false" in _calls(page, r"/queue\?")[-1]["url"]
    expect(page.locator(".lp-qcard .lp-rd-title")).to_have_text("Кэшбэк за переводы между своими картами")
    expect(page.get_by_role("radiogroup", name="Решение")).to_be_visible()

    page.get_by_role("button", name="История проверенных записей").click()
    page.get_by_role("tab", name="Отклонено ЦК").click()
    page.get_by_role("tab", name="Очередь лазеек").click()
    assert "history=true" in _calls(page, r"/queue\?")[-1]["url"]
    expect(page.get_by_role("radiogroup", name="Решение")).to_have_count(0)
    assert not page._lp_errors
    page.close()


def test_history_verdict_correction_appends_to_the_full_decision_journal(browser):
    page = _open(browser, rich=True)
    page.get_by_role("tab", name="Очередь лазеек").click()
    page.get_by_role("button", name="История проверенных записей").click()
    expect(page.locator(".lp-qi")).to_contain_text("Льготный период")
    page.get_by_role("button", name="Скорректировать вердикт").click()
    dialog = page.get_by_role("dialog", name="Изменить вердикт")
    expect(dialog).to_contain_text("Прежние решения и комментарии останутся без изменений")
    dialog.get_by_role("radio", name="Мошенническая схема").click()
    dialog.get_by_label("Комментарий эксперта").fill("Корректировка: подтверждена схема обмана")
    dialog.get_by_role("button", name="Сохранить").click()
    expect(dialog).to_have_count(0)

    page.get_by_role("tab", name="Очередь схем").click()
    page.locator(".lp-qi", has_text="Льготный период").click()
    timeline = page.locator(".lp-qcard .lp-tl")
    expect(timeline).to_contain_text("Перепроверил: механизм работает")
    expect(timeline).to_contain_text("Корректировка: подтверждена схема обмана")
    expect(timeline).to_contain_text("уязвимость → мошенническая схема")
    sent = _calls(page, r"/records/verdict$", "POST")[-1]["body"]
    assert sent == {
        "record_ids": [3], "classification": "fraud_scheme",
        "comment": "Корректировка: подтверждена схема обмана", "source": "history",
    }
    page.close()



# ── Отклонено ЦК ───────────────────────────────────────────────────────────

def _open_rejected(browser, **cfg):
    page = _open(browser, **cfg)
    page.get_by_role("tab", name="Отклонено ЦК").click()
    page.locator("#lp-panel-queue_rejected").wait_for(state="visible")
    return page


def test_rejected_tab_loads_only_rejected_queue_and_ignores_late_answers(browser):
    """Открытие вкладки — ровно один /queue/rejected?sort=new без параметров типа и
    истории; поздний ответ другой вкладки не попадает в список; без «Истории»."""
    page = _open(browser, slowQueue=True)
    page.get_by_role("tab", name="Очередь лазеек").click()          # медленный ответ /queue
    page.get_by_role("tab", name="Отклонено ЦК").click()           # быстрый /queue/rejected
    panel = page.locator("#lp-panel-queue_rejected")
    expect(panel.locator(".lp-qi")).to_have_count(1)
    expect(panel.locator(".lp-qi")).to_contain_text("Отклонённая экспертом запись")
    page.wait_for_timeout(900)                                         # медленный /queue пришёл позже
    expect(panel.locator(".lp-qi")).to_have_count(1)
    expect(panel).not_to_contain_text("Кэшбэк за переводы")
    rejected = _calls(page, r"/queue/rejected\?")
    # Постраничная выдача добавляет окно первой страницы; типа и истории по-прежнему нет.
    assert len(rejected) == 1 and rejected[0]["url"].endswith("/queue/rejected?sort=new&limit=30&offset=0")
    assert "classification" not in rejected[0]["url"] and "history" not in rejected[0]["url"]
    expect(panel.locator(".lp-qh1")).to_contain_text("Отклонено ЦК КС")
    expect(panel.locator(".lp-qh1").locator("button")).to_have_count(0)   # без переключателя «История»
    expect(panel.locator(".lp-qi-m")).to_contain_text("проверено")
    expect(panel.locator(".lp-qi-m .lp-tnum")).to_have_count(0)         # без вероятности
    expect(page.get_by_role("tab", name="Отклонено ЦК")).to_contain_text("1")  # счётчик totals.rejected
    assert not page._lp_errors
    page.close()


def test_rejected_queue_states_empty_error_and_denied(browser):
    """Пустая выборка — «Нет отклонённых записей» без списка и без «Истории»; сбой
    /queue/rejected — поверхность ошибки с «Повторить»; отказ после открытия вкладки —
    fail-closed экран без записей и без запросов карточек."""
    empty = _open(browser, rejectedEmpty=True)
    empty.get_by_role("tab", name="Отклонено ЦК").click()
    panel = empty.locator("#lp-panel-queue_rejected")
    expect(panel).to_contain_text("Нет отклонённых записей")
    expect(panel).to_contain_text("эксперт ЦК КС отметит пост")
    expect(panel.locator(".lp-qi")).to_have_count(0)
    expect(panel.get_by_role("button", name="История")).to_have_count(0)
    empty.close()

    for fails in (500, "network"):
        broken = _open(browser, rejectedFails=fails)
        broken.get_by_role("tab", name="Отклонено ЦК").click()
        panel = broken.locator("#lp-panel-queue_rejected")
        alert = panel.get_by_role("alert")
        expect(alert).to_contain_text("Не удалось загрузить отклонённые записи")
        expect(alert.get_by_role("button", name="Повторить")).to_be_visible()
        expect(panel).not_to_contain_text("Нет отклонённых записей")
        broken.close()

    denied = _open(browser)
    denied.get_by_role("tab", name="Отклонено ЦК").click()
    expect(denied.locator("#lp-panel-queue_rejected .lp-qi")).to_have_count(1)
    denied.evaluate("window.__rejectQueue = true")                   # роль отозвана после открытия
    denied.get_by_role("tab", name="Очередь лазеек").click()
    denied.get_by_role("tab", name="Отклонено ЦК").click()
    heading = denied.get_by_role("heading", name="Нет доступа к очереди верификации")
    expect(heading).to_be_visible()
    panel = denied.locator("#lp-panel-queue_rejected")
    expect(panel.locator(".lp-qi")).to_have_count(0)
    expect(panel.locator(".lp-qcard")).to_have_count(0)
    content_calls = len(_calls(denied, r"/records/\d+/content"))
    denied.wait_for_timeout(300)
    assert len(_calls(denied, r"/records/\d+/content")) == content_calls   # без запросов карточек
    denied.close()


def test_rejected_card_is_read_only_and_hotkeys_do_not_send_verdict(browser):
    """Карточка отклонённой записи — только чтение: «Проверено экспертом», без формы
    решения; 1/2/3 и Ctrl+Enter не отправляют вердикт; без права — без кнопки
    корректировки, с подсказкой, кто выносит решение."""
    page = _open(browser)
    page.get_by_role("tab", name="Отклонено ЦК").click()
    card = page.locator("#lp-panel-queue_rejected .lp-qcard")
    expect(card).to_contain_text("Проверено экспертом")
    expect(card.get_by_role("radiogroup", name="Решение")).to_have_count(0)
    expect(card.get_by_role("button", name="Сохранить решение")).to_have_count(0)
    expect(card.get_by_role("button", name="Скорректировать вердикт")).to_be_visible()
    for key in ("1", "2", "3", "Control+Enter", "Meta+Enter"):
        page.keyboard.press(key)
    page.wait_for_timeout(300)
    assert _calls(page, r"/records/verdict", "POST") == []
    page.close()

    readonly = _open(browser, canMark=False)
    readonly.get_by_role("tab", name="Отклонено ЦК").click()
    panel = readonly.locator("#lp-panel-queue_rejected")
    expect(panel.get_by_role("button", name="Скорректировать вердикт")).to_have_count(0)
    expect(panel).to_contain_text("Решение выносит эксперт ЦК КС.")
    expect(panel.get_by_role("radiogroup", name="Решение")).to_have_count(0)
    readonly.close()


def test_rejected_correction_sends_history_source_and_returns_record_to_findings(browser):
    """Корректировка из отклонённой очереди: без комментария диалог не отправляет;
    с комментарием — POST с source=history, повторные /queue/rejected и /catalog/summary;
    возврат в «Очередь лазеек» — ожидающие с history=false, запись — в истории находок."""
    page = _open(browser)
    page.get_by_role("tab", name="Отклонено ЦК").click()
    page.get_by_role("button", name="Скорректировать вердикт").click()
    dialog = page.get_by_role("dialog", name="Изменить вердикт")
    dialog.get_by_role("radio", name="Уязвимость").click()
    expect(dialog.get_by_role("button", name="Сохранить")).to_be_disabled()   # без комментария
    assert _calls(page, r"/records/verdict", "POST") == []
    dialog.get_by_label("Комментарий эксперта").fill("Механизм подтверждён повторно")
    dialog.get_by_role("button", name="Сохранить").click()
    expect(dialog).to_have_count(0)
    assert _calls(page, r"/records/verdict", "POST")[-1]["body"] == {
        "record_ids": [7], "classification": "vulnerability",
        "comment": "Механизм подтверждён повторно", "source": "history",
    }
    expect(page.locator("#lp-panel-queue_rejected")).to_contain_text("Нет отклонённых записей")
    assert len(_calls(page, r"/queue/rejected\?")) == 2            # загрузка и перечитывание
    assert len(_calls(page, r"/catalog/summary")) >= 2

    page.get_by_role("tab", name="Очередь лазеек").click()
    back = _calls(page, r"/queue\?")[-1]["url"]
    assert "classification=vulnerability" in back and "history=false" in back and "sort=old" in back
    expect(page.locator(".lp-qi")).not_to_contain_text("Отклонённая экспертом запись")
    page.get_by_role("button", name="История проверенных записей").click()
    expect(page.locator("#lp-qi-7")).to_contain_text("Отклонённая экспертом запись")
    page.close()


def test_rejected_tab_keeps_history_mode_of_other_queues(browser):
    """История «Очереди схем» → «Отклонено ЦК» → «Очередь схем»: отклонённая очередь
    без «Истории», а «Очередь схем» возвращается в режим истории."""
    page = _open(browser)
    page.get_by_role("tab", name="Очередь схем").click()
    page.get_by_role("button", name="История проверенных записей").click()
    expect(page.locator(".lp-qh1")).to_contain_text("Проверено ЦК КС")
    page.get_by_role("tab", name="Отклонено ЦК").click()
    expect(page.locator("#lp-panel-queue_rejected .lp-qi")).to_have_count(1)
    expect(page.get_by_role("button", name="История проверенных записей")).to_have_count(0)
    page.get_by_role("tab", name="Очередь схем").click()
    expect(page.locator(".lp-qh1")).to_contain_text("Проверено ЦК КС")
    last = _calls(page, r"/queue\?")[-1]["url"]
    assert "classification=fraud_scheme" in last and "history=true" in last
    assert _calls(page, r"/queue/rejected\?")[-1]["url"].endswith("/queue/rejected?sort=new&limit=30&offset=0")
    page.close()


# ── Исследование ────────────────────────────────────────────────────────────


def test_research_clarifies_with_chips_and_never_replaces_the_base(browser):
    page = _open(browser)
    page.get_by_role("tab", name="Исследовать").click()
    expect(page.get_by_role("heading", name="Что проверить?")).to_be_visible()
    page.get_by_role("button", name="Схемы с оплатой по QR-коду в СБП").click()
    expect(page.locator(".lp-clar")).to_contain_text("Какие банки смотреть?")
    page.locator(".lp-opt", has_text="Сбербанк").click()
    page.get_by_role("button", name="Начать исследование").click()
    expect(page.locator(".lp-msg-a").last).to_contain_text("Итог исследования")
    expect(page.locator(".lp-cands")).to_contain_text("Подмена QR-кода на кассе")
    # Событие records из потока не подменяет список «Базы».
    page.get_by_role("tab", name=re.compile("База")).click()
    expect(page.locator(".lp-c", has_text="Запись агента")).to_have_count(0)
    expect(page.locator(".lp-c")).to_have_count(3)
    page.close()


def test_saved_research_shows_findings_that_open_in_the_base(browser):
    page = _open(browser)
    page.get_by_role("tab", name="Исследовать").click()
    page.get_by_role("button", name="Открыть исследование Кэшбэк за переводы").click()
    cands = page.locator(".lp-cands")
    expect(cands).to_contain_text("Находки исследования · 1")
    expect(page.get_by_role("button", name="PDF")).to_be_visible()
    cands.locator(".lp-cand").first.click()
    expect(page.get_by_role("tab", name=re.compile("База"))).to_have_attribute("aria-selected", "true")
    expect(page.locator(".lp-rd .lp-rd-title")).to_have_text("Кэшбэк за переводы между своими картами")
    page.close()


# ── Доступ ──────────────────────────────────────────────────────────────────


def test_access_sheet_revokes_role_only_after_undo_window(browser):
    page = _open(browser, clock=True)
    page.get_by_role("button", name="Доступ").click()
    sheet = page.get_by_role("dialog", name="Доступ к модулю")
    expect(sheet).to_contain_text("expert.ivanova")
    sheet.get_by_role("button", name="Отозвать").click()
    expect(sheet).not_to_contain_text("expert.ivanova")
    page.locator(".lp-toast").get_by_role("button", name="Отменить").click()
    expect(sheet).to_contain_text("expert.ivanova")
    assert not _calls(page, r"/admin/roles/revoke", "POST")
    sheet.get_by_role("button", name="Отозвать").click()
    page.clock.run_for(10_500)
    page.wait_for_timeout(200)
    assert _calls(page, r"/admin/roles/revoke", "POST")[-1]["body"] == {"username": "expert.ivanova"}
    page.keyboard.press("Escape")
    expect(sheet).to_have_count(0)
    page.close()


# ── Телефон ─────────────────────────────────────────────────────────────────


def test_phone_width_shows_list_then_record_then_back(browser):
    page = _open(browser, width=390)
    reader = page.locator(".lp-rd-wrap")
    expect(reader).to_be_hidden()
    page.locator(".lp-c").nth(1).click()
    expect(reader).to_be_visible()
    expect(page.locator(".lp-list")).to_be_hidden()
    page.locator(".lp-rd").get_by_role("button", name="База").click()
    expect(page.locator(".lp-list")).to_be_visible()
    width = page.evaluate("document.documentElement.scrollWidth")
    assert width <= 390
    page.close()


# ── Статический контракт ────────────────────────────────────────────────────


def _css():
    return (STATIC / "loophole.css").read_text(encoding="utf-8")


def test_colors_come_only_from_tokens():
    css = re.sub(r"/\*.*?\*/", "", _css(), flags=re.S)
    outside = re.sub(r"(:root|html\.dark)\s*\{[^}]*\}", "", css)
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b|oklch\(|rgba?\(|hsla?\(", outside)


def test_ui_uses_svg_icons_not_emoji():
    jsx = (STATIC / "loophole.jsx").read_text(encoding="utf-8")
    assert not re.findall(r"[\U0001F300-\U0001FAFF☀-➿]", jsx)
    assert "function Icon(" in jsx


def test_legacy_source_panel_is_kept_unchanged_and_isolated():
    css = _css()
    assert "Наследие модуля" in css
    legacy = css[css.index("Наследие модуля"):]
    for rule in (".lp-sources-surface", ".lp-source-card", ".lp-parsers-modal"):
        assert rule in legacy
    # Новые компоненты не делят имена классов со старой панелью.
    new = set(re.findall(r"\.(lp-[a-z0-9-]+)", css[:css.index("Наследие модуля")]))
    old = set(re.findall(r"\.(lp-[a-z0-9-]+)", legacy))
    assert new & old <= {"lp-btn-primary"}



# ── Исправления после аудита 27.09 ──────────────────────────────────────────


def test_prebuilt_page_runs_without_babel(browser):
    page = _open(browser, compiled=True)
    expect(page.get_by_role("heading", name="Аудит уязвимостей", level=1)).to_be_visible()
    assert page.evaluate("typeof window.Babel") == "undefined"
    assert not page._lp_errors
    page.close()


def test_not_confirmed_shows_no_probability_and_cards_say_what_is_checked(browser):
    page = _open(browser)
    cards = page.locator(".lp-kpi")
    expect(cards.nth(2)).to_contain_text("проверено экспертом:")
    page.locator(".lp-hid").get_by_role("button", name="Показать все").click()
    item = page.locator(".lp-c", has_text="Списание за неактивность")
    expect(item).not_to_contain_text("вероятность")
    item.click()
    facts = page.locator(".lp-rd .lp-facts")
    expect(facts).to_contain_text("находки нет")
    expect(page.locator(".lp-rd")).not_to_contain_text("Уверенность модели")
    page.close()


def test_new_selection_opens_its_first_record_and_arrows_move_through_list(browser):
    page = _open(browser)
    page.locator(".lp-c").nth(2).click()
    expect(page.locator(".lp-rd .lp-rd-title")).to_have_text("Льготный период при частичном погашении")
    page.get_by_role("group", name="Тип записи").get_by_role("button", name=re.compile("^Схемы")).click()
    # Карточка прошлой выборки не остаётся: открыта первая запись новой.
    expect(page.locator(".lp-rd .lp-rd-title")).to_have_text("Подмена QR-кода на кассе")
    page.get_by_role("group", name="Тип записи").get_by_role("button", name="Уязвимости и схемы").click()
    page.locator(".lp-c-title").first.focus()
    page.keyboard.press("ArrowDown")
    expect(page.locator(".lp-c-title").nth(1)).to_be_focused()
    expect(page.locator(".lp-rd .lp-rd-title")).to_have_text("Подмена QR-кода на кассе")
    page.close()


def test_headline_doubt_and_expert_history_in_the_card(browser):
    page = _open(browser, rich=True)
    page.locator(".lp-c").nth(1).click()
    reader = page.locator(".lp-rd")
    expect(reader.locator(".lp-rd-title")).to_have_text("Подмена QR-кода поверх кода магазина")
    expect(reader.locator(".lp-rd-topic")).to_have_text("Тема: Подмена QR-кода на кассе")
    expect(reader.locator(".lp-callout-doubt")).to_contain_text(
        "Модель сомневается: похоже на новость без описания приёма.")
    expect(reader).to_contain_text("Копии")
    page.locator(".lp-c", has_text="Льготный период").click()
    expect(reader.locator(".lp-tl")).to_contain_text(
        "Решение ЦК КС (expert.petrov): не подтверждено → уязвимость")
    expect(reader.locator(".lp-tl")).to_contain_text("«Перепроверил: механизм работает»")
    page.close()


def test_queue_decision_applies_to_exact_copies(browser):
    page = _open(browser, rich=True, clock=True)
    page.get_by_role("tab", name="Очередь лазеек").click()
    items = page.locator(".lp-qi")
    expect(items).to_have_count(2)
    expect(items.first).to_contain_text("+1 копия")
    copies = page.get_by_label(re.compile("Применить и к 1 копии в очереди"))
    expect(copies).to_be_checked()
    page.get_by_role("radio", name=re.compile("Не подтверждено")).click()
    page.get_by_label("Комментарий участника ЦК").fill("Одна и та же новость")
    page.get_by_role("button", name="Сохранить решение").click()
    expect(items).to_have_count(0)
    expect(page.locator(".lp-toast")).to_contain_text("для 2 записей")
    page.clock.run_for(10_500)
    page.wait_for_timeout(200)
    body = _calls(page, r"/records/verdict$", "POST")[-1]["body"]
    assert sorted(body["record_ids"]) == [1, 6] and body["source"] == "queue"
    page.close()


# ── Панель решения: «шторка» на малых экранах ────────────────────────────────

def _open_queue_card(browser, width, height, **cfg):
    """Очередь с открытой карточкой на фрейме заданного размера: состояние панели решения
    вычисляется при монтировании, поэтому размер задаётся до загрузки страницы."""
    page = _open(browser, width=width, height=height, **cfg)
    page.get_by_role("tab", name="Очередь лазеек").click()
    page.locator(".lp-qi").first.wait_for()
    if not page.locator(".lp-qcard").is_visible():
        page.locator(".lp-qi").first.click()
    expect(page.locator(".lp-qcard .lp-dec")).to_be_visible()
    return page


_PANEL_METRICS = """() => {
  const panel = document.querySelector('.lp-qcard .lp-dec');
  const h = el => Math.round(el.getBoundingClientRect().height);
  const opts = [...panel.querySelectorAll('.lp-dopt')];
  return {height: h(panel), optHeights: opts.map(h), comHeight: h(panel.querySelector('.lp-dcom')),
    optOver: opts.map(o => o.scrollWidth - o.clientWidth),
    over: document.documentElement.scrollWidth - document.documentElement.clientWidth};
}"""


def test_decision_panel_starts_collapsed_on_small_frames(browser):
    """Десктоп: панель решения раскрыта, как раньше, и сворачивается кнопкой. Фрейм шириной
    ≤ 916 или высотой ≤ 640: панель сразу свёрнута в полосу не выше 64 px — текст записи
    виден; «Развернуть» показывает форму целиком, «Свернуть» прячет её снова."""
    page = _open_queue_card(browser, 1280, 900)
    panel = page.locator(".lp-qcard .lp-dec")
    comment = page.get_by_label("Комментарий участника ЦК")
    expect(panel.get_by_role("button", name="Свернуть")).to_have_attribute("aria-expanded", "true")
    expect(comment).to_be_visible()
    panel.get_by_role("button", name="Свернуть").click()
    expect(comment).to_be_hidden()
    expect(panel.get_by_role("radiogroup", name="Решение")).to_be_hidden()
    assert panel.bounding_box()["height"] <= 64
    panel.get_by_role("button", name="Развернуть").click()
    expect(comment).to_be_visible()
    page.close()
    for width, height in ((1208, 600), (948, 620), (861, 550), (390, 600), (320, 560)):
        page = _open_queue_card(browser, width, height)
        panel = page.locator(".lp-qcard .lp-dec")
        expect(panel.get_by_role("button", name="Развернуть")).to_have_attribute(
            "aria-expanded", "false")
        expect(page.get_by_label("Комментарий участника ЦК")).to_be_hidden()
        expect(panel).to_contain_text("Решение не выбрано")
        assert panel.bounding_box()["height"] <= 64, (width, height)
        panel.get_by_role("button", name="Развернуть").click()
        expect(page.get_by_label("Комментарий участника ЦК")).to_be_visible()
        collapse = panel.get_by_role("button", name="Свернуть")
        expect(collapse).to_have_attribute("aria-expanded", "true")
        expect(collapse).to_be_in_viewport()          # раскрытая панель видна целиком
        # ...и её полоса не спрятана под липкой шапкой карточки (без прокрутки перед кликом).
        geometry = page.evaluate("""() => {
          const head = document.querySelector('.lp-qcard .lp-rd-head').getBoundingClientRect();
          const toggle = document.querySelector('.lp-dec-toggle').getBoundingClientRect();
          return {headBottom: head.bottom, toggleTop: toggle.top, vh: innerHeight};
        }""")
        assert geometry["toggleTop"] >= geometry["headBottom"], (width, height, geometry)
        assert geometry["toggleTop"] + 28 <= geometry["vh"], (width, height, geometry)
        collapse.click()
        expect(page.get_by_label("Комментарий участника ЦК")).to_be_hidden()
        assert not page._lp_errors
        page.close()


def test_decision_panel_follows_frame_size_until_the_expert_toggles(browser):
    """Пока эксперт не трогал кнопку, панель следует за размером экрана (поворот телефона,
    изменение окна); после ручного сворачивания или раскрытия держится его выбор."""
    page = _open_queue_card(browser, 1280, 900)
    toggle = page.locator(".lp-qcard .lp-dec-toggle")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    page.set_viewport_size({"width": 390, "height": 600})
    expect(toggle).to_have_attribute("aria-expanded", "false")
    page.set_viewport_size({"width": 1280, "height": 900})
    expect(toggle).to_have_attribute("aria-expanded", "true")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    page.set_viewport_size({"width": 390, "height": 600})
    page.set_viewport_size({"width": 1280, "height": 900})
    expect(toggle).to_have_attribute("aria-expanded", "false")
    page.close()


def test_shortcuts_expand_collapsed_decision_panel_and_save_ready_draft(browser):
    """Клавиша 1/2/3 на свёрнутой панели выбирает решение, раскрывает её и ставит фокус
    в комментарий; ⌘/Ctrl+Enter по неполному черновику раскрывает панель без запроса,
    по готовому — сохраняет решение, не требуя раскрытия."""
    page = _open_queue_card(browser, 390, 600, clock=True)
    panel = page.locator(".lp-qcard .lp-dec")
    comment = page.get_by_label("Комментарий участника ЦК")
    page.keyboard.press("3")
    expect(comment).to_be_focused()
    expect(page.get_by_role("radio", name=re.compile("Не подтверждено"))).to_have_attribute(
        "aria-checked", "true")
    panel.get_by_role("button", name="Свернуть").click()
    expect(panel).to_contain_text("Не подтверждено · нужен комментарий")
    page.keyboard.press("Control+Enter")
    expect(comment).to_be_focused()
    expect(panel.get_by_role("button", name="Свернуть")).to_have_attribute("aria-expanded", "true")
    assert not _calls(page, r"/records/verdict$", "POST")
    comment.fill("Новость без описания приёма")
    panel.get_by_role("button", name="Свернуть").click()
    expect(panel).to_contain_text("Не подтверждено · готово к сохранению")
    page.keyboard.press("Control+Enter")
    expect(page.locator(".lp-qi")).to_have_count(0)
    page.clock.run_for(10_500)
    page.wait_for_timeout(200)
    sent = _calls(page, r"/records/verdict$", "POST")
    assert len(sent) == 1
    assert sent[0]["body"]["classification"] == "not_confirmed"
    assert sent[0]["body"]["comment"] == "Новость без описания приёма"
    page.close()


def test_collapsed_decision_panel_keeps_draft_across_records(browser):
    """Свёрнутая панель показывает сводку черновика; решение и комментарий записи
    сохраняются при переходе по очереди (J/K) и обратно, панель остаётся свёрнутой."""
    page = _open_queue_card(browser, 861, 550, rich=True)
    panel = page.locator(".lp-qcard .lp-dec")
    title = page.locator(".lp-qcard .lp-rd-title")
    page.keyboard.press("2")
    comment = page.get_by_label("Комментарий участника ЦК")
    expect(comment).to_be_focused()
    comment.fill("Схема обмана")
    panel.get_by_role("button", name="Свернуть").click()
    first = title.inner_text()
    expect(panel).to_contain_text("Мошенническая схема · готово к сохранению")
    page.keyboard.press("j")
    expect(title).not_to_have_text(first)
    expect(panel).to_contain_text("Решение не выбрано")
    page.keyboard.press("k")
    expect(title).to_have_text(first)
    expect(panel).to_contain_text("Мошенническая схема · готово к сохранению")
    panel.get_by_role("button", name="Развернуть").click()
    expect(comment).to_have_value("Схема обмана")
    expect(page.get_by_role("radio", name=re.compile("Мошенническая схема"))).to_have_attribute(
        "aria-checked", "true")
    page.close()


def test_decision_panel_is_compact_on_small_frames(browser):
    """Раскрытая панель на малом фрейме пропорционально меньше: кнопки решения до 40 px
    (на телефоне в две колонки, до 352 px — в одну), комментарий в две строки; панель
    занимает меньше половины высоты 861×550 и 390×600, горизонтальной прокрутки нет."""
    for width, height, limit in ((1208, 580, 232), (861, 550, 264), (390, 600, 288),
                                 (360, 440, 306), (320, 560, 330)):
        page = _open_queue_card(browser, width, height)
        page.locator(".lp-qcard .lp-dec-toggle").click()
        expect(page.get_by_label("Комментарий участника ЦК")).to_be_visible()
        m = page.evaluate(_PANEL_METRICS)
        assert m["height"] <= limit, (width, height, m)
        assert max(m["optHeights"]) <= 56 and m["comHeight"] <= 56, (width, height, m)
        assert max(m["optOver"]) <= 0 and m["over"] <= 0, (width, height, m)
        page.close()


def test_new_research_reuses_the_empty_one(browser):
    page = _open(browser)
    page.get_by_role("tab", name="Исследовать").click()
    expect(page.get_by_role("heading", name="Что проверить?")).to_be_visible()
    page.get_by_role("button", name="Новое исследование", exact=True).click()
    page.wait_for_timeout(300)
    assert not _calls(page, r"/workspace$", "POST")
    expect(page.get_by_label("Сообщение аналитику")).to_be_focused()
    page.close()


def test_phone_opens_record_at_the_card_not_at_page_top(browser):
    page = _open(browser, width=390)
    page.locator(".lp-c").nth(1).click()
    page.wait_for_timeout(200)
    assert page.evaluate("window.scrollY") > 300
    expect(page.locator(".lp-rd .lp-rd-title")).to_be_focused()
    top = page.locator(".lp-rd-head").bounding_box()["y"]
    assert top < 200
    page.close()


# ── Фильтры, поиск и порядок по публикации в очереди (add-queue-filters-search) ──

def _queue_filters(page, panel_id):
    """Панель фильтров очереди вкладки (role=search, «Фильтры очереди»)."""
    return page.locator(f"#{panel_id}").get_by_role("search", name="Фильтры очереди")


def _pick_participant(page, panel_id, text, choice):
    """Поле «Участник ЦК»: ввод текста поиска (логин или ФИО) и выбор подсказки."""
    field = _queue_filters(page, panel_id).get_by_label("Участник ЦК")
    field.fill(text)
    page.get_by_role("option", name=re.compile(choice)).click()
    page.wait_for_timeout(250)
    return field


def test_queue_filters_panel_live_text_search_and_resets(browser):
    """Панель в ожидающей очереди: поля «Текст» и период, без «Наименования»; «/» фокусирует
    «Текст»; три символа — один запрос с q_text (не на каждый символ); «Сброс» очищает всё."""
    page = _open(browser)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    panel = page.locator("#lp-panel-queue")
    filters = _queue_filters(page, "lp-panel-queue")
    for label in ("Текст", "Дата публикации — с", "Дата публикации — по"):
        expect(filters.get_by_label(label)).to_be_visible()
    expect(filters.get_by_text("Наименование")).to_have_count(0)
    expect(filters.get_by_label("Участник ЦК")).to_have_count(0)
    expect(filters.get_by_role("button", name="Сбросить фильтры")).to_have_count(0)
    expect(panel.locator(".lp-qi")).to_have_count(1)

    page.keyboard.press("/")
    text = filters.get_by_label("Текст")
    expect(text).to_be_focused()
    before = len(_calls(page, r"/queue\?"))
    text.type("кэ", delay=40)                                       # два символа — без запроса
    page.wait_for_timeout(600)
    assert len(_calls(page, r"/queue\?")) == before
    text.type("ш", delay=40)                                       # третий символ
    page.wait_for_timeout(600)
    calls = _calls(page, r"/queue\?")
    assert len(calls) == before + 1 and "q_text=" in unquote(calls[-1]["url"])
    expect(filters.get_by_role("button", name="Сбросить фильтры")).to_be_visible()
    expect(filters.locator(".lp-fchip")).to_contain_text(["«кэш»"])

    filters.get_by_role("button", name="Сбросить фильтры").click()
    page.wait_for_timeout(250)
    assert "q_text=" not in _calls(page, r"/queue\?")[-1]["url"]
    expect(filters.get_by_role("button", name="Сбросить фильтры")).to_have_count(0)
    expect(text).to_have_value("")
    assert not page._lp_errors
    page.close()

def test_queue_filters_survive_history_and_participant_resets_in_awaiting(browser):
    """«Переключение истории сохраняет фильтры»: период уходит и в историю; «Участник ЦК»
    появляется только в read-only; «Участник сбрасывается в ожидающей очереди»: после
    возврата participant из запроса исчезает, период остаётся."""
    page = _open(browser)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    filters = _queue_filters(page, "lp-panel-queue")
    filters.get_by_label("Дата публикации — с").fill("2026-09-01")
    page.wait_for_timeout(250)
    assert "period_from=2026-09-01" in _calls(page, r"/queue\?")[-1]["url"]

    page.get_by_role("button", name="История проверенных записей").click()
    page.wait_for_timeout(250)
    history_url = _calls(page, r"/queue\?")[-1]["url"]
    assert "history=true" in history_url and "period_from=2026-09-01" in history_url
    assert "participant=" not in history_url
    assert len(_calls(page, r"/queue/participants")) == 1
    _pick_participant(page, "lp-panel-queue", "Иванова", "Иванова")        # поиск по ФИО
    assert "participant=expert.ivanova" in _calls(page, r"/queue\?")[-1]["url"]
    assert len(_calls(page, r"/queue/participants")) == 1          # список не перезапрашивается

    page.get_by_role("button", name="Вернуться к текущей очереди").click()
    page.wait_for_timeout(250)
    back = _calls(page, r"/queue\?")[-1]["url"]
    assert "history=false" in back and "period_from=2026-09-01" in back
    assert "participant=" not in back
    expect(filters.get_by_label("Участник ЦК")).to_have_count(0)

    # Другой путь в ожидающий режим: участник выбран в «Отклонено ЦК» (read-only), а
    # «Очередь лазеек» осталась в ожидающем режиме — при возврате на неё участник
    # сбрасывается, чтобы «История» затем не подхватила устаревшее значение.
    page.get_by_role("tab", name="Отклонено ЦК").click()
    page.wait_for_timeout(250)
    _pick_participant(page, "lp-panel-queue_rejected", "ivanova", "Иванова")   # поиск по логину
    page.wait_for_timeout(250)
    assert "participant=expert.ivanova" in _calls(page, r"/queue/rejected\?")[-1]["url"]
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    page.wait_for_timeout(250)
    back_awaiting = _calls(page, r"/queue\?")[-1]["url"]
    assert "history=false" in back_awaiting and "participant=" not in back_awaiting
    page.get_by_role("button", name="История проверенных записей").click()
    page.wait_for_timeout(250)
    assert "participant=" not in _calls(page, r"/queue\?")[-1]["url"]
    expect(filters.get_by_label("Участник ЦК")).to_have_value("")
    assert not page._lp_errors
    page.close()


def test_queue_participants_render_options_and_survive_endpoint_failure(browser):
    """«Панель в истории»: варианты из /queue/participants, anonymous → «Без авторизации»;
    при 404/500 список пуст, выбор «Все участники» остаётся, очередь работает."""
    page = _open(browser)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    page.get_by_role("button", name="История проверенных записей").click()
    field = _queue_filters(page, "lp-panel-queue").get_by_label("Участник ЦК")
    field.click()
    expect(page.get_by_role("option")).to_have_text(
        ["Без авторизации", "Иванова И. И.expert.ivanova", "Петров П. П.expert.petrov"])
    expect(field).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Escape")                                    # Esc закрывает подсказки
    expect(page.get_by_role("option")).to_have_count(0)
    page.close()

    for status in (404, 500):
        page = _open(browser, participantsFail=status)
        page.get_by_role("tab", name="Отклонено ЦК").click()
        panel = page.locator("#lp-panel-queue_rejected")
        expect(panel.locator(".lp-qi")).to_have_count(1)          # очередь работает
        field = _queue_filters(page, "lp-panel-queue_rejected").get_by_label("Участник ЦК")
        expect(field).to_have_value("")
        field.click()
        expect(page.get_by_role("listbox", name="Участники ЦК")).to_contain_text(
            "Список участников недоступен")
        assert len(_calls(page, r"/queue/participants")) == 1
        assert not page._lp_errors
        page.close()


def test_queue_order_offers_publication_sorts_in_both_modes_and_survives_tabs(browser):
    """«Прежние варианты на месте»: сегмент «Порядок» — прежние два варианта в обоих режимах;
    «Новый порядок»: икона даты публикации перебирает pub_new → pub_old → порядок режима
    и переживает заход в «Отклонено ЦК»; выбор в сегменте снимает её."""
    page = _open(browser)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    panel = page.locator("#lp-panel-queue")
    order = panel.get_by_role("group", name="Порядок")
    expect(order.get_by_role("button")).to_have_text(["сначала старые", "по вероятности"])
    date_icon = _queue_filters(page, "lp-panel-queue").get_by_role("button", name="Сортировать по дате публикации")
    expect(date_icon).to_have_attribute("aria-pressed", "false")
    date_icon.click()                                            # pub_new
    page.wait_for_timeout(250)
    assert "sort=pub_new" in _calls(page, r"/queue\?")[-1]["url"]

    page.get_by_role("tab", name="Отклонено ЦК").click()
    page.wait_for_timeout(250)
    rejected_order = page.locator("#lp-panel-queue_rejected").get_by_role("group", name="Порядок")
    expect(rejected_order.get_by_role("button")).to_have_text(["сначала новые", "сначала старые"])
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    page.wait_for_timeout(250)
    assert "sort=pub_new" in _calls(page, r"/queue\?")[-1]["url"]      # порядок пережил вкладку
    page.get_by_role("button", name="История проверенных записей").click()
    page.wait_for_timeout(250)
    expect(panel.get_by_role("group", name="Порядок").get_by_role("button")).to_have_text(
        ["сначала новые", "сначала старые"])
    assert not page._lp_errors
    page.close()


def test_queue_empty_state_with_filters_offers_reset_and_restores_previous_text(browser):
    """«Фильтр без совпадений»: «Ничего не найдено по заданным фильтрам» и кнопка
    «Сбросить фильтры»; после сброса — прежнее «Нет отклонённых записей»; панель
    фильтров над пустым состоянием остаётся (иначе фильтр не изменить)."""
    page = _open(browser, rejectedEmpty=True)
    page.get_by_role("tab", name="Отклонено ЦК").click()
    panel = page.locator("#lp-panel-queue_rejected")
    expect(panel.locator(".lp-state-t")).to_have_text("Нет отклонённых записей")
    filters = _queue_filters(page, "lp-panel-queue_rejected")
    expect(filters).to_be_visible()
    filters.get_by_label("Текст").fill("несуществующее")
    filters.get_by_label("Текст").press("Enter")
    page.wait_for_timeout(250)
    expect(panel.locator(".lp-state-t")).to_have_text("Ничего не найдено по заданным фильтрам")
    assert "q_text=" in _calls(page, r"/queue/rejected\?")[-1]["url"]
    reset = panel.locator(".lp-state-a").get_by_role("button", name="Сбросить фильтры")
    expect(reset).to_be_visible()
    reset.click()
    page.wait_for_timeout(250)
    expect(panel.locator(".lp-state-t")).to_have_text("Нет отклонённых записей")
    assert "q_text=" not in _calls(page, r"/queue/rejected\?")[-1]["url"]
    assert not page._lp_errors
    page.close()


def test_queue_filter_change_ignores_late_answer_of_previous_filter(browser):
    """«Поздний ответ»: после смены фильтра ответ прежней выборки пришёл позже —
    на экране остаётся результат нового запроса (пустая выборка под «подмена»),
    а не записи прежнего («кэшбэк»)."""
    page = _open(browser, slowQueue=True)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    panel = page.locator("#lp-panel-queue")
    expect(panel.locator(".lp-qi")).to_have_count(1)
    filters = _queue_filters(page, "lp-panel-queue")
    text = filters.get_by_label("Текст")
    text.type("кэш", delay=40)                              # ответ №1 — с записью (slowQueue)
    text.type("бэк сбп", delay=40)                          # «кэшбэк сбп» — ответ №2
    text.fill("")                                          # сброс текста — ответ №3
    text.type("подмен", delay=40)                           # в «Очереди лазеек» пусто — ответ №4
    page.wait_for_timeout(900)                             # оба медленных ответа пришли
    expect(panel.locator(".lp-state-t")).to_have_text("Ничего не найдено по заданным фильтрам")
    expect(panel).not_to_contain_text("Кэшбэк за переводы")
    assert not page._lp_errors
    page.close()


def test_queue_filter_panel_and_order_segment_fit_their_containers(browser):
    """Ширина 1440 / 1180 / 390: панель фильтров, заголовок списка и корень не выходят за
    контейнер (scrollWidth ≤ clientWidth); «Порядок» — select, все четыре варианта
    доступны без обрезания (design.md: при переполнении сегмента — select)."""
    for width in (1440, 1180, 390):
        page = _open(browser, width=width)
        page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
        expect(page.locator("#lp-panel-queue .lp-qi")).to_have_count(1)
        page.get_by_role("button", name="История проверенных записей").click()
        expect(page.locator("#lp-panel-queue .lp-qi")).to_have_count(1)      # список, не скелет
        toggle = page.locator("#lp-panel-queue .lp-fbtn")                    # ≤672: фильтры за кнопкой
        if toggle.is_visible():
            toggle.click()
        expect(page.locator("#lp-panel-queue").get_by_label("Участник ЦК")).to_be_visible()
        order = page.locator("#lp-panel-queue").get_by_role("group", name="Порядок")
        expect(order.get_by_role("button")).to_have_count(2)
        metrics = page.evaluate("""() => {
          const q = s => document.querySelector("#lp-panel-queue " + s);
          const over = el => el ? el.scrollWidth - el.clientWidth : null;
          const seg = q(".lp-seg"), head = q(".lp-qhead");
          const root = document.getElementById("loophole-root");
          const icon = q(".lp-qsortdate");
          return {panel: over(q(".lp-qfilter")), head: over(head), root: over(root),
            segW: seg.getBoundingClientRect().width, headW: head.clientWidth,
            iconW: icon ? icon.getBoundingClientRect().width : null};
        }""")
        assert metrics["panel"] <= 0 and metrics["head"] <= 0, (width, metrics)
        assert metrics["root"] <= 0, (width, metrics)
        assert metrics["segW"] <= metrics["headW"] + 1, (width, metrics)
        assert metrics["iconW"] and metrics["iconW"] <= 120, (width, metrics)
        assert not page._lp_errors
        page.close()


def test_queue_filter_chip_drops_one_filter_and_slash_focuses_text(browser):
    """Чип активного фильтра убирает только его (остальные остаются); «/» в очереди
    фокусирует «Текст» — как поиск общей базы (DESIGN.md §7)."""
    page = _open(browser)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    filters = _queue_filters(page, "lp-panel-queue")
    filters.get_by_label("Текст").type("обсужд")                      # живой поиск
    filters.get_by_label("Дата публикации — с").fill("2026-09-01")
    page.wait_for_timeout(700)
    expect(filters.locator(".lp-fchip")).to_have_count(2)
    filters.get_by_role("button", name="Убрать фильтр «обсужд»").click()
    page.wait_for_timeout(250)
    last = _calls(page, r"/queue\?")[-1]["url"]
    assert "q_text=" not in last and "period_from=2026-09-01" in last
    expect(filters.locator(".lp-fchip")).to_have_count(1)
    expect(filters.get_by_label("Текст")).to_have_value("")
    page.keyboard.press("/")
    expect(filters.get_by_label("Текст")).to_be_focused()
    assert not page._lp_errors
    page.close()

def test_queue_filters_hide_behind_button_on_phone_while_chips_stay_visible(browser):
    """≤672 (DESIGN.md §5): строка контролов уходит за кнопку «Фильтры · N», поиск остаётся,
    чипы и сброс видны без раскрытия; кнопка раскрывает строку."""
    page = _open(browser, width=390)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    filters = _queue_filters(page, "lp-panel-queue")
    text = filters.get_by_label("Текст")
    expect(text).to_be_visible()
    expect(filters.get_by_label("Дата публикации — с")).to_be_hidden()
    button = filters.get_by_role("button", name=re.compile("^Фильтры"))
    expect(button).to_be_visible()
    text.type("кэш", delay=40)
    page.wait_for_timeout(250)
    expect(button).to_contain_text("Фильтры · 1")
    expect(filters.locator(".lp-fchip")).to_be_visible()           # чипы видны без раскрытия
    expect(filters.get_by_role("button", name="Сбросить фильтры")).to_be_visible()
    button.click()
    expect(filters.get_by_label("Дата публикации — с")).to_be_visible()
    assert not page._lp_errors
    page.close()


def test_queue_long_participant_name_does_not_overflow_on_phone(browser):
    """Длинный идентификатор участника: select.lp-dd и чип не раздвигают страницу на 390
    (текст чипа усекается), documentElement без горизонтальной прокрутки."""
    long_id = "expert." + "verylongsurname" * 6
    page = _open(browser, width=390, participants=[{"user_id": long_id}])
    page.get_by_role("tab", name="Отклонено ЦК").click()
    page.locator("#lp-panel-queue_rejected .lp-qi").first.wait_for()
    page.locator("#lp-panel-queue_rejected .lp-fbtn").click()
    filters = _queue_filters(page, "lp-panel-queue_rejected")
    filters.get_by_label("Участник ЦК").click()                # открыть подсказки
    page.get_by_role("option", name=long_id).click()
    page.wait_for_timeout(250)
    page.wait_for_timeout(250)
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
    panel = page.locator("#lp-panel-queue_rejected .lp-qfilter")
    assert panel.evaluate("el => el.scrollWidth - el.clientWidth") <= 0
    expect(filters.locator(".lp-fchip")).to_contain_text(long_id)
    assert not page._lp_errors
    page.close()


def test_queue_date_sort_icon_cycles_and_order_segment_clears_it(browser):
    """Икона даты публикации: выкл → pub_new → pub_old → порядок режима (ожидающая — old,
    история — new); состояние видно в aria-pressed и title; при активной иконе в сегменте
    «Порядок» ни один вариант не нажат; выбор в сегменте снимает икону."""
    page = _open(browser)
    page.get_by_role("tab", name=re.compile("Очередь лазеек")).click()
    page.locator("#lp-panel-queue .lp-qi").first.wait_for()
    # Ищем по классу: доступное имя иконы меняется вместе с состоянием.
    icon = page.locator("#lp-panel-queue .lp-qsortdate")
    seg = page.locator("#lp-panel-queue").get_by_role("group", name="Порядок")
    expect(icon).to_have_attribute("aria-pressed", "false")
    expect(icon).to_have_attribute("aria-label", "Сортировать по дате публикации")
    icon.click()
    page.wait_for_timeout(250)
    assert "sort=pub_new" in _calls(page, r"/queue\?")[-1]["url"]
    expect(icon).to_have_attribute("aria-pressed", "true")
    expect(icon).to_have_attribute("title", "По дате публикации: сначала свежие")
    expect(icon).to_have_attribute("aria-label", "По дате публикации: сначала свежие")
    expect(seg.locator(".lp-seg-on")).to_have_count(0)               # «Порядок» ничего не выбран
    expect(icon.locator("svg")).to_have_count(2)                     # часы + стрелка направления
    icon.click()
    page.wait_for_timeout(250)
    assert "sort=pub_old" in _calls(page, r"/queue\?")[-1]["url"]
    expect(icon).to_have_attribute("title", "По дате публикации: сначала старые")
    icon.click()
    page.wait_for_timeout(250)
    assert "sort=old" in _calls(page, r"/queue\?")[-1]["url"]         # порядок режима ожидающей
    expect(icon).to_have_attribute("aria-pressed", "false")
    expect(icon).to_have_attribute("aria-label", "Сортировать по дате публикации")
    icon.click()
    page.wait_for_timeout(250)
    seg.get_by_role("button", name="по вероятности").click()
    page.wait_for_timeout(250)
    assert "sort=conf" in _calls(page, r"/queue\?")[-1]["url"]
    expect(icon).to_have_attribute("aria-pressed", "false")           # сегмент снял икону
    page.get_by_role("button", name="История проверенных записей").click()
    page.locator("#lp-panel-queue .lp-qi").first.wait_for()
    for _ in range(3):
        icon.click()
        page.wait_for_timeout(250)
    assert "sort=new" in _calls(page, r"/queue\?")[-1]["url"]        # третий шаг в истории — «сначала новые»
    assert not page._lp_errors
    page.close()


def test_queue_text_filter_is_live_from_three_characters(browser):
    """«Живой поиск по тексту»: два символа — запроса нет; три — очередь перезагружается
    с q_text через ~350 мс без Enter (DESIGN.md §7); возврат к двум символам снимает фильтр;
    чип появляется вместе с фильтром."""
    page = _open(browser)
    page.get_by_role("tab", name=re.compile("Очередь схем")).click()
    panel = page.locator("#lp-panel-queue_schemes")
    expect(panel.locator(".lp-qi")).to_have_count(1)
    filters = _queue_filters(page, "lp-panel-queue_schemes")
    field = filters.get_by_label("Текст")
    before = len(_calls(page, r"/queue\?"))
    field.type("qr", delay=40)                                    # два символа — без фильтра
    page.wait_for_timeout(700)
    assert len(_calls(page, r"/queue\?")) == before
    field.type("-", delay=40)                                     # третий символ
    page.wait_for_timeout(700)
    live = _calls(page, r"/queue\?")[-1]["url"]
    assert "q_text=qr-" in unquote(live) and len(_calls(page, r"/queue\?")) == before + 1
    expect(filters.locator(".lp-fchip")).to_contain_text(["«qr-»"])
    field.type("x", delay=40)                                     # нет совпадений — пусто под фильтром
    expect(panel.locator(".lp-state-t")).to_have_text("Ничего не найдено по заданным фильтрам")
    field.press("Backspace")                                      # снова «qr-»
    expect(panel.locator(".lp-qi")).to_have_count(1)
    field.press("Backspace")                                      # «qr» — фильтр снят
    page.wait_for_timeout(700)
    assert "q_text=" not in _calls(page, r"/queue\?")[-1]["url"]
    expect(filters.locator(".lp-fchip")).to_have_count(0)
    assert not page._lp_errors
    page.close()