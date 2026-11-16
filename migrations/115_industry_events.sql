-- «Мероприятия» в разделе «Новостные обзоры»: анонсы отраслевых мероприятий
-- (собираются с сайтов организаторов и календарей, позже — добавляются коллегами)
-- и итоги от коллег — журналы и отчёты, которые читаются прямо в сервисе.
-- Только новые таблицы; внешних ключей на существующие нет — блокировок на них не берём.
SET lock_timeout = '3s';

CREATE TABLE IF NOT EXISTS industry_event (
    event_id    bigserial PRIMARY KEY,
    title       text        NOT NULL,
    starts_on   date        NOT NULL,
    ends_on     date        NOT NULL,
    place       text,
    online      boolean     NOT NULL DEFAULT false,
    organizer   text,
    url         text,
    note        text,
    topical     boolean     NOT NULL DEFAULT true,   -- по теме розничного аудита
    added_by    text,                                -- логин коллеги, если добавлено не сбором
    norm        text        NOT NULL,                -- название для склейки повторов с разных сайтов
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    hidden_at   timestamptz
);
CREATE INDEX IF NOT EXISTS industry_event_dates_idx ON industry_event (starts_on, ends_on);

-- откуда мероприятие известно: один сайт — одна строка; по ней же видно, когда сайт последний раз его показывал
CREATE TABLE IF NOT EXISTS industry_event_source (
    source      text        NOT NULL,
    url         text        NOT NULL,
    event_id    bigint      NOT NULL REFERENCES industry_event (event_id) ON DELETE CASCADE,
    title       text,
    first_seen  timestamptz NOT NULL DEFAULT now(),
    last_seen   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, url)
);
CREATE INDEX IF NOT EXISTS industry_event_source_ev_idx ON industry_event_source (event_id);

-- журнал или отчёт коллеги: сам файл, текст и ссылки по страницам
CREATE TABLE IF NOT EXISTS industry_event_doc (
    doc_id       bigserial PRIMARY KEY,
    event_id     bigint      NOT NULL REFERENCES industry_event (event_id),
    kind         text        NOT NULL DEFAULT 'journal',     -- journal | report
    title        text        NOT NULL,
    annotation   text,
    highlights   jsonb       NOT NULL DEFAULT '[]'::jsonb,
    filename     text        NOT NULL,
    size         integer     NOT NULL,
    sha256       text        NOT NULL,
    pages        integer     NOT NULL,
    sections     jsonb       NOT NULL DEFAULT '[]'::jsonb,   -- подпись каждой страницы
    links        jsonb       NOT NULL DEFAULT '[]'::jsonb,   -- ссылки с местом на странице (доли)
    page_text    jsonb       NOT NULL DEFAULT '[]'::jsonb,
    data         bytea       NOT NULL,
    status       text        NOT NULL DEFAULT 'published',   -- draft | published | withdrawn
    created_by   text        NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    front_until  date,                                       -- до какого дня показывать на главной
    mailed_on    date                                        -- день письма «Выпуск дня», в которое вошло
);
CREATE INDEX IF NOT EXISTS industry_event_doc_ev_idx ON industry_event_doc (event_id);

-- страницы картинками: читать в сервисе можно без программы просмотра PDF
CREATE TABLE IF NOT EXISTS industry_event_doc_page (
    doc_id  bigint  NOT NULL REFERENCES industry_event_doc (doc_id) ON DELETE CASCADE,
    n       integer NOT NULL,
    w       integer NOT NULL,
    h       integer NOT NULL,
    img     bytea   NOT NULL,
    thumb   bytea   NOT NULL,
    PRIMARY KEY (doc_id, n)
);

-- люди: автор итогов, был на мероприятии, собирается пойти
CREATE TABLE IF NOT EXISTS industry_event_person (
    event_id   bigint      NOT NULL REFERENCES industry_event (event_id) ON DELETE CASCADE,
    username   text        NOT NULL,
    role       text        NOT NULL,                          -- author | was | going
    doc_id     bigint      REFERENCES industry_event_doc (doc_id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS industry_event_person_uq
    ON industry_event_person (event_id, username, role, COALESCE(doc_id, 0));
