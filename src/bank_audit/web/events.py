"""«Мероприятия» раздела «Новостные обзоры»: анонсы и итоги от коллег.

Анонсы собирает digest/events_src.py с сайтов организаторов и календарей; здесь
они ложатся в базу со склейкой повторов. Итоги — журнал или отчёт коллеги в PDF:
при приёме из файла достаём текст и ссылки (pypdf) и рисуем страницы картинками
(pypdfium2, ставится вместе с pdfplumber), чтобы читать прямо в сервисе — на
любом устройстве и без внешних библиотек просмотра.

Что откуда — не смешиваем: у мероприятия видно, с какого сайта оно взято и
когда сайт последний раз его показывал; у итогов — кто из коллег автор (имя
берётся из профиля, в коде имён нет). Прошедшее мероприятие в анонсы не попадает.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from .. import db
from ..digest import events_src as src

log = logging.getLogger(__name__)
MSK = ZoneInfo("Europe/Moscow")
MAX_PDF = 20 * 1024 * 1024
MAX_PAGES = 80
PAGE_W, THUMB_W = 1400, 260          # ширина картинки страницы и миниатюры, px
FRONT_DAYS = 7                       # сколько дней свежие итоги стоят на главной
PAST_DAYS = 90                       # «Прошли недавно»
COLLECT_EVERY_H = 20


class DocError(ValueError):
    """Файл не принят: причина словами."""


def today_msk() -> date:
    return datetime.now(MSK).date()


def _rows(sql: str, p: dict | None = None) -> list[dict]:
    with db.session() as s:
        return [dict(r) for r in s.execute(text(sql), p or {}).mappings().all()]


def _one(sql: str, p: dict | None = None) -> dict | None:
    r = _rows(sql, p)
    return r[0] if r else None


# ── сбор анонсов ────────────────────────────────────────────────────────────
def upsert_found(site: dict, items: list[dict], today: date | None = None) -> dict:
    """Записать найденное на сайте. Повтор — та же дата начала (±1 день) и близкое
    название: тогда мероприятию добавляется источник, а недостающие поля дополняются.
    Сайт организатора главнее каталога: его название, место и ссылка замещают прежние."""
    today = today or today_msk()
    new = merged = seen = 0
    for it in items:
        if it["ends_on"] < today - timedelta(days=PAST_DAYS):
            continue
        norm = src.norm_title(it["title"])
        with db.session() as s:
            known = s.execute(text("""SELECT event_id FROM industry_event_source
                                       WHERE source = :s AND url = :u"""),
                              {"s": site["key"], "u": it["url"]}).scalar()
            if known:
                s.execute(text("""UPDATE industry_event_source SET last_seen = now(), title = :t
                                   WHERE source = :s AND url = :u"""),
                          {"s": site["key"], "u": it["url"], "t": it["title"]})
                # сайт мог перенести мероприятие — даты берём с него, если он один источник
                s.execute(text("""UPDATE industry_event e SET starts_on = :a, ends_on = :b, updated_at = now()
                                   WHERE event_id = :id AND (starts_on, ends_on) IS DISTINCT FROM (:a, :b)
                                     AND (SELECT count(*) FROM industry_event_source x
                                           WHERE x.event_id = e.event_id) = 1"""),
                          {"id": known, "a": it["starts_on"], "b": it["ends_on"]})
                s.commit()
                seen += 1
                continue
            cand = s.execute(text("""SELECT event_id, norm, title, organizer, place, url, note FROM industry_event
                                      WHERE starts_on BETWEEN :a AND :b AND hidden_at IS NULL"""),
                             {"a": it["starts_on"] - timedelta(days=1),
                              "b": it["starts_on"] + timedelta(days=1)}).mappings().all()
            hit = next((c for c in cand if src.same_event(norm, c["norm"])), None)
            if hit:
                eid = hit["event_id"]
                if site.get("aggregator"):
                    # каталог не переписывает то, что сказал организатор; название берём у него,
                    # только если оно заметно короче прежнего («10-я ежегодная практическая…» → суть)
                    if len(it["title"]) + 12 < len(hit["title"]) and not s.execute(text(
                            """SELECT 1 FROM industry_event_source WHERE event_id = :id AND source = ANY(:own)"""),
                            {"id": eid, "own": [x["key"] for x in src.SITES if not x.get("aggregator")]}).scalar():
                        s.execute(text("UPDATE industry_event SET title = :t, norm = :n WHERE event_id = :id"),
                                  {"t": it["title"], "n": norm, "id": eid})
                    s.execute(text("""UPDATE industry_event SET
                                        place = COALESCE(NULLIF(place, ''), NULLIF(:pl, '')),
                                        organizer = COALESCE(NULLIF(organizer, ''), NULLIF(:org, '')),
                                        note = COALESCE(NULLIF(note, ''), NULLIF(:note, '')),
                                        topical = topical OR :top, updated_at = now()
                                      WHERE event_id = :id"""),
                              {"id": eid, "pl": it["place"], "org": it["organizer"], "note": it["note"],
                               "top": it["topical"]})
                else:
                    s.execute(text("""UPDATE industry_event SET title = :t, norm = :n, url = :u,
                                        place = COALESCE(NULLIF(:pl, ''), place), online = :on,
                                        organizer = COALESCE(NULLIF(:org, ''), organizer),
                                        note = COALESCE(NULLIF(:note, ''), note),
                                        starts_on = :a, ends_on = :b, topical = :top, updated_at = now()
                                      WHERE event_id = :id"""),
                              {"id": eid, "t": it["title"], "n": norm, "u": it["url"], "pl": it["place"],
                               "on": it["online"], "org": it["organizer"], "note": it["note"],
                               "a": it["starts_on"], "b": it["ends_on"], "top": it["topical"]})
                merged += 1
            else:
                eid = s.execute(text("""INSERT INTO industry_event
                        (title, starts_on, ends_on, place, online, organizer, url, note, topical, norm)
                        VALUES (:t, :a, :b, :pl, :on, :org, :u, :note, :top, :n) RETURNING event_id"""),
                                {"t": it["title"], "a": it["starts_on"], "b": it["ends_on"], "pl": it["place"],
                                 "on": it["online"], "org": it["organizer"], "u": it["url"], "note": it["note"],
                                 "top": it["topical"], "n": norm}).scalar()
                new += 1
            s.execute(text("""INSERT INTO industry_event_source (source, url, event_id, title)
                               VALUES (:s, :u, :id, :t) ON CONFLICT (source, url) DO NOTHING"""),
                      {"s": site["key"], "u": it["url"], "id": eid, "t": it["title"]})
            s.commit()
    return {"found": len(items), "new": new, "merged": merged, "seen": seen}


def _setting(key: str, value: dict | None = None) -> dict:
    with db.session() as s:
        if value is not None:
            s.execute(text("""INSERT INTO app_setting (key, value, updated_at, updated_by)
                               VALUES (:k, CAST(:v AS jsonb), now(), 'events')
                               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now(),
                                                               updated_by = EXCLUDED.updated_by"""),
                      {"k": key, "v": json.dumps(value, ensure_ascii=False)})
            s.commit()
            return value
        v = s.execute(text("SELECT value FROM app_setting WHERE key = :k"), {"k": key}).scalar()
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            v = None
    return v if isinstance(v, dict) else {}


def collect(force: bool = False) -> dict:
    """Прочитать все сайты и записать найденное. Состояние (когда читали, что вышло) —
    в app_setting: по нему интерфейс честно говорит, какой сайт сегодня не открылся."""
    st = _setting("events_collect")
    now = datetime.now(MSK)
    if not force and st.get("at"):
        try:
            if now - datetime.fromisoformat(st["at"]) < timedelta(hours=COLLECT_EVERY_H):
                return {"skipped": True}
        except ValueError:
            pass
    sites = dict(st.get("sites") or {})
    total = {"new": 0, "merged": 0}
    for site in src.SITES:
        items, err = src.fetch_site(site, now.date())
        prev = sites.get(site["key"]) or {}
        if err:
            sites[site["key"]] = {**prev, "error": err, "tried_at": now.isoformat(timespec="minutes")}
            log.warning("[events] %s: %s", site["key"], err)
            continue
        r = upsert_found(site, items, now.date())
        total["new"] += r["new"]
        total["merged"] += r["merged"]
        sites[site["key"]] = {"ok_at": now.isoformat(timespec="minutes"), "found": r["found"], "error": None}
    _setting("events_collect", {"at": now.isoformat(timespec="minutes"), "sites": sites})
    log.info("[events] сбор анонсов: %s", total)
    return {**total, "sites": sites}


async def events_background_loop() -> None:
    """Анонсы — раз в сутки; проверка раз в час, первый проход через три минуты после старта."""
    import asyncio
    await asyncio.sleep(180)
    while True:
        try:
            await asyncio.to_thread(collect)
        except Exception:  # noqa: BLE001 — нет таблиц или сети: раздел живёт на том, что собрано
            log.warning("[events] сбор анонсов не прошёл", exc_info=True)
        await asyncio.sleep(3600)


# ── приём PDF ───────────────────────────────────────────────────────────────
def read_pdf(data: bytes, images: bool = True) -> dict:
    """Текст и ссылки по страницам, картинки страниц. Ссылки — с местом на странице
    в долях её размера: интерфейс кладёт их поверх картинки."""
    if not data.startswith(b"%PDF"):
        raise DocError("Это не PDF. Сохраните документ в PDF и приложите снова.")
    if len(data) > MAX_PDF:
        raise DocError("Файл больше 20 МБ.")
    from pypdf import PdfReader
    try:
        rd = PdfReader(io.BytesIO(data))
        n = len(rd.pages)
    except Exception as e:  # noqa: BLE001
        raise DocError("PDF не читается: файл повреждён или защищён паролем.") from e
    if not 0 < n <= MAX_PAGES:
        raise DocError(f"В документе {n} страниц, принимаем до {MAX_PAGES}.")
    texts, links = [], []
    for i, pg in enumerate(rd.pages):
        try:
            texts.append((pg.extract_text() or "").strip())
        except Exception:  # noqa: BLE001 — страница-картинка: текста нет
            texts.append("")
        w, h = float(pg.mediabox.width) or 1.0, float(pg.mediabox.height) or 1.0
        for a in (pg.get("/Annots") or []):
            try:
                a = a.get_object()
                uri, rc = (a.get("/A") or {}).get("/URI"), a.get("/Rect")
                if not uri or not rc or not str(uri).lower().startswith(("http://", "https://")):
                    continue
                x1, y1, x2, y2 = (float(v) for v in rc)
                links.append({"p": i + 1, "u": str(uri)[:800],
                              "l": round(min(x1, x2) / w * 100, 2), "t": round((1 - max(y1, y2) / h) * 100, 2),
                              "w": round(abs(x2 - x1) / w * 100, 2), "h": round(abs(y2 - y1) / h * 100, 2)})
            except Exception:  # noqa: BLE001 — кривая аннотация не мешает остальным
                continue
    title = ""
    try:
        title = str((rd.metadata or {}).get("/Title") or "").strip()
    except Exception:  # noqa: BLE001
        pass
    return {"pages": n, "text": texts, "links": links, "title": title,
            "images": render_pages(data) if images else []}


def render_pages(data: bytes) -> list[dict]:
    import pypdfium2 as pdfium
    out = []
    pdf = pdfium.PdfDocument(data)
    try:
        for i in range(len(pdf)):
            page = pdf[i]
            wpt = page.get_width() or 595.0
            img = page.render(scale=PAGE_W / wpt).to_pil().convert("RGB")
            big, small = io.BytesIO(), io.BytesIO()
            img.save(big, "JPEG", quality=84, optimize=True)
            th = img.copy()
            th.thumbnail((THUMB_W, THUMB_W * 3))
            th.save(small, "JPEG", quality=78, optimize=True)
            out.append({"n": i + 1, "w": img.width, "h": img.height,
                        "img": big.getvalue(), "thumb": small.getvalue()})
    finally:
        pdf.close()
    return out


def _sections(texts: list[str]) -> list[str]:
    """Подпись страницы для содержания: первая содержательная строка её текста."""
    out = []
    for i, t in enumerate(texts):
        lines = [x.strip() for x in t.splitlines() if len(x.strip()) > 3]
        # верхний колонтитул повторяется на каждой странице — в нём рубрика стоит последней
        head = lines[0] if lines else ""
        label = ""
        if i == 0:
            label = "Обложка"
        elif head:
            m = re.search(r"(?:·|—|\|)\s*итоги\s+\d{4}\s+(.{3,40})$", head, re.I)
            label = (m.group(1) if m else (lines[1] if len(lines) > 1 else head)).strip()
        label = re.sub(r"\s+", " ", label)[:48]
        out.append(label[:1].upper() + label[1:].lower() if label.isupper() else label)
    return out


def add_doc(*, data: bytes, filename: str, event_id: int, authors: list[str], created_by: str,
            title: str = "", annotation: str = "", highlights: list[str] | None = None,
            kind: str = "journal", front_days: int = FRONT_DAYS, publish: bool = True) -> dict:
    """Принять журнал или отчёт. Авторы — логины коллег; имена покажет интерфейс из профилей."""
    info = read_pdf(data)
    sha = hashlib.sha256(data).hexdigest()
    if not _one("SELECT 1 AS x FROM industry_event WHERE event_id = :e", {"e": event_id}):
        raise DocError("Мероприятие не найдено.")
    dup = _one("""SELECT doc_id FROM industry_event_doc
                   WHERE sha256 = :s AND event_id = :e AND status <> 'withdrawn'""", {"s": sha, "e": event_id})
    if dup:
        raise DocError(f"Этот файл уже опубликован (документ {dup['doc_id']}).")
    name = re.split(r"[\\/]", filename or "document.pdf")[-1][:160]
    day = today_msk()
    with db.session() as s:
        doc_id = s.execute(text("""
            INSERT INTO industry_event_doc (event_id, kind, title, annotation, highlights, filename, size, sha256,
                                            pages, sections, links, page_text, data, status, created_by,
                                            published_at, front_until)
            VALUES (:e, :k, :t, :a, CAST(:h AS jsonb), :f, :sz, :sha, :p, CAST(:sec AS jsonb),
                    CAST(:l AS jsonb), CAST(:pt AS jsonb), :d, :st, :by, :pub, :fu)
            RETURNING doc_id"""),
            {"e": event_id, "k": kind, "t": (title or info["title"] or name)[:300], "a": annotation.strip() or None,
             "h": json.dumps([x.strip() for x in (highlights or []) if x.strip()][:6], ensure_ascii=False),
             "f": name, "sz": len(data), "sha": sha, "p": info["pages"],
             "sec": json.dumps(_sections(info["text"]), ensure_ascii=False),
             "l": json.dumps(info["links"], ensure_ascii=False),
             "pt": json.dumps(info["text"], ensure_ascii=False), "d": data,
             "st": "published" if publish else "draft", "by": created_by,
             "pub": datetime.now(MSK) if publish else None,
             "fu": day + timedelta(days=front_days) if publish and front_days > 0 else None}).scalar()
        for im in info["images"]:
            s.execute(text("""INSERT INTO industry_event_doc_page (doc_id, n, w, h, img, thumb)
                               VALUES (:d, :n, :w, :h, :img, :th)"""),
                      {"d": doc_id, "n": im["n"], "w": im["w"], "h": im["h"], "img": im["img"], "th": im["thumb"]})
        for u in dict.fromkeys(a for a in authors if a):
            s.execute(text("""INSERT INTO industry_event_person (event_id, username, role, doc_id)
                               VALUES (:e, :u, 'author', :d) ON CONFLICT DO NOTHING"""),
                      {"e": event_id, "u": u, "d": doc_id})
        s.commit()
    return {"doc_id": doc_id, "pages": info["pages"], "links": len(info["links"])}


# ── коллега добавляет сам: мероприятие и итоги ──────────────────────────────
PICK_DAYS = 150                      # за сколько дней назад предлагать мероприятия для итогов
_STAGED: dict[tuple[str, str], dict] = {}        # (логин, метка) → принятый файл до публикации, полчаса


def add_event(*, title: str, starts_on: date, ends_on: date | None = None, place: str = "",
              online: bool = False, organizer: str = "", url: str = "", added_by: str) -> dict:
    """Мероприятие от коллеги. Такое же уже есть (та же дата ±1 день, близкое название) — вернём его."""
    title = re.sub(r"\s+", " ", title or "").strip()
    if len(title) < 4:
        raise DocError("Укажите название мероприятия.")
    ends_on = ends_on or starts_on
    if ends_on < starts_on or (ends_on - starts_on).days > 60:
        raise DocError("Проверьте даты: окончание не раньше начала.")
    if not date(2020, 1, 1) <= starts_on <= today_msk() + timedelta(days=800):
        raise DocError("Проверьте дату мероприятия.")
    url = (url or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        raise DocError("Ссылка должна начинаться с https://")
    norm = src.norm_title(title)
    with db.session() as s:
        cand = s.execute(text("""SELECT event_id, norm FROM industry_event
                                  WHERE starts_on BETWEEN :a AND :b AND hidden_at IS NULL"""),
                         {"a": starts_on - timedelta(days=1), "b": starts_on + timedelta(days=1)}).mappings().all()
        hit = next((c for c in cand if c["norm"] == norm or src.same_event(norm, c["norm"])), None)
        if hit:
            return {"event_id": hit["event_id"], "existing": True}
        eid = s.execute(text("""INSERT INTO industry_event
                (title, starts_on, ends_on, place, online, organizer, url, topical, added_by, norm)
                VALUES (:t, :a, :b, :pl, :on, :org, :u, true, :by, :n) RETURNING event_id"""),
                        {"t": title[:300], "a": starts_on, "b": ends_on, "pl": (place or "").strip()[:160],
                         "on": bool(online), "org": (organizer or "").strip()[:160], "u": url[:800],
                         "by": added_by, "n": norm}).scalar()
    return {"event_id": eid, "existing": False}


def pick_events() -> list[dict]:
    """Мероприятия, к которым можно приложить итоги: недавно прошедшие и идущие (свежие сверху)."""
    day = today_msk()
    rows = _rows(_EV_SQL + " AND e.starts_on BETWEEN :a AND :b ORDER BY e.starts_on DESC, e.event_id DESC",
                 {"a": day - timedelta(days=PICK_DAYS), "b": day + timedelta(days=1)})
    return [{"id": r["event_id"], "title": r["title"], "starts_on": r["starts_on"].isoformat(),
             "ends_on": r["ends_on"].isoformat(), "organizer": r["organizer"] or "", "place": r["place"] or ""}
            for r in rows]


def suggest_event(title: str, first_text: str) -> dict | None:
    """Про какое мероприятие файл: название мероприятия целиком встречается в заголовке
    или на первой странице. Не нашли — человек выберет сам."""
    hay = src.norm_title(f"{title} {first_text[:2500]}")
    hay_stems = {w[:6] for w in hay.split() if len(w) > 2}
    best = None
    for ev in pick_events():
        stems = {w[:6] for w in src.norm_title(ev["title"]).split() if len(w) > 2}
        if len(stems) >= 2 and stems <= hay_stems and (best is None or len(stems) > best[0]):
            best = (len(stems), ev)
    return best[1] if best else None


def stage_file(username: str, token: str, data: bytes, filename: str) -> dict:
    """Принять файл итогов до публикации: проверить, прочитать название, страницы и текст."""
    import time
    now = time.monotonic()
    for k in [k for k, v in _STAGED.items() if now - v["at"] > 1800]:
        _STAGED.pop(k, None)
    for k in [k for k in _STAGED if k[0] == username]:        # один неопубликованный файл на человека
        _STAGED.pop(k, None)
    info = read_pdf(data, images=False)
    name = re.split(r"[\\/]", filename or "document.pdf")[-1][:160]
    _STAGED[(username, token)] = {"at": now, "data": data, "name": name}
    first = info["text"][0] if info["text"] else ""
    return {"token": token, "filename": name, "size": len(data), "pages": info["pages"],
            "links": len(info["links"]), "title": info["title"] or re.sub(r"\.pdf$", "", name, flags=re.I).replace("_", " "),
            "event": suggest_event(info["title"], first), "text": "\n".join(info["text"])[:6000]}


def staged(username: str, token: str) -> dict | None:
    return _STAGED.get((username, token))


def unstage(username: str, token: str) -> None:
    _STAGED.pop((username, token), None)


def known_users(usernames: list[str]) -> list[str]:
    us = list(dict.fromkeys(u for u in usernames if u))
    if not us:
        return []
    got = {r["username"] for r in _rows("SELECT username FROM app_user WHERE username = ANY(:u)", {"u": us})}
    return [u for u in us if u in got]


_DRAFT_SYS = (
    "Ты помогаешь сотруднику банка коротко представить коллегам его отчёт о мероприятии. По тексту отчёта "
    "напиши аннотацию — два-три предложения простым русским языком о том, что в отчёте, — и три-четыре "
    "главных пункта (каждый — одна строка до 120 знаков). Только то, что есть в тексте: без оценок, без "
    "выдуманных чисел и имён. Ответь JSON: {\"annotation\": \"…\", \"highlights\": [\"…\"]}.")


async def draft_annotation(doc_text: str) -> dict:
    """Набросок аннотации быстрой моделью. Сбой — пусто: человек напишет сам."""
    if len((doc_text or "").strip()) < 200:
        return {}
    try:
        from ..ai.analyst import fast_model
        from ..ai.llm_utils import _loose_json_loads
        from ..ai.report_title import _client
        resp = await _client().chat.completions.create(
            model=fast_model(), max_tokens=600,
            messages=[{"role": "system", "content": _DRAFT_SYS}, {"role": "user", "content": doc_text[:6000]}])
        j = _loose_json_loads(resp.choices[0].message.content or "")
        if not isinstance(j, dict):
            return {}
        return {"annotation": re.sub(r"\s+", " ", str(j.get("annotation") or "")).strip()[:900],
                "highlights": [re.sub(r"\s+", " ", str(x)).strip()[:200] for x in (j.get("highlights") or [])
                               if str(x).strip()][:4]}
    except Exception as e:  # noqa: BLE001 — набросок не обязателен
        log.warning("[events] набросок аннотации не получен (%s)", type(e).__name__)
        return {}


def show_on_front(doc_id: int, days: int = FRONT_DAYS) -> None:
    """Показать итоги на главной (плашка, лента, письмо следующего дня)."""
    with db.session() as s:
        s.execute(text("""UPDATE industry_event_doc SET front_until = :u, mailed_on = NULL
                           WHERE doc_id = :d AND status = 'published'"""),
                  {"d": doc_id, "u": today_msk() + timedelta(days=days)})


def doc_owner(doc_id: int) -> str | None:
    r = _one("SELECT created_by FROM industry_event_doc WHERE doc_id = :d", {"d": doc_id})
    return r["created_by"] if r else None


def notify_owners(doc_id: int, actor: str, owners: list[str]) -> int:
    """Владельцу сервиса: коллега опубликовал итоги — решить, показывать ли на главной."""
    from . import notices
    d = doc_meta(doc_id, admin=True)
    if not d or not owners:
        return 0
    return notices.notify(owners, "event_doc", actor=actor, link="#events?tab=results",
                          ref={"doc_id": doc_id, "title": d["title"], "pending": True,
                               "event": (d.get("event") or {}).get("title")})


# ── правка итогов: авторы и владелец сервиса ────────────────────────────────
def can_edit(doc_id: int, username: str, admin: bool = False) -> bool:
    """Править могут авторы (все, кто указан у документа), тот, кто его загрузил, и владелец сервиса."""
    if admin:
        return bool(_one("SELECT 1 AS x FROM industry_event_doc WHERE doc_id = :d", {"d": doc_id}))
    return bool(_one("""SELECT 1 AS x FROM industry_event_doc d
                         WHERE d.doc_id = :d AND (d.created_by = :u OR EXISTS (
                               SELECT 1 FROM industry_event_person p
                                WHERE p.doc_id = d.doc_id AND p.username = :u AND p.role = 'author'))""",
                     {"d": doc_id, "u": username}))


def update_doc(doc_id: int, *, title: str | None = None, annotation: str | None = None,
               highlights: list[str] | None = None) -> None:
    """Название, «о чём итоги», «главное». None — поле не трогаем."""
    sets, p = [], {"d": doc_id}
    if title is not None:
        if not title.strip():
            raise DocError("Название не может быть пустым.")
        sets.append("title = :t")
        p["t"] = title.strip()[:300]
    if annotation is not None:
        sets.append("annotation = :a")
        p["a"] = annotation.strip()[:1200] or None
    if highlights is not None:
        sets.append("highlights = CAST(:h AS jsonb)")
        p["h"] = json.dumps([x.strip()[:240] for x in highlights if x and x.strip()][:6], ensure_ascii=False)
    if not sets:
        return
    with db.session() as s:
        s.execute(text(f"UPDATE industry_event_doc SET {', '.join(sets)} WHERE doc_id = :d"), p)


def replace_file(doc_id: int, data: bytes, filename: str) -> dict:
    """Заменить файл: адрес документа, авторы и срок показа остаются прежними,
    страницы, текст и ссылки берутся из нового файла."""
    info = read_pdf(data)
    sha = hashlib.sha256(data).hexdigest()
    name = re.split(r"[\\/]", filename or "document.pdf")[-1][:160]
    with db.session() as s:
        if not s.execute(text("SELECT 1 FROM industry_event_doc WHERE doc_id = :d FOR UPDATE"), {"d": doc_id}).scalar():
            raise DocError("Документ не найден.")
        s.execute(text("""UPDATE industry_event_doc SET filename = :f, size = :sz, sha256 = :sha, pages = :p,
                                 sections = CAST(:sec AS jsonb), links = CAST(:l AS jsonb),
                                 page_text = CAST(:pt AS jsonb), data = :data
                           WHERE doc_id = :d"""),
                  {"d": doc_id, "f": name, "sz": len(data), "sha": sha, "p": info["pages"],
                   "sec": json.dumps(_sections(info["text"]), ensure_ascii=False),
                   "l": json.dumps(info["links"], ensure_ascii=False),
                   "pt": json.dumps(info["text"], ensure_ascii=False), "data": data})
        s.execute(text("DELETE FROM industry_event_doc_page WHERE doc_id = :d"), {"d": doc_id})
        for im in info["images"]:
            s.execute(text("""INSERT INTO industry_event_doc_page (doc_id, n, w, h, img, thumb)
                               VALUES (:d, :n, :w, :h, :img, :th)"""),
                      {"d": doc_id, "n": im["n"], "w": im["w"], "h": im["h"], "img": im["img"], "th": im["thumb"]})
    return {"doc_id": doc_id, "pages": info["pages"], "links": len(info["links"])}


def set_status(doc_id: int, published: bool) -> None:
    """Снять с публикации или вернуть. Снятое видят только авторы и владелец сервиса."""
    with db.session() as s:
        s.execute(text("""UPDATE industry_event_doc
                             SET status = :st, published_at = COALESCE(published_at, now())
                           WHERE doc_id = :d"""),
                  {"d": doc_id, "st": "published" if published else "withdrawn"})


# Файл приходит частями: прокси перед сервисом не пропускает тело больше мегабайта.
# Части лежат в памяти процесса (сервис — один процесс) не дольше десяти минут.
_PARTS: dict[tuple[str, str], dict] = {}
PART_MAX = 800 * 1024


def put_part(username: str, upload: str, i: int, of: int, chunk: bytes) -> bytes | None:
    """Принять часть файла. Возвращает весь файл, когда пришла последняя часть."""
    import time
    now = time.monotonic()
    for k in [k for k, v in _PARTS.items() if now - v["at"] > 600]:
        _PARTS.pop(k, None)
    if not re.fullmatch(r"[0-9a-z]{8,40}", upload or "") or not 1 <= of <= 60 or not 0 <= i < of:
        raise DocError("Загрузка прервалась. Выберите файл ещё раз.")
    if len(chunk) > PART_MAX:
        raise DocError("Часть файла слишком большая.")
    key = (username, upload)
    st = _PARTS.setdefault(key, {"at": now, "of": of, "parts": {}})
    if st["of"] != of:
        _PARTS.pop(key, None)
        raise DocError("Загрузка прервалась. Выберите файл ещё раз.")
    st["parts"][i] = chunk
    st["at"] = now
    if sum(len(c) for c in st["parts"].values()) > MAX_PDF:
        _PARTS.pop(key, None)
        raise DocError("Файл больше 20 МБ.")
    if len(st["parts"]) < of:
        return None
    _PARTS.pop(key, None)
    return b"".join(st["parts"][n] for n in range(of))


# ── выдача ──────────────────────────────────────────────────────────────────
def _people(event_ids: list[int]) -> dict[int, list[dict]]:
    if not event_ids:
        return {}
    out: dict[int, list[dict]] = {}
    for r in _rows("""SELECT p.event_id, p.doc_id, p.role, p.username,
                             COALESCE(NULLIF(u.display_name, ''), p.username) AS name
                        FROM industry_event_person p LEFT JOIN app_user u USING (username)
                       WHERE p.event_id = ANY(:ids) ORDER BY p.created_at, p.username""", {"ids": event_ids}):
        out.setdefault(r["event_id"], []).append(r)
    return out


def _ev(r: dict) -> dict:
    labels = [src.SITE_LABEL.get(k, k) for k in (r.get("sources") or []) if k]
    return {"id": r["event_id"], "title": r["title"], "starts_on": r["starts_on"].isoformat(),
            "ends_on": r["ends_on"].isoformat(), "place": r["place"] or "", "online": bool(r["online"]),
            "organizer": r["organizer"] or "", "url": r["url"] or "", "note": r["note"] or "",
            "topical": bool(r["topical"]), "sources": list(dict.fromkeys(labels)),
            "by_colleague": bool(r.get("added_by"))}


_EV_SQL = """SELECT e.*, (SELECT array_agg(DISTINCT x.source) FROM industry_event_source x
                           WHERE x.event_id = e.event_id) AS sources
               FROM industry_event e WHERE e.hidden_at IS NULL"""


def _doc(r: dict, people: list[dict]) -> dict:
    return {"id": r["doc_id"], "kind": r["kind"], "title": r["title"], "annotation": r["annotation"] or "",
            "highlights": r["highlights"] or [], "pages": r["pages"], "filename": r["filename"],
            "size": r["size"], "v": r["sha256"][:10],
            "published_at": r["published_at"].isoformat() if r["published_at"] else None,
            "fresh": bool(r["front_until"] and r["front_until"] >= today_msk()),
            "pending": r["front_until"] is None,        # ещё не показывали на главной и не сообщали коллегам
            "authors": [{"name": p["name"]} for p in people if p["role"] == "author" and p["doc_id"] == r["doc_id"]]}


_DOC_COLS = """d.doc_id, d.event_id, d.kind, d.title, d.annotation, d.highlights, d.pages, d.filename, d.size,
               d.sha256, d.published_at, d.front_until"""


_STATS: dict = {"at": -1e9, "v": {}}


def doc_stats() -> dict[int, dict]:
    """Сколько человек открыли и скачали каждый документ — по людям, не по нажатиям.
    Считаем по журналу интерфейса (события event_doc_open / event_doc_download); минуту держим в памяти."""
    import time
    now = time.monotonic()
    if now - _STATS["at"] < 60:
        return _STATS["v"]
    out: dict[int, dict] = {}
    try:
        since = _one("SELECT min(created_at) AS t FROM industry_event_doc")
        if since and since["t"]:
            for r in _rows("""SELECT payload->>'doc' AS doc, payload->>'action' AS action,
                                     count(DISTINCT username) AS n
                                FROM usage_event
                               WHERE kind = 'ui' AND page = 'events' AND created_at >= :t
                                 AND payload->>'action' IN ('event_doc_open', 'event_doc_download')
                                 AND payload->>'doc' ~ '^[0-9]+$'
                               GROUP BY 1, 2""", {"t": since["t"]}):
                key = "opened" if r["action"] == "event_doc_open" else "downloaded"
                out.setdefault(int(r["doc"]), {"opened": 0, "downloaded": 0})[key] = int(r["n"])
    except Exception:  # noqa: BLE001 — счётчик не должен ронять страницу
        log.warning("[events] счётчик открытий не посчитан", exc_info=True)
    _STATS.update(at=now, v=out)
    return out


def listing(username: str = "", admin: bool = False) -> dict:
    """Всё для страницы «Мероприятия»: анонсы, итоги от коллег, недавно прошедшие, состояние сайтов.
    Снятые с публикации итоги видят только их авторы и владелец сервиса — чтобы вернуть."""
    day = today_msk()
    evs = _rows(_EV_SQL + " AND e.ends_on >= :d ORDER BY e.starts_on, e.ends_on, e.event_id",
                {"d": day - timedelta(days=PAST_DAYS)})
    docs = _rows(f"""SELECT {_DOC_COLS}, d.status, d.created_by FROM industry_event_doc d
                      WHERE d.status IN ('published', 'withdrawn') ORDER BY d.published_at DESC""")
    ev_ids = list({d["event_id"] for d in docs})
    with_doc = {r["event_id"]: r for r in (_rows(_EV_SQL + " AND e.event_id = ANY(:ids)", {"ids": ev_ids})
                                           if ev_ids else [])}
    ppl = _people(ev_ids)
    out_docs, stats = [], doc_stats()
    for d in docs:
        if d["event_id"] not in with_doc:
            continue
        people = ppl.get(d["event_id"], [])
        mine = admin or d["created_by"] == username or any(
            p["username"] == username and p["role"] == "author" and p["doc_id"] == d["doc_id"] for p in people)
        if d["status"] != "published" and not mine:
            continue
        out_docs.append({**_doc(d, people), "event": _ev(with_doc[d["event_id"]]), "can_edit": mine,
                         "withdrawn": d["status"] != "published",
                         **(stats.get(d["doc_id"]) or {"opened": 0, "downloaded": 0})})
    # событие со снятыми итогами для остальных — обычное «прошло недавно»
    with_pub = {d["event_id"] for d in docs if d["status"] == "published"}
    st = _setting("events_collect")
    sites = []
    for s in src.SITES:
        x = (st.get("sites") or {}).get(s["key"]) or {}
        sites.append({"key": s["key"], "label": s["label"], "url": s["url"], "ok_at": x.get("ok_at"),
                      "error": bool(x.get("error")), "tried_at": x.get("tried_at")})
    return {"today": day.isoformat(),
            "upcoming": [_ev(e) for e in evs if e["ends_on"] >= day],
            "past": [_ev(e) for e in reversed(evs) if e["ends_on"] < day and e["event_id"] not in with_pub
                     and e["topical"]][:40],
            "docs": out_docs, "sites": sites, "collected_at": st.get("at"), "can_front": admin,
            "pick": pick_events()}


def front() -> dict:
    """Для главной страницы «Новостных обзоров»: ближайшие по теме и свежие итоги.
    Пусто и то и другое — плашки нет."""
    day = today_msk()
    # на главную — только надёжное: с сайта организатора (регулятор, ассоциация), добавленное
    # коллегой или подтверждённое двумя сайтами; одиночная строка каталога остаётся в разделе
    own = [x["key"] for x in src.SITES if not x.get("aggregator")]
    up = _rows(_EV_SQL + """ AND e.ends_on >= :d AND e.starts_on <= :lim AND e.topical
                            AND (e.added_by IS NOT NULL
                                 OR EXISTS (SELECT 1 FROM industry_event_source x
                                             WHERE x.event_id = e.event_id AND x.source = ANY(:own))
                                 OR (SELECT count(DISTINCT x.source) FROM industry_event_source x
                                      WHERE x.event_id = e.event_id) > 1)
                            ORDER BY e.starts_on, e.ends_on, e.event_id LIMIT 3""",
               {"d": day, "lim": day + timedelta(days=45), "own": own})
    docs = _rows(f"""SELECT {_DOC_COLS} FROM industry_event_doc d
                      WHERE d.status = 'published' AND d.front_until >= :d
                      ORDER BY d.published_at DESC LIMIT 2""", {"d": day})
    ev_ids = list({d["event_id"] for d in docs})
    evs = {r["event_id"]: r for r in (_rows(_EV_SQL + " AND e.event_id = ANY(:ids)", {"ids": ev_ids})
                                      if ev_ids else [])}
    ppl = _people(ev_ids)
    return {"today": day.isoformat(), "upcoming": [_ev(e) for e in up],
            "docs": [{**_doc(d, ppl.get(d["event_id"], [])), "event": _ev(evs[d["event_id"]])}
                     for d in docs if d["event_id"] in evs]}


def doc_meta(doc_id: int, admin: bool = False, username: str = "") -> dict | None:
    r = _one(f"""SELECT {_DOC_COLS}, d.sections, d.links, d.status FROM industry_event_doc d
                  WHERE d.doc_id = :id""", {"id": doc_id})
    if not r:
        return None
    mine = can_edit(doc_id, username, admin) if (username or admin) else False
    if r["status"] != "published" and not mine:
        return None
    ev = _one(_EV_SQL + " AND e.event_id = :e", {"e": r["event_id"]})
    sizes = _rows("SELECT n, w, h FROM industry_event_doc_page WHERE doc_id = :id ORDER BY n", {"id": doc_id})
    out = _doc(r, _people([r["event_id"]]).get(r["event_id"], []))
    out.update(sections=r["sections"] or [], links=r["links"] or [], sizes=sizes, event=_ev(ev) if ev else None,
               can_edit=mine, withdrawn=r["status"] != "published")
    return out


def doc_page(doc_id: int, n: int, thumb: bool = False, admin: bool = False) -> bytes | None:
    col = "thumb" if thumb else "img"
    r = _one(f"""SELECT p.{col} AS b FROM industry_event_doc_page p JOIN industry_event_doc d USING (doc_id)
                  WHERE p.doc_id = :id AND p.n = :n AND (d.status = 'published' OR :adm)""",
             {"id": doc_id, "n": n, "adm": admin})
    return bytes(r["b"]) if r else None


def doc_file(doc_id: int, admin: bool = False) -> dict | None:
    r = _one("""SELECT filename, data FROM industry_event_doc
                 WHERE doc_id = :id AND (status = 'published' OR :adm)""", {"id": doc_id, "adm": admin})
    return {"name": r["filename"], "data": bytes(r["data"])} if r else None


# ── письмо «Выпуск дня» и колокольчик ───────────────────────────────────────
def brief_docs(day: date, claim: bool = False) -> list[dict]:
    """Итоги от коллег для письма-выпуска: каждый документ входит в письма одного дня —
    первого после публикации. claim — письмо действительно собирается к отправке."""
    try:
        if claim:
            with db.session() as s:
                s.execute(text("""UPDATE industry_event_doc SET mailed_on = :d
                                   WHERE status = 'published' AND mailed_on IS NULL
                                     AND front_until IS NOT NULL"""), {"d": day})
                s.commit()
        rows = _rows(f"""SELECT {_DOC_COLS} FROM industry_event_doc d
                          WHERE d.status = 'published' AND d.front_until IS NOT NULL
                            AND (d.mailed_on = :d OR (d.mailed_on IS NULL AND NOT :c))
                          ORDER BY d.published_at DESC LIMIT 3""", {"d": day, "c": claim})
        ev_ids = list({d["event_id"] for d in rows})
        evs = {r["event_id"]: r for r in (_rows(_EV_SQL + " AND e.event_id = ANY(:ids)", {"ids": ev_ids})
                                          if ev_ids else [])}
        ppl = _people(ev_ids)
        return [{**_doc(d, ppl.get(d["event_id"], [])), "event": _ev(evs[d["event_id"]])}
                for d in rows if d["event_id"] in evs]
    except Exception:  # noqa: BLE001 — до миграции таблиц нет: письмо уходит без блока
        log.warning("[events] итоги для письма не собраны", exc_info=True)
        return []


def announce(doc_id: int, actor: str) -> int:
    """Одно уведомление в колокольчик всем, кто заходил за последние полгода (кроме авторов)."""
    from . import notices
    d = doc_meta(doc_id)
    if not d:
        return 0
    skip = {r["username"] for r in _rows("""SELECT username FROM industry_event_person
                                             WHERE doc_id = :d AND role = 'author'""", {"d": doc_id})}
    users = [r["username"] for r in _rows("""SELECT username FROM app_user
                                              WHERE last_seen_at > now() - interval '180 days'""")
             if r["username"] not in skip]
    names = [a["name"] for a in d["authors"]]
    notices.notify(users, "event_doc", actor=actor, link=f"#events?doc={doc_id}",
                   ref={"doc_id": doc_id, "title": d["title"], "pages": d["pages"], "authors": names,
                        "event": (d.get("event") or {}).get("title")})
    return len(users)
