-- «Мероприятия», вторая очередь: материалы вокруг мероприятия (организатор, публикации),
-- пересказ модели, отбор «по теме» моделью, напоминание тем, кто собирался пойти,
-- Word и PowerPoint как вложения. Только таблицы раздела (миграция 115) — чужих не трогаем.
SET lock_timeout = '3s';

ALTER TABLE industry_event ADD COLUMN IF NOT EXISTS topical_by   text;          -- rule | model | user: кто решил «по теме»
ALTER TABLE industry_event ADD COLUMN IF NOT EXISTS summary      jsonb;         -- пересказ модели: {text, refs, n, at}
ALTER TABLE industry_event ADD COLUMN IF NOT EXISTS materials_at timestamptz;   -- когда последний раз искали публикации
ALTER TABLE industry_event ADD COLUMN IF NOT EXISTS hidden_by    text;

ALTER TABLE industry_event_person ADD COLUMN IF NOT EXISTS asked_at timestamptz; -- напомнили «поделитесь итогами»

ALTER TABLE industry_event_doc ADD COLUMN IF NOT EXISTS ftype text NOT NULL DEFAULT 'pdf';   -- pdf | docx | pptx

-- материалы мероприятия: что дал организатор и что писали в открытых источниках.
-- origin говорит, откуда строка: doc:<номер>:<страница> — ссылка из итогов коллеги,
-- search — найдено поиском, site — со страницы мероприятия у организатора.
CREATE TABLE IF NOT EXISTS industry_event_material (
    material_id  bigserial PRIMARY KEY,
    event_id     bigint      NOT NULL REFERENCES industry_event (event_id) ON DELETE CASCADE,
    kind         text        NOT NULL,              -- organizer | press
    url          text        NOT NULL,
    title        text,
    host         text,
    published_on date,
    snippet      text,
    origin       text        NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    hidden_at    timestamptz,
    UNIQUE (event_id, url)
);
CREATE INDEX IF NOT EXISTS industry_event_material_ev_idx ON industry_event_material (event_id);
