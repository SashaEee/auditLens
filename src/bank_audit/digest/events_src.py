"""Анонсы отраслевых мероприятий: чтение сайтов организаторов и календарей.

Сайты читаются без браузера (тем же способом, что источники новостей). У каждого
свой разбор: карточки с датой над названием (Банк России, Ассоциация банков
России), таблица календаря отрасли («Банковское обозрение»), разметка schema.org
у каталога. Разбор — чистые функции от текста страницы,
чтобы их проверяли тесты без сети.

Правило свежести: мероприятие хранится с датами проведения, а не «найдено
тогда-то»; прошедшее в анонсы не попадает, сколько бы его ни показывал сайт.
"""
from __future__ import annotations

import html
import logging
import re
from datetime import date, timedelta
from urllib.parse import urljoin

log = logging.getLogger(__name__)

# key — ключ сайта; label — как назвать в интерфейсе; pages — что читать;
# organizer — организатор по умолчанию (у сайта организатора); topical — всё ли
# с этого сайта по теме розничного аудита (иначе решает правило not_topical)
SITES: list[dict] = [
    {"key": "cbr_events", "label": "Банк России", "url": "https://cbr.ru/about_br/activity/",
     "parser": "cbr", "organizer": "Банк России"},
    {"key": "asros_events", "label": "Ассоциация банков России", "url": "https://www.asros.ru/events/",
     "parser": "asros", "organizer": "Ассоциация банков России"},
    {"key": "bosfera_calendar", "label": "Банковское обозрение", "aggregator": True,
     "url": "https://bosfera.ru/bo/kalendar-meropriyatiy-finansovoy-otrasli", "parser": "bosfera_calendar"},
    {"key": "allevents_banking", "label": "All-events", "aggregator": True,
     "url": "https://all-events.ru/events/calendar/theme-is-banking/", "parser": "schema_org"},
    {"key": "profbanking", "label": "ПрофБанкинг", "aggregator": True,
     "url": "https://www.profbanking.com/news/126-calendar", "parser": "profbanking"},
    {"key": "moex_ir", "label": "Московская биржа", "aggregator": True,
     "url": "https://www.moex.com/a8915", "parser": "moex"},
    {"key": "cfo_russia", "label": "CFO-Russia", "aggregator": True, "organizer": "CFO-Russia",
     "url": "https://www.cfo-russia.ru/meropriyatiya/", "parser": "cfo",
     "pages": ["https://www.cfo-russia.ru/meropriyatiya/conference2026.php",
               "https://www.cfo-russia.ru/meropriyatiya/conference2027.php"]},
    {"key": "expomap_fin", "label": "Expomap", "aggregator": True,
     "url": "https://expomap.ru/conference/theme/finansy-banki-investicii/", "parser": "jsonld"},
]
SITE_LABEL = {s["key"]: s["label"] for s in SITES}

_MONTHS = ("янв", "фев", "мар", "апр", "ма", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")
_MON = r"(янв\w*|фев\w*|мар\w*|апр\w*|ма[йяе]\w*|июн\w*|июл\w*|авг\w*|сен\w*|окт\w*|ноя\w*|дек\w*)"
_DASH = r"\s*[-–—]\s*"
# «30 июня — 2 июля 2026», «1 ноября — 5 декабря 2026 года»
_D_CROSS = re.compile(rf"(\d{{1,2}})\s+{_MON}{_DASH}(\d{{1,2}})\s+{_MON}(?:\s+(20\d{{2}}))?", re.I)
# «18 ноября 2026», «17 - 19 февраля 2027», «03 декабрь 2026», «18-19 ноября»
_D_ONE = re.compile(rf"(\d{{1,2}})(?:{_DASH}(\d{{1,2}}))?\s+{_MON}(?:\s+(20\d{{2}}))?", re.I)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _txt(s: str) -> str:
    return _WS.sub(" ", html.unescape(_TAG.sub(" ", s or "")).replace("\xa0", " ")).strip()


def _month(word: str) -> int | None:
    w = word.lower()
    for i, p in enumerate(_MONTHS):
        if w.startswith(p) and not (p == "ма" and w.startswith("мар")):
            return i + 1
    return None


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def parse_dates(text: str, today: date | None = None) -> tuple[date, date] | None:
    """Даты проведения из русского текста. Год не указан — ближайшее вхождение:
    этот год, а если месяц уже давно прошёл (больше двух месяцев назад) — следующий."""
    today = today or date.today()
    t = _txt(text)

    def year_for(m: int, d: int, y: str | None) -> int:
        if y:
            return int(y)
        cand = _mk(today.year, m, min(d, 28)) or today
        return today.year + 1 if cand < today - timedelta(days=62) else today.year

    m = _D_CROSS.search(t)
    if m:
        m1, m2 = _month(m.group(2)), _month(m.group(4))
        if m1 and m2:
            y2 = year_for(m2, int(m.group(3)), m.group(5))
            y1 = y2 - 1 if m1 > m2 else y2
            a, b = _mk(y1, m1, int(m.group(1))), _mk(y2, m2, int(m.group(3)))
            if a and b and a <= b:
                return a, b
    m = _D_ONE.search(t)
    if m:
        mo = _month(m.group(3))
        if mo:
            y = year_for(mo, int(m.group(1)), m.group(4))
            a = _mk(y, mo, int(m.group(1)))
            b = _mk(y, mo, int(m.group(2))) if m.group(2) else a
            if a and b and a <= b:
                return a, b
    return None


_ONLINE = re.compile(r"онлайн|online|вебинар|дистанц", re.I)
# у Банка России в том же списке — учебные вебинары для участников рынка о допуске и
# отчётности: розничному аудиту они не по теме, показываются только во «Всех»
_NOT_TOPICAL = re.compile(
    r"должностных лиц|квалификационн|процедур\w* допуска|государственн\w+ реестр|инвестиционных платформ|"
    r"цифровых валют|структурированной информации|микрофинансовой организации в|"
    r"конкурс|студент|школьник|олимпиад|летняя .*школа", re.I)
# календарь отрасли и каталог шире банковской розницы (трейдинг, франчайзинг, туризм):
# по теме — только то, в названии чего есть слова про банки, клиента, платежи, риски, право, ИИ
_TOPICAL = re.compile(
    r"банк|bank|финтех|fintech|финанс|платеж|платёж|pay|кредит|ипотек|клиент|cx\b|сервис|жалоб|риск|"
    r"комплаенс|антифрод|мошенн|кибербез|безопасност|страхов|цифров|искусственн|\bии\b|\bai\b|"
    r"данны|аудит|надзор|регулир|юридич|legal|лигал|банкрот|взыскан|бэк-офис|процесс", re.I)


def _item(title: str, dates: tuple[date, date] | None, *, url: str = "", place: str = "",
          organizer: str = "", note: str = "", strict: bool = False) -> dict | None:
    """Одно мероприятие. strict — сайт шире нашей темы: по теме только то, что подходит под _TOPICAL."""
    title = _txt(title).strip(" .")
    if not dates or len(title) < 4:
        return None
    place = _txt(place).strip(" ./,")
    hours = ""
    if re.match(r"время\b", place, re.I):          # у вебинаров на месте города стоит время
        hours, place = re.sub(r"^время\s*(с\s*)?", "", place, flags=re.I), ""
    online = bool(_ONLINE.search(place) or _ONLINE.search(title[:40]))
    place = re.sub(r",\s*Россия$", "", re.sub(r"^г\.\s*", "", place))
    if online and not place:
        place = "онлайн" + (f", {hours.replace('.', ':').replace(' - ', '–')}" if hours else "")
    topical = not _NOT_TOPICAL.search(title) and (not strict or bool(_TOPICAL.search(title)))
    return {"title": title[:300], "starts_on": dates[0], "ends_on": dates[1], "url": url[:800],
            "place": place[:160], "online": online, "organizer": _txt(organizer)[:160],
            "note": _txt(note)[:400], "topical": topical}


def parse_cbr(page: str, base: str, today: date | None = None) -> list[dict]:
    """Банк России: блок news-event — «дата / место», ниже ссылка-название."""
    out = []
    for blk in re.split(r'<div class="news-event">', page or "")[1:]:
        pd = re.search(r'class="news_place-date">(.*?)</div>', blk, re.S)
        a = re.search(r'class="news_title">\s*<a href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not pd or not a:
            continue
        when, _, where = _txt(pd.group(1)).partition("/")
        it = _item(a.group(2), parse_dates(when, today), url=urljoin(base, a.group(1)), place=where)
        if it:
            out.append(it)
    return out


def parse_asros(page: str, base: str, today: date | None = None) -> list[dict]:
    """Ассоциация банков России: карточка event — даты, место, название, пояснение."""
    out = []
    for blk in re.split(r'<div class="event event_card[^"]*">', page or "")[1:]:
        dt = re.search(r'class="event__dates">(.*?)</p>', blk, re.S)
        a = re.search(r'<a class="event__title" href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not dt or not a:
            continue
        pl = re.search(r'class="event__place">(.*?)</p>', blk, re.S)
        tx = re.search(r'class="event__text">(.*?)</div>', blk, re.S)
        it = _item(a.group(2), parse_dates(dt.group(1), today), url=urljoin(base, a.group(1)),
                   place=pl.group(1) if pl else "", note=tx.group(1) if tx else "")
        if it:
            out.append(it)
    return out


def parse_bosfera_calendar(page: str, base: str, today: date | None = None) -> list[dict]:
    """Календарь отрасли: строки таблицы «дата | название (со ссылкой) | организатор», год не указан."""
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page or "", re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) < 3:
            continue
        dates = parse_dates(cells[0], today)
        a = re.search(r'<a[^>]+href="([^"]+)"', cells[1])
        url = html.unescape(a.group(1)).split("?")[0] if a else ""
        it = _item(cells[1], dates, url=url, organizer=cells[2], strict=True)
        if it:
            out.append(it)
    return out


def parse_schema_org(page: str, base: str, today: date | None = None) -> list[dict]:
    """Каталог с микроразметкой schema.org/Event: даты начала и конца, название, место, адрес страницы."""
    out = []
    for blk in re.split(r'itemtype="https?://schema\.org/Event"', page or "")[1:]:
        blk = blk[:6000]

        def prop(name: str) -> str:
            m = re.search(rf'itemprop="{name}"[^>]*?content="([^"]*)"', blk) or \
                re.search(rf'itemprop="{name}"[^>]*>(.*?)<', blk, re.S)
            return html.unescape(m.group(1)).strip() if m else ""
        try:
            a = date.fromisoformat(prop("startDate")[:10])
            b = date.fromisoformat((prop("endDate") or prop("startDate"))[:10])
        except ValueError:
            continue
        um = re.search(r'itemprop="url"[^>]*?(?:href|content)="([^"]+)"', blk)
        city = prop("addressLocality")
        it = _item(prop("name"), (a, max(a, b)), url=urljoin(base, um.group(1)) if um else "", place=city,
                   strict=True)
        if it:
            out.append(it)
    return out


_PB_LEAD = re.compile(rf"^\d{{1,2}}(?:{_DASH}\d{{1,2}})?\s+{_MON}(?:\s+20\d{{2}})?(?:\s+года)?\s+", re.I)
_PB_VERB = re.compile(r"^(?:в\s+.{2,60}?\s+)?(?:состоится|пройд[её]т|будет проходить)\s+", re.I)
_PB_TAIL = re.compile(r"\s+(?:состоится|пройд[её]т)\s+.*$", re.I)
_CITY = re.compile(r"\bв\s+(Москве|Санкт-Петербурге|Сочи|Казани|Екатеринбурге|Новосибирске|Нижнем Новгороде)\b")
_CITY_NOM = {"Москве": "Москва", "Санкт-Петербурге": "Санкт-Петербург", "Сочи": "Сочи", "Казани": "Казань",
             "Екатеринбурге": "Екатеринбург", "Новосибирске": "Новосибирск", "Нижнем Новгороде": "Нижний Новгород"}


def parse_profbanking(page: str, base: str, today: date | None = None) -> list[dict]:
    """ПрофБанкинг: анонс — заметка. Дата мероприятия стоит в заголовке или в первых словах текста
    (рядом в разметке — дата публикации заметки, её не берём). Название — заголовок без даты и «состоится»."""
    out = []
    # по кускам от заголовка до заголовка: вступление заметки не должно захватить соседнюю
    for blk in re.split(r'<h2 itemprop="name">', page or "")[1:]:
        m = re.match(r'\s*<a href="([^"]+)"[^>]*>(.*?)</a>\s*</h2>(.*)', blk[:3000], re.S)
        if not m:
            continue
        head = _txt(m.group(2))
        im = re.search(r'class="introtext"[^>]*>(.*?)</div>', m.group(3), re.S)
        intro = _txt(im.group(1)) if im else ""
        dates = parse_dates(head, today) if _PB_LEAD.match(head) or _PB_TAIL.search(head) else None
        if not dates and re.match(r"\d{1,2}", intro):          # текст начинается с даты мероприятия
            dates = parse_dates(intro[:60], today)
        name = _PB_TAIL.sub("", _PB_VERB.sub("", _PB_LEAD.sub("", head))).strip()
        if len(name) > 110 and ":" in name:                     # «Форум «…»: как превратить…» — без подзаголовка
            name = name.split(":", 1)[0].strip()
        cm = _CITY.search(f"{head} {intro[:200]}")
        it = _item(name[:1].upper() + name[1:], dates, url=urljoin(base, m.group(1)),
                   place=_CITY_NOM[cm.group(1)] if cm else "", note=intro)
        if it:
            out.append(it)
    return out


def parse_moex(page: str, base: str, today: date | None = None) -> list[dict]:
    """Календарь Московской биржи: строка таблицы «дата | город | тема | название | организатор».
    Архив в той же странице записан датами цифрами — он нам не нужен и не разбирается."""
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page or "", re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(cells) != 5 or not re.search(r"20\d{2}", _txt(cells[0])):
            continue
        a = re.search(r'<a[^>]+href="([^"]+)"', cells[3])
        it = _item(cells[3], parse_dates(cells[0], today), url=html.unescape(a.group(1)).split("?")[0] if a else "",
                   place=cells[1], organizer=cells[4], strict=True)
        if it:
            out.append(it)
    return out


def parse_cfo(page: str, base: str, today: date | None = None) -> list[dict]:
    """План мероприятий CFO-Russia: карточка — «N. Название» со ссылкой и строка «дата город»."""
    out = []
    for m in re.finditer(r'<a href="([^"]+)" class="card-title">(.*?)</a>.{0,300}?class="card-date">(.*?)</p>',
                         page or "", re.S):
        when = _txt(m.group(3))
        place = re.sub(r"^.*?(?:20\d{2}\s*года?|20\d{2})\s*", "", when)
        it = _item(re.sub(r"^\s*\d+\.\s*", "", _txt(m.group(2))), parse_dates(when, today),
                   url=urljoin(base, m.group(1)), place=place, strict=True)
        if it:
            out.append(it)
    return out


def parse_jsonld(page: str, base: str, today: date | None = None) -> list[dict]:
    """Каталог с разметкой JSON-LD (schema.org/Event). Зарубежные мероприятия не берём."""
    import json
    out = []

    def walk(o):
        if isinstance(o, dict):
            if str(o.get("@type", "")).endswith("Event"):
                yield o
            for v in o.values():
                yield from walk(v)
        elif isinstance(o, list):
            for v in o:
                yield from walk(v)
    for blk in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page or "", re.S | re.I):
        try:
            data = json.loads(blk)
        except ValueError:
            continue
        for e in walk(data):
            loc = e.get("location") or {}
            loc = loc[0] if isinstance(loc, list) and loc else loc
            adr = loc.get("address") if isinstance(loc, dict) else {}
            adr = adr if isinstance(adr, dict) else {}
            country = str(adr.get("addressCountry") or "").strip().lower()
            if country and country not in ("ru", "rus", "россия", "russia", "российская федерация"):
                continue
            try:
                a = date.fromisoformat(str(e.get("startDate") or "")[:10])
                b = date.fromisoformat(str(e.get("endDate") or e.get("startDate") or "")[:10])
            except ValueError:
                continue
            online = "Online" in str(e.get("eventAttendanceMode") or "")
            it = _item(str(e.get("name") or ""), (a, max(a, b)), url=str(e.get("url") or ""),
                       place="онлайн" if online else str(adr.get("addressLocality") or
                                                         (loc.get("name") if isinstance(loc, dict) else "") or ""),
                       note=str(e.get("description") or ""), strict=True)
            if it:
                out.append(it)
    return out


PARSERS = {"cbr": parse_cbr, "asros": parse_asros, "bosfera_calendar": parse_bosfera_calendar,
           "schema_org": parse_schema_org, "profbanking": parse_profbanking, "moex": parse_moex,
           "cfo": parse_cfo, "jsonld": parse_jsonld}

# ── склейка повторов: одно мероприятие на разных сайтах ─────────────────────
_STOP = {"и", "в", "на", "по", "для", "о", "об", "с", "к", "из", "the", "of", "and", "конференция", "форум",
         "международный", "ежегодная", "ежегодный", "практическая", "практическую", "всероссийский", "года", "год"}


def norm_title(title: str) -> str:
    """Название без кавычек, номеров, годов и общих слов — для сравнения."""
    t = re.sub(r"[«»\"'“”„().,:;!?/\\\-–—_]+", " ", (title or "").lower().replace("ё", "е"))
    words = [w for w in t.split() if w not in _STOP and not re.fullmatch(r"(20\d{2}|\d{1,2}|[ivxlcdm]+|\d+-?[а-я]{1,3})", w)]
    return " ".join(words)[:200]


def _stems(norm: str) -> set[str]:
    return {w[:6] for w in norm.split() if len(w) > 2}


def same_event(a_norm: str, b_norm: str) -> bool:
    """Названия про одно и то же: одно входит в другое или общих слов больше половины."""
    if not a_norm or not b_norm:
        return False
    if a_norm == b_norm or (len(a_norm) > 9 and a_norm in b_norm) or (len(b_norm) > 9 and b_norm in a_norm):
        return True
    a, b = _stems(a_norm), _stems(b_norm)
    if min(len(a), len(b)) < 2:
        return False
    return len(a & b) / min(len(a), len(b)) >= 0.6 and len(a & b) >= 2


def fetch_site(site: dict, today: date | None = None) -> tuple[list[dict], str | None]:
    """Мероприятия с одного сайта и ошибка, если страница не прочиталась или пуста."""
    from . import news as nm
    try:
        items, seen = [], set()
        for url in site.get("pages") or [site["url"]]:
            r = nm._get(url)
            if r.status_code != 200:
                return [], f"http {r.status_code}"
            for it in PARSERS[site["parser"]](r.text, url, today):
                key = (it["title"], it["starts_on"])
                if key not in seen:
                    seen.add(key)
                    items.append(it)
        for it in items:
            if not it["organizer"] and site.get("organizer"):
                it["organizer"] = site["organizer"]
            it["url"] = it["url"] or site["url"]
        return items, (None if items else "мероприятий на странице не найдено")
    except Exception as e:  # noqa: BLE001 — один сайт не держит остальные
        return [], f"{type(e).__name__}: {str(e)[:120]}"
