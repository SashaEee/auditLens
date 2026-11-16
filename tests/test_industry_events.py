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
