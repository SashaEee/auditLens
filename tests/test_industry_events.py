"""«Мероприятия» раздела «Новостные обзоры»: разбор сайтов с анонсами, склейка повторов,
подпись в письме. Без сети и без базы: страницы — короткие вырезки настоящей разметки."""
from __future__ import annotations

from datetime import date, datetime, timezone

from bank_audit.digest import events_src as es
from bank_audit.web import mail_templates as T
from bank_audit.web import notices

TODAY = date(2026, 11, 16)

CBR = """
<div class="news-event"><div class="col-md-11 news_text">
<div class="news_place-date"><span>18 ноября 2026  года
</span>&nbsp;/&nbsp;<span>онлайн</span></div>
<div class="news_title"><a href="/about_br/activity/18112026/">Актуальные вопросы оценки должностных лиц операторов инвестиционных платформ</a></div>
</div></div>
<div class="news-event"><div class="col-md-11 news_text">
<div class="news_place-date"><span>17 - 19 февраля 2027 года</span>&nbsp;/&nbsp;<span>Екатеринбург</span></div>
<div class="news_title"><a href="/about_br/activity/17-18022027/">Форум «Кибербезопасность в финансах»</a></div>
</div></div>
<div class="news-event"><div class="col-md-11 news_text">
<div class="news_place-date"><span>13 ноября 2026 года</span>&nbsp;/&nbsp;<span>Ситуационный центр города Москвы</span></div>
<div class="news_title"><a href="/about_br/activity/activity_13112026/">Конференция «Фокус на клиента»</a></div>
</div></div>
"""

ASROS = """
<div class="event event_card event_card_small"><div class="event__left"><div class="event__info-wrap">
<p class="event__dates">18&nbsp;ноября 2026&nbsp;года</p><p class="event__place">Время с 10.00 - 12.00</p></div></div>
<div class="event__right"><a class="event__title" href="/events/vebinar-otchetnost/">Вебинар «Отчетность - взгляд из ИТ».</a>
<div class="event__text"><p>Ассоциация проводит вебинар.</p></div></div></div>
<div class="event event_card event_card_small"><div class="event__left"><div class="event__info-wrap">
<p class="event__dates">8&nbsp;декабря 2026&nbsp;года</p><p class="event__place">Москва</p></div></div>
<div class="event__right"><a class="event__title" href="/events/law-2026/">XII Банковская юридическая конференция</a>
<div class="event__text">Баланс интересов на финансовом рынке.</div></div></div>
<div class="event event_card event_card_small"><div class="event__left"><div class="event__info-wrap">
<p class="event__dates">1 ноября — 5 декабря 2026 года</p><p class="event__place">Чебоксары</p></div></div>
<div class="event__right"><a class="event__title" href="/events/znatoki/">Конкурс «Знатоки финансового рынка»</a></div></div>
"""

CALENDAR = """
<table><tr><td><p>Дата</p></td><td><p>Название мероприятия</p></td><td><p>Организатор</p></td></tr>
<tr><td><p class="rtecenter"><span>17-18<br /> ноября</span></p></td>
<td><p><a href="https://example.org/back-office/2026/?utm_source=x" target="_blank"><span>10-я ежегодная практическую конференция «Бэк-офис, операционная эффективность и развитие бизнес-процессов в банках»</span></a></p></td>
<td><p><span>Организатор Один</span></p></td></tr>
<tr><td><p><span>17-19<br /> ноября</span></p></td><td><p><span>Московская неделя трейдинга</span></p></td><td><p><span>Организатор Два</span></p></td></tr>
<tr><td><p><span>14<br /> января</span></p></td><td><p><span>Форум «Антифрод Россия»</span></p></td><td><p><span>Организатор Три</span></p></td></tr>
</table>
"""

SCHEMA = """
<div itemscope itemtype="http://schema.org/Event" style="display: none">
<div class="event-date" itemprop="startDate" content="2026-11-17T00:00:00+03:00">17 ноября 2026</div>
<div class="event-date" itemprop="endDate" content="2026-11-18T00:00:00+03:00">18 ноября 2026</div>
<span itemprop="name">Бэк-офис, операционная эффективность и развитие бизнес-процессов в банках</span>
<a itemprop="url" href="/events/bek-ofis/">Подробнее</a>
<div itemprop="location" itemscope itemtype="http://schema.org/Place"><span itemprop="addressLocality">Москва, Россия</span></div></div>
<div itemscope itemtype="http://schema.org/Event" style="display: none">
<div itemprop="startDate" content="2026-12-04T00:00:00+03:00">4 декабря</div>
<div itemprop="endDate" content="2026-12-05T00:00:00+03:00">5 декабря</div>
<span itemprop="name">Краснодар Франчайзинг Экспо 2026</span><a itemprop="url" href="/events/franch/">Подробнее</a>
<span itemprop="addressLocality">Краснодар, Россия</span></div>
"""


def test_dates_ru():
    assert es.parse_dates("18 ноября 2026  года") == (date(2026, 11, 18), date(2026, 11, 18))
    assert es.parse_dates("17 - 19 февраля 2027 года") == (date(2027, 2, 17), date(2027, 2, 19))
    assert es.parse_dates("1 ноября — 5 декабря 2026 года") == (date(2026, 11, 1), date(2026, 12, 5))
    assert es.parse_dates("03 декабрь 2026") == (date(2026, 12, 3), date(2026, 12, 3))
    assert es.parse_dates("3 мая 2027") == (date(2027, 5, 3), date(2027, 5, 3))          # «мая» — не март
    # год не указан: ближайшее вхождение — январь после ноября это уже следующий год
    assert es.parse_dates("17-18 ноября", TODAY) == (date(2026, 11, 17), date(2026, 11, 18))
    assert es.parse_dates("14 января", TODAY) == (date(2027, 1, 14), date(2027, 1, 14))
    assert es.parse_dates("без даты") is None and es.parse_dates("31 февраля 2027") is None


def test_cbr_page():
    items = es.parse_cbr(CBR, "https://cbr.ru/about_br/activity/", TODAY)
    assert [i["title"] for i in items][1:] == ["Форум «Кибербезопасность в финансах»", "Конференция «Фокус на клиента»"]
    web, forum, conf = items
    assert web["online"] and web["place"] == "онлайн" and not web["topical"]      # учебный вебинар о допуске — не по теме
    assert forum["place"] == "Екатеринбург" and (forum["starts_on"], forum["ends_on"]) == (date(2027, 2, 17), date(2027, 2, 19))
    assert conf["url"] == "https://cbr.ru/about_br/activity/activity_13112026/" and conf["topical"]


def test_asros_page():
    web, law, contest = es.parse_asros(ASROS, "https://www.asros.ru/events/", TODAY)
    # у вебинара на месте города стоит время — это не место
    assert web["online"] and web["place"] == "онлайн, 10:00–12:00" and web["note"].startswith("Ассоциация")
    assert law["place"] == "Москва" and law["starts_on"] == date(2026, 12, 8)
    assert not contest["topical"] and contest["ends_on"] == date(2026, 12, 5)


def test_calendar_and_catalog_are_filtered_by_topic():
    cal = es.parse_bosfera_calendar(CALENDAR, "https://bosfera.ru/x", TODAY)
    assert len(cal) == 3 and cal[0]["url"] == "https://example.org/back-office/2026/"        # метки рекламы срезаны
    assert cal[0]["organizer"] == "Организатор Один" and cal[0]["topical"]
    assert not cal[1]["topical"]                     # трейдинг — шире нашей темы
    assert cal[2]["starts_on"] == date(2027, 1, 14) and cal[2]["topical"]
    cat = es.parse_schema_org(SCHEMA, "https://all-events.ru/events/calendar/", TODAY)
    assert cat[0]["place"] == "Москва" and cat[0]["url"] == "https://all-events.ru/events/bek-ofis/"
    assert (cat[0]["starts_on"], cat[0]["ends_on"]) == (date(2026, 11, 17), date(2026, 11, 18))
    assert not cat[1]["topical"]


def test_same_event_across_sites():
    n = es.norm_title
    a = n("10-я ежегодная практическую конференция «Бэк-офис, операционная эффективность и развитие бизнес-процессов в банках»")
    b = n("Бэк-офис, операционная эффективность и развитие бизнес-процессов в банках")
    assert es.same_event(a, b)
    assert es.same_event(n("X Международный банковский форум 2026 (IBF 2026)"), n("X Международный банковский форум"))
    assert not es.same_event(n("FINNEXT Asia"), n("ИТ в банках"))
    assert not es.same_event(n("Форум"), n("Форум"))            # пустое после чистки название ничего не склеивает


def test_sites_are_declared_consistently():
    assert all(s["parser"] in es.PARSERS and s["url"].startswith("https://") for s in es.SITES)
    assert len({s["key"] for s in es.SITES}) == len(es.SITES)


def test_byline_has_no_gender_and_brief_block():
    one = {"id": 7, "kind": "journal", "title": "Итоги форума", "annotation": "Коротко о главном.", "pages": 11,
           "authors": [{"name": "Анна Смирнова"}],
           "event": {"title": "Форум «Пример»", "starts_on": "2026-11-13", "ends_on": "2026-11-13", "organizer": "Организатор"}}
    assert T.event_byline(one) == "Анна Смирнова делится итогами: Форум «Пример», 13 ноября · Организатор"
    two = {**one, "authors": [{"name": "Анна Смирнова"}, {"name": "Игорь Петров"}],
           "event": {**one["event"], "ends_on": "2026-11-14"}}
    assert T.event_byline(two).startswith("Анна Смирнова и Игорь Петров делятся итогами: Форум «Пример», 13–14 ноября")
    d = {"headline": "Заголовок дня", "signals": [], "n_signals": 0, "mine": 0, "tariffs": 0, "issue": {}, "events": [one]}
    now = datetime(2026, 11, 16, 8, tzinfo=timezone.utc)
    m = T.render_brief(d, now, "Иванов Иван")
    for part in ("Итоги от коллег", "Анна Смирнова делится итогами", "Итоги форума", "Журнал · 11 страниц",
                 "go=events%3Fdoc%3D7"):
        assert part in m["html"], part
    assert "Анна Смирнова делится итогами" in m["text"]
    # на личную почту — без имён и названий
    p = T.render_brief(d, now, "", private=True)
    assert "Анна Смирнова" not in p["html"] and "Итоги форума" not in p["html"] and "go=events%3Fdoc%3D7" in p["html"]


def test_notice_kind():
    assert notices.KIND_GROUP["event_doc"] == "events" and "events" in notices.GROUPS
    assert "event_doc" in notices.NO_MAIL          # письмом идёт только блоком в «Выпуске дня»
    assert notices.title_of("event_doc", {"title": "Итоги форума"}) == "Итоги от коллег: «Итоги форума»"


def test_file_arrives_in_parts():
    """Файл итогов приходит частями (прокси не пропускает тело больше мегабайта) и собирается по порядку."""
    import pytest

    from bank_audit.web import events as E
    E._PARTS.clear()
    assert E.put_part("u", "abc12345xyz", 0, 3, b"aa") is None
    assert E.put_part("u", "abc12345xyz", 2, 3, b"cc") is None
    assert E.put_part("u", "abc12345xyz", 1, 3, b"bb") == b"aabbcc"
    assert not E._PARTS                                   # собранное в памяти не остаётся
    # одна и та же метка у разных людей — разные загрузки
    assert E.put_part("a", "samekey12", 0, 2, b"1") is None and E.put_part("b", "samekey12", 1, 2, b"2") is None
    E._PARTS.clear()
    for bad in (("u", "bad key!", 0, 1, b"x"), ("u", "abc12345xyz", 3, 3, b"x"),
                ("u", "abc12345xyz", 0, 1, b"x" * (E.PART_MAX + 1))):
        with pytest.raises(E.DocError):
            E.put_part(*bad)
    with pytest.raises(E.DocError):                       # не PDF — понятный отказ, а не сбой разбора
        E.read_pdf(b"hello world")


def test_pending_notice_and_new_event_fields():
    """Владельцу — отдельная формулировка: итоги коллеги ждут показа на главной."""
    assert notices.title_of("event_doc", {"title": "Итоги форума", "pending": True}) \
        == "Новые итоги мероприятия ждут показа на главной: «Итоги форума»"
    import pytest

    from bank_audit.web import events as E
    # проверки полей мероприятия срабатывают до обращения к базе
    for bad in ({"title": "Ф", "starts_on": date(2026, 12, 1)},
                {"title": "Форум «Пример»", "starts_on": date(2026, 12, 5), "ends_on": date(2026, 12, 1)},
                {"title": "Форум «Пример»", "starts_on": date(2019, 1, 1)},
                {"title": "Форум «Пример»", "starts_on": date(2026, 12, 1), "url": "ftp://x"}):
        with pytest.raises(E.DocError):
            E.add_event(added_by="u", **bad)


PROFB = """
<h2 itemprop="name"> <a href="/calendar/5687-cx" itemprop="url"> 9 декабря 2026 года в Quattro Space состоится форум CX Fintech Day</a> </h2>
<div class="introtext"><p>9 декабря 2026 года в Quattro Space состоится форум CX Fintech Day, посвященный клиентскому опыту.</p></div>
<h2 itemprop="name"> <a href="/calendar/5659-crm" itemprop="url"> Форум финансовых компаний по развитию CRM систем «CRM В ФИНАНСАХ 2026»: Как превратить CRM в финансовой компании в драйвер роста и не потерять клиента</a> </h2>
<div class="introtext"><p>3-4 декабря в Москве состоится IX Всероссийский Форум финансовых компаний.</p></div>
<h2 itemprop="name"> <a href="/calendar/5655-edo" itemprop="url"> Международный Форум ЭДО состоится 3 декабря в Москве</a> </h2>
<div class="introtext"><p>3 декабря 2026 года в Москве состоится ключевое отраслевое событие.</p></div>
<h2 itemprop="name"> <a href="/calendar/1-news" itemprop="url"> Заметка без даты мероприятия</a> </h2>
<div class="introtext"><p>Текст без даты в начале.</p></div>
"""

MOEX = """
<table><tbody>
<tr><td height="26">17 ноября 2026 г.</td><td>Москва, Россия</td><td>акции, облигации</td><td><a href="https://example.org/f?x=1">Форум «Рынок ценных бумаг»</a></td><td>Организатор</td></tr>
<tr><td>3 декабря 2026 г.</td><td>Москва, Россия</td><td>акции</td><td>Финансовый рынок. Итоги</td><td>Издание</td></tr>
<tr><td>30.01.2025</td><td>очно</td><td>ESG</td><td>Архивная строка</td><td>MOEX</td></tr>
</tbody></table>
"""

CFO = """
<div class="card card--centered"><div class="card-wrapper"><a href="/meropriyatiya/x/" class="card-title"> 1. Круглый стол «Клиентский сервис в банке» </a></div>
<p class="card-date">17 ноября 2026 года Онлайн</p></div>
<div class="card card--centered"><div class="card-wrapper"><a href="/meropriyatiya/y/" class="card-title"> 2. Форум финансовых директоров фармацевтического бизнеса </a></div>
<p class="card-date">19-20 ноября 2026 года Москва</p></div>
"""

JSONLD = """
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Event","name":"Банковский форум о платежах",
 "startDate":"2026-12-08T00:00:00","endDate":"2026-12-08T23:59:59","url":"https://expo.example/e1/",
 "location":{"@type":"Place","name":"Москва","address":{"@type":"PostalAddress","addressLocality":"Москва","addressCountry":"RU"}}}</script>
<script type="application/ld+json">{"@type":"Event","name":"Banking Week","startDate":"2026-11-16","endDate":"2026-11-20",
 "url":"https://expo.example/e2/","location":{"@type":"Place","address":{"addressLocality":"Лондон","addressCountry":"GB"}}}</script>
<script type="application/ld+json">{не json</script>
"""


def test_more_sites():
    pb = es.parse_profbanking(PROFB, "https://www.profbanking.com/news/126-calendar", TODAY)
    assert [(i["title"], i["starts_on"], i["ends_on"]) for i in pb] == [
        ("Форум CX Fintech Day", date(2026, 12, 9), date(2026, 12, 9)),
        ("Форум финансовых компаний по развитию CRM систем «CRM В ФИНАНСАХ 2026»", date(2026, 12, 3), date(2026, 12, 4)),
        ("Международный Форум ЭДО", date(2026, 12, 3), date(2026, 12, 3))]          # заметка без даты не берётся
    assert pb[1]["place"] == "Москва" and pb[0]["url"].endswith("/calendar/5687-cx")
    mx = es.parse_moex(MOEX, "https://www.moex.com/a8915", TODAY)
    assert len(mx) == 2 and mx[0]["url"] == "https://example.org/f" and mx[0]["place"] == "Москва"   # архив цифрами не берём
    assert mx[0]["organizer"] == "Организатор" and not mx[0]["topical"]                              # ценные бумаги — не по теме
    cf = es.parse_cfo(CFO, "https://www.cfo-russia.ru/meropriyatiya/conference2026.php", TODAY)
    assert cf[0]["title"] == "Круглый стол «Клиентский сервис в банке»" and cf[0]["online"] and cf[0]["topical"]
    assert (cf[1]["starts_on"], cf[1]["ends_on"], cf[1]["place"]) == (date(2026, 11, 19), date(2026, 11, 20), "Москва")
    jl = es.parse_jsonld(JSONLD, "https://expo.example/", TODAY)
    assert [i["title"] for i in jl] == ["Банковский форум о платежах"]                              # зарубежное пропущено


def test_organizer_materials_and_office_files():
    import pytest

    from bank_audit.web import events as E
    n = es.norm_title("Конференция «Фокус на клиента»")
    assert E._is_organizer("www.cbr.ru".removeprefix("www."), "cbr.ru", n)
    assert E._is_organizer("vkvideo.ru", "cbr.ru", n)                              # запись трансляции
    assert E._is_organizer("xn--80aaolibhnfc8atel.xn--p1ai", "cbr.ru", n)          # сайт мероприятия: название в адресе
    assert not E._is_organizer("kommersant.ru", "cbr.ru", n)
    assert E.file_type(b"%PDF-1.7 ...", "x.bin") == "pdf" and E.file_type(b"PK\x03\x04", "Отчёт.DOCX") == "docx"
    for data, name in ((b"PK\x03\x04", "x.zip"), (b"\xd0\xcf\x11\xe0", "old.doc"), (b"hello", "x.pdf")):
        with pytest.raises(E.DocError):
            E.file_type(data, name)
    with pytest.raises(E.DocError):                                                # архив с расширением .docx, но не Word
        E.read_office(b"PK\x03\x04 not a real file", "docx")
    assert notices.KIND_GROUP["event_ask"] == "events" and "event_ask" in notices.NO_MAIL
    assert notices.title_of("event_ask", {"event": "Форум"}) == "Вы собирались на «Форум» — поделитесь итогами с коллегами"


def test_assistant_tool_is_declared():
    from bank_audit.ai import agent_tools as T
    spec = next(s for s in T.TOOLS if s.name == "event_reports")
    assert "рассказ коллег" in spec.description and spec.fn is T.tool_event_reports


def test_doc_kind_and_single_upload():
    from bank_audit.web import events as E
    assert E.guess_kind("Итоги_форума_журнал.pdf", "", "pdf") == "journal"
    assert E.guess_kind("отчёт.pdf", "Итоги форума", "pdf") == "report" and E.guess_kind("x.docx", "", "docx") == "report"
    assert E.guess_kind("слайды.pptx", "Журнал", "pptx") == "slides"
    # новая загрузка того же человека сбрасывает его брошенную: память не копит части
    E._PARTS.clear()
    E.put_part("u", "firstupload1", 0, 3, b"a")
    E.put_part("v", "otheruser001", 0, 2, b"x")
    E.put_part("u", "secondupload", 0, 2, b"b")
    assert set(E._PARTS) == {("v", "otheruser001"), ("u", "secondupload")}
    E._PARTS.clear()


def test_video_title_and_topic_batches(monkeypatch):
    from bank_audit.web import events as E
    # видеоплощадка без скриптов отдаёт своё общее название — пишем, что это и где, а не выдаём его за ролик
    assert E._video_title("vkvideo.ru", "VK Video: watch videos online for free") == "Видео на VK Видео"
    assert E._video_title("rutube.ru", None) == "Видео на Rutube"
    assert E._video_title("vkvideo.ru", "Конференция «Фокус на клиента»: пленарная сессия") \
        == "Конференция «Фокус на клиента»: пленарная сессия"
    assert E._video_title("cbr.ru", "Банк России") == "Банк России" and E._video_title("cbr.ru", None) is None

    # отбор по теме: одна неудачная пачка проход не останавливает, две подряд — останавливают
    rows = [{"event_id": i, "title": f"Форум {i}", "organizer": ""} for i in range(1, 46)]
    monkeypatch.setattr(E, "_rows", lambda sql, p=None: rows)
    saved: list[tuple[int, bool]] = []

    class _S:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, q, p): saved.append((p["e"], p["t"]))
    monkeypatch.setattr(E.db, "session", lambda: _S())

    calls = []
    async def ask(part, fail=(2,)):
        calls.append(len(part))
        if len(calls) in fail:
            raise ValueError("оборванный ответ")
        return {part[0]["event_id"]}
    monkeypatch.setattr(E, "_ask_topics", ask)
    assert E.judge_topics() == {"judged": 30, "of": 45} and calls == [15, 15, 15]
    assert (1, True) in saved and (2, False) in saved and (31, True) in saved and all(e not in range(16, 31) for e, _ in saved)

    calls.clear(); saved.clear()
    async def down(part):
        calls.append(len(part)); raise TimeoutError
    monkeypatch.setattr(E, "_ask_topics", down)
    assert E.judge_topics() == {"judged": 0, "of": 45} and calls == [15, 15] and not saved
