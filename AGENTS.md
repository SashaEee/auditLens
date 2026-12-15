# AGENTS.md — AuditLens

Файл для AI-агентов и разработчиков, работающих с этим репозиторием.
Писать и комментировать код/документацию — на русском (так ведётся весь проект).

## Когда нужна спецификация

- До планирования изменений сверить Graphify и Understand-Anything; создать или обновить спецификацию по [шаблону](docs/specs/_TEMPLATE.md). Если локальных графов нет, запустить `bash scripts/sdd/refresh.sh` (см. [требования](docs/specs/WORKFLOW.md#воспроизведение-карты)).
- Не менять код нескольких модулей без согласованной спецификации. Изменения в [красных зонах](docs/specs/CONSTITUTION.md) согласовывать отдельно.
- После задачи сверить diff и область влияния, актуализировать паспорта и оба графа по [процессу](docs/specs/WORKFLOW.md).

## 1. Что это за проект

**AuditLens** — Deep-Research платформа для внутреннего аудита банковских продуктов
(закрытый корпоративный контур, боевых данных нет). Аудитор задаёт вопрос на русском
языке — получает аналитический отчёт со ссылками `[N]` на первоисточники, графиками
и PDF-экспортом за 1–3 минуты.

**Главный архитектурный принцип:** числа считает детерминированный код, LLM только
формулирует. Графики и сравнительные таблицы строятся из `bundle.facts` без LLM;
Critic регуляркой сверяет каждое число в тексте с фактами (допуск 2%); запрещено
извлекать числа из SERP-сниппетов — только из прочитанной страницы. Любые изменения
не должны нарушать этот принцип.

Детальная документация: `docs/ARCHITECTURE.md`, `docs/ONBOARDING.md`,
`docs/SETUP.md`, `docs/USAGE.md`, `docs/DEPLOY_UVA.md`, `docs/TROUBLESHOOTING.md`.

## 2. Стек

- **Backend:** Python 3.11+, FastAPI + uvicorn, SQLAlchemy 2 + psycopg3, SSE
  (`sse-starlette`), structlog, Pydantic 2.
- **БД:** PostgreSQL + pgvector (локально pg16 в Docker, на проде managed PG 17.5),
  эмбеддинги BGE-M3 1024d (HNSW). Alembic в зависимостях есть, но миграции —
  это плоские SQL-файлы в `migrations/` (см. §6).
- **Frontend:** React 18 **без сборки и без node** — `index.html` + `app.jsx`,
  Babel-standalone транспилирует JSX прямо в браузере. Графики — Chart.js.
  Модуль раздела «Аудит уязвимостей» во фрейме предсобран (см. §7 и `DESIGN.md`).
- **LLM:** любой OpenAI-совместимый эндпоинт (прод — Foundation Models Cloud.ru).
  Пять тиров моделей: FAST / SMART / REASONING / ANALYST / INSIGHT + деградационная
  цепочка `явный аргумент → спец-env → SMART/FAST → LLM_MODEL_NAME → хардкод`
  (реестр — `src/bank_audit/ai/analyst.py`, `_tier_models()`). Смена модели =
  env + рестарт, без правки кода.
- **Поиск:** Яндекс через корпоративный шлюз (`rag/search_gateway.py`: свой лимит
  частоты, размыкатель при 401/402/403/5xx, TLS нашим бандлом) → запасной fleet-SearXNG
  (домены — оператором `site:` в тексте, не `include_domains`) → ddgs. Страницы,
  закрытые антиботом, скрапер отчёта читает из сохранённой копии Яндекса до браузера.
- **Скрейпинг / PDF:** Playwright Chromium + playwright-stealth; httpx + selectolax
  для простых страниц; pdfplumber/pdfminer для PDF-документов.
- **Агент «Лазейки»:** nanobot-ai (отдельный harness, модель `openai/gpt-4.1` —
  Gemini валит tool-схемы, см. `docs/ARCHITECTURE.md` §4.4).

## 3. Структура кода

Python-пакет в `src`-layout, устанавливается как `auditlens` (модуль `bank_audit`):

```
src/bank_audit/
├── cli.py                  # CLI `auditlens` (serve / ingest / enrich / quality / list_sources)
├── config.py               # Settings (БД, workspace; LLM-полей НЕТ — модели через os.getenv)
├── db.py                   # SQLAlchemy-сессии
├── web/                    # FastAPI-приложение
│   ├── app.py              #   все REST/SSE-эндпоинты (+/healthz, /readyz — строго ДО catch-all SPA)
│   ├── pdf_export.py       #   серверный HTML→PDF через Playwright
│   └── static/             #   ВЕСЬ фронт: index.html (разметка+все CSS), app.jsx (всё SPA)
├── research/gptr/          # ОТЧЁТ ИИ-помощника: stream.py (шаги), own_data.py (данные AuditLens),
│   │                       #   facts.py, critic.py, lead.py (добор), brief.py (замысел),
│   │                       #   dossier.py (разделы), viz.py, gaps.py — см. docs/ARCHITECTURE.md §5
├── research/v2/            # из прежней схемы живы conductor.py (план: задача и рамка) и tools/;
│   │                       #   agents/, analyst.py, base_agent.py отчётом не вызываются
├── research/               # прежний конвейер (orchestrator, query_planner, gap_filler…) — не вызывается
├── ai/                     # analyst.py (быстрый ответ), clarify.py, llm_utils.py (тиры, reasoning_effort)
├── rag/                    # embedder, indexer, retriever, crawler, trust.py, отзывы (reviews_dash, review_annotate, review_glossary и пр.)
├── digest/                 # «Новостные обзоры» — ежедневный брифинг (детерминированный SQL + 3 LLM-вызова/сутки)
├── loophole/               # «Лазейки» — nanobot-агент: chat/, parsers/, kb/, pii_mask.py,
│   │                       #   repository.py, authorization.py (server-side RBAC, story 1.1)
├── sources/ collectors/    # адаптеры источников (banki/sravni/cbr/finuslugi…), browser.py/http.py
├── normalizer/ quality/    # нормализация офферов (SCD2), data-quality чеки
├── analytics/              # views.sql (аналитические вью, CREATE OR REPLACE)
├── storage/ orchestrator/ notifier/  # хранилище, раннер ingest'а, email-алерты
└── categories.py models.py clock.py hashing.py logging_setup.py
```

Прочее:

- `migrations/` — SQL-миграции `NNN_*.sql` (001–042) + `ensure_vector.sql`.
- `config/` — `settings.yaml`, `sources.yaml` (реестр источников), CA-бандлы.
- `openclaw/` — yaml-описания агентов/cron-джобов парсеров.
- `scripts/` — `setup.sh`/`setup.ps1`, демо-сидинг, вспомогательные `_test_*.py`/`_*.py`.
- `deploy/hermes-al/` — конфигурация развёртывания агента Hermes.
- `workspace/` — рантайм-артефакты (raw-выгрузки, отчёты), не код.
- `.worktrees/`, `_bmad/`, `docs/loophole/bmad/` — рабочие ветки и BMAD-артефакты
  планирования; в код не ходят.
- `docs/loophole/openspec/` — спецификации OpenSpec модуля «Лазейки» (`openspec/specs/` —
  текущее поведение, `openspec/changes/` — планируемые изменения); контекст —
  `openspec/config.yaml`. CLI-команды openspec из корня репозитория корень не находят:
  запускать с cwd `docs/loophole` либо с флагом `--store auditlens-loophole`.
- `demo/responses/`, `scripts/golden_*` — демо и golden-run для проверки качества.

## 4. Команды

Установка с нуля — `bash scripts/setup.sh` (venv, deps с `[local-embeddings]`,
docker compose, миграции). Ручной вариант:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'                # + '.[local-embeddings]' если нужен torch локально
playwright install chromium
docker compose up -d                   # Postgres (порт 5434) + SearXNG (порт 8888)
bash scripts/setup.sh init-db          # миграции
cp .env.example .env                   # заполнить DATABASE_URL, LLM_BASE_URL, LLM_API_KEY, LLM_MODEL_*
```

Запуск и проверки:

```bash
auditlens serve --reload               # или: uvicorn bank_audit.web.app:app --host 127.0.0.1 --port 8000
pytest                                 # тесты
ruff check src                         # линт (line-length 100, target py311)
mypy src                               # типы (опционально)
auditlens ingest --source <ключ>       # прогон парсера из config/sources.yaml
auditlens quality                      # data-quality чеки
```

Замечания:

- **Windows:** Bash — Git Bash; в venv активировать `source .venv/Scripts/activate`.
- Postgres из `docker-compose.yml` слушает хостовый порт **5434** (не 5432) —
  в `.env` это `localhost:5434`, в `.env.example` стоит 5432 (не сработает с compose).
- Пакет ставится editable (`pip install -e .`): правки `src/` и статики видны сразу.
- `uv.lock` в репо есть, но основной путь установки — pip (Dockerfile использует pip).

## 5. Тесты

- `pytest` из корня; тесты лежат в `tests/` (`test_smoke.py`, `test_digest.py`,
  `test_review_themes.py`) и `tests/loophole/` (~35 файлов, покрывают весь модуль «Лазеек»).
- **Тесты работают без сети и без реальной БД:** `tests/loophole/conftest.py`
  выставляет env-дефолты и поднимает in-memory SQLite; LLM/web_search/fetch мокаются.
  Тесты Postgres-специфики (JSONB/TEXT[]) проверяют структуру миграции текстом, не выполняя её.
- Парсеры тестируются на HTML-фикстурах (`tests/fixtures/`, встроенные строки).
- При добавлении функциональности — добавлять тесты в том же стиле (без сети/БД).
- `scripts/_test_*.py` и `scripts/_*.py` — ad-hoc проверочные скрипты, под pytest не попадают.

## 6. Миграции БД

- Плоские SQL-файлы `migrations/NNN_*.sql`, накатываются **по одному разу** через журнал
  `schema_migrations` (см. `docker/entrypoint.sh`, режим `migrate`); миграции идемпотентны.
- Новая миграция = новый файл со следующим номером; `ON_ERROR_STOP=1` при накате.
- `ensure_vector.sql` НЕ журналируется и применяется **каждый** migrate: до-создаёт
  `document_chunk.embedding vector(1024)` + HNSW, когда суперюзер поставит pgvector.
  `CREATE EXTENSION vector` в `005_rag_foundation.sql` обёрнут в
  `DO $$ … EXCEPTION WHEN insufficient_privilege` — роль приложения в managed-PG не суперюзер.
- После миграций применяется `src/bank_audit/analytics/views.sql` (CREATE OR REPLACE).
- Режим `serve` миграции не запускает (только при `RUN_MIGRATIONS_ON_START=1`).
- На проде миграции накатываются руками (`docker cp` + `psql`), журнала нет —
  см. честный разрыв в `docs/ARCHITECTURE.md` §3.4.

## 7. Соглашения по коду

- Язык комментариев, докстрингов, коммитов и документации — **русский**.
- Ruff: line-length 100, Python 3.11+; `.editorconfig`: UTF-8, LF, 4 пробела,
  final newline, trim trailing whitespace.
- `from __future__ import annotations` в начале модулей — распространённый паттерн.
- Логирование — через `logging_setup.setup()` / structlog, не `print`.
- LLM-вызовы — только через существующие утилиты (`ai/llm_utils.py`, тиринг моделей),
  не создавать новых клиентов. Централизованного конфига моделей нет — модели
  резолвятся через `os.getenv` в точках вызова (де-факто реестр — `ai/analyst.py`).
- Зависимости: не добавлять без необходимости. Известные грабли — `nanobot-ai`
  конфликтует с langgraph по websockets (<16 vs >=16), поэтому стоит
  `langchain-openai` без мета-пакета `langchain`; torch/sentence-transformers —
  только в extra `local-embeddings`, в прод-образ их не тянуть (~2.5 ГБ).
- Коммиты: короткое описание по-русски (префиксы `docs:`/`chore:` встречаются),
  **без `Co-Authored-By`-трейлеров**; фича-ветки → PR в `main`.
- Фронт основного сайта — `index.html` + `app.jsx`, **без сборки**: правишь файл,
  обновляешь страницу; ошибки парсинга JSX смотреть в консоли DevTools. Исключение —
  модуль раздела «Аудит уязвимостей»: `loophole.jsx` предсобирается в `loophole.js`
  (`node scripts/build_loophole_js.mjs`, в коммит оба файла; тест сверяет sha256).
- **Названия разделов** (с 01.10.2026), в порядке меню: «Аудит отзывов», «Аудит уязвимостей»,
  «Новостные обзоры», «ИИ-помощник»; «Данные» свёрнуты; «Рынок · позиция» — режим «Новостных
  обзоров» (`OvSeg`). В тексте не склоняются — «в разделе «Аудит отзывов»». Адреса (`#overview`,
  `#market`, `#reviews`, `#ai`, `#loophole`) и ключи прежние; вход в приложение — `#overview`.
- **Интерфейс — по `DESIGN.md`** (токены, компоненты, тексты, раскладка, доступность,
  проверка). Читать перед любой правкой UI; `design-qa.md` — журнал прежнего макета.

## 8. Деплой

- Прод: один контейнер `auditlens-app` на ВМ в Cloud.ru (`ecs-oarb`,
  `--network host`, порт 8000, `--env-file ~/auditlens/.env`). TLS и аутентификация
  терминируются на внешнем nginx + SSO (OIDC) — приложение за периметром.
- **Флаг `--init` ОБЯЗАТЕЛЕН** (tini реапит зомби-процессы Chromium от Playwright).
- Dockerfile: editable install, Playwright в отдельном слое, non-root user `appuser`,
  entrypoint `serve` (default) / `migrate`. Healthcheck — `/healthz` (без БД), БД — `/readyz`.
- Итеративный hot-patch статики: `tar czf - app.jsx index.html | ssh … 'docker cp …'`
  (scp/rsync на сервере сломаны). **Hot-patch ≠ durable** — слетает при рестарте,
  для постоянства нужен ребилд образа (полная процедура — `docs/ONBOARDING.md` §6,
  `docs/DEPLOY_UVA.md`).
- Режим `serve` БД не трогает; миграции на проде — отдельно и руками.

## 9. Безопасность

- Секреты — только в `.env` (в `.gitignore`) и `~/auditlens/.env` на сервере;
  **никогда** не коммитить и не класть в образ. Шаблоны: `.env.example`, `.env.prod.example`.
- В прод-контуре дефолт — внутренняя модель `openai/gpt-oss-120b`; внешние модели
  (gemini/claude/gpt) включаются по согласованию с командой инфраструктуры сменой
  5 строк env (см. «рубильник комплаенса», `docs/ARCHITECTURE.md` §4.3).
- Модуль «Лазейки» маскирует ПД перед отправкой в LLM (`loophole/pii_mask.py`) —
  не обходить это.
- Источники с trust-классами: регуляторы 0.98, банки 0.95, агрегаторы 0.65, блоги исключаются.
- HTTP-клиенту (httpx) CA-бандл передаётся явно (`verify=CA_BUNDLE_PATH`,
  `config/ca_bundle_combined.pem` — certifi + Russian Trusted Root).

## 10. Грабли, о которые уже споткнулись

- OpenAI-совместимый эндпоинт ≠ OpenAI-совместимое поведение: Gemini валит
  tool-схемы nanobot-ai → у «Лазеек» отдельная модель `LOOPHOLE_NANOBOT_MODEL=openai/gpt-4.1`.
- `pgvector/pgvector:pg16` не имеет локали `ru_RU.UTF-8` — в compose стоит `C.UTF-8`,
  не менять.
- `/healthz` и `/readyz` должны регистрироваться строго до catch-all `/{full_path:path}`
  в `web/app.py` — иначе SPA-фоллбэк отдаст 200+HTML на health-пробу.
- `reasoning_effort` подмешивается monkey-patch'ем клиента (`_patch_client_reasoning_effort`
  в `ai/llm_utils.py`): глобально `low`, точечно `medium` через `deep_reasoning_extra()`.
- Директория `.worktrees/` содержит копии кода рабочих веток — не путать с основным `src/`.
- [2026-09-08] Проблема: прогресс subagent задерживался до ответа модели при
  объединении очереди событий и runner через `asyncio.wait` → Решение: использовать
  `FIRST_COMPLETED`; проверять событие анализа до разблокировки LLM в runtime-тесте.
- [2026-09-08] Проблема: Windows sandbox блокирует `.git/index.lock` и запуск
  venv Python → Решение: запрошенную Git-операцию и локальные тесты запускать через
  разрешённую эскалацию; пути тестов предварительно находить через `rg --files`.
- [2026-09-08] Проблема: Nanobot.run по умолчанию использует общую сохраняемую
  сессию `sdk:default` → Решение: дочерним исследователям задавать уникальный
  `session_key`, `ephemeral=True` и отдельный временный workspace.
- [2026-09-08] Проблема: Python преобразует `\n` внутри JavaScript-строки
  браузерного SSE-теста в недопустимый литерал → Решение: передавать JavaScript
  через raw-строку Python либо аргумент `page.evaluate`.
- [2026-09-08] Проблема: общий счётчик исследования оставался «0 из 0» при
  работающих subagents → Решение: вычислять его из обычных и дочерних подзадач;
  проверять согласованность центральной панели и карточек чата в браузере.
- [2026-09-08] Проблема: общий для поиска и LLM лимит subagent в 60 секунд
  прерывал рабочие запросы → Решение: настраиваемый лимит 180 секунд, ограниченный
  общим дедлайном; безопасные коды ошибок и длительность стадии в журнале.
- [2026-09-08] Проблема: Qwen3.6-35B-A3B расходовала 8192 токена на thinking,
  возвращая пустой ответ классификатора → Решение: у дочернего экземпляра этой
  модели передавать `chat_template_kwargs.enable_thinking=false`; проверять
  настоящий SDK и живой сервис, а не только подменённую классификацию.
- [2026-09-08] Проблема: основной агент тратил 30 минут на повторные поиски и
  ожидание модели, не формируя кандидатов → Решение: ограничивать весь вызов
  SDK вместе с повторами, автоматически анализировать прочитанные источники,
  учитывать прогресс извлечения и сохранять реестр материалов при остановке.
- [2026-09-08] Проблема: `on_retry_wait` SDK вызывается несколько раз за одно
  ожидание → Решение: ограничивать реальные попытки локальным `_CHAT_RETRY_DELAYS`,
  не считать heartbeat повторным запросом; финальный ответ не считать раундом поиска.
- [2026-09-08] Проблема: Cloud.ru отклоняет system-сообщение в середине истории;
  SDK готовит копию сообщений до `before_iteration` → Решение: обновлять один блок
  состояния в первом system-сообщении после итерации, проверять следующий запрос
  настоящего SDK. Тестовые workspace SDK изолировать через `tmp_path`.
- [2026-09-08] Проблема: сетевой сбой извлечения выглядел как пустой успешный результат
  → Решение: явный безопасный код ошибки, отдельный статус источника; регрессионные
  тесты сохраняют проверку отмены и запрет позднего изменения контекста.
- [2026-09-08] Проблема: таймеры прерывали основную модель по запросу пользователя
  → Решение: 0 отключает общий и модельный таймеры; локальный HTTP-клиент без timeout,
  штатный адаптер полного ответа SDK исключает stream idle timeout. Connect-timeout
  ~10 с применяется всегда; дефолт read 600 с (LOOPHOLE_MODEL_TIMEOUT_SECONDS, 0–3600).
  Отмена сохраняется.
- [2026-09-08] Проблема: сбой subagent терял необработанную выдачу
  → Решение: сохранять разметку порциями по два материала и передавать остаток новому
  изолированному исследователю, до двух замен; отмена не запускает замену.
- [2026-09-08] Проблема: длинные сообщения сжимались по высоте и выходили за границы
  → Решение: flex-shrink: 0 для элементов чата, min-width: 0 и перенос длинных строк;
  проверять scrollWidth/scrollHeight на ширинах 1440 и 390.
- [2026-09-08] Проблема: после обрыва сообщения инструментов оставались _live, а замены
  искажали счётчик задач → Решение: закрывать live-состояние в finally, считать цепочку
  замен одной подзадачей. Автоматическое извлечение также отправляет SSE-прогресс.
- [2026-09-08] Проблема: адаптер полного ответа SDK отправлял ошибку как дельту и
  отключал повтор → Решение: передавать дельту только при успешном finish_reason.
- [2026-09-08] Проблема: close_mcp SDK очищал новые фоновые задачи, созданные во время
  gather, вызывая list.remove ValueError → Решение: дождаться всех поколений задач
  и их callbacks до штатного закрытия; общий лимит очистки managed agent сохраняется.
- [2026-09-08] Проблема: при requested_count терялось последнее событие инструмента
  → Решение: после внутренней остановки доставлять накопленные события; проверять
  остановку на полном источнике с title и паузой потребителя SSE.
- [2026-09-08] Проблема: исследователи истекали в очереди, а поиск и четыре порции
  делили 180 секунд → Решение: очередь ограничена общим дедлайном, отдельный лимит
  начинается после получения слота и обновляется для каждой операции; UI показывает queued.
- [2026-09-08] Проблема: SDK обрывал дочерний stream по idle, модель возвращала category=none
  → Решение: полный HTTP-ответ под дедлайном порции; для поддерживаемой Qwen — строгая
  JSON-схема меток, локальная валидация сохраняется. Проверять реальный эндпоинт и очередь.
- [2026-09-08] Проблема: зависание TLS до отправки запроса расходовало 180 секунд анализа
  → Решение: отдельный connect timeout 10 секунд только для дочернего клиента, повтор SDK
  и передача остатка замене. Политика основной модели не меняется. Проверять стадию
  исключения: ConnectTimeout не является ошибкой разметки или долгим reasoning.
- [2026-09-08] Проблема: отключение core.autocrlf только для diff-check превращает CRLF
  рабочей копии в ложные trailing whitespace → Решение: запускать git diff --check
  с настройками репозитория, не менять нормализацию строк ради подавления предупреждений.
- [2026-12-14] Проблема: сборка Dockerfile падала на `playwright install` с
  `libatomic.so.1: cannot open shared object file` в `python:3.12-slim` (trixie)
  → Решение: пакет `libatomic1` добавлен в системные зависимости первого слоя.
- [2026-12-14] Проблема: на Windows (`core.autocrlf=true`) контейнер падал с
  `env: 'bash\r': No such file or directory` из-за CRLF в `docker/entrypoint.sh`
  → Решение: нормализация `sed -i 's/\r$//'` в `Dockerfile` после `COPY entrypoint.sh`.
