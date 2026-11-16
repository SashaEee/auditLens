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
            # скрытые тоже смотрим: спрятанное владельцем мероприятие сбор не должен заводить заново
            cand = s.execute(text("""SELECT event_id, norm, title, organizer, place, url, note, hidden_at
                                       FROM industry_event WHERE starts_on BETWEEN :a AND :b"""),
                             {"a": it["starts_on"] - timedelta(days=1),
                              "b": it["starts_on"] + timedelta(days=1)}).mappings().all()
            hit = next((c for c in cand if src.same_event(norm, c["norm"])), None)
            if hit:
                eid = hit["event_id"]
                if hit["hidden_at"]:
                    pass
                elif site.get("aggregator"):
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
    try:
        total["topics"] = judge_topics()
    except Exception:  # noqa: BLE001 — до миграции 116 или без модели: действует правило по словам
        log.warning("[events] отбор по теме не прошёл", exc_info=True)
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
        for job in (ask_for_results, refresh_materials):
            try:
                await asyncio.to_thread(job)
            except Exception:  # noqa: BLE001
                log.warning("[events] %s не прошло", job.__name__, exc_info=True)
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


FTYPES = {"pdf": "application/pdf",
          "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}


def file_type(data: bytes, filename: str = "") -> str:
    """PDF — по началу файла; Word и PowerPoint — архив с расширением .docx / .pptx."""
    if data.startswith(b"%PDF"):
        return "pdf"
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    if data.startswith(b"PK") and ext in ("docx", "pptx"):
        return ext
    raise DocError("Принимаем PDF, Word (.docx) и PowerPoint (.pptx). Старые .doc и .ppt сохраните заново.")


def read_office(data: bytes, ftype: str) -> dict:
    """Текст из Word или PowerPoint. По страницам такие файлы в сервисе не читаются — только скачиваются:
    превратить их в страницы на сервере нечем. У презентации «страницы» — число слайдов."""
    if len(data) > MAX_PDF:
        raise DocError("Файл больше 20 МБ.")
    texts, title = [], ""
    try:
        if ftype == "docx":
            import docx
            d = docx.Document(io.BytesIO(data))
            title = (d.core_properties.title or "").strip()
            texts = ["\n".join(p.text for p in d.paragraphs if p.text.strip())]
            pages = 0
        else:
            from pptx import Presentation
            pr = Presentation(io.BytesIO(data))
            title = (pr.core_properties.title or "").strip()
            for sl in pr.slides:
                texts.append("\n".join(sh.text_frame.text for sh in sl.shapes
                                       if getattr(sh, "has_text_frame", False) and sh.text_frame.text.strip()))
            pages = len(texts)
            if pages > 300:
                raise DocError("В презентации больше 300 слайдов.")
    except DocError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DocError("Файл не читается: он повреждён или защищён паролем.") from e
    return {"pages": pages, "text": texts, "links": [], "title": title, "images": []}


def guess_kind(filename: str, title: str, ftype: str) -> str:
    """Как назвать документ в интерфейсе: презентация, журнал (если так назван сам файл) или отчёт."""
    if ftype == "pptx":
        return "slides"
    return "journal" if "журнал" in f"{filename} {title}".lower() else "report"


def read_file(data: bytes, filename: str = "", images: bool = True) -> dict:
    ft = file_type(data, filename)
    info = read_pdf(data, images) if ft == "pdf" else read_office(data, ft)
    return {**info, "ftype": ft}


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
    info = read_file(data, filename)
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
                                            published_at, front_until, ftype)
            VALUES (:e, :k, :t, :a, CAST(:h AS jsonb), :f, :sz, :sha, :p, CAST(:sec AS jsonb),
                    CAST(:l AS jsonb), CAST(:pt AS jsonb), :d, :st, :by, :pub, :fu, :ft)
            RETURNING doc_id"""),
            {"e": event_id, "k": kind, "t": (title or info["title"] or name)[:300], "a": annotation.strip() or None,
             "h": json.dumps([x.strip() for x in (highlights or []) if x.strip()][:6], ensure_ascii=False),
             "f": name, "sz": len(data), "sha": sha, "p": info["pages"],
             "sec": json.dumps(_sections(info["text"]) if info["ftype"] == "pdf" else [], ensure_ascii=False),
             "l": json.dumps(info["links"], ensure_ascii=False),
             "pt": json.dumps(info["text"], ensure_ascii=False), "d": data,
             "st": "published" if publish else "draft", "by": created_by,
             "pub": datetime.now(MSK) if publish else None,
             "fu": day + timedelta(days=front_days) if publish and front_days > 0 else None,
             "ft": info["ftype"]}).scalar()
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


# ── отбор «по теме» моделью ────────────────────────────────────────────────
_TOPIC_SYS = (
    "Ты отбираешь мероприятия для внутренних аудиторов розничного бизнеса банка. По теме: клиентский опыт "
    "и жалобы клиентов, розничные банковские продукты (вклады, кредиты, карты, ипотека, платежи), мошенничество "
    "и кибербезопасность, антифрод, надзор и регулирование банков, банковское право, взыскание, ИИ и цифровизация "
    "в банках и финтехе, операционные процессы банков, мероприятия Банка России и банковских ассоциаций для "
    "банков в целом. Не по теме: рынок ценных бумаг, облигации, трейдинг и инвесторы; финансовые директора "
    "других отраслей (фарма, ритейл, девелопмент), налоги и отчётность компаний; HR, маркетинг, недвижимость, "
    "франчайзинг; конкурсы и школы для студентов; узкие учебные вебинары регулятора о допуске, реестрах и "
    "формах отчётности участников рынка. Получишь список «номер: название — организатор». "
    "Ответь JSON: {\"topical\": [номера мероприятий по теме]}.")


async def _chat(system: str, user: str, max_tokens: int = 3000) -> str:
    """Один вопрос быстрой модели. Клиента закрываем там же, где открыли: проходы раздела идут
    в рабочем потоке со своим циклом, и брошенное соединение потом пишет в журнал
    «Event loop is closed» — ложный след сбоя."""
    from ..ai.analyst import fast_model
    from ..ai.report_title import _client
    client = _client()
    try:
        resp = await client.chat.completions.create(
            model=fast_model(), max_tokens=max_tokens,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
        return resp.choices[0].message.content or ""
    finally:
        close = getattr(client, "close", None)
        if close:
            try:
                await close()
            except Exception:  # noqa: BLE001 — ответ уже получен, закрытие не важно
                pass


async def _ask_topics(rows: list[dict]) -> set[int] | None:
    from ..ai.llm_utils import _loose_json_loads
    lines = "\n".join(f"{r['event_id']}: {r['title']}" + (f" — {r['organizer']}" if r["organizer"] else "")
                      for r in rows)
    j = _loose_json_loads(await _chat(_TOPIC_SYS, lines))
    ids = j.get("topical") if isinstance(j, dict) else None
    if not isinstance(ids, list):
        return None
    known = {r["event_id"] for r in rows}
    return {int(x) for x in ids if str(x).isdigit() and int(x) in known}


def judge_topics(limit: int = 120, batch: int = 15) -> dict:
    """Что «по теме аудита», решает модель по названию и организатору — один раз на мероприятие.
    До её ответа (или при сбое) действует правило по словам; добавленное коллегой — всегда по теме.
    Сначала предстоящие: их видят в анонсах. Пачки небольшие — на сорока названиях быстрая модель
    тратила ответ на рассуждение и обрывала JSON (прод, 16.11.2026). Одна неудачная пачка проход
    не останавливает, две подряд — модель недоступна, остальное решится в следующий раз."""
    import asyncio
    day = today_msk()
    rows = _rows("""SELECT event_id, title, organizer FROM industry_event
                     WHERE topical_by IS NULL AND added_by IS NULL AND hidden_at IS NULL AND ends_on >= :p
                     ORDER BY (ends_on >= :d) DESC, starts_on LIMIT :n""",
                 {"p": day - timedelta(days=PAST_DAYS), "d": day, "n": limit})
    done = fails = 0
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        try:
            yes = asyncio.run(_ask_topics(part))
        except Exception as e:  # noqa: BLE001 — модель недоступна: остаётся правило по словам
            log.warning("[events] отбор по теме: модель не ответила (%s)", type(e).__name__)
            fails += 1
            if fails >= 2:
                break
            continue
        fails = 0
        if yes is None:
            continue
        with db.session() as s:
            for r in part:
                s.execute(text("""UPDATE industry_event SET topical = :t, topical_by = 'model'
                                   WHERE event_id = :e AND topical_by IS NULL"""),
                          {"e": r["event_id"], "t": r["event_id"] in yes})
        done += len(part)
    return {"judged": done, "of": len(rows)}


# ── материалы вокруг мероприятия: организатор, публикации, пересказ ────────
_SKIP_HOSTS = ("t.me", "vk.com", "youtube.com", "youtu.be", "dzen.ru", "ok.ru", "rutube.ru")
MAT_WINDOW_DAYS = 12                 # сколько дней после мероприятия ищем публикации
MAT_PER_RUN = 3                      # мероприятий за один проход: шлюз поиска общий


def _host(url: str) -> str:
    from urllib.parse import urlparse
    try:
        return (urlparse(url).hostname or "").removeprefix("www.").lower()
    except ValueError:
        return ""


def _same_site(a: str, b: str) -> bool:
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


_VIDEO_HOSTS = ("vkvideo.ru", "rutube.ru", "youtube.com", "youtu.be")
_VIDEO_NAME = {"vkvideo.ru": "VK Видео", "rutube.ru": "Rutube", "youtube.com": "YouTube", "youtu.be": "YouTube"}
# без скриптов видеоплощадка отдаёт своё общее название, а не название ролика
_VIDEO_GENERIC = re.compile(r"^\s*(vk\s*video|vk\s*видео|rutube|youtube)\b|watch videos|смотреть видео онлайн", re.I)


def _video_title(host: str, title: str | None) -> str | None:
    """Ролик на видеоплощадке: если название страницы — общее название площадки, пишем, что это
    и где лежит. Что именно в ролике, мы не знаем — и не придумываем."""
    name = next((n for h, n in _VIDEO_NAME.items() if _same_site(host, h)), None)
    if name and (not title or _VIDEO_GENERIC.search(title)):
        return f"Видео на {name}"
    return title


def _is_organizer(host: str, org_host: str, norm_title: str) -> bool:
    """Материал организатора: его сайт, запись трансляции или отдельный сайт мероприятия
    (в адресе стоит само название: «фокуснаклиента.рф» у конференции «Фокус на клиента»)."""
    if _same_site(host, org_host) or any(_same_site(host, v) for v in _VIDEO_HOSTS):
        return True
    try:
        name = host.encode("ascii").decode("idna")
    except (UnicodeError, ValueError):
        name = host
    name = re.sub(r"[^a-zа-я0-9]", "", name.lower().replace("ё", "е").rsplit(".", 1)[0])
    stems = [w[:5] for w in norm_title.split() if len(w) > 3]
    return len(stems) >= 2 and all(s in name for s in stems)


def sync_doc_links(event_id: int) -> int:
    """Ссылки из итогов коллег — в материалы мероприятия: сайт организатора отдельно, остальное — публикации.
    У каждой строки остаётся, из какого документа и с какой страницы она взята."""
    ev = _one("SELECT url, norm FROM industry_event WHERE event_id = :e", {"e": event_id})
    if not ev:
        return 0
    org = _host(ev["url"] or "")
    n = 0
    with db.session() as s:
        for d in s.execute(text("""SELECT doc_id, links FROM industry_event_doc
                                    WHERE event_id = :e AND status = 'published'"""), {"e": event_id}).mappings().all():
            for lk in d["links"] or []:
                url, h = str(lk.get("u") or "")[:800], _host(str(lk.get("u") or ""))
                if not h:
                    continue
                n += s.execute(text("""INSERT INTO industry_event_material (event_id, kind, url, host, origin)
                                        VALUES (:e, :k, :u, :h, :o) ON CONFLICT (event_id, url) DO NOTHING"""),
                               {"e": event_id, "k": "organizer" if _is_organizer(h, org, ev["norm"]) else "press",
                                "u": url, "h": h, "o": f"doc:{d['doc_id']}:{lk.get('p') or 1}"}).rowcount
    return n


_T_OG = re.compile(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']{4,300})["\']', re.I)
_T_OG2 = re.compile(r'<meta[^>]+content=["\']([^"\']{4,300})["\'][^>]+property=["\']og:title["\']', re.I)
_T_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_D_OG = re.compile(r'<meta[^>]+(?:property|name)=["\'](?:og:)?description["\'][^>]+content=["\']([^"\']{20,600})["\']', re.I)


def enrich_materials(event_id: int, limit: int = 30) -> int:
    """Заголовок, дата и первые слова страницы — для материалов, у которых их ещё нет.
    Страница не открылась — строка остаётся с адресом сайта: это честнее выдуманного заголовка."""
    import html as _html

    from ..digest import news as nm
    rows = _rows("""SELECT material_id, url FROM industry_event_material
                     WHERE event_id = :e AND title IS NULL AND hidden_at IS NULL ORDER BY material_id LIMIT :n""",
                 {"e": event_id, "n": limit})
    n = 0
    for r in rows:
        title = snip = None
        when = None
        try:
            resp = nm._get(r["url"])
            if resp.status_code == 200 and "html" in (resp.headers.get("content-type") or "html"):
                page = resp.text
                m = _T_OG.search(page) or _T_OG2.search(page) or _T_TAG.search(page)
                if m:
                    title = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()[:300]
                dm = _D_OG.search(page)
                if dm:
                    snip = re.sub(r"\s+", " ", _html.unescape(dm.group(1))).strip()[:500]
                dt = nm.date_from_html(page)
                when = dt.astimezone(MSK).date() if dt else None
        except Exception:  # noqa: BLE001 — сайт закрыт или режет роботов
            pass
        title = _video_title(_host(r["url"]), title)
        with db.session() as s:
            # пустая строка вместо NULL: «пробовали, заголовка нет» — второй раз не ходим
            s.execute(text("""UPDATE industry_event_material
                                 SET title = :t, snippet = COALESCE(snippet, :s), published_on = COALESCE(published_on, :d)
                               WHERE material_id = :m"""),
                      {"m": r["material_id"], "t": title or "", "s": snip, "d": when})
        n += bool(title)
    return n


def search_materials(event_id: int) -> int:
    """Публикации о мероприятии в открытых источниках — через общий поиск сервиса.
    Берём только то, в чьём заголовке или описании есть название мероприятия."""
    from ..rag import web_search
    ev = _one("SELECT title, organizer, url, starts_on, ends_on, norm FROM industry_event WHERE event_id = :e",
              {"e": event_id})
    if not ev:
        return 0
    name = re.sub(r"[«»\"]", "", ev["title"]).strip()
    hours = max(48, int((datetime.now(MSK).date() - ev["starts_on"]).days + 2) * 24)
    queries = [f"{name} {ev['organizer'] or ''} итоги".strip(), f"{name} {ev['starts_on'].year}"]
    stems = {w[:6] for w in ev["norm"].split() if len(w) > 3}
    org, n = _host(ev["url"] or ""), 0
    for q in queries:
        try:
            res = web_search.search(q, max_results=12, fresh_hours=min(hours, 24 * 30), caller="events")
        except Exception as e:  # noqa: BLE001 — поиск недоступен: материалы останутся те, что есть
            log.warning("[events] поиск публикаций: %s", type(e).__name__)
            break
        with db.session() as s:
            for r in res or []:
                url, h = str(r.get("url") or "")[:800], _host(str(r.get("url") or ""))
                if not h or any(_same_site(h, x) for x in _SKIP_HOSTS):
                    continue
                hay = {w[:6] for w in src.norm_title(f"{r.get('title') or ''} {r.get('snippet') or ''}").split()}
                if len(stems) < 2 or len(stems & hay) < max(2, (len(stems) + 1) // 2):
                    continue
                when = None
                try:
                    when = datetime.fromisoformat(str(r.get("date"))[:10]).date() if r.get("date") else None
                except ValueError:
                    pass
                n += s.execute(text("""INSERT INTO industry_event_material
                                         (event_id, kind, url, title, host, published_on, snippet, origin)
                                       VALUES (:e, :k, :u, :t, :h, :d, :s, 'search')
                                       ON CONFLICT (event_id, url) DO NOTHING"""),
                               {"e": event_id, "k": "organizer" if _same_site(h, org) else "press", "u": url,
                                "t": re.sub(r"\s+", " ", str(r.get("title") or "")).strip()[:300], "h": h,
                                "d": when, "s": re.sub(r"\s+", " ", str(r.get("snippet") or "")).strip()[:500]}).rowcount
    return n


_SUM_SYS = (
    "Ты коротко пересказываешь, что было на отраслевом мероприятии, для сотрудников банка. Дан список открытых "
    "публикаций: номер, издание, заголовок, первые слова. Напиши 3–5 предложений простым русским языком: главные "
    "решения, цифры и заявления. Только то, что есть в публикациях; после каждого утверждения — номера публикаций "
    "в квадратных скобках, например [2] или [1][4]. Без оценок, без советов, без вступлений. Если публикаций мало "
    "или они не о самом мероприятии — ответь пустой строкой. Ответь JSON: {\"text\": \"…\"}.")


def summarize(event_id: int) -> bool:
    """«Коротко о мероприятии» — пересказ модели по открытым публикациям (не по итогам коллег)."""
    import asyncio

    from ..ai.llm_utils import _loose_json_loads
    ev = _one("SELECT title, starts_on FROM industry_event WHERE event_id = :e", {"e": event_id})
    mats = _rows("""SELECT material_id, host, title, snippet FROM industry_event_material
                     WHERE event_id = :e AND hidden_at IS NULL AND kind = 'press' AND COALESCE(title, '') <> ''
                     ORDER BY (snippet IS NULL), material_id LIMIT 14""", {"e": event_id})
    if not ev or len(mats) < 3:
        return False
    listing_ = "\n".join(f"[{i + 1}] {m['host']}: {m['title']}" + (f" — {m['snippet'][:400]}" if m["snippet"] else "")
                         for i, m in enumerate(mats))

    try:
        j = _loose_json_loads(asyncio.run(_chat(
            _SUM_SYS, f"Мероприятие: {ev['title']}, {ev['starts_on']:%d.%m.%Y}\n\n{listing_}")))
    except Exception as e:  # noqa: BLE001
        log.warning("[events] пересказ не получен (%s)", type(e).__name__)
        return False
    txt = re.sub(r"\s+", " ", str((j or {}).get("text") or "")).strip() if isinstance(j, dict) else ""
    used = sorted({int(x) for x in re.findall(r"\[(\d{1,2})\]", txt) if 0 < int(x) <= len(mats)})
    if len(txt) < 80 or not used:
        return False
    # номера в тексте — по порядку упоминания, чтобы на странице сноски шли 1, 2, 3…
    order = {old: i + 1 for i, old in enumerate(used)}
    txt = re.sub(r"\[(\d{1,2})\]", lambda m: f"[{order[int(m.group(1))]}]" if int(m.group(1)) in order else "", txt)
    with db.session() as s:
        s.execute(text("UPDATE industry_event SET summary = CAST(:j AS jsonb) WHERE event_id = :e"),
                  {"e": event_id, "j": json.dumps({"text": txt[:1800], "refs": [mats[o - 1]["material_id"] for o in used],
                                                    "n": len(mats), "at": datetime.now(MSK).isoformat(timespec="minutes")},
                                                   ensure_ascii=False)})
    return True


def build_materials(event_id: int, search: bool = True) -> dict:
    """Собрать материалы одного мероприятия: ссылки из итогов коллег, поиск, заголовки, пересказ."""
    out = {"links": sync_doc_links(event_id)}
    if search:
        out["found"] = search_materials(event_id)
    out["titled"] = enrich_materials(event_id)
    out["summary"] = summarize(event_id)
    with db.session() as s:
        s.execute(text("UPDATE industry_event SET materials_at = now() WHERE event_id = :e"), {"e": event_id})
    return out


def refresh_materials() -> int:
    """Раз в проход — несколько недавно прошедших мероприятий, о которых стоит собрать материалы:
    есть итоги коллег, кто-то отмечался или это мероприятие регулятора либо ассоциации.
    Ищем на следующий день и ещё раз через неделю: публикации выходят не сразу."""
    day = today_msk()
    own = [x["key"] for x in src.SITES if not x.get("aggregator")]
    rows = _rows("""SELECT e.event_id FROM industry_event e
                     WHERE e.hidden_at IS NULL AND e.topical AND e.ends_on < :d AND e.ends_on >= :a
                       AND (e.materials_at IS NULL
                            OR (e.materials_at < now() - interval '5 days' AND e.materials_at::date <= e.ends_on + 3))
                       AND (EXISTS (SELECT 1 FROM industry_event_person p WHERE p.event_id = e.event_id)
                            OR EXISTS (SELECT 1 FROM industry_event_source x
                                        WHERE x.event_id = e.event_id AND x.source = ANY(:own)))
                     ORDER BY (e.materials_at IS NULL) DESC, e.ends_on DESC LIMIT :n""",
                 {"d": day, "a": day - timedelta(days=MAT_WINDOW_DAYS), "own": own, "n": MAT_PER_RUN})
    for r in rows:
        try:
            log.info("[events] материалы мероприятия %s: %s", r["event_id"], build_materials(r["event_id"]))
        except Exception:  # noqa: BLE001 — одно мероприятие не держит остальные
            log.warning("[events] материалы мероприятия %s не собраны", r["event_id"], exc_info=True)
    return len(rows)


def event_page(event_id: int, username: str = "", admin: bool = False) -> dict | None:
    """Страница мероприятия: что рассказали коллеги, что дал организатор, что писали — раздельно."""
    ev = _one(_EV_ALL + " WHERE e.event_id = :e", {"e": event_id})
    if not ev or (ev["hidden_at"] and not admin):
        return None
    ppl = _people([event_id]).get(event_id, [])
    docs = _rows(f"""SELECT {_DOC_COLS}, d.status, d.created_by FROM industry_event_doc d
                      WHERE d.event_id = :e AND d.status = 'published' ORDER BY d.published_at DESC""", {"e": event_id})
    stats = doc_stats()
    mats = _rows("""SELECT material_id, kind, url, title, host, published_on, origin FROM industry_event_material
                     WHERE event_id = :e AND hidden_at IS NULL
                     ORDER BY (origin = 'search'), published_on DESC NULLS LAST, material_id""", {"e": event_id})

    def m_out(m: dict) -> dict:
        o = m["origin"] or ""
        page = o.split(":")[2] if o.startswith("doc:") and o.count(":") >= 2 else None
        return {"id": m["material_id"], "url": m["url"], "title": m["title"] or "", "host": m["host"] or "",
                "tried": m["title"] is not None,        # страницу уже открывали: пустой заголовок = не открылась
                "date": m["published_on"].isoformat() if m["published_on"] else None,
                "from": "search" if o == "search" else "doc" if o.startswith("doc:") else "site",
                "doc": int(o.split(":")[1]) if o.startswith("doc:") else None, "page": int(page) if page else None}
    summ = ev.get("summary") if isinstance(ev.get("summary"), dict) else None
    if summ:
        ids = [m["material_id"] for m in mats]
        summ = {**summ, "refs": [r for r in summ.get("refs") or [] if r in ids]}
    day = today_msk()
    return {"today": day.isoformat(), "event": _ev(ev, ppl, username), "past": ev["ends_on"] < day,
            "docs": [{**_doc(d, ppl), "can_edit": admin or d["created_by"] == username,
                      **(stats.get(d["doc_id"]) or {"opened": 0, "downloaded": 0})} for d in docs],
            "organizer": [m_out(m) for m in mats if m["kind"] == "organizer"],
            "press": [m_out(m) for m in mats if m["kind"] == "press"],
            "summary": summ if summ and summ.get("refs") else None,
            "materials_at": ev["materials_at"].isoformat() if ev.get("materials_at") else None,
            "can_manage": admin}


def hide_material(material_id: int) -> None:
    with db.session() as s:
        s.execute(text("UPDATE industry_event_material SET hidden_at = now() WHERE material_id = :m"),
                  {"m": material_id})


# ── отметки: собираюсь пойти, был на мероприятии; скрыть мероприятие ───────
def mark(event_id: int, username: str, role: str, on: bool) -> None:
    """«Пойду» до мероприятия и «участвовал» после. Автор итогов и так считается бывшим."""
    if role not in ("going", "was"):
        raise DocError("Неизвестная отметка.")
    ev = _one("SELECT starts_on, ends_on FROM industry_event WHERE event_id = :e AND hidden_at IS NULL",
              {"e": event_id})
    if not ev:
        raise DocError("Мероприятие не найдено.")
    day = today_msk()
    if on and role == "going" and ev["ends_on"] < day:
        raise DocError("Мероприятие уже прошло.")
    if on and role == "was" and ev["starts_on"] > day:
        raise DocError("Мероприятие ещё не началось.")
    with db.session() as s:
        s.execute(text("""DELETE FROM industry_event_person
                           WHERE event_id = :e AND username = :u AND role = :r AND doc_id IS NULL"""),
                  {"e": event_id, "u": username, "r": role})
        if on:
            s.execute(text("""INSERT INTO industry_event_person (event_id, username, role)
                               VALUES (:e, :u, :r)"""), {"e": event_id, "u": username, "r": role})


def hide_event(event_id: int, username: str, on: bool) -> None:
    """Владелец сервиса убирает мероприятие из анонсов (ошибка, не по теме) или возвращает."""
    with db.session() as s:
        s.execute(text("""UPDATE industry_event SET hidden_at = CASE WHEN :on THEN now() END,
                                 hidden_by = CASE WHEN :on THEN :u END, updated_at = now()
                           WHERE event_id = :e"""), {"e": event_id, "u": username, "on": bool(on)})


def ask_for_results(now: datetime | None = None) -> int:
    """Тем, кто отмечал «Пойду»: на следующий рабочий день после мероприятия — одно напоминание
    поделиться итогами. Один раз; тем, кто уже поделился, не пишем."""
    from . import notices
    now = now or datetime.now(MSK)
    if now.weekday() >= 5 or now.hour < 10:
        return 0
    rows = _rows("""SELECT p.event_id, p.username, e.title FROM industry_event_person p
                      JOIN industry_event e USING (event_id)
                     WHERE p.role = 'going' AND p.asked_at IS NULL AND e.hidden_at IS NULL
                       AND e.ends_on < :d AND e.ends_on >= :a
                       AND NOT EXISTS (SELECT 1 FROM industry_event_person a
                                        WHERE a.event_id = p.event_id AND a.username = p.username
                                          AND a.role = 'author')""",
                 {"d": now.date(), "a": now.date() - timedelta(days=5)})
    for r in rows:
        notices.notify([r["username"]], "event_ask", link=f"#events?share={r['event_id']}",
                       ref={"event": r["title"], "event_id": r["event_id"]})
    if rows:
        with db.session() as s:
            s.execute(text("""UPDATE industry_event_person SET asked_at = now()
                               WHERE role = 'going' AND asked_at IS NULL AND (event_id, username) IN
                                     (SELECT unnest(CAST(:e AS bigint[])), unnest(CAST(:u AS text[])))"""),
                      {"e": [r["event_id"] for r in rows], "u": [r["username"] for r in rows]})
    return len(rows)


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
    info = read_file(data, filename, images=False)
    name = re.split(r"[\\/]", filename or "document.pdf")[-1][:160]
    _STAGED[(username, token)] = {"at": now, "data": data, "name": name, "ftype": info["ftype"]}
    first = info["text"][0] if info["text"] else ""
    return {"token": token, "filename": name, "size": len(data), "pages": info["pages"], "ftype": info["ftype"],
            "links": len(info["links"]),
            "title": info["title"] or re.sub(r"\.(pdf|docx|pptx)$", "", name, flags=re.I).replace("_", " "),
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
        from ..ai.llm_utils import _loose_json_loads
        # запас по длине: быстрая модель сначала рассуждает (≈1,5 тыс. знаков), и при лимите в 600
        # ответ обрывался на середине JSON (проверено на проде 16.11)
        raw = await _chat(_DRAFT_SYS, doc_text[:6000], max_tokens=2500)
        try:
            j = _loose_json_loads(raw)
        except ValueError:
            # оборванный ответ: аннотация обычно успевает дописаться — берём её
            m = re.search(r'"annotation"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
            j = {"annotation": m.group(1).replace('\\"', '"')} if m else None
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


def doc_event(doc_id: int) -> int | None:
    r = _one("SELECT event_id FROM industry_event_doc WHERE doc_id = :d", {"d": doc_id})
    return r["event_id"] if r else None


def pulse(names: bool = False) -> dict:
    """Для «Пульса»: как читают итоги и как пользуются разделом. Имена — только владельцу сервиса."""
    docs = _rows("""SELECT d.doc_id, d.title, d.pages, d.ftype, d.status, d.published_at, d.front_until, d.mailed_on,
                           e.title AS event FROM industry_event_doc d JOIN industry_event e USING (event_id)
                     ORDER BY d.published_at DESC NULLS LAST LIMIT 30""")
    since = _one("SELECT min(created_at) AS t FROM industry_event_doc")
    acts: dict[int, dict] = {}
    if since and since["t"]:
        for r in _rows("""SELECT payload->>'doc' AS doc, payload->>'action' AS action, username,
                                 max(COALESCE((payload->>'max_page')::int, 0)) AS max_page, count(*) AS n,
                                 min(created_at) AS first_at
                            FROM usage_event
                           WHERE kind = 'ui' AND page = 'events' AND created_at >= :t
                             AND payload->>'action' IN ('event_doc_open', 'event_doc_read', 'event_doc_download')
                             AND payload->>'doc' ~ '^[0-9]+$' AND username IS NOT NULL
                           GROUP BY 1, 2, 3""", {"t": since["t"]}):
            u = acts.setdefault(int(r["doc"]), {}).setdefault(r["username"], {"max_page": 0, "down": False, "at": None})
            if r["action"] == "event_doc_open":
                u["at"] = r["first_at"]
            elif r["action"] == "event_doc_read":
                u["max_page"] = max(u["max_page"], int(r["max_page"] or 0))
            else:
                u["down"] = True
        clicks = {int(r["doc"]): int(r["n"]) for r in _rows(
            """SELECT payload->>'doc' AS doc, count(*) AS n FROM usage_event
                WHERE kind = 'news_click' AND page = 'events' AND created_at >= :t
                  AND payload->>'source' = 'event_doc' AND payload->>'doc' ~ '^[0-9]+$'
                GROUP BY 1""", {"t": since["t"]})}
    else:
        clicks = {}
    people = {}
    if names and acts:
        us = list({u for a in acts.values() for u in a})
        people = {r["username"]: r["display_name"] or r["username"] for r in _rows(
            "SELECT username, display_name FROM app_user WHERE username = ANY(:u)", {"u": us})}
    out = []
    for d in docs:
        a = acts.get(d["doc_id"], {})
        half = max(1, (d["pages"] + 1) // 2) if d["pages"] else 0
        row = {"id": d["doc_id"], "title": d["title"], "event": d["event"], "pages": d["pages"], "ftype": d["ftype"],
               "status": d["status"], "published_at": d["published_at"].isoformat() if d["published_at"] else None,
               "on_front": bool(d["front_until"] and d["front_until"] >= today_msk()),
               "mailed_on": d["mailed_on"].isoformat() if d["mailed_on"] else None,
               "opened": sum(1 for u in a.values() if u["at"]), "downloaded": sum(1 for u in a.values() if u["down"]),
               "read_half": sum(1 for u in a.values() if half and u["max_page"] >= half),
               "read_all": sum(1 for u in a.values() if d["pages"] and u["max_page"] >= d["pages"]),
               "link_clicks": clicks.get(d["doc_id"], 0)}
        if names:
            row["people"] = sorted(({"name": people.get(u, u), "max_page": v["max_page"], "down": v["down"],
                                     "at": v["at"].isoformat() if v["at"] else None} for u, v in a.items()),
                                   key=lambda x: x["at"] or "", reverse=True)[:60]
        out.append(row)
    ev = _one("""SELECT count(*) FILTER (WHERE hidden_at IS NULL AND ends_on >= :d) AS upcoming,
                        count(*) FILTER (WHERE hidden_at IS NULL AND ends_on >= :d AND topical) AS topical,
                        count(*) FILTER (WHERE added_by IS NOT NULL) AS by_colleagues,
                        count(*) FILTER (WHERE hidden_at IS NOT NULL) AS hidden FROM industry_event""",
              {"d": today_msk()}) or {}
    marks = _one("""SELECT count(*) FILTER (WHERE role = 'going') AS going, count(*) FILTER (WHERE role = 'was') AS was,
                           count(DISTINCT username) FILTER (WHERE role IN ('going', 'was')) AS people
                      FROM industry_event_person""") or {}
    st = _setting("events_collect")
    return {"docs": out, "events": ev, "marks": marks, "collected_at": st.get("at"),
            "sites": [{"label": s["label"], **{k: v for k, v in ((st.get("sites") or {}).get(s["key"]) or {}).items()
                                               if k in ("ok_at", "found", "error", "tried_at")}} for s in src.SITES]}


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
    info = read_file(data, filename)
    sha = hashlib.sha256(data).hexdigest()
    name = re.split(r"[\\/]", filename or "document.pdf")[-1][:160]
    with db.session() as s:
        if not s.execute(text("SELECT 1 FROM industry_event_doc WHERE doc_id = :d FOR UPDATE"), {"d": doc_id}).scalar():
            raise DocError("Документ не найден.")
        s.execute(text("""UPDATE industry_event_doc SET filename = :f, size = :sz, sha256 = :sha, pages = :p,
                                 sections = CAST(:sec AS jsonb), links = CAST(:l AS jsonb),
                                 page_text = CAST(:pt AS jsonb), data = :data, ftype = :ft
                           WHERE doc_id = :d"""),
                  {"d": doc_id, "f": name, "sz": len(data), "sha": sha, "p": info["pages"], "ft": info["ftype"],
                   "sec": json.dumps(_sections(info["text"]) if info["ftype"] == "pdf" else [], ensure_ascii=False),
                   "l": json.dumps(info["links"], ensure_ascii=False),
                   "pt": json.dumps(info["text"], ensure_ascii=False), "data": data})
        s.execute(text("DELETE FROM industry_event_doc_page WHERE doc_id = :d"), {"d": doc_id})
        for im in info["images"]:
            s.execute(text("""INSERT INTO industry_event_doc_page (doc_id, n, w, h, img, thumb)
                               VALUES (:d, :n, :w, :h, :img, :th)"""),
                      {"d": doc_id, "n": im["n"], "w": im["w"], "h": im["h"], "img": im["img"], "th": im["thumb"]})
    return {"doc_id": doc_id, "pages": info["pages"], "links": len(info["links"]), "ftype": info["ftype"]}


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
    if key not in _PARTS:
        for k in [k for k in _PARTS if k[0] == username]:      # память не копит брошенные загрузки
            _PARTS.pop(k, None)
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


def _ev(r: dict, people: list[dict] | None = None, me: str = "") -> dict:
    labels = [src.SITE_LABEL.get(k, k) for k in (r.get("sources") or []) if k]
    out = _ev_base(r, labels)
    if people is not None:
        # «были» — и те, кто отметился, и авторы итогов; одного человека считаем один раз
        going = {p["username"]: p["name"] for p in people if p["role"] == "going"}
        was = {p["username"]: p["name"] for p in people if p["role"] in ("was", "author")}
        out.update(going=[{"name": n} for n in going.values()], was=[{"name": n} for n in was.values()],
                   me_going=me in going, me_was=me in was)
    return out


def _ev_base(r: dict, labels: list[str]) -> dict:
    return {"id": r["event_id"], "title": r["title"], "starts_on": r["starts_on"].isoformat(),
            "ends_on": r["ends_on"].isoformat(), "place": r["place"] or "", "online": bool(r["online"]),
            "organizer": r["organizer"] or "", "url": r["url"] or "", "note": r["note"] or "",
            "topical": bool(r["topical"]), "sources": list(dict.fromkeys(labels)),
            "by_colleague": bool(r.get("added_by")), "hidden": bool(r.get("hidden_at"))}


_EV_ALL = """SELECT e.*, (SELECT array_agg(DISTINCT x.source) FROM industry_event_source x
                           WHERE x.event_id = e.event_id) AS sources
               FROM industry_event e"""
_EV_SQL = _EV_ALL + " WHERE e.hidden_at IS NULL"


def _doc(r: dict, people: list[dict]) -> dict:
    return {"id": r["doc_id"], "kind": r["kind"], "title": r["title"], "annotation": r["annotation"] or "",
            "highlights": r["highlights"] or [], "pages": r["pages"], "filename": r["filename"],
            "ftype": r.get("ftype") or "pdf",
            "size": r["size"], "v": r["sha256"][:10],
            "published_at": r["published_at"].isoformat() if r["published_at"] else None,
            "fresh": bool(r["front_until"] and r["front_until"] >= today_msk()),
            "pending": r["front_until"] is None,        # ещё не показывали на главной и не сообщали коллегам
            "authors": [{"name": p["name"]} for p in people if p["role"] == "author" and p["doc_id"] == r["doc_id"]]}


_DOC_COLS = """d.doc_id, d.event_id, d.kind, d.title, d.annotation, d.highlights, d.pages, d.filename, d.size,
               d.sha256, d.published_at, d.front_until, d.ftype"""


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
    evs = _rows(_EV_ALL + (" WHERE " if admin else " WHERE e.hidden_at IS NULL AND ")
                + "e.ends_on >= :d ORDER BY e.starts_on, e.ends_on, e.event_id",
                {"d": day - timedelta(days=PAST_DAYS)})
    marks = _people([e["event_id"] for e in evs])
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
            "upcoming": [_ev(e, marks.get(e["event_id"], []), username) for e in evs if e["ends_on"] >= day],
            "past": [_ev(e, marks.get(e["event_id"], []), username) for e in reversed(evs)
                     if e["ends_on"] < day and e["event_id"] not in with_pub and e["topical"]][:40],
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
    r = _one("""SELECT filename, data, ftype FROM industry_event_doc
                 WHERE doc_id = :id AND (status = 'published' OR :adm)""", {"id": doc_id, "adm": admin})
    return {"name": r["filename"], "data": bytes(r["data"]), "ftype": r["ftype"] or "pdf",
            "mime": FTYPES.get(r["ftype"] or "pdf", "application/octet-stream")} if r else None


def search_docs(query: str = "", limit: int = 5) -> list[dict]:
    """Итоги мероприятий от коллег для ИИ-помощника: по словам запроса — выдержки со страницами.
    Это слова коллег о мероприятии, а не данные сервиса: помощник обязан так их и подавать."""
    docs = _rows(f"""SELECT {_DOC_COLS}, d.page_text FROM industry_event_doc d
                      WHERE d.status = 'published' ORDER BY d.published_at DESC LIMIT 40""")
    ev_ids = list({d["event_id"] for d in docs})
    evs = {r["event_id"]: r for r in (_rows(_EV_SQL + " AND e.event_id = ANY(:ids)", {"ids": ev_ids})
                                      if ev_ids else [])}
    ppl = _people(ev_ids)
    words = [w[:6] for w in src.norm_title(query).split() if len(w) > 3]
    out = []
    for d in docs:
        ev = evs.get(d["event_id"])
        if not ev:
            continue
        pages = d["page_text"] or []
        hits = []
        for i, txt_ in enumerate(pages):
            low = (txt_ or "").lower().replace("ё", "е")
            score = sum(low.count(w) for w in words)
            if score:
                hits.append((score, i + 1, txt_))
        head = f"{d['title']} {d['annotation'] or ''} {ev['title']}".lower().replace("ё", "е")
        if words and not hits and not any(w in head for w in words):
            continue
        hits.sort(key=lambda x: -x[0])
        out.append({"doc_id": d["doc_id"], "title": d["title"],
                    "kind": {"journal": "журнал", "slides": "презентация"}.get(d["kind"], "отчёт"),
                    "authors": [p["name"] for p in ppl.get(d["event_id"], [])
                                if p["role"] == "author" and p["doc_id"] == d["doc_id"]],
                    "event": ev["title"], "event_date": ev["starts_on"].isoformat(), "organizer": ev["organizer"] or "",
                    "published": d["published_at"].date().isoformat() if d["published_at"] else None,
                    "annotation": d["annotation"] or "", "highlights": d["highlights"] or [],
                    "link": f"#events?doc={d['doc_id']}",
                    "excerpts": [{"page": n, "text": re.sub(r"\s+", " ", t_)[:1400]} for _s, n, t_ in hits[:4]]
                    or [{"page": 1, "text": re.sub(r"\s+", " ", pages[0])[:1400]}] if pages else []})
        if len(out) >= max(1, min(int(limit or 5), 10)):
            break
    return out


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
