from __future__ import annotations
import json, os, re, asyncio, logging, time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, Query, BackgroundTasks, HTTPException, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import text
from sse_starlette.sse import EventSourceResponse
from .. import db
from .. import categories as cat_meta
from ..config import Settings
from ..ai.analyst import resolve_route, stream_analysis
from ..ai.clarify import generate_clarifications, build_enriched_question
from .demo_stream import is_demo_mode_active, find_demo_response, stream_demo_response
from ..notifier.alerts import alerts_background_loop
from ..rag import cache as rag_cache
from ..rag.indexer import ingest_document_from_url
from ..rag.url_discovery import bootstrap_bank_profile, TOP_BANK_SITES
from ..rag.crawler import crawl_one_bank, crawl_all_profiles
from .auth import CurrentUser, get_current_user
from . import telemetry, userdata, runctx

STATIC_DIR = Path(__file__).parent / "static"
settings = Settings.load()
db.init(settings)

log = logging.getLogger(__name__)

# LOG_LEVEL был в .env, но логирование нигде не настраивалось: все log.info
# приложения (старт автосбора, протухание, url-check, дайджест) уходили в
# никуда — автоматика была чёрным ящиком. Настраиваем один раз на старте.
logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    force=True,
)


_MCP_ON = bool(os.getenv("AGENT_MCP_KEY"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Фоновые циклы:
    #  • alerts_background_loop — раз в 30 мин quality_flag → email
    #  • digest_background_loop — выпуск «Обзора» в 07:00 МСК (+catch-up)
    #  • ingest_background_loop — автосбор тарифов в 05:00 МСК (+quality)
    #  • parser_scheduler_loop — cron-запуск парсеров + self-healing (PARSER_SCHEDULER_ENABLED)
    # (cookie-warming убран: требовал Playwright, на сервере циклически падал)
    from ..digest.scheduler import (bankiru_fts_background_loop, digest_background_loop,
                                    foryou_pregen_loop, ingest_background_loop,
                                    judge_background_loop, kb_crawl_background_loop,
                                    keyrate_background_loop,
                                    newsflow_background_loop, update_background_loop)
    from ..rag import ingest_queue
    from .mail_delivery import mail_background_loop
    from .events import events_background_loop
    from ..loophole.parsers.scheduler import (
        ENABLED as PARSER_SCHED_ENABLED,
        parser_scheduler_loop,
    )
    from ..loophole.scheduled_analytics_scheduler import (
        ENABLED as SCHEDULED_ANALYTICS_ENABLED,
        scheduled_analytics_loop,
    )
    from ..loophole import repository as loophole_repo
    tasks = [
        asyncio.create_task(alerts_background_loop()),
        asyncio.create_task(digest_background_loop()),
        asyncio.create_task(ingest_background_loop()),
        # сторож ключевой ставки: выпуск собирается раз в сутки, а ЦБ меняет
        # ставку в свой срок — без сторожа новое значение ждало бы утра
        asyncio.create_task(keyrate_background_loop()),
        # зеркало полнотекста по корпусу отзывов: словесная нога поиска живёт в
        # нашей БД, а корпус наполняет чужой крон — без догона зеркало отстаёт
        asyncio.create_task(bankiru_fts_background_loop()),
        # ночной судья новостного выпуска → метрика мусора в Пульсе (этап 6)
        asyncio.create_task(judge_background_loop()),
        asyncio.create_task(newsflow_background_loop()),
        asyncio.create_task(update_background_loop()),
        # предгенерация «Для вас» для активных: первый заход дня без 21с LLM
        asyncio.create_task(foryou_pregen_loop()),
        # письма-уведомления: сразу о личном и утренняя сводка (web/mail_delivery.py)
        asyncio.create_task(mail_background_loop()),
        # ночной обход ключевых страниц сайтов банков → архив базы знаний (ДАН-02)
        asyncio.create_task(kb_crawl_background_loop()),
        # анонсы отраслевых мероприятий: сайты организаторов и календарей, раз в сутки
        asyncio.create_task(events_background_loop()),
    ]
    # «Пульс» → «Итоги»: ночная разметка новых запросов по направлениям аудита
    if os.getenv("OUTCOMES_LABEL_ENABLED", "1") == "1":
        from .outcomes import label_loop as outcomes_label_loop
        tasks.append(asyncio.create_task(outcomes_label_loop()))
    # Планировщик парсеров «Лазеек»: по cron запускает сгенерированный код.
    # В самом модуле флаг PARSER_SCHEDULER_ENABLED по умолчанию ВКЛЮЧЁН —
    # на первую выкатку он гасится переменной окружения на проде, включаем
    # осознанно после проверки, что генерация и запуск ведут себя предсказуемо.
    if PARSER_SCHED_ENABLED:
        tasks.append(asyncio.create_task(parser_scheduler_loop()))
    if SCHEDULED_ANALYTICS_ENABLED:
        tasks.append(asyncio.create_task(scheduled_analytics_loop()))
    # «Аудит уязвимостей»: отметка «не о банках» для новых записей внешнего
    # сборщика. Пока ручная дозаливка не сделана (таблица пуста), не пишет.
    from ..loophole.relevance import TAGGER_ENABLED, topic_tagger_loop
    if TAGGER_ENABLED:
        tasks.append(asyncio.create_task(topic_tagger_loop()))
    # Воркеры индексации базы знаний. Раньше на каждую прочитанную агентом
    # страницу поднимался свой daemon-поток: при остановке контейнера их
    # убивало на полуслове, документ оставался без фрагментов — и навсегда,
    # потому что повторная загрузка отсекалась как дубль.
    ingest_queue.start()
    # MCP-сервер инструментов для агента Hermes (ai/mcp_server.py): его менеджер
    # сессий должен жить всё время работы приложения.
    from contextlib import AsyncExitStack
    mcp_stack = AsyncExitStack()
    if _MCP_ON:
        from ..ai import mcp_server
        await mcp_stack.enter_async_context(mcp_server.server().session_manager.run())
    try:
        # Reaper: зависшие 'running' запуски после рестарта → 'error'.
        # Best-effort: недоступная БД/неприменённые миграции не должны
        # ронять старт приложения.
        try:
            await asyncio.to_thread(loophole_repo.reap_stale_runs)
        except Exception:
            log.warning("[lifespan] reap_stale_runs failed", exc_info=True)
        # Прогоны ИИ-помощника, которые оборвал прошлый перезапуск: итог в
        # журнал и уведомление тому, кто ждал отчёт. В фоне: старт не ждёт базу.
        asyncio.create_task(_ai_reconcile_later())
        # «Аудит сети ВСП»: расчёт (десятки мегабайт) и счётчики грузим заранее, в фоне, — первый посетитель
        # после запуска не ждёт. Ошибки внутри не роняют старт: вкладка загрузит всё сама по первому запросу.
        try:
            import threading
            from . import vsp_api
            threading.Thread(target=vsp_api.warm, name="vsp-warm", daemon=True).start()
        except Exception:
            log.warning("[lifespan] vsp warm failed", exc_info=True)
        yield
    finally:
        # Идущие прогоны ИИ-помощника перезапуск обрывает: пусть сохранят, что
        # успели, с причиной «обновление сервиса» — человеку скажем честно.
        try:
            from . import ai_runs
            cut = await ai_runs.shutdown()
            if cut:
                log.warning("[lifespan] остановка сервиса оборвала прогонов помощника: %d", cut)
        except Exception:
            log.warning("[lifespan] ai_runs shutdown failed", exc_info=True)
        await mcp_stack.aclose()
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        # Даём очереди доработать. Без этого воркеры (не daemon) не дадут
        # контейнеру остановиться, а с нулевым ожиданием мы вернулись бы
        # к обрыву индексации на полуслове.
        ingest_queue.drain(timeout=float(os.getenv("INGEST_DRAIN_S", "10")))


app = FastAPI(title="Bank Audit Platform", docs_url=None, lifespan=lifespan)
# CORS: за реверс-прокси Облака УВА фронт и API на одном origin поддомена → CORS
# обычно не нужен. Дефолт "*" сохраняет прежнее поведение (локалка); в проде задать
# CORS_ALLOW_ORIGINS=https://<app>.uva-advanced.ru (через запятую), или "" чтобы выключить.
_cors_env = os.getenv("CORS_ALLOW_ORIGINS", "*").strip()
if _cors_env:
    _cors_origins = [o.strip() for o in _cors_env.split(",") if o.strip()]
    app.add_middleware(CORSMiddleware, allow_origins=_cors_origins,
                       allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def _telemetry_mw(request: Request, call_next):
    """Телеметрия API: латентность/статус каждого /api-запроса + исключения.
    Запись — fire-and-forget в отдельном треде, основной запрос не тормозим."""
    path = request.url.path
    # /api/journal — приёмник самой телеметрии: без исключения каждый батч
    # событий писался как api_request и раздувал тепловую карту и латентность
    if not path.startswith("/api/") or path in ("/api/track", "/api/journal"):
        return await call_next(request)
    import time as _t
    t0 = _t.perf_counter()
    username = request.headers.get("X-Authentik-Username") or None
    try:
        resp = await call_next(request)
    except Exception as e:
        dur = int((_t.perf_counter() - t0) * 1000)
        asyncio.get_running_loop().create_task(asyncio.to_thread(
            telemetry.log_event, username, "api_error", telemetry.norm_path(path),
            dur, 500, {"error": f"{type(e).__name__}: {str(e)[:200]}",
                       "method": request.method}))
        raise
    dur = int((_t.perf_counter() - t0) * 1000)
    kind = "api_error" if resp.status_code >= 500 else "api_request"
    asyncio.get_running_loop().create_task(asyncio.to_thread(
        telemetry.log_event, username, kind, telemetry.norm_path(path),
        dur, resp.status_code, None))
    return resp


# ── helpers ──────────────────────────────────────────────────────────────────

def q(sql: str, params: dict = {}):
    with db.session() as s:
        return [dict(r) for r in s.execute(text(sql), params).mappings().all()]

def scalar(sql: str, params: dict = {}):
    with db.session() as s:
        return s.execute(text(sql), params).scalar_one_or_none()


# ── auth / identity / user-data ───────────────────────────────────────────────

class MeUpdate(BaseModel):
    timezone: Optional[str] = None
    prefs: Optional[dict] = None

class InterestsUpdate(BaseModel):
    pinned: Optional[list] = None
    muted: Optional[list] = None
    custom: Optional[list] = None

class RenameReq(BaseModel):
    title: str

class PinReq(BaseModel):
    pinned: bool

class ShareReq(BaseModel):
    shared_with: Optional[str] = None    # None → всем пользователям инструмента

class PersonalFeedback(BaseModel):
    topics: list[str] = []               # слаги тем для «× не интересно» → заглушить
    action: str = "mute"


@app.get("/api/whoami")
def whoami(user: CurrentUser = Depends(get_current_user)):
    """Текущий пользователь из заголовков Authentik (за nginx forward-auth)."""
    return {"username": user.username, "name": user.name,
            "authenticated": user.authenticated, "email": user.email}


def _can_vsp(username: str | None, name: str | None = None) -> bool:
    try:
        from .vsp_api import can_vsp
        return can_vsp(username, name)
    except Exception:  # noqa: BLE001 — модуль ВСП не должен ронять профиль
        return False


@app.get("/api/me")
def get_me(tz: Optional[str] = None, user: CurrentUser = Depends(get_current_user)):
    """Профиль пользователя (+ upsert app_user, обновление last_seen/TZ)."""
    # без заголовка с именем user.name — это логин; им нельзя затирать сохранённое имя
    real_name = user.name if user.name != user.username else None
    row = userdata.touch_user(user.username, real_name, timezone=tz, email=user.email) or {}
    try:
        from . import mail_delivery
        mail_addr = mail_delivery.address(user.username)
    except Exception:  # noqa: BLE001 — до миграции 088 / без БД
        mail_addr = None
    return {
        "username": user.username,
        "has_email": bool(mail_addr),
        "name": row.get("display_name") or user.name,
        "timezone": row.get("timezone") or "Europe/Moscow",
        "prefs": row.get("prefs") or {},
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "interests": userdata.top_interests(user.username),
        "recommendations": userdata.recommend_topics(user.username),
        "profile_note": row.get("profile_note"),
        "profile_note_at": row.get("profile_note_at"),
        "personalization": userdata.personalization_score(user.username),
        "is_admin": telemetry.is_admin(user.username),
        "can_vsp": _can_vsp(user.username, user.name),
        "can_pulse": telemetry.can_pulse(user.username),
        "can_ingest": _can_run_ingest(user),
        "authenticated": user.authenticated,
    }


@app.put("/api/me")
def put_me(body: MeUpdate, user: CurrentUser = Depends(get_current_user)):
    userdata.touch_user(user.username, user.name if user.name != user.username else None)
    if body.timezone:
        userdata.set_timezone(user.username, body.timezone)
    if body.prefs is not None:
        if "active_case" in body.prefs:         # активное дело: «В дело» — одним нажатием
            v = body.prefs["active_case"]
            body.prefs["active_case"] = v if isinstance(v, int) and v > 0 else None
        body.prefs.pop("mail_promo_at", None)  # дату ставит только сервер
        if "mail_promo" in body.prefs:          # приглашение подключить почту закрыто
            from zoneinfo import ZoneInfo
            # seen — после первого показа (через неделю покажем ещё раз), again — после повтора
            body.prefs["mail_promo"] = "again" if body.prefs["mail_promo"] == "again" else "seen"
            body.prefs["mail_promo_at"] = datetime.now(ZoneInfo("Europe/Moscow")).date().isoformat()
        if "mail" in body.prefs:                # письма: сразу о личном / утренняя сводка
            m = body.prefs["mail"] if isinstance(body.prefs["mail"], dict) else {}
            body.prefs["mail"] = {k: bool(m[k]) for k in ("instant", "digest", "brief") if k in m}
        if "notify_off" in body.prefs:          # выключенные группы колокольчика
            from . import notices
            off = body.prefs["notify_off"] if isinstance(body.prefs["notify_off"], list) else []
            body.prefs["notify_off"] = [g for g in notices.GROUPS if g in off]
        userdata.update_prefs(user.username, body.prefs)
        if "self_description" in body.prefs:   # профиль изменился → «Для вас» устарел
            try:
                userdata.clear_personal_digest(user.username)
            except Exception:
                pass
    return {"ok": True}


# ── своя почта для писем: указать, подтвердить кодом, отключить ──────────────
# Пока система входа не передаёт почту, адрес вводят в колокольчике. Логика,
# лимиты и рассылка — web/mail_delivery.py.

class MailAddrIn(BaseModel):
    email: str


class MailCodeIn(BaseModel):
    code: str


def _mail_user(fn, *args):
    from . import mail_delivery
    try:
        return fn(*args)
    except mail_delivery.MailUserError as e:
        raise HTTPException(e.status, str(e))


# ── С прошлого визита (волна 5 аудита 03.10: удержание активных) ─────────────
# Каждый визит должен заканчиваться находкой, а не «всё то же». Общий слой —
# из выпуска (работает у всех, без подписок), личный — подписки на сигналы и
# колокольчик. «Прошлый визит» — последний просмотр страницы раньше чем за
# 2 ч: текущий заход не считается.
_SINCE_GAP_H = 2


def since_last_visit(username: str) -> dict:
    prev = scalar("""SELECT max(created_at) FROM usage_event
                      WHERE username = :u AND kind = 'page_view'
                        AND created_at < now() - make_interval(hours => :h)""",
                  {"u": username, "h": _SINCE_GAP_H})
    if not prev:
        return {"first_visit": True}
    p = {"u": username, "prev": prev}
    out: dict = {"prev": prev.isoformat(), "first_visit": False,
                 "gap_days": int(scalar("SELECT EXTRACT(day FROM now() - CAST(:prev AS timestamptz))",
                                        p) or 0)}
    # 1. выпуски, вышедшие после прошлого визита: заголовок свежего — повод открыть
    try:
        iss = q("""SELECT digest_date, payload->>'headline' AS headline
                     FROM daily_digest WHERE section = 'headline' AND generated_at > :prev
                    ORDER BY digest_date DESC LIMIT 7""", p)
        out["issues"] = {"n": len(iss), "latest": iss[0]["headline"] if iss else None,
                         "date": iss[0]["digest_date"].isoformat() if iss else None}
    except Exception:  # noqa: BLE001
        out["issues"] = {"n": 0}
    # 2. важные новости потока (оценка повода для аудитора ≥ 6)
    try:
        nw = q("""SELECT coalesce(s2->>'headline', title) AS title, url, value
                    FROM news_item
                   WHERE first_seen > :prev AND value >= 6
                     AND (event_id IS NULL OR s2 IS NOT NULL)
                   ORDER BY value DESC, ts DESC NULLS LAST LIMIT 3""", p)
        n_news = scalar("""SELECT count(*) FROM news_item
                            WHERE first_seen > :prev AND value >= 6
                              AND (event_id IS NULL OR s2 IS NOT NULL)""", p)
        out["news"] = {"n": int(n_news or 0), "top": nw}
    except Exception:  # noqa: BLE001
        out["news"] = {"n": 0, "top": []}
    # 3. новые всплески жалоб на Сбер — инструментом пользуются аудиторы Сбера:
    # их зона — продукты и риски Сбера; чужой банк — только если на него
    # подписались (для сравнения). Свои подписки — первыми.
    try:
        from ..rag import review_codebook as cb
        subs = {(r["bank"], r["product"] or "") for r in q(
            "SELECT bank, coalesce(product, '') AS product FROM review_subscription WHERE username = :u", p)}
        sig = q("""SELECT bank, product, issue, level, (stats->>'ratio')::numeric AS ratio
                     FROM signal_journal WHERE first_seen > :prev
                    ORDER BY (level = 'high') DESC, first_seen DESC LIMIT 100""", p)
        for r in sig:
            r["label"] = (cb.ISSUES.get(r["issue"]) or (r["issue"],))[0]
            r["mine"] = (r["bank"], r["product"] or "") in subs or (r["bank"], "") in subs
        sig = [r for r in sig if r["mine"] or r["bank"] == "Сбербанк"]
        sig.sort(key=lambda r: (not r["mine"], r["level"] != "high"))
        out["signals"] = {"n": len(sig), "mine": sum(1 for r in sig if r["mine"]), "top": sig[:3],
                          "has_subs": bool(subs)}
    except Exception:  # noqa: BLE001
        out["signals"] = {"n": 0, "mine": 0, "top": [], "has_subs": False}
    # 4. тарифы: значимые изменения Сбера и рынка (без откатов и смены выдачи)
    try:
        rows = q(f"""SELECT b.is_sber, count(*) AS n FROM change_history ch
                       JOIN product_offer o USING (offer_id) JOIN bank b USING (bank_id)
                       {_CTX_JOIN_SQL}
                      WHERE ch.changed_at > :prev AND {_SAME_CTX_SQL} AND {_SIGNIFICANT_CHANGE_SQL}
                        AND ch.change_id NOT IN ({_REVERT_IDS_SQL})
                      GROUP BY 1""", {**p, "rev_days": max(1, min(out["gap_days"] + 1, 90))})
        out["tariffs"] = {"sber": sum(int(r["n"]) for r in rows if r["is_sber"]),
                          "market": sum(int(r["n"]) for r in rows)}
    except Exception:  # noqa: BLE001
        out["tariffs"] = {"sber": 0, "market": 0}
    # 5. дела, отчёты, обращения — непрочитанное в колокольчике
    try:
        from . import notices
        out["bell"] = int(notices.unread(username).get("unread") or 0)
    except Exception:  # noqa: BLE001
        out["bell"] = 0
    return out


@app.get("/api/me/since")
def me_since(user: CurrentUser = Depends(get_current_user)):
    return since_last_visit(user.username)


@app.get("/api/me/email")
def get_my_email(user: CurrentUser = Depends(get_current_user)):
    from . import mail_delivery
    return mail_delivery.state(user.username)


@app.post("/api/me/email")
def set_my_email(req: MailAddrIn, user: CurrentUser = Depends(get_current_user)):
    """Указали адрес — уходит письмо с кодом."""
    from . import mail_delivery
    return _mail_user(mail_delivery.start, user.username, req.email, _mail_name(user))


@app.post("/api/me/email/confirm")
def confirm_my_email(req: MailCodeIn, user: CurrentUser = Depends(get_current_user)):
    from . import mail_delivery
    return _mail_user(mail_delivery.confirm, user.username, req.code, _mail_name(user))


@app.delete("/api/me/email")
def drop_my_email(pending: bool = False, user: CurrentUser = Depends(get_current_user)):
    """pending=1 — забыть неподтверждённый адрес; иначе — отключить почту совсем."""
    from . import mail_delivery
    if pending:
        mail_delivery.cancel(user.username)
        return mail_delivery.state(user.username)
    return mail_delivery.remove(user.username)


@app.put("/api/me/interests")
def put_interests(body: InterestsUpdate, user: CurrentUser = Depends(get_current_user)):
    userdata.set_interest_overrides(user.username, pinned=body.pinned,
                                    muted=body.muted, custom=body.custom)
    try:
        userdata.clear_personal_digest(user.username)   # темы изменились → пересобрать
    except Exception:
        pass
    return {"ok": True, "interests": userdata.top_interests(user.username)}


@app.post("/api/me/profile/refresh")
async def refresh_profile_note(user: CurrentUser = Depends(get_current_user)):
    """Пересобрать LLM-нарратив профиля интересов по недавним запросам."""
    from .profile_ai import generate_profile_note
    note = await generate_profile_note(user.username)
    return {"note": note}


# ── персональный дайджест «Обзора» (Фаза 3) ───────────────────────────────────

@app.get("/api/overview/personal")
async def overview_personal(user: CurrentUser = Depends(get_current_user)):
    """Личный слой «Обзора»: lead + «Для вас» + тишина. None → персонализация выключена."""
    from ..digest import personal
    try:
        userdata.touch_user(user.username, user.name)
    except Exception:
        pass
    p = await personal.build_personal(user.username)
    return {"personal": p}


@app.post("/api/overview/personal/refresh")
async def overview_personal_refresh(user: CurrentUser = Depends(get_current_user)):
    from ..digest import personal
    p = await personal.build_personal(user.username, force=True)
    return {"personal": p}


class FeedbackIn(BaseModel):
    kind: str                       # news | for_you | check | ai_answer
    item_key: str
    verdict: int                    # +1 / -1
    topics: list[str] = []
    payload: dict = {}


class OnboardingIn(BaseModel):
    products: list[str] = []
    risks: list[str] = []


# ключ риска → фраза в custom-темы: её же парсят dimension_weights (регекспы
# измерений) и вектор профиля — onboarding не заводит новых хранилищ вовсе
_RISK_PHRASES = {
    "fraud": "противодействие мошенничеству и фрод",
    "ops": "операционные сбои и доступность сервисов",
    "compliance": "комплаенс и требования регулятора",
    "market": "тарифы и позиции конкурентов",
    "conduct": "качество продаж и жалобы клиентов",
}
# чип онбординга → продукт в разметке жалоб (review_codebook.PRODUCTS)
_OB_REVIEW_PRODUCT = {"deposit": "Вклад", "ipoteka": "Ипотека", "credit_card": "Кредитная карта",
                      "debit_card": "Дебетовая карта", "consumer_loan": "Потребительский кредит",
                      "auto": "Автокредит", "savings": "Накопительный счёт",
                      "transfers": "Переводы и платежи", "acquiring": "Бизнес: эквайринг",
                      "rko": "Бизнес: счёт и РКО"}
_OB_PRODUCTS = {"deposit", "ipoteka", "credit_card", "debit_card", "consumer_loan",
                "auto", "rko", "savings", "acquiring", "premium", "transfers",
                # темы направлений аудита (directions.py)
                "metals", "field", "youth", "selfemp", "atm", "invest", "svo", "payroll"}
_OB_REVIEW_PRODUCT.update({"metals": "Драгметаллы и ОМС", "invest": "Инвестиции",
                           "field": "Выездной сервис — курьеры и выезд",
                           "atm": "УС — банкоматы и терминалы", "payroll": "Зарплатные проекты"})


@app.post("/api/me/onboarding")
async def me_onboarding(body: OnboardingIn,
                        user: CurrentUser = Depends(get_current_user)):
    """Холодный старт «Для вас» (этап D): два вопроса чипами вместо пустой
    страницы. Продукты — в закреплённые, риски — фразами в custom; сразу
    собираем разворот и возвращаем его (один раз подождать ~15 с честнее,
    чем каждый день смотреть на дефолтный набор)."""
    # строка app_user обязана существовать: set_interest_overrides делает UPDATE
    # и на новом пользователе молча писал в никуда (пойман тестом 05.08)
    userdata.touch_user(user.username, user.name)
    prods = [p for p in body.products if p in _OB_PRODUCTS][:8]
    phrases = [_RISK_PHRASES[r] for r in body.risks if r in _RISK_PHRASES]
    cur = userdata.top_interests(user.username)
    userdata.set_interest_overrides(
        user.username,
        pinned=list(dict.fromkeys((cur.get("pinned") or []) + prods)),
        custom=list(dict.fromkeys((cur.get("custom") or []) + phrases)))
    userdata.update_prefs(user.username, {"onboarded": True})
    # выбранные продукты — сразу подписки «Следить» по Сберу: новый всплеск жалоб
    # по ним придёт в колокольчик и в «С прошлого визита» (волна 5)
    try:
        from ..rag import reviews_work
        for k in prods:
            if _OB_REVIEW_PRODUCT.get(k):
                reviews_work.subs_add(user.username, "Сбербанк", _OB_REVIEW_PRODUCT[k])
    except Exception:  # noqa: BLE001 — подписка не мешает собрать страницу
        log.warning("onboarding: подписки не созданы", exc_info=True)
    from ..digest import personal
    p = await personal.build_foryou(user.username, force=True)
    return {"ok": True, "foryou": p}


@app.post("/api/feedback")
def post_feedback(body: FeedbackIn, user: CurrentUser = Depends(get_current_user)):
    """Единая точка оценок 👍/👎. Контентные (news/for_you/check) учат ЕГО
    рекомендации; ai_answer — контур качества (разбор командой);
    check_taken — «взял в работу» (влияет на генерацию зацепок, не на ранк)."""
    if body.kind not in ("news", "for_you", "check", "ai_answer", "check_taken", "digest_card") \
            or body.verdict not in (1, -1) or not body.item_key:
        raise HTTPException(400, "bad feedback")
    res = userdata.save_feedback(user.username, body.kind, body.item_key[:500],
                                 body.verdict, topics=body.topics[:10],
                                 payload=body.payload)
    # 👎 и «неверный факт» в ответе ИИ — сразу команде: раньше отметка ложилась
    # в базу и никуда не шла (claim_feedback не читал ни один модуль)
    if body.kind == "ai_answer" and res.get("verdict") == -1:
        from . import inbox
        pl = body.payload or {}
        inbox.notify_team("team_ai_minus", actor=user.username, link="#pulse?tab=ai",
                          ref={"question": str(pl.get("question") or "")[:200],
                               "claim": bool(pl.get("claim_feedback")),
                               "snippet": str(pl.get("quote") or pl.get("comment") or "")[:160],
                               "report_id": pl.get("report_id")})
    # 👍 на ответ ИИ дополнительно усиливает темы вопроса в профиле интересов
    if body.kind == "ai_answer" and res.get("verdict") == 1:
        q = str((body.payload or {}).get("question") or "")
        if q:
            try:
                userdata.update_interests_from_query(user.username, q)
            except Exception:
                pass
    return {"ok": True, **res}


@app.get("/api/feedback")
def get_feedback(kind: str, user: CurrentUser = Depends(get_current_user)):
    """Карта оценок пользователя по kind — для рендера уже проставленных."""
    if kind not in ("news", "for_you", "check", "ai_answer", "check_taken", "digest_card"):
        raise HTTPException(400, "bad kind")
    return {"items": userdata.feedback_map(user.username, kind)}


@app.get("/api/quality/ai-feedback")
def quality_ai_feedback(user: CurrentUser = Depends(get_current_user)):
    """Пульс оценок ИИ-ответов. Осталось от убранной вкладки «Качество»;
    фронт это не зовёт, но маршрут держим для ручной диагностики.

    Отдаёт жалобы КОЛЛЕГ с текстами вопросов — значит только владельцу.
    Раньше проверки не было: хватало быть авторизованным."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    return userdata.ai_feedback_stats()


# ── плашка «В облаках турбулентность» (web/banner.py) ─────────────────────────

@app.get("/api/banner")
def banner_get(user: CurrentUser = Depends(get_current_user)):
    """Плашка для всех: о перебоях у облачных провайдеров. Фронт спрашивает при
    входе и раз в 10 минут — выключение в «Пульсе» доходит без перезагрузки."""
    from . import banner
    st = banner.state()
    return {"banner": st if st["active"] else None}


class BannerIn(BaseModel):
    active: bool
    days: Optional[int] = None          # None — пока не выключат
    title: Optional[str] = None
    body: Optional[str] = None


@app.get("/api/admin/banner")
def admin_banner_get(user: CurrentUser = Depends(get_current_user)):
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    from . import banner
    return banner.state()


@app.post("/api/admin/banner")
def admin_banner_set(req: BannerIn, user: CurrentUser = Depends(get_current_user)):
    """Включить или выключить плашку — только владелец."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    from . import banner
    return banner.set_state(active=req.active, days=req.days, by=user.username,
                            title=req.title, body=req.body)


# ── телеметрия и дашборд «Пульс» (только владелец, env ADMIN_USERS) ───────────

class TrackIn(BaseModel):
    events: list[dict] = []


# «journal» вместо «track», «pulse» вместо «metrics»: слова track/metrics/telemetry
# режутся адблокерами (EasyPrivacy) → события молча пропадали у части пользователей.
# Старые пути оставлены алиасами для уже загруженных вкладок.
@app.post("/api/journal")
@app.post("/api/track")
def track_events(body: TrackIn, user: CurrentUser = Depends(get_current_user)):
    """Батч клиентских событий (page_view/page_leave/client_error). Best-effort."""
    n = telemetry.track_batch(user.username, body.events)
    return {"ok": True, "accepted": n}


@app.get("/api/admin/pulse")
@app.get("/api/admin/metrics")
def admin_metrics(days: int = 14, me: Optional[bool] = None,
                  user: CurrentUser = Depends(get_current_user)):
    """Метрики «Пульса»: аудитория + продукт + техника одним ответом.
    me — считать ли смотрящего; по умолчанию владелец себя не считает (он
    проверяет инструмент), коллеги с доступом к «Пульсу» — считают."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    wm = me if me is not None else telemetry.with_me_default(user.username)
    res = telemetry.metrics(days, telemetry.excluded(user.username, with_me=wm))
    hidden = telemetry.hidden_users()
    owner = telemetry.is_admin(user.username)
    res.update({"with_me": wm, "hidden_n": sum(1 for u in hidden if u != user.username),
                "is_owner": owner})
    if not owner:                       # адреса почты видит только владелец, остальные — кто и какая
        for r in (res.get("mail") or {}).get("people") or []:
            r.pop("email", None)
    return res


@app.get("/api/admin/pulse/slices")
def admin_pulse_slices(user: CurrentUser = Depends(get_current_user)):
    """Срезы «Аудита отзывов»: версия, готовность разметки, траты, отметки, эталон."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from ..rag import review_slices as rs
    out = rs.status()
    try:
        from ..rag import review_slices_canary
        out["canary"] = review_slices_canary.history(4)
    except Exception:  # noqa: BLE001 — до миграции 107 карточка без канарейки
        out["canary"] = []
    return out


@app.get("/api/admin/pulse/reach")
def admin_pulse_reach(me: Optional[bool] = None, user: CurrentUser = Depends(get_current_user)):
    """Охват подразделений по загруженному штату: какая доля пользуется инструментом."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from . import org_reach
    wm = me if me is not None else telemetry.with_me_default(user.username)
    # кто не нашёлся в штате — поимённо только владельцу: он грузит выгрузку и по списку видит,
    # кого в ней не хватает
    return org_reach.report(user.username, wm, people=telemetry.is_admin(user.username))


class RosterIn(BaseModel):
    name: str = ""
    data: str                       # xlsx в base64


@app.post("/api/admin/pulse/reach")
def admin_pulse_reach_load(body: RosterIn, user: CurrentUser = Depends(get_current_user)):
    """Загрузка штата (кадровой выгрузки xlsx) — только владелец. ФИО не сохраняются."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "owner only")
    import base64
    import binascii
    from . import org_reach
    try:
        raw = base64.b64decode(body.data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "файл не прочитался")
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(400, "файл больше 10 МБ")
    try:
        return org_reach.load_roster(raw)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:  # noqa: BLE001 — битый xlsx и прочее
        raise HTTPException(400, "не получилось разобрать выгрузку — нужен файл .xlsx")


@app.get("/api/admin/pulse/vsp")
def admin_pulse_vsp(days: int = Query(30, ge=1, le=365), me: Optional[bool] = None,
                    user: CurrentUser = Depends(get_current_user)):
    """«Сеть ВСП» в «Пульсе»: кто пользуется разделом «Аудит сети ВСП» и кому он открыт.
    Только владелец: раздел в закрытом доступе, и кому его открывать — решает он."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "owner only")
    from . import vsp_pulse
    return vsp_pulse.report(user.username, days, me)


@app.get("/api/admin/pulse/costs")
def admin_pulse_costs(user: CurrentUser = Depends(get_current_user)):
    """Траты на модели: отдел против лимита, AuditLens, по дням, месяцам и моделям."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from . import cloud_costs
    return cloud_costs.summary()


@app.get("/api/admin/pulse/outcomes")
def admin_pulse_outcomes(days: int = 0, me: Optional[bool] = None,
                         user: CurrentUser = Depends(get_current_user)):
    """«Итоги»: запросы по направлениям аудита, их пригодность, путь от вопроса
    к аудит-делу, обращения и заявки на источники. days=0 — за всё время."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from . import outcomes
    wm = me if me is not None else telemetry.with_me_default(user.username)
    return outcomes.report(user.username, wm, days)


@app.get("/api/admin/pulse/outcomes.xlsx")
def admin_pulse_outcomes_xlsx(days: int = 0, me: Optional[bool] = None,
                              user: CurrentUser = Depends(get_current_user)):
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from urllib.parse import quote as _q
    from . import outcomes
    wm = me if me is not None else telemetry.with_me_default(user.username)
    rep = outcomes.report(user.username, wm, days)
    name = f"AuditLens_итоги_{'всё_время' if not rep['period']['days'] else str(rep['period']['days']) + '_дн'}.xlsx"
    return Response(content=outcomes.to_xlsx(rep),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_q(name)}"})


_OUTCOMES_TASK: Optional[asyncio.Task] = None


@app.post("/api/admin/pulse/outcomes/label")
async def admin_pulse_outcomes_label(user: CurrentUser = Depends(get_current_user)):
    """Разметить новые запросы сейчас, не дожидаясь ночи — только владелец."""
    global _OUTCOMES_TASK
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "owner only")
    from . import outcomes
    if _OUTCOMES_TASK and not _OUTCOMES_TASK.done():
        return {"started": False, "running": True}
    _OUTCOMES_TASK = asyncio.create_task(outcomes.label_new("manual"))
    return {"started": True, "pending": await asyncio.to_thread(outcomes.pending_count)}


_EVAL_TASK: Optional[asyncio.Task] = None


@app.get("/api/admin/agent-eval")
def admin_agent_eval(limit: int = 12, engine: str = "hermes",
                     user: CurrentUser = Depends(get_current_user)):
    """Регрессионный набор ИИ-аналитика: прогоны и кейсы последнего — карточка «Пульса».
    engine: hermes — быстрый режим, deep — отчёт."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from ..ai import agent_eval
    res = agent_eval.history(max(1, min(limit, 50)), "deep" if engine == "deep" else "hermes")
    res["running"] = bool(_EVAL_TASK and not _EVAL_TASK.done())
    return res


@app.get("/api/admin/pulse/report-steps")
def admin_report_steps(days: int = 30, user: CurrentUser = Depends(get_current_user)):
    """«Пульс» → «Качество ИИ»: какие задачи ставят отчёту, сколько занимает каждый
    шаг и сколько отчётов оборвано. Аудит 11.11: учёта по шагам не было, и никто
    не видел, что план занимает минуту из пяти."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from ..ai import report_stats
    return report_stats.steps(max(1, min(int(days or 30), 180)))


class AgentEvalReq(BaseModel):
    model: Optional[str] = None
    judge: bool = True
    engine: str = "quick"


@app.post("/api/admin/agent-eval")
async def admin_agent_eval_run(req: AgentEvalReq, user: CurrentUser = Depends(get_current_user)):
    """Запустить прогон в фоне (один за раз): быстрый режим — 15 вопросов за 3–8 минут,
    отчёт — 5 вопросов за 15–25 минут."""
    global _EVAL_TASK
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    if _EVAL_TASK and not _EVAL_TASK.done():
        raise HTTPException(409, "прогон уже идёт")
    from ..ai.agent_eval import run_eval
    _EVAL_TASK = asyncio.create_task(run_eval(model=req.model or None, use_judge=req.judge,
                                              trigger="admin",
                                              engine="deep" if req.engine == "deep" else "quick"))
    return {"started": True}


@app.get("/api/admin/users")
def admin_users(days: int = 30, me: Optional[bool] = None,
                user: CurrentUser = Depends(get_current_user)):
    """Все пользователи со сводкой по каждому — вкладка «Люди»."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    return telemetry.users_directory(days, telemetry.excluded(user.username, with_me=me))


class HiddenReq(BaseModel):
    hidden: bool


@app.post("/api/admin/users/{username}/hidden")
def admin_user_hidden(username: str, req: HiddenReq,
                      user: CurrentUser = Depends(get_current_user)):
    """Служебная учётка (разработка, админ входа) — не считать в «Пульсе»."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    if not telemetry.set_hidden(username, req.hidden):
        raise HTTPException(404, "user not found")
    try:
        userdata.log_event(user.username, "admin_user_hidden",
                           {"username": username, "hidden": req.hidden})
    except Exception:
        pass
    return {"ok": True, "hidden": req.hidden}


@app.get("/api/admin/users/{username}")
def admin_user_card(username: str, days: int = 30,
                    user: CurrentUser = Depends(get_current_user)):
    """Полный разрез одного человека: страницы, вопросы, отчёты, оценки, след."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    card = telemetry.user_card(username, days)
    if not card:
        raise HTTPException(404, "user not found")
    return card


@app.get("/api/admin/reports")
def admin_reports(days: int = 30, limit: int = 200, q: Optional[str] = None,
                  username: Optional[str] = None, only_bad: bool = False,
                  mode: Optional[str] = None, me: Optional[bool] = None,
                  with_files: bool = False,
                  user: CurrentUser = Depends(get_current_user)):
    """Отчёты и сохранённые быстрые ответы ВСЕХ пользователей: недовольные — первыми.
    with_files — только с файлами помощника (презентации, выгрузки)."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    return telemetry.reports_all(days=days, limit=limit, q=q,
                                 username=username, only_bad=only_bad, mode=mode,
                                 exclude=telemetry.excluded(user.username, with_me=me),
                                 with_files=with_files)


@app.get("/api/admin/session/{sid}")
def admin_session(sid: int, user: CurrentUser = Depends(get_current_user)):
    """Чужая переписка целиком — чтобы разобрать жалобу на быстрый ответ."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    data = telemetry.session_view(sid)
    if not data:
        raise HTTPException(404, "session not found")
    try:
        userdata.log_event(user.username, "admin_session_open",
                           {"session_id": sid,
                            "owner": (data.get("session") or {}).get("username")})
    except Exception:
        pass
    return data


@app.get("/api/admin/complaints")
def admin_complaints(days: int = 30, limit: int = 60, me: Optional[bool] = None,
                     user: CurrentUser = Depends(get_current_user)):
    """Все дизлайки с ФИО и ссылкой на предмет жалобы."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    res = telemetry.complaints(days, limit, telemetry.excluded(user.username, with_me=me))
    return {"days": days, **res}


# ── «Обратная связь»: обращения к команде (строка внизу меню) ────────────────
# Адреса /api/inbox, а не feedback/support: такие слова режут блокировщики.

class TicketIn(BaseModel):
    kind: str = "other"
    section: Optional[str] = None
    section_label: Optional[str] = None
    body: str = ""
    context: dict = {}
    files: list[dict] = []


class TicketFileIn(BaseModel):
    data: str
    w: Optional[int] = None
    h: Optional[int] = None


class TicketMsgIn(BaseModel):
    body: str = ""


class TicketConfirmIn(BaseModel):
    ok: bool
    comment: Optional[str] = None


class TicketAdminIn(BaseModel):
    status: Optional[str] = None
    reply: Optional[str] = None


def _ticket_call(fn, *a, **kw):
    from . import inbox
    try:
        return fn(*a, **kw)
    except inbox.TicketError as e:
        raise HTTPException(400, str(e))


@app.post("/api/inbox")
def inbox_create(req: TicketIn, user: CurrentUser = Depends(get_current_user)):
    """Новое обращение: тип, раздел, текст, контекст страницы, снимки экрана."""
    from . import inbox
    userdata.touch_user(user.username, user.name)
    return _ticket_call(inbox.create, user.username, req.kind, req.section,
                        req.section_label, req.body, req.context, req.files)


@app.post("/api/inbox/{tid}/file")
def inbox_add_file(tid: int, req: TicketFileIn, user: CurrentUser = Depends(get_current_user)):
    from . import inbox
    return _ticket_call(inbox.add_file, user.username, tid, req.data, req.w, req.h)


@app.get("/api/inbox/mine")
def inbox_mine(user: CurrentUser = Depends(get_current_user)):
    """«Мои обращения»: статусы, ответы команды, снимки."""
    from . import inbox
    return inbox.mine(user.username)


@app.get("/api/inbox/unread")
def inbox_unread(user: CurrentUser = Depends(get_current_user)):
    """Сколько обращений с непрочитанным ответом — точка у строки меню."""
    from . import inbox
    return inbox.unread_info(user.username)


@app.post("/api/inbox/{tid}/seen")
def inbox_seen(tid: int, user: CurrentUser = Depends(get_current_user)):
    from . import inbox, notices
    inbox.mark_seen(user.username, tid)
    notices.mark_read(user.username, link=f"inbox:{tid}")
    return {"ok": True}


# ── Уведомления (колокольчик у карточки пользователя) ──────────────────────
# Адрес /api/bell: слово notification режут блокировщики всплывающих окон.

class BellReadIn(BaseModel):
    ids: list[int] = []
    all: bool = False
    link: Optional[str] = None      # «case:12:analysis» — открыли вкладку, к которой оно ведёт


def _inbox_team() -> set[str]:
    from . import inbox
    return set(inbox.team_users())


@app.get("/api/bell")
def bell_list(user: CurrentUser = Depends(get_current_user)):
    """Последние уведомления (новые и прочитанные) и настройки групп."""
    from . import notices
    u = userdata.get_user(user.username) or {}
    return {"items": notices.items(user.username),
            "groups": notices.settings(u.get("prefs"), team=user.username in _inbox_team(),
                                       vsp=_can_vsp(user.username, user.name))}


@app.get("/api/bell/unread")
def bell_unread(user: CurrentUser = Depends(get_current_user)):
    """Точка на колокольчике + самое свежее (для разовой заметки) + ответы на
    обращения (точка у строки «Обратная связь») — одним опросом."""
    from . import inbox, notices
    out = notices.unread(user.username)
    try:
        out["inbox"] = inbox.unread_info(user.username)
    except Exception:  # noqa: BLE001
        out["inbox"] = {"unread": 0, "last_at": None}
    return out


@app.post("/api/bell/read")
def bell_read(req: BellReadIn, user: CurrentUser = Depends(get_current_user)):
    from . import notices
    if req.link:
        return {"ok": True, "n": notices.mark_read(user.username, link=req.link[:80], prefix=True)}
    return {"ok": True, "n": notices.mark_read(user.username, req.ids, everything=req.all)}


@app.post("/api/inbox/{tid}/message")
def inbox_message(tid: int, req: TicketMsgIn, user: CurrentUser = Depends(get_current_user)):
    from . import inbox
    _ticket_call(inbox.user_message, user.username, tid, req.body)
    return {"ok": True}


@app.post("/api/inbox/{tid}/confirm")
def inbox_confirm(tid: int, req: TicketConfirmIn, user: CurrentUser = Depends(get_current_user)):
    from . import inbox
    _ticket_call(inbox.confirm, user.username, tid, req.ok, req.comment)
    return {"ok": True}


@app.get("/api/inbox/file/{fid}")
def inbox_file(fid: int, user: CurrentUser = Depends(get_current_user)):
    """Снимок экрана: автору обращения и владельцу инструмента."""
    from . import inbox
    got = inbox.get_file(fid, user.username, telemetry.can_pulse(user.username))
    if not got:
        raise HTTPException(404, "file not found")
    data, mime = got
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "private, max-age=86400",
                             "X-Content-Type-Options": "nosniff"})


class InboxMailIn(BaseModel):
    all: list[str] = []
    sections: dict[str, list[str]] = {}


@app.get("/api/admin/inbox-mail")
def admin_inbox_mail_get(user: CurrentUser = Depends(get_current_user)):
    """Кому уходят письма об обращениях: все — владельцу, по разделам — ответственным."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    from . import inbox_mail
    return inbox_mail.describe()


@app.post("/api/admin/inbox-mail")
def admin_inbox_mail_set(req: InboxMailIn, user: CurrentUser = Depends(get_current_user)):
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    from . import inbox_mail
    inbox_mail.set_routes(req.all, req.sections, user.username)
    return inbox_mail.describe()


@app.get("/api/admin/inbox")
def admin_inbox(status: str = "open", kind: Optional[str] = None, section: Optional[str] = None,
                user: CurrentUser = Depends(get_current_user)):
    """«Пульс» → «Обращения»: список с фильтрами, непрочитанные сверху."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from . import inbox
    return inbox.admin_list(status, kind, section)


@app.get("/api/admin/inbox/{tid}")
def admin_inbox_get(tid: int, user: CurrentUser = Depends(get_current_user)):
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from . import inbox
    t = inbox.admin_get(tid)
    if not t:
        raise HTTPException(404, "ticket not found")
    return t


@app.post("/api/admin/inbox/{tid}")
def admin_inbox_update(tid: int, req: TicketAdminIn, user: CurrentUser = Depends(get_current_user)):
    """Статус и ответ автору; смена статуса видна автору строкой в переписке."""
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    from . import inbox
    t = inbox.admin_update(tid, user.username, req.status, req.reply)
    if not t:
        raise HTTPException(404, "ticket not found")
    replied = bool((req.reply or "").strip())
    if replied or t.get("status_changed"):
        from . import notices
        ref = {"no": tid, "status": t.get("status"), "status_label": t.get("status_label")}
        if replied:
            ref["reply"] = True
            ref["snippet"] = _snippet(req.reply)
        notices.notify([t.get("username")], "ticket", actor=user.username,
                       link=f"inbox:{tid}", ref=ref)
    try:
        userdata.log_event(user.username, "admin_ticket_update",
                           {"ticket_id": tid, "status": req.status, "replied": bool(req.reply)})
    except Exception:
        pass
    return t


@app.get("/api/overview/foryou")
async def overview_foryou(user: CurrentUser = Depends(get_current_user)):
    """Персональный разворот «Для вас»: полноценная страница под профиль аудитора.
    None → персонализация выключена. Никогда не 500-ит (best-effort по дизайну)."""
    from ..digest import personal
    try:
        userdata.touch_user(user.username, user.name)
    except Exception:
        pass
    p = await personal.build_foryou(user.username)
    return {"foryou": p}


@app.post("/api/overview/foryou/refresh")
async def overview_foryou_refresh(user: CurrentUser = Depends(get_current_user)):
    from ..digest import personal
    p = await personal.build_foryou(user.username, force=True)
    return {"foryou": p}


@app.post("/api/overview/personal/feedback")
def overview_personal_feedback(body: PersonalFeedback,
                               user: CurrentUser = Depends(get_current_user)):
    """«× не интересно» на карточке → заглушить темы (учится под пользователя)."""
    if body.topics and body.action == "mute":
        cur = userdata.top_interests(user.username)
        muted = set(cur.get("muted") or []) | {t for t in body.topics if t}
        userdata.set_interest_overrides(user.username, muted=list(muted))
        userdata.log_event(user.username, "personal_feedback",
                           {"muted": body.topics})
    return {"ok": True, "interests": userdata.top_interests(user.username)}


@app.get("/api/users")
def get_users(user: CurrentUser = Depends(get_current_user)):
    """Директория пользователей инструмента (для шеринга)."""
    return {"users": userdata.list_users(exclude=user.username)}


# ── история чатов ─────────────────────────────────────────────────────────────

@app.get("/api/chat/sessions")
def get_sessions(user: CurrentUser = Depends(get_current_user)):
    return {"sessions": userdata.list_sessions(user.username)}


@app.get("/api/chat/sessions/{sid}")
def get_session_ep(sid: int, user: CurrentUser = Depends(get_current_user)):
    msgs = userdata.get_session_messages(sid, user.username)
    if msgs is None:
        raise HTTPException(404, "session not found")
    return {"session_id": sid, "messages": msgs}


@app.post("/api/chat/sessions/{sid}/rename")
def rename_session_ep(sid: int, body: RenameReq,
                      user: CurrentUser = Depends(get_current_user)):
    return {"ok": userdata.rename_session(sid, user.username, body.title)}


@app.post("/api/chat/sessions/{sid}/pin")
def pin_session_ep(sid: int, body: PinReq,
                   user: CurrentUser = Depends(get_current_user)):
    return {"ok": userdata.pin_session(sid, user.username, body.pinned)}


@app.delete("/api/chat/sessions/{sid}")
def delete_session_ep(sid: int, user: CurrentUser = Depends(get_current_user)):
    return {"ok": userdata.delete_session(sid, user.username)}


# ── отчёты + шеринг ───────────────────────────────────────────────────────────

@app.get("/api/reports")
def get_reports(user: CurrentUser = Depends(get_current_user)):
    return {"reports": userdata.list_reports(user.username),
            "shared": userdata.list_shared_with_me(user.username)}


@app.get("/api/reports/{rid}")
def get_report_ep(rid: int, user: CurrentUser = Depends(get_current_user)):
    r = userdata.get_report(rid, user.username)
    admin_view = False
    if r is None and telemetry.can_pulse(user.username):
        # Владелец инструмента разбирает жалобы на отчёты — без доступа к самому
        # отчёту это невозможно. Доступ НЕ тихий: помечаем ответ и пишем след.
        r = userdata.get_report(rid, user.username, as_admin=True)
        admin_view = r is not None
    if r is None:
        raise HTTPException(404, "report not found")
    if admin_view:
        r = {**r, "admin_view": True}
    else:
        from . import notices
        notices.mark_read(user.username, link=f"report:{rid}")
    # Визуализации, сохранённые раньше, — та же полировка, что у новых: таблица,
    # склеенная в одну строку, делится по строкам, строка покрытия по-русски.
    try:
        from ..research.gptr import viz as _viz
        pl = r.get("payload") if isinstance(r.get("payload"), dict) else None
        if pl and isinstance(pl.get("viz"), list):
            r = {**r, "payload": {**pl, "viz": [
                {**v, "html": _viz.polish(v.get("html") or "")} if isinstance(v, dict) else v
                for v in pl["viz"]]}}
    except Exception:  # noqa: BLE001
        log.warning("полировка визуализаций отчёта %s не удалась", rid, exc_info=True)
    try:    # телеметрия чтений отчётов (свой/расшаренный) — для «Пульса»
        userdata.log_event(user.username,
                           "admin_report_open" if admin_view else "report_open",
                           {"report_id": rid, "own": r.get("owner") == user.username,
                            "owner": r.get("owner")})
    except Exception:
        pass
    return r


@app.delete("/api/reports/{rid}")
def delete_report_ep(rid: int, user: CurrentUser = Depends(get_current_user)):
    # отчёт в деле не удаляем: у элемента дела ссылка на номер отчёта, без него — битая
    with db.session() as s:
        cases = [r[0] for r in s.execute(text(
            "SELECT DISTINCT c.title FROM audit_case_item i JOIN audit_case c ON c.case_id = i.case_id"
            " WHERE i.kind = 'report' AND i.ref_id = :r AND c.deleted_at IS NULL"), {"r": rid}).all()]
    if cases:
        raise HTTPException(409, "Отчёт лежит в деле «" + "», «".join(cases[:3])
                            + "» — сначала уберите его оттуда")
    return {"ok": userdata.delete_report(rid, user.username)}


@app.post("/api/reports/{rid}/share")
def share_report_ep(rid: int, body: ShareReq,
                    user: CurrentUser = Depends(get_current_user)):
    sid = userdata.share_report(rid, user.username, body.shared_with)
    if sid is None:
        raise HTTPException(403, "not owner")
    userdata.log_event(user.username, "share",
                       {"report_id": rid, "with": body.shared_with})
    if body.shared_with:
        from . import notices
        notices.notify([body.shared_with], "report_shared", actor=user.username,
                       link=f"report:{rid}", ref={"report": userdata.report_title(rid)})
    return {"ok": True, "share_id": sid}


@app.get("/api/reports/{rid}/shares")
def report_shares_ep(rid: int, user: CurrentUser = Depends(get_current_user)):
    return {"shares": userdata.list_report_shares(rid, user.username)}


@app.post("/api/shares/{share_id}/revoke")
def revoke_share_ep(share_id: int, user: CurrentUser = Depends(get_current_user)):
    return {"ok": userdata.revoke_share(share_id, user.username)}


# ── dashboard ─────────────────────────────────────────────────────────────────

@app.get("/api/summary")
def summary():
    return {
        "banks":     scalar("SELECT count(*) FROM bank"),
        "offers":    scalar("SELECT count(*) FROM product_offer WHERE is_active"),
        "reviews":   scalar("SELECT count(*) FROM review"),
        "changes":   scalar(f"SELECT count(*) FROM change_history ch {_CTX_JOIN_SQL}"
                            f" WHERE ch.changed_at > now()-interval '7d' AND {_SAME_CTX_SQL}"),
        "flags_err": scalar("SELECT count(*) FROM quality_flag WHERE severity='error' AND created_at > now()-interval '1d'"),
        "flags_warn":scalar("SELECT count(*) FROM quality_flag WHERE severity='warn'  AND created_at > now()-interval '1d'"),
        "last_run":  scalar("SELECT max(finished_at) FROM extraction_run WHERE status='ok'"),
        "categories": q("SELECT category, count(*) n FROM v_offer_current GROUP BY category ORDER BY n DESC"),
    }

# ── дневной дайджест «Обзора» (утренний брифинг) ─────────────────────────────

def _digest_today():
    from ..digest.scheduler import _today_msk
    return _today_msk()


@app.get("/api/overview/digest")
async def overview_digest(date: Optional[str] = None, version: Optional[str] = None):
    """Выпуск дня (или последний доступный ≤ сегодня). Без date при отсутствии
    сегодняшнего выпуска lazy-запускает генерацию в фоне и СРАЗУ отдаёт вчерашний
    с meta.refreshing=true — никогда не пустой экран и не 500."""
    from ..digest import store as digest_store
    from ..digest.scheduler import ensure_digest
    today = _digest_today()
    want = None
    if date:
        from datetime import date as _date
        try:
            want = _date.fromisoformat(date)
        except ValueError:
            raise HTTPException(400, f"плохая дата: {date}")
    doc = await asyncio.to_thread(digest_store.read_latest, today, want, version == "morning")
    if date and doc["meta"]["empty"]:
        raise HTTPException(404, f"дайджест за {date} не найден")
    if not date and not version and not doc["meta"]["refreshing"]:
        # lazy catch-up и при ПОЛНОМ отсутствии выпуска, и при упавшем на середине
        # прогоне (часть секций есть, но день не полон) — иначе висит до утра.
        # Ночью (до GEN_HOUR) не генерим и refreshing не включаем — иначе фронт
        # поллил бы всю ночь, а выпуск дня рождался бы в 00:xx до автосбора.
        from ..digest.pipeline import REQUIRED
        from ..digest.scheduler import lazy_allowed
        complete = await asyncio.to_thread(digest_store.day_complete, today, REQUIRED)
        if not complete and lazy_allowed():
            asyncio.create_task(ensure_digest("lazy"))     # не ждём
            doc["meta"]["refreshing"] = True
    # часы расписания — в meta, чтобы UI не хардкодил «до 07:00 МСК»
    from ..digest.scheduler import GEN_HOUR, INGEST_HOUR
    doc["meta"]["digest_hour_msk"] = GEN_HOUR
    doc["meta"]["ingest_hour_msk"] = INGEST_HOUR
    doc["meta"]["delta"] = await asyncio.to_thread(_digest_delta, doc)
    return doc


def _digest_delta(doc: dict) -> dict:
    """Сравнение с предыдущим выпуском — «−22 ко вчера» под числами пульса.

    Считается в API, а не при генерации: во-первых, работает и для уже
    выпущенных дайджестов, во-вторых, поломка сравнения физически не может
    сорвать утреннюю генерацию. Сравниваются СНАПШОТЫ выпусков, а не живые
    значения: скользящее окно «за 7 дней» само по себе меньше к вечеру, и это
    не событие.
    """
    try:
        from ..digest import store as digest_store
        cur_day = doc.get("date")
        if not cur_day:
            return {}
        from datetime import date as _d
        cur = _d.fromisoformat(cur_day)
        prev_day = next((d for d in digest_store.list_dates(10)
                         if _d.fromisoformat(d) < cur), None)
        if not prev_day:
            return {}
        prev = digest_store.read_latest(cur, _d.fromisoformat(prev_day))

        def _pl(document: dict, section: str) -> dict:
            return ((document.get("sections") or {}).get(section) or {}).get("payload") or {}

        now_rp, was_rp = _pl(doc, "reviews_pulse"), _pl(prev, "reviews_pulse")
        now_tm, was_tm = _pl(doc, "tariff_moves"), _pl(prev, "tariff_moves")

        def _d2(a, b):
            try:
                return round(float(a) - float(b), 2)
            except (TypeError, ValueError):
                return None

        out = {"prev_date": prev_day}
        # «Меняли сами» — только внутри одной методики счёта: с 03.10 откаты за
        # сутки не считаются изменениями, и первая дельта была бы ложной
        if (now_tm.get("method") or "") == (was_tm.get("method") or ""):
            out["sber_changes"] = _d2((now_tm.get("totals") or {}).get("sber_changes_7d"),
                                      (was_tm.get("totals") or {}).get("sber_changes_7d"))

        def _method(pl: dict) -> str:
            # старые снимки без поля: метод виден по источнику «вне кодификатора»
            if pl.get("method"):
                return str(pl["method"]).split(":")[0]
            return str((pl.get("unclassified") or {}).get("src") or "?")

        # Жалобы сравниваем только внутри одной методики: иначе «ко вчера»
        # показывает смену счёта (25.09: «+5,5 пп эскалации» после перехода
        # с меток на разметку ИИ), а не событие
        if _method(now_rp) != _method(was_rp):
            out["method_changed"] = True
        else:
            out["week"] = _d2((now_rp.get("overall") or {}).get("week"),
                              (was_rp.get("overall") or {}).get("week"))
            out["escalation_pct"] = _d2((now_rp.get("kpi") or {}).get("escalation_pct"),
                                        (was_rp.get("kpi") or {}).get("escalation_pct"))
            out["unclassified"] = _d2((now_rp.get("unclassified") or {}).get("week"),
                                      (was_rp.get("unclassified") or {}).get("week"))
            # ведущая тема: сравниваем только если тема ТА ЖЕ, иначе дельта врёт
            nd = (now_rp.get("diverge") or [{}])[0]
            wd = next((x for x in (was_rp.get("diverge") or [])
                       if x.get("key") == nd.get("key")), None)
            if nd.get("key") and wd:
                out["diverge_key"] = nd["key"]
                out["diverge_week"] = _d2(nd.get("week"), wd.get("week"))
        return {k: v for k, v in out.items() if v is not None}
    except Exception as e:  # noqa: BLE001 — дельта необязательна
        log.info("digest delta skipped: %s", e)
        return {}


@app.get("/api/overview/digest/dates")
def overview_digest_dates():
    from ..digest import store as digest_store
    return {"dates": digest_store.list_dates()}


@app.get("/api/overview/research")
def overview_research(limit: int = Query(8, ge=1, le=20)):
    """Полка «Исследования и обзоры»: свежие публикации источников-исследований
    (Банк России, Ассоциация банков России, «Эксперт РА», ВШЭ, BusinesStat)."""
    from ..digest import newsflow as nf
    from ..digest.news import SOURCES
    from .sources_catalog import news_source_label
    try:
        items = nf.research_shelf(limit)
    except Exception:  # noqa: BLE001 — полка не должна ронять страницу
        log.warning("overview: полка исследований не собрана", exc_info=True)
        items = []
    for it in items:
        it["source_label"] = news_source_label(it["source"])
    return {"items": items,
            "sources": [{"key": s["key"], "label": news_source_label(s["key"]), "url": s["url"]}
                        for s in SOURCES if s.get("tag") == "research"]}


# ── «Мероприятия»: анонсы и итоги от коллег (web/events.py) ─────────────────
def _events_guard(fn, empty):
    """Раздел не должен ронять страницу: до миграции или при сбое базы — пустой ответ."""
    try:
        return fn()
    except Exception:  # noqa: BLE001
        log.warning("events: данные не собраны", exc_info=True)
        return empty


@app.get("/api/overview/events")
def overview_events():
    """Плашка «Анонс мероприятий» и запись «Итоги от коллег» на главной «Новостных обзоров»."""
    from . import events
    return _events_guard(events.front, {"upcoming": [], "docs": []})


@app.get("/api/events")
def events_listing(user: CurrentUser = Depends(get_current_user)):
    from . import events
    return _events_guard(lambda: events.listing(user.username, telemetry.is_admin(user.username)),
                         {"upcoming": [], "past": [], "docs": [], "sites": []})


@app.get("/api/events/doc/{doc_id}")
def events_doc(doc_id: int, user: CurrentUser = Depends(get_current_user)):
    from . import events
    d = events.doc_meta(doc_id, telemetry.is_admin(user.username), user.username)
    if not d:
        raise HTTPException(404, "документ не найден")
    return d


class EventNew(BaseModel):
    title: str
    starts_on: str
    ends_on: Optional[str] = None
    place: str = ""
    online: bool = False
    organizer: str = ""
    url: str = ""


def _events_add(body: "EventNew", username: str) -> dict:
    from datetime import date as _date
    from . import events
    try:
        a = _date.fromisoformat((body.starts_on or "")[:10])
        b = _date.fromisoformat(body.ends_on[:10]) if body.ends_on else None
    except ValueError:
        raise HTTPException(400, "Укажите дату мероприятия.")
    try:
        return events.add_event(title=body.title, starts_on=a, ends_on=b, place=body.place, online=body.online,
                                organizer=body.organizer, url=body.url, added_by=username)
    except events.DocError as e:
        raise HTTPException(400, str(e))


@app.post("/api/events")
def events_propose(body: EventNew, user: CurrentUser = Depends(get_current_user)):
    """Коллега предлагает мероприятие: оно сразу встаёт в анонсы с пометкой «добавлено коллегой».
    Такое уже есть — вернём его, дубля не будет."""
    r = _events_add(body, user.username)
    try:
        userdata.log_event(user.username, "event_add", {"event_id": r["event_id"], "existing": r["existing"]})
    except Exception:  # noqa: BLE001
        pass
    return r


@app.post("/api/events/upload")
async def events_upload(request: Request, up: str, i: int, of: int,
                        user: CurrentUser = Depends(get_current_user)):
    """Файл итогов до публикации (частями, как замена файла). С последней частью — что в нём нашли:
    название, страницы, мероприятие, набросок аннотации."""
    from urllib.parse import unquote
    from . import events
    chunk = await request.body()
    try:
        whole = events.put_part(user.username, up, i, of, chunk)
        if whole is None:
            return {"ok": True, "got": i + 1, "of": of}
        st = await asyncio.to_thread(events.stage_file, user.username, up, whole,
                                     unquote(request.headers.get("x-filename", "")))
    except events.DocError as e:
        raise HTTPException(400, str(e))
    doc_text = st.pop("text", "")
    try:
        draft = await asyncio.wait_for(events.draft_annotation(doc_text), timeout=28)
    except Exception:  # noqa: BLE001 — набросок не обязателен
        draft = {}
    return {"ok": True, "done": True, **st, "draft": draft}


class EventDocNew(BaseModel):
    token: str
    event_id: Optional[int] = None
    new_event: Optional[EventNew] = None
    authors: list[str] = []
    title: str = ""
    annotation: str = ""
    highlights: list[str] = []
    front: bool = False           # сразу на главную и сообщить коллегам — решает только владелец сервиса


@app.post("/api/events/doc")
async def events_doc_new(body: EventDocNew, user: CurrentUser = Depends(get_current_user)):
    """Коллега публикует итоги мероприятия. В разделе они видны сразу; на главную, в колокольчик
    всем и в письмо идут после подтверждения владельца сервиса (его собственные — сразу, если отмечено)."""
    from . import events
    st = events.staged(user.username, body.token)
    if not st:
        raise HTTPException(400, "Файл не найден — приложите его ещё раз.")
    if not body.event_id and not body.new_event:
        raise HTTPException(400, "Выберите мероприятие.")
    event_id = body.event_id or _events_add(body.new_event, user.username)["event_id"]
    admin = telemetry.is_admin(user.username)
    front = admin and body.front
    try:
        r = await asyncio.to_thread(
            events.add_doc, data=st["data"], filename=st["name"], event_id=event_id,
            authors=events.known_users([user.username, *body.authors]), created_by=user.username,
            kind=events.guess_kind(st["name"], body.title, st.get("ftype") or "pdf"),
            title=body.title, annotation=body.annotation, highlights=body.highlights,
            front_days=events.FRONT_DAYS if front else 0)
    except events.DocError as e:
        raise HTTPException(400, str(e))
    events.unstage(user.username, body.token)
    asyncio.get_running_loop().create_task(asyncio.to_thread(_events_materials_bg, event_id, True))
    if front:
        events.announce(r["doc_id"], user.username)
    else:
        events.notify_owners(r["doc_id"], user.username, sorted(telemetry._env_users("ADMIN_USERS")))
    try:
        userdata.log_event(user.username, "event_doc_add", {"doc_id": r["doc_id"], "pages": r["pages"],
                                                           "front": front})
    except Exception:  # noqa: BLE001
        pass
    return {"doc_id": r["doc_id"], "on_front": front}


@app.post("/api/events/doc/{doc_id}/front")
def events_doc_front(doc_id: int, user: CurrentUser = Depends(get_current_user)):
    """Владелец сервиса: показать итоги коллеги на главной и сообщить всем (колокольчик, письмо следующего дня)."""
    from . import events
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    owner = events.doc_owner(doc_id)
    if not owner:
        raise HTTPException(404, "документ не найден")
    events.show_on_front(doc_id)
    return {"ok": True, "notified": events.announce(doc_id, owner)}


class EventMark(BaseModel):
    role: str = "going"            # going — собираюсь пойти, was — участвовал
    on: bool = True


@app.get("/api/events/item/{event_id}")
def events_item(event_id: int, user: CurrentUser = Depends(get_current_user)):
    """Страница мероприятия: итоги коллег, материалы организатора, публикации, пересказ модели."""
    from . import events
    try:
        d = events.event_page(event_id, user.username, telemetry.is_admin(user.username))
    except Exception:  # noqa: BLE001
        log.warning("events: страница мероприятия не собрана", exc_info=True)
        raise HTTPException(503, "Страница временно недоступна")
    if not d:
        raise HTTPException(404, "мероприятие не найдено")
    return d


@app.post("/api/events/item/{event_id}/mark")
def events_item_mark(event_id: int, body: EventMark, user: CurrentUser = Depends(get_current_user)):
    """«Пойду» до мероприятия, «участвовал» — после: коллеги видят имя рядом с мероприятием."""
    from . import events
    try:
        events.mark(event_id, user.username, body.role, body.on)
    except events.DocError as e:
        raise HTTPException(400, str(e))
    try:
        userdata.log_event(user.username, "event_mark", {"event_id": event_id, "role": body.role, "on": body.on})
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


class EventFlag(BaseModel):
    on: bool = True


@app.post("/api/events/item/{event_id}/hide")
def events_item_hide(event_id: int, body: EventFlag, user: CurrentUser = Depends(get_current_user)):
    """Владелец сервиса убирает мероприятие из анонсов или возвращает."""
    from . import events
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    events.hide_event(event_id, user.username, body.on)
    return {"ok": True}


@app.post("/api/events/item/{event_id}/materials")
async def events_item_materials(event_id: int, user: CurrentUser = Depends(get_current_user)):
    """Владелец сервиса: собрать материалы мероприятия заново (ссылки из итогов, поиск, пересказ).
    Работа идёт в фоне — страница перечитывает себя сама."""
    from . import events
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    asyncio.get_running_loop().create_task(asyncio.to_thread(_events_materials_bg, event_id, True))
    return {"ok": True}


@app.post("/api/events/material/{material_id}/hide")
def events_material_hide(material_id: int, user: CurrentUser = Depends(get_current_user)):
    from . import events
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    events.hide_material(material_id)
    return {"ok": True}


def _events_materials_bg(event_id: int, search: bool) -> None:
    from . import events
    try:
        log.info("[events] материалы мероприятия %s: %s", event_id, events.build_materials(event_id, search=search))
    except Exception:  # noqa: BLE001 — материалы не обязательны: страница живёт и без них
        log.warning("[events] материалы мероприятия %s не собраны", event_id, exc_info=True)


@app.get("/api/admin/events")
def admin_events(user: CurrentUser = Depends(get_current_user)):
    """«Пульс» → «Мероприятия»: кто открывал итоги, до какой страницы дочитал, сколько скачали."""
    from . import events
    if not telemetry.can_pulse(user.username):
        raise HTTPException(403, "admin only")
    return events.pulse(names=telemetry.is_admin(user.username))


class EventDocEdit(BaseModel):
    title: Optional[str] = None
    annotation: Optional[str] = None
    highlights: Optional[list[str]] = None
    published: Optional[bool] = None       # false — снять с публикации, true — вернуть


def _events_editor(doc_id: int, user: CurrentUser) -> bool:
    """Править итоги могут их авторы и владелец сервиса; остальным — 403."""
    from . import events
    admin = telemetry.is_admin(user.username)
    if not events.can_edit(doc_id, user.username, admin):
        raise HTTPException(403, "править могут только авторы")
    return admin


@app.put("/api/events/doc/{doc_id}")
def events_doc_edit(doc_id: int, body: EventDocEdit, user: CurrentUser = Depends(get_current_user)):
    """Автор правит название, «о чём итоги» и «главное», снимает с публикации или возвращает."""
    from . import events
    admin = _events_editor(doc_id, user)
    try:
        events.update_doc(doc_id, title=body.title, annotation=body.annotation, highlights=body.highlights)
        if body.published is not None:
            events.set_status(doc_id, body.published)
    except events.DocError as e:
        raise HTTPException(400, str(e))
    try:
        userdata.log_event(user.username, "event_doc_edit",
                           {"doc_id": doc_id, "published": body.published,
                            "fields": [k for k in ("title", "annotation", "highlights") if getattr(body, k) is not None]})
    except Exception:  # noqa: BLE001 — журнал не мешает правке
        pass
    return events.doc_meta(doc_id, admin, user.username)


@app.post("/api/events/doc/{doc_id}/file")
async def events_doc_replace(doc_id: int, request: Request, up: str, i: int, of: int,
                             user: CurrentUser = Depends(get_current_user)):
    """Заменить файл итогов. Файл приходит частями (прокси не пропускает тело больше мегабайта):
    up — метка загрузки, i из of — номер части. С последней частью файл разбирается и подменяет прежний."""
    from urllib.parse import unquote
    from . import events
    admin = _events_editor(doc_id, user)
    chunk = await request.body()
    try:
        whole = events.put_part(user.username, up, i, of, chunk)
        if whole is None:
            return {"ok": True, "got": i + 1, "of": of}
        name = unquote(request.headers.get("x-filename", "")) or "document.pdf"
        r = await asyncio.to_thread(events.replace_file, doc_id, whole, name)
    except events.DocError as e:
        raise HTTPException(400, str(e))
    try:
        userdata.log_event(user.username, "event_doc_edit", {"doc_id": doc_id, "file": True, "pages": r["pages"]})
    except Exception:  # noqa: BLE001
        pass
    log.info("[events] файл документа %s заменён: %s стр.", doc_id, r["pages"])
    ev_id = events.doc_event(doc_id)
    if ev_id:
        asyncio.get_running_loop().create_task(asyncio.to_thread(_events_materials_bg, ev_id, False))
    return {"ok": True, "done": True, "doc": events.doc_meta(doc_id, admin, user.username)}


@app.get("/api/events/doc/{doc_id}/page/{n}")
def events_doc_page(doc_id: int, n: int, t: int = 0, user: CurrentUser = Depends(get_current_user)):
    """Страница журнала картинкой (t=1 — миниатюра). Адрес несёт отпечаток файла (?v=…),
    поэтому браузер хранит её долго: при замене файла адрес сменится."""
    from . import events
    b = events.doc_page(doc_id, n, bool(t), telemetry.is_admin(user.username))
    if not b and events.can_edit(doc_id, user.username):       # снятое с публикации видит автор
        b = events.doc_page(doc_id, n, bool(t), True)
    if not b:
        raise HTTPException(404, "страница не найдена")
    return Response(content=b, media_type="image/jpeg", headers={
        "Cache-Control": "private, max-age=604800, immutable", "X-Content-Type-Options": "nosniff"})


@app.get("/api/events/doc/{doc_id}/file")
def events_doc_file(doc_id: int, user: CurrentUser = Depends(get_current_user)):
    """Скачать исходный PDF."""
    from urllib.parse import quote as _quote
    from . import events
    f = events.doc_file(doc_id, telemetry.is_admin(user.username) or events.can_edit(doc_id, user.username))
    if not f:
        raise HTTPException(404, "документ не найден")
    try:
        userdata.log_event(user.username, "event_doc_download", {"doc_id": doc_id})
    except Exception:  # noqa: BLE001 — журнал не мешает скачиванию
        pass
    return Response(content=f["data"], media_type=f["mime"], headers={
        "Content-Disposition": f"attachment; filename=\"auditlens.{f['ftype']}\"; filename*=UTF-8''{_quote(f['name'])}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


class DigestRefreshRequest(BaseModel):
    force: bool = True
    sections: Optional[list[str]] = None
    late: bool = False          # явное «да» на перегенерацию после полудня


@app.get("/api/overview/live")
def overview_live():
    """Те же цифры, что у вкладки «Отзывы», на текущий момент — без моделей.

    Выпуск «Обзора» — снимок на утро, а жалобы за день дописываются: к вечеру
    норма и число за неделю сдвигаются, и «×4,4» в выпуске против «×4,2» в
    «Отзывах» выглядело ошибкой. Фронт показывает эти значения строкой
    «Сейчас» в расшифровке, не переписывая утренний выпуск."""
    rd = _rd()
    bank = "Сбербанк"
    wk = rd.weekly_signals(bank) or {}
    ov = rd.overview(bank) or {}
    wp = rd.week_pulse(bank) or {}
    keys = ("key", "week", "baseline_week", "ratio", "market_ratio")
    return {
        "signals": [{k: x.get(k) for k in keys} for x in (wk.get("signals") or [])],
        "diverge": [{k: x.get(k) for k in keys} for x in (wp.get("diverge") or [])],
        "overall": wk.get("overall"), "week_end": wk.get("week_end"),
        **{k: ov.get(k) for k in ("total", "escalation_pct", "escalation_filed_pct",
                                  "market_escalation_pct", "escalation_sig")},
    }


@app.post("/api/overview/digest/refresh")
async def overview_digest_refresh(req: DigestRefreshRequest,
                                  user: CurrentUser = Depends(get_current_user)):
    """Ручной перезапуск (целиком или точечно: {"sections":["news","headline"]}).

    Только владельцу: выпуск один на всех, перегенерация тратит модели на всех,
    а после полудня забирает в сегодняшний выпуск новости, которые утром ушли
    бы в завтрашний (day_events исключает уже опубликованное). Поэтому после
    12:00 МСК — только с явным late=true (фронт спрашивает подтверждение)."""
    from ..digest import store as digest_store
    from ..digest.scheduler import ensure_digest
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "Перегенерация выпуска доступна только владельцу")
    from zoneinfo import ZoneInfo
    if datetime.now(ZoneInfo("Europe/Moscow")).hour >= 12 and not req.late:
        raise HTTPException(409, "После 12:00 перегенерация сдвигает новости завтрашнего "
                                 "выпуска — нужно явное подтверждение (late=true)")
    if await asyncio.to_thread(digest_store.run_in_progress, _digest_today()):
        raise HTTPException(409, "Дайджест уже генерируется")
    asyncio.create_task(ensure_digest("manual", force=req.force,
                                      sections=req.sections))
    return Response(status_code=202,
                    content=json.dumps({"started": True}),
                    media_type="application/json")


def _parse_rate_move(diff) -> tuple[Optional[float], Optional[float]]:
    """from/to ставки из diff (значения в истории — строки, бывают с запятой)."""
    if isinstance(diff, str):
        try:
            diff = json.loads(diff)
        except Exception:  # noqa: BLE001
            return None, None
    rate = (diff or {}).get("rate_pct") or {}

    def _f(v):
        try:
            return float(str(v).replace(",", "."))
        except (TypeError, ValueError):
            return None
    return _f(rate.get("from")), _f(rate.get("to"))


# Смена выдачи агрегатора — не изменение условий (normalizer/offers.py);
# те же условия берёт связка «Отзывов» с «Рынком»
from ..normalizer.rules import bank_key as _bank_key, bank_key_alts as _bank_key_alts  # noqa: E402
from ..normalizer.offers import (CTX_JOIN_SQL as _CTX_JOIN_SQL,  # noqa: E402
                                 REVERT_IDS_SQL as _REVERT_IDS_SQL,
                                 revert_ids_sql as _revert_ids_sql,
                                 SAME_CTX_SQL as _SAME_CTX_SQL,
                                 SIGNIFICANT_CHANGE_SQL as _SIGNIFICANT_CHANGE_SQL)


@app.get("/api/recent-changes")
def recent_changes(category: Optional[str] = None, bank_slug: Optional[str] = None,
                   offer_id: Optional[int] = None, days: int = 7,
                   significant: bool = True, limit: int = 50, offset: int = 0,
                   fold: Optional[str] = None, focus: Optional[int] = None, v: int = 1):
    """Журнал изменений условий — посадочная для диплинков с Обзора.

    significant=True — тот же критерий, что в итогах выпуска: нестаточное поле
    в диффе ИЛИ |Δ ставки| ≥ 0,01 п.п.; откаты (условия вернулись к прежним в
    течение 72 ч) скрыты тем же правилом, что и в итогах выпуска.
    significant=False — всё как есть, вместе с микрошумом и откатами.

    v=2 — объект: items, total, hidden_reverts, folded (категории из fold
    свёрнуты в строку «N изменений у M банков» — РКО не вытесняет вклады и
    кредиты из общего журнала), focus/focus_status (изменение из ссылки:
    shown | reverted | folded | insignificant | filtered | outside_window). Раньше журнал
    отдавал 120 строк без страниц, и 50 из 50 последних были «пилой» одного
    сборщика РКО (аудит 03.10, РЫН-05)."""
    days = max(1, min(days, 90))
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    base, params = [_SAME_CTX_SQL], {"days": days, "lim": limit, "off": offset,
                                     "rev_days": days}
    if category:
        base.append("o.category = :cat"); params["cat"] = category
    if bank_slug:
        base.append("b.slug = :bs"); params["bs"] = bank_slug
    if offer_id:
        base.append("ch.offer_id = :oid"); params["oid"] = offer_id
    cond = list(base)
    if significant:
        cond.append(_SIGNIFICANT_CHANGE_SQL)
        cond.append(f"ch.change_id NOT IN ({_REVERT_IDS_SQL})")
    # свёртка — только для общего журнала: при фильтре по банку или категории
    # пользователь пришёл именно за этими строками
    fold_set = sorted({c for c in (fold or "").split(",") if c}) if not (category or bank_slug or offer_id) else []
    if fold_set:
        params["fold"] = fold_set
    frm = f"""FROM change_history ch
          JOIN product_offer o USING(offer_id)
          JOIN bank b USING(bank_id)
          {_CTX_JOIN_SQL}
         WHERE ch.changed_at > now() - make_interval(days => :days)"""
    where = " AND ".join(cond)
    nofold = " AND o.category::text <> ALL(:fold)" if fold_set else ""
    rows = q(f"""
        SELECT ch.change_id, ch.offer_id, ch.changed_at, ch.diff,
               b.slug AS bank_slug, b.name AS bank_name, b.is_sber,
               o.category, o.title, o.url, count(*) OVER () AS total_rows
          {frm} AND {where}{nofold}
         ORDER BY ch.changed_at DESC, ch.change_id DESC
         LIMIT :lim OFFSET :off
    """, params)
    for r in rows:
        f, t = _parse_rate_move(r.get("diff"))
        r["rate_from"], r["rate_to"] = f, t
        r["rate_delta"] = round(t - f, 4) if f is not None and t is not None else None
    total = int(rows[0].pop("total_rows")) if rows else 0
    for r in rows:
        r.pop("total_rows", None)
    if v < 2:
        return rows
    if not rows and offset:
        total = int(scalar(f"SELECT count(*) {frm} AND {where}{nofold}", params) or 0)
    out = {"items": rows, "total": total, "offset": offset, "limit": limit,
           "folded": [], "hidden_reverts": 0, "focus": None, "focus_status": None}
    if fold_set:
        out["folded"] = q(f"""
            SELECT o.category::text AS category, count(*) AS n,
                   count(DISTINCT o.bank_id) AS n_banks, max(ch.changed_at) AS last_at
              {frm} AND {where} AND o.category::text = ANY(:fold)
             GROUP BY 1 ORDER BY 2 DESC""", params)
    if significant and offset == 0:
        # те же условия, что у строк журнала, кроме самого «не откат»: число
        # относится к показанному списку (без свёрнутых категорий и микрошума)
        out["hidden_reverts"] = int(scalar(f"""
            SELECT count(*) {frm} AND {" AND ".join(base)} AND {_SIGNIFICANT_CHANGE_SQL}
               AND ch.change_id IN ({_REVERT_IDS_SQL}){nofold}""", params) or 0)
    if focus:
        fp = {**params, "fid": focus}
        # фильтры журнала (категория, банк, смена выдачи) — и для изменения из
        # ссылки: иначе в журнале вкладов закреплялась строка РКО
        hit = q(f"""
            SELECT ch.change_id, ch.offer_id, ch.changed_at, ch.diff,
                   b.slug AS bank_slug, b.name AS bank_name, b.is_sber,
                   o.category, o.title, o.url,
                   ({_SIGNIFICANT_CHANGE_SQL}) AS sig,
                   (ch.change_id IN ({_REVERT_IDS_SQL})) AS rev
              {frm} AND {" AND ".join(base)} AND ch.change_id = :fid""", fp)
        if not hit:
            # есть в окне, но не проходит фильтры журнала — «filtered»
            out["focus_status"] = ("filtered" if scalar(
                f"SELECT 1 {frm} AND ch.change_id = :fid", fp) else "outside_window")
        else:
            h = hit[0]
            if significant and h.pop("rev"):
                out["focus_status"] = "reverted"
            elif significant and not h.pop("sig", True):
                out["focus_status"] = "insignificant"
            elif fold_set and h["category"] in fold_set:
                out["focus_status"] = "folded"
            else:
                out["focus_status"] = "shown"
            h.pop("rev", None)
            h.pop("sig", None)
            f, t = _parse_rate_move(h.get("diff"))
            h["rate_from"], h["rate_to"] = f, t
            h["rate_delta"] = round(t - f, 4) if f is not None and t is not None else None
            out["focus"] = h
    return out


# ── market ────────────────────────────────────────────────────────────────────

@app.get("/api/market")
def market(category: str = "deposit", limit: int = 100, offset: int = 0,
           q_text: Optional[str] = Query(None, alias="q"),
           term: Optional[str] = None,
           segment: Optional[str] = None,
           sub: Optional[str] = None,
           user: CurrentUser = Depends(get_current_user)):
    # выбор категории на «Рынке» — сигнал интереса (этап A); дефолтная
    # категория (deposit при первом заходе) тоже осмысленна, но слабее шумит:
    # считаем только НЕдефолтные, по симметрии с «Отзывами»
    if category and category != "deposit":
        _cat_slug = {"deposit": "deposit", "mortgage": "ipoteka",
                     "card_credit": "credit_card", "card_debit": "debit_card",
                     "auto_loan": "auto", "credit": "consumer_loan"}.get(category)
        if _cat_slug:
            userdata.update_interests_from_signal(
                user.username, products=[_cat_slug], weight=0.3)
    """Витрина категории: чистая база (без псевдо-офферов рейтингов), серверный
    поиск и пагинация — раньше limit=100 молча усекал категорию, а поиск шарил
    только по загруженной сотне."""
    return _market_rows(category, limit, offset, q_text, term, segment, sub)


# Сколько ближайших по смыслу подмешивать в отбор витрины. Порог по косинусу
# в этом проекте трижды оказывался неработоспособным, поэтому берём фиксированный
# пул лучших и отдаём решение об уместности остальным фильтрам.
_MARKET_VEC_POOL = 120


def _market_query_vector(q_text: str) -> Optional[str]:
    """Вектор запроса для витрины; None, если эмбеддер недоступен.

    Поиск не должен падать из-за того, что модель эмбеддингов не отвечает:
    в этом случае остаются подстрока и полнотекст.
    """
    text_q = (q_text or "").strip()
    if len(text_q) < 3:
        return None
    try:
        from ..rag import embedder
        vec = embedder.embed_one(text_q)
        return str(vec) if vec else None
    except Exception as e:                      # noqa: BLE001
        logging.getLogger(__name__).info(
            "рынок: вектор запроса недоступен (%s) — ищем словами", type(e).__name__)
        return None


def _market_rows(category: str, limit: int, offset: int,
                 q_text: Optional[str], term: Optional[str],
                 segment: Optional[str], sub: Optional[str],
                 max_limit: int = 200):
    """Строки витрины. Вынесено из эндпоинта, чтобы выгрузка в файл отдавала
    РОВНО то же, что видно на экране, с теми же фильтрами."""
    limit = max(1, min(limit, max_limit))
    # не-банки (сервисы подбора, застройщики) не показываем в банковской витрине
    cond, params = ["m.category = :c",
                    "m.bank_name !~* :nonbank"], {
        "c": category, "l": limit, "off": max(0, offset),
        "nonbank": cat_meta.NON_BANK_SQL_RE,
        # Хосты витрин-агрегаторов: ссылка на них — не первоисточник.
        "aggr_host": r"^https?://(www\.)?(sravni\.ru|banki\.ru|bankiros\.ru|vbr\.ru)"}
    if q_text:
        # Три ноги поиска, объединением. Подстрока и полнотекст дополняют друг
        # друга: замер на проде — «дебетовые карты» подстрокой не находились
        # ВООБЩЕ (0 против 7), но «автокредит» подстрока находит 4 против 3,
        # потому что ловит слово внутри составного названия.
        #
        # Третья нога — смысловая. Аудиторы писали восемь раз: поиск идёт по
        # формам слов. «Детская карта» находилась у трёх банков и не находилась
        # у четвёртого, где тот же продукт назван иначе. Вектор ищет по банку,
        # названию, виду продукта и условиям; если векторов ещё нет, ветка
        # просто не добавляется и поиск работает как прежде.
        legs = ["m.bank_name ILIKE :qq", "m.title ILIKE :qq",
                "o.search_tsv @@ websearch_to_tsquery("
                "CAST('russian' AS regconfig), :q_fts)",
                "to_tsvector(CAST('russian' AS regconfig), coalesce(m.title,''))"
                " @@ websearch_to_tsquery(CAST('russian' AS regconfig), :q_fts)"]
        qvec = _market_query_vector(q_text)
        if qvec:
            legs.append("o.offer_id IN (SELECT offer_id FROM near)")
            params["qvec"] = qvec
            params["near_pool"] = _MARKET_VEC_POOL
        cond.append("(" + " OR ".join(legs) + ")")
        params["qq"] = f"%{q_text.strip()}%"
        params["q_fts"] = q_text.strip()
    if term:
        cond.append("m.term_bucket = :tb"); params["tb"] = term
    # сегмент и вид продукта: премиальная карта не должна ранжироваться рядом
    # с детской, а залоговый кредит — рядом с наличными (аудит 11.08.2026)
    if segment:
        cond.append("coalesce(m.segment, 'mass') = :seg"); params["seg"] = segment
    if sub:
        cond.append("m.sub_segment = :sub"); params["sub"] = sub
    # сортировка по СОПОСТАВИМОЙ метрике категории (у карт это не ставка)
    meta = cat_meta.CAT_META.get(category)
    m_field = meta["metric"] if meta else "rate_pct"
    m_lower = meta["metric_lower_is_better"] if meta else False
    order = (f"{m_field} ASC NULLS LAST" if m_lower
             else f"{m_field} DESC NULLS LAST")
    m_dir = "ASC" if m_lower else "DESC"
    # Неправдоподобные числа — В КОНЕЦ, а не в начало. Сторож правдоподобия
    # (normalizer/offers.py:implausible) давно помечает такие офферы, но витрина
    # его не читала: ПСБ «Народный вклад» со ставкой 30% при ключевой 14%
    # стоял ПЕРВОЙ строкой рынка с готовым флагом в базе. Аудиторы шли
    # проверять и находили на сайте банка 10,5% — доверие к инструменту
    # ломалось именно здесь (обратная связь ТБ, август 2026).
    # Один продукт, собранный двумя сборщиками, показывался двумя строками:
    # «НС Банк · Достигай» приходил и из API, и со страницы агрегатора. Внутри
    # берём ОДНУ запись на (банк, продукт) — предпочитая ту, у которой есть
    # ссылка на сам продукт, а при равенстве более полные условия, — и только
    # снаружи сортируем витрину по метрике категории.
    # При поиске выдача упорядочивается по близости к запросу: сначала прямые
    # попадания в название и банк, затем ближайшие по смыслу. Без запроса
    # порядок прежний — по банку и названию, чтобы витрина читалась как список.
    rel_cols = rel_join = rel_order = ""
    flag_first = True
    if q_text:
        rel_cols = (",\n                   (m.title ILIKE :qq OR m.bank_name ILIKE :qq) AS exact_hit"
                    ",\n                   COALESCE(nr.rk, 1000000) AS vec_rank")
        rel_order = "p.exact_hit DESC, p.vec_rank, "
        # Найденное по названию встаёт выше пометки о сомнительном числе.
        # Иначе запрос «семейная ипотека» не находил её вовсе: льготная ставка
        # 6% помечается сторожем правдоподобия, а помеченные строки уходят в
        # конец списка. Пометка остаётся видимой в карточке — она предупреждает,
        # но не прячет то, что аудитор искал прямо по имени.
        flag_first = False
        rel_join = ("LEFT JOIN near nr ON nr.offer_id = m.offer_id"
                    if "qvec" in params else
                    "LEFT JOIN (SELECT CAST(NULL AS bigint) offer_id,"
                    " CAST(NULL AS bigint) rk WHERE FALSE) nr ON nr.offer_id = m.offer_id")

    # Без поиска список открывается «чистыми» строками, помеченные — в конце.
    flag_order = "(p.implausible_reason IS NOT NULL), " if flag_first else ""
    if not flag_first:
        rel_order += "(p.implausible_reason IS NOT NULL), "

    near_cte = ""
    if "qvec" in params:
        # Ближайшие по смыслу — отдельным списком: так вектор не участвует в
        # сортировке витрины, а только расширяет отбор. Порядок строк остаётся
        # прежним (банк, название), иначе аудитор не нашёл бы знакомую строку.
        near_cte = """
        near AS (
            SELECT offer_id,
                   row_number() OVER (ORDER BY embedding <=> CAST(:qvec AS vector)) AS rk
              FROM product_offer
             WHERE embedding IS NOT NULL
             ORDER BY embedding <=> CAST(:qvec AS vector)
             LIMIT :near_pool
        ),
"""
    return q(f"""
        WITH {near_cte}picked AS (
            -- Ключ дедупа — ИМЯ банка, а не слаг: 774 банка из 833 в
            -- справочнике заведены как unknown_*, и один банк живёт под
            -- двумя слугами («ns-bank» и «unknown_6099d9c55c»), из-за чего
            -- его продукт показывался дважды.
            SELECT DISTINCT ON (
                     lower(regexp_replace(m.bank_name, '[^[:alnum:]]', '', 'g')),
                     lower(m.title), m.category)
                   m.bank_slug, m.bank_name, m.is_sber, m.offer_id, m.title,
                   m.url, m.primary_source, m.segment, m.sub_segment,
                   m.rate_min, m.rate_max, m.psk_min, m.psk_max,
                   m.rate_pct, m.rate_kind, m.term_bucket,
                   m.amount_min, m.amount_max, m.term_months_min,
                   m.term_months_max, m.fee_open, m.fee_service, m.grace_days,
                   m.cashback_pct, m.early_withdraw, m.capitalization,
                   m.replenishable, m.conditions, m.valid_from, m.category,
                   e.payload->>'free_kind'          AS free_kind,
                   e.payload->'free_conditions'     AS free_conditions,
                   e.payload->>'rate_attainability' AS attain,
                   e.payload->'rate_requires'       AS rate_requires,
                   e.payload->>'product_kind'       AS product_kind,
                   qf.reason                        AS implausible_reason,
                   -- Куда ведёт «первоисточник»: на сайт организации или лишь
                   -- на раздел агрегатора, где искомого продукта нет. Аудиторы
                   -- писали об этом четырежды: проверить актуальность нечем.
                   (m.url IS NOT NULL AND m.url !~* :aggr_host) AS first_party
                   {rel_cols}
              FROM v_market_rub_offer m
              LEFT JOIN product_offer o ON o.offer_id = m.offer_id
              {rel_join}
              LEFT JOIN offer_enrichment e ON e.offer_id = m.offer_id
              LEFT JOIN LATERAL (
                  SELECT q2.detail->>'reason' AS reason
                    FROM quality_flag q2
                   WHERE q2.entity_type = 'offer' AND q2.entity_id = m.offer_id
                     AND q2.severity = 'warn' AND q2.detail ? 'reason'
                     -- сомнение про ТЕКУЩУЮ версию условий (см. ниже _market_position)
                     AND q2.created_at >= m.valid_from
                   ORDER BY q2.created_at DESC
                   LIMIT 1) qf ON true
             WHERE {' AND '.join(cond)}
             ORDER BY lower(regexp_replace(m.bank_name, '[^[:alnum:]]', '', 'g')),
                      lower(m.title), m.category,
                      (m.bank_slug NOT LIKE 'unknown_%') DESC,
                      (m.url !~* :aggr_host) DESC NULLS LAST,
                      (m.amount_min IS NOT NULL) DESC,
                      -- Один продукт наблюдается на нескольких сроках (сбор
                      -- спрашивает 3/6/12/24/36 мес, а вилки сроков источник
                      -- не отдаёт). Представителем берём ЛУЧШЕЕ предложение
                      -- банка по метрике категории, иначе строка «Рынка»
                      -- зависела бы от того, какое наблюдение легло первым.
                      -- Фильтр по сроку работает ДО этого выбора, поэтому
                      -- «вклады от года» показывают именно длинные условия.
                      m.{m_field} {m_dir} NULLS LAST, m.offer_id
        )
        SELECT p.*, count(*) OVER () AS total
          FROM picked p
         ORDER BY {flag_order}{rel_order}p.{order}
         LIMIT :l OFFSET :off
    """, params)


@app.get("/api/market/export.csv")
def market_export(category: str = "deposit",
                  q_text: Optional[str] = Query(None, alias="q"),
                  term: Optional[str] = None,
                  segment: Optional[str] = None,
                  sub: Optional[str] = None,
                  user: CurrentUser = Depends(get_current_user)):
    """Витрина категории файлом. Аудиторы просили выгрузку, чтобы считать в
    таблице и прикладывать к рабочим материалам: на экране цифры видно, а
    сослаться на них в отчёте было нечем.

    CSV с точкой с запятой и BOM — Excel открывает такой файл двойным щелчком
    и не ломает кириллицу; запятая как разделитель ему не подходит.
    """
    rows = _market_rows(category, 5000, 0, q_text, term, segment, sub,
                        max_limit=5000)
    cols = [("bank_name", "Банк"), ("title", "Продукт"),
            ("rate_pct", "Ставка, %"), ("psk_min", "ПСК от, %"),
            ("psk_max", "ПСК до, %"), ("term_months_min", "Срок от, мес"),
            ("term_months_max", "Срок до, мес"),
            ("amount_min", "Сумма от"), ("amount_max", "Сумма до"),
            ("fee_open", "Открытие, ₽"),
            ("fee_service", "Обслуживание, ₽/мес" if category == "rko" else "Обслуживание, ₽/год"),
            ("grace_days", "Льготный период, дн"),
            ("cashback_pct", "Кэшбэк, %"), ("segment", "Сегмент"),
            ("sub_segment", "Вид продукта"),
            ("early_withdraw", "Досрочное снятие"),
            ("capitalization", "Капитализация"),
            ("replenishable", "Пополнение"),
            ("valid_from", "Условия от"), ("url", "Источник"),
            ("implausible_reason", "Отметка о проверке")]

    from decimal import Decimal

    def cell(v) -> str:
        if v is None:
            return ""
        if isinstance(v, bool):
            return "да" if v else "нет"
        if isinstance(v, (Decimal, float)):
            # Дробная часть через запятую — иначе русский Excel считает
            # «19.0000» текстом, и по колонке нельзя ни сортировать, ни считать.
            t = f"{v:.2f}".rstrip("0").rstrip(".")
            return t.replace(".", ",")
        if isinstance(v, datetime):
            return v.strftime("%d.%m.%Y")      # без микросекунд и часового пояса
        return str(v).replace(";", ",").replace("\r", " ").replace("\n", " ")

    lines = [";".join(t for _, t in cols)]
    for r in rows:
        lines.append(";".join(cell(r.get(k)) for k, _ in cols))
    body = "\ufeff" + "\r\n".join(lines) + "\r\n"
    name = f"auditlens-{category}-{datetime.now(timezone.utc):%Y%m%d}.csv"
    return Response(content=body.encode("utf-8"),
                    media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition":
                             f'attachment; filename="{name}"'})


# Среда из APP_ENV. В проде (пусто, prod, production) интерфейс без меток; на
# остальных стендах у логотипа стоит метка, чтобы стенд не путали с продом.
_ENV_LABELS = {"test": "Тест", "stage": "Тест", "staging": "Тест",
               "dev": "Разработка", "local": "Локально", "pilot": "Пилот"}
_APP_INFO: dict = {"at": 0.0, "info": None}


def _code_updated_at() -> Optional[str]:
    """Когда последний раз менялся код приложения: самый свежий файл пакета.
    Выкладка (rsync, сборка образа, docker cp) сохраняет время файлов, поэтому
    дата совпадает с последней правкой, а не с перезапуском контейнера."""
    root = Path(__file__).resolve().parents[1]
    newest = 0.0
    for p in root.rglob("*"):
        if "__pycache__" in p.parts or p.suffix not in (".py", ".jsx", ".html", ".css"):
            continue
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:
            continue
    return datetime.fromtimestamp(newest, timezone.utc).isoformat() if newest else None


@app.get("/api/meta/app")
def meta_app():
    """О продукте: версия, дата последнего обновления кода, среда."""
    now = time.time()
    if _APP_INFO["info"] is None or now - _APP_INFO["at"] > 600:
        from .. import __version__
        env = (os.getenv("APP_ENV") or "").strip().lower()
        prod = env in ("", "prod", "production")
        _APP_INFO["info"] = {
            "version": __version__,
            "updated_at": _code_updated_at(),
            "env": env or "prod",
            "env_label": None if prod else _ENV_LABELS.get(env, env.capitalize()),
        }
        _APP_INFO["at"] = now
    return _APP_INFO["info"]


@app.get("/api/meta/schedule")
def meta_schedule():
    """Реальное расписание автообновления + свежесть данных.
    UI берёт часы отсюда, а не хардкодом: смена INGEST_HOUR_MSK в env
    сразу отражается в интерфейсе."""
    from ..digest.scheduler import ingest_schedule, nightly_sources
    sch = ingest_schedule()
    # только ночной сбор: отзывы площадок пишут журнал дважды в сутки, и «обновлено
    # час назад» показывалось, пока тарифы стояли с 25.09
    sch["last_run"] = scalar(
        "SELECT max(finished_at) FROM extraction_run WHERE status='ok' AND source = ANY(:src)",
        {"src": nightly_sources()})
    return sch


@app.get("/api/meta/categories")
def meta_categories():
    """Единый словарь категорий (categories.py) + живые счётчики."""
    counts = {r["category"]: r for r in q("""
        SELECT category, count(*) AS n,
               count(*) FILTER (WHERE is_sber) AS n_sber
          FROM v_market_rub_offer
         WHERE bank_name !~* :nonbank
         GROUP BY category
    """, {"nonbank": cat_meta.NON_BANK_SQL_RE})}
    out = []
    for c in cat_meta.CATEGORIES:
        cc = counts.get(c["id"], {})
        # какие сегменты и виды продукта реально есть в категории — фронт рисует
        # чипы только по существующим, а не по всему словарю
        segs = q("""
            SELECT coalesce(segment, 'mass') AS seg, count(*) AS n
              FROM v_market_rub_offer
             WHERE category = :c AND bank_name !~* :nonbank
             GROUP BY 1 ORDER BY 2 DESC
        """, {"c": c["id"], "nonbank": cat_meta.NON_BANK_SQL_RE})
        subs = q("""
            SELECT sub_segment AS sub, count(*) AS n
              FROM v_market_rub_offer
             WHERE category = :c AND sub_segment IS NOT NULL
               AND bank_name !~* :nonbank
             GROUP BY 1 ORDER BY 2 DESC
        """, {"c": c["id"], "nonbank": cat_meta.NON_BANK_SQL_RE})
        out.append({**c, "n": cc.get("n", 0), "n_sber": cc.get("n_sber", 0),
                    "segments": segs, "sub_segments": subs})
    return out


@app.get("/api/meta/coverage")
def meta_coverage():
    """Чего в витрине нет и почему.

    Аудиторы четырежды написали, что не нашли инвестиции, драгметаллы, валюту и
    страхование. Витрина показывала только покрытые категории и молчала про
    остальные — «мы этого не собираем» было неотличимо от «этого нет на рынке».
    Здесь непокрытие становится данными: причина, что требуется и сколько
    записей уже есть, если категория собирается, но не ранжируется.
    """
    have = {r["category"]: r["n"] for r in q("""
        SELECT category::text AS category, count(*) AS n
          FROM product_offer WHERE is_active GROUP BY 1
    """)}
    items = []
    for cid, note in cat_meta.NOT_COVERED.items():
        items.append({"id": cid, "label": note["label"], "reason": note["reason"],
                      "status": note["status"], "needs": note.get("needs"),
                      "collected": int(have.get(cid, 0))})
    # сперва то, что уже собрано (его можно показать хотя бы справочно)
    items.sort(key=lambda x: (-x["collected"], x["label"]))
    return {"covered": [c["id"] for c in cat_meta.CATEGORIES], "not_covered": items}


# «бесплатно всегда» лучше «бесплатно при условии», а то — лучше платного
_FREE_RANK = {"unconditional": 2, "conditional": 1, "paid": 0}


def _prem_key(p: dict):
    """Насколько дёшево обходится премиум: сначала безусловные, потом по
    порогу, в конце — платные. Меньше значит мягче."""
    if p.get("free_kind") == "unconditional":
        return (0, 0.0)
    if p.get("free_kind") == "conditional":
        return (1, p.get("threshold") if p.get("threshold") is not None else float("inf"))
    return (2, p.get("fee") if p.get("fee") is not None else float("inf"))


# ПСК не может быть ниже номинальной ставки того же сценария: она включает все
# платежи. Разрыв в несколько десятых — это разные сценарии в «от» (сумма,
# срок), а ПСК 11 при ставке 24 — несогласованные числа источника. У 34 из 85
# банков в кредитах ПСК оказывалась ниже их же ставки, и лидером рынка
# становился банк с ошибкой в ярлыке (аудит 03.10).
_PSK_TOL = 0.3
# Тариф РКО или карты, бесплатный только первые месяцы, — акция, а не цена:
# «Взлетай! (первые 3 мес.)» стоял в ранге наравне с постоянными нулями.
_PROMO_PERIOD_RE = re.compile(
    r"перв\w*\s+(\d+\s*)?(мес|месяц|год)|на\s+\d+\s*(мес|месяц)|\d+\s*мес\w*\s+бесплатн",
    re.I)
# окна срока: ранг вклада на 3 месяца и на 3 года — разные вопросы
_TERM_RU = {"0-3": "до 3 мес", "4-6": "4–6 мес", "7-12": "7–12 мес", "13+": "от года"}
# Окна — только у вкладов: их срок точный (seedPeriodDays). У кредитов окно
# считается по МИНИМАЛЬНОМУ сроку, и «кредит до 3 мес» — это кредит на 3–60 мес
_TERM_CATS = ("deposit",)
_SUBSEG_RU = {"ip": "для ИП", "ooo": "для ООО", "any": "ИП и ООО", "new": "новостройка",
              "secondary": "вторичка", "refin": "рефинансирование", "pledge": "под залог",
              "house": "ИЖС", "commercial": "коммерческая", "subsidized": "господдержка",
              "cash": "наличными", "auto": "авто", "installment": "рассрочка",
              "classic": "классические"}
_SEG_RU = {"premium": "премиум", "private": "private", "kids": "детские",
           "youth": "молодёжные", "pension": "пенсионные", "mass": "массовые"}


def _group_label(seg: Optional[str], sub: Optional[str], has_kinds: bool) -> str:
    """Подпись сопоставимой группы. Вид без распознанного подвида — «прочие»:
    прежнее «массовые: #39/42» читалось как массовый продукт, а это просто
    офферы, вид которых не распознан."""
    if sub and sub != "_":
        return _SUBSEG_RU.get(sub, sub)
    if seg and seg != "mass":
        return _SEG_RU.get(seg, seg)
    return "прочие" if has_kinds else "массовые"


def _jsonb(v):
    """jsonb из драйвера приходит то dict/list, то строкой — приводим к python."""
    if v is None or isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return None


@app.get("/api/market/atlas")
def market_atlas(term: Optional[str] = None):
    """Атлас позиций: по каждой категории — распределение ЛУЧШИХ офферов банков
    (одна точка = один банк, чтобы банк с 15 витринными вкладами не перетягивал
    медиану), позиция Сбера в нём (ранг/перцентиль), квартили, лидер.
    Для lower_is_better «лучший» = минимальная ставка и ранг по возрастанию."""
    # Берём ВСЕ офферы витринных категорий и отсеиваем по СВОЕЙ метрике внутри
    # цикла. Прежний глобальный фильтр «есть хоть какая-то метрика» скрывал
    # выбывших: оффер без своей метрики просто не доходил до подсчёта, и
    # паспорт выборки показывал ноль потерь там, где терялась треть рынка.
    cond = "m.category = ANY(:cats)"
    params: dict = {"cats": [c["id"] for c in cat_meta.CATEGORIES]}
    if term:
        cond += " AND m.term_bucket = :tb"; params["tb"] = term
    # offer_enrichment — извлечённый LLM смысл условий. Именно он отличает
    # «бесплатно всегда» от «бесплатно при остатке 2,5 млн»: по цене оба стоят
    # на нуле, и без этого поля ранг карт вырожден (124 банка из 163 на лучшем
    # значении). Джойн левый: не обогащённый оффер участвует как раньше.
    rows = q(f"""
        SELECT m.category, m.bank_slug, m.bank_name, m.is_sber, m.offer_id, m.title,
               m.rate_pct, m.rate_kind, m.term_bucket, m.segment, m.sub_segment,
               m.rate_min, m.rate_max, m.psk_min, m.psk_max,
               m.fee_service, m.grace_days, m.cashback_pct,
               e.payload->>'free_kind'          AS free_kind,
               e.payload->>'rate_attainability' AS attain,
               e.payload->'free_conditions'     AS free_conditions,
               e.payload->'rate_requires'       AS rate_requires,
               -- Сторож правдоподобия. Витрина его читает и уводит такие
               -- строки в конец списка (см. _market_rows), а позиция на рынке
               -- считалась по ним как по обычным числам: ПСБ «Народный вклад»
               -- под 30% при ключевой 14% задирал медиану и становился
               -- «лидером», против которого меряется отставание Сбера.
               qf.reason                        AS implausible_reason
          FROM v_market_rub_offer m
          LEFT JOIN offer_enrichment e ON e.offer_id = m.offer_id
          LEFT JOIN LATERAL (
              SELECT q2.detail->>'reason' AS reason
                FROM quality_flag q2
               WHERE q2.entity_type = 'offer' AND q2.entity_id = m.offer_id
                 AND q2.severity = 'warn' AND q2.detail ? 'reason'
                 -- сомнение про ТЕКУЩУЮ версию условий: исправленная ставка не
                 -- должна жить под отметкой, поставленной прошлой версии
                 AND q2.created_at >= m.valid_from
               ORDER BY q2.created_at DESC
               LIMIT 1) qf ON true
         WHERE {cond}
    """, params)
    # ключевая ставка ЦБ — база числового стража субсидий (кэш SOAP ЦБ)
    key_rate = None
    try:
        from ..digest.news import fetch_key_rate
        kr = fetch_key_rate() or {}
        key_rate = float(kr.get("current")) if kr.get("current") else None
    except Exception:  # noqa: BLE001 — без КС работает только текстовый фильтр
        pass
    by_cat: dict[str, dict] = {}
    by_group: dict[tuple, dict] = {}     # (категория, сегмент, подсегмент) → банки
    # Разбор бесплатности собираем ОТДЕЛЬНО от ранга. У кредиток метрика —
    # грейс-период, и банк на витрине представляет карта с самым длинным грейсом,
    # которая вполне может быть платной; считать по ней «сколько банков
    # бесплатны» — подменять вопрос. Здесь у каждого банка берём лучший
    # ответ по САМОЙ бесплатности среди всех его карт категории.
    free_by_bank: dict[str, dict[str, dict]] = {}
    # Премиальные карты — отдельный разговор. По ЦЕНЕ они неразличимы: у всех
    # ноль. Разница в том, ЧЕМ этот ноль куплен: у Сбера порог 2 млн руб. на
    # счетах, у ВТБ Привилегии — 10 млн, у ИНГО — 15 млн. Порог и есть
    # настоящая цена премиума, и сравнивать банки нужно по нему.
    premium: dict[str, dict[str, dict]] = {}
    subsidized: dict[str, int] = {}
    no_metric: dict[str, int] = {}       # метрика пуста — оффер молча выпадал
    teaser: dict[str, int] = {}          # ПСК сильно выше заявленной ставки
    psk_fallback: dict[str, int] = {}    # ПСК не раскрыта — сравниваем по ставке
    non_bank: dict[str, int] = {}        # застройщики и сервисы подбора
    implausible: dict[str, int] = {}     # число не прошло сторожа правдоподобия
    psk_mismatch: dict[str, int] = {}    # ПСК ниже своей же ставки — берём ставку
    promo_period: dict[str, int] = {}    # цена только на первые месяцы — акция
    upper_bound: dict[str, int] = {}     # «до N%» — верхняя граница, не ставка
    seen_banks: dict[str, set] = {}      # все банки категории до отсева
    # лучшие офферы банков по окнам срока внутри группы: (кат, сег, подсег, срок)
    by_term: dict[tuple, dict] = {}

    def bkey(row) -> str:
        """Ключ банка — очищенное ИМЯ, а не слаг.

        774 банка из 833 заведены как unknown_*, и один банк живёт под двумя
        слагами. Витрина это уже учитывает (см. _market_rows), а позиция на
        рынке ключевала по слагу: дубль банка становился ОТДЕЛЬНОЙ точкой,
        раздувал знаменатель «#N из M» и мог занять место лидера, против
        которого меряется отставание.
        """
        # общий ключ организации (normalizer.rules.bank_key): прежняя чистка
        # только пунктуации оставляла «ТОЧКА» и «Точка Банк» двумя точками
        # рынка — 23–35 пар по категориям (аудит 03.10, РЫН-09)
        return _bank_key(row["bank_name"]) or row["bank_slug"]

    def _pkey(b) -> str:
        return _bank_key(b.get("name")) or b["slug"]

    for r in rows:
        meta = cat_meta.CAT_META.get(r["category"])
        if not meta:                       # не витринная категория (рейтинги и пр.)
            continue
        seen_banks.setdefault(r["category"], set()).add(bkey(r))
        if (r["category"] in ("card_debit", "card_credit")
                and r.get("free_kind") in _FREE_RANK
                and not cat_meta.is_non_bank(r["bank_name"])):
            if (r.get("segment") == "premium"
                    and r.get("free_kind") in ("unconditional", "conditional", "paid")):
                conds = _jsonb(r.get("free_conditions")) or []
                thr = None
                for cnd in conds:
                    if not isinstance(cnd, dict):
                        continue
                    # порогом премиума считаем ОСТАТОК на счетах: обороты и
                    # покупки — другая природа обязательства, в один ряд с
                    # неснижаемым остатком их ставить нельзя
                    if cnd.get("type") in ("balance", "turnover") and cnd.get("threshold_rub"):
                        v = float(cnd["threshold_rub"])
                        thr = v if thr is None else min(thr, v)
                pslot = premium.setdefault(r["category"], {})
                prev = pslot.get(bkey(r))
                fee_ = (float(r["fee_service"]) if r.get("fee_service") is not None else None)
                cand = {"slug": r["bank_slug"], "name": r["bank_name"],
                        "is_sber": bool(r["is_sber"]), "title": r["title"],
                        "fee": fee_, "free_kind": r["free_kind"], "threshold": thr}
                # банк представляет САМОЕ МЯГКОЕ его премиальное предложение
                if prev is None or _prem_key(cand) < _prem_key(prev):
                    pslot[bkey(r)] = cand
            slot = free_by_bank.setdefault(r["category"], {})
            prev = slot.get(bkey(r))
            if prev is None or _FREE_RANK[r["free_kind"]] > _FREE_RANK[prev["free_kind"]]:
                slot[bkey(r)] = {
                    "free_kind": r["free_kind"],
                    "conditions": _jsonb(r.get("free_conditions")) or [],
                    "is_sber": bool(r["is_sber"]),
                }
        # тизер: минимальная ставка рекламная, полная стоимость много выше.
        # Медианный разрыв по рынку — ноль, поэтому 5 пп это уже сигнал.
        try:
            if (r.get("psk_min") is not None and r.get("rate_pct") is not None
                    and float(r["psk_min"]) - float(r["rate_pct"]) > 5):
                teaser[r["category"]] = teaser.get(r["category"], 0) + 1
        except (TypeError, ValueError):
            pass
        val = r.get(meta["metric"])
        psk_bad = False
        if val is None and meta["metric"] == "psk_min":
            # ПСК раскрыта не у всех — берём ставку, но помечаем, что сравнение
            # для этого банка идёт по рекламной границе
            val = r.get("rate_pct")
            if val is not None:
                psk_fallback[r["category"]] = psk_fallback.get(r["category"], 0) + 1
        elif val is not None and meta["metric"] == "psk_min":
            ref = r.get("rate_min") if r.get("rate_min") is not None else r.get("rate_pct")
            try:
                if ref is not None and float(val) < float(ref) - _PSK_TOL:
                    # ПСК ниже ставки — числа источника не согласованы; честнее
                    # сравнивать такой банк по его ставке, чем ставить лидером
                    val, psk_bad = ref, True
                    psk_mismatch[r["category"]] = psk_mismatch.get(r["category"], 0) + 1
            except (TypeError, ValueError):
                pass
        if val is not None and meta["metric"] == "rate_pct" and r.get("rate_kind") == "max":
            # «до 30%» — верхняя граница витрины агрегатора, а не ставка по
            # договору; в одном ранжире с обычными ставками она даёт фору
            upper_bound[r["category"]] = upper_bound.get(r["category"], 0) + 1
            continue
        if (val is not None and meta["metric"] == "fee_service"
                and _PROMO_PERIOD_RE.search(r.get("title") or "")):
            promo_period[r["category"]] = promo_period.get(r["category"], 0) + 1
            continue
        if val is None:
            # 113 дебетовых карт (треть рынка) не имели fee_service и просто
            # исчезали из сравнения — теперь это видимое число в паспорте выборки
            no_metric[r["category"]] = no_metric.get(r["category"], 0) + 1
            continue
        if cat_meta.is_non_bank(r["bank_name"]):
            non_bank[r["category"]] = non_bank.get(r["category"], 0) + 1
            continue                       # застройщик/сервис подбора — не банк
        if (r["category"] in ("deposit", "savings_account")
                and float(val) <= 0.01):
            # ставка вклада 0 — это не «худшее предложение рынка», а пустое
            # значение источника; в ранге такой оффер занижает позицию банка
            no_metric[r["category"]] = no_metric.get(r["category"], 0) + 1
            continue
        if cat_meta.is_subsidized(r["title"], r["category"], float(val), key_rate):
            # Господдержка (семейная/IT/военная/образовательный с субсидией):
            # ставка установлена государством и ОДИНАКОВА у всех банков —
            # ранжировать банки по ней бессмысленно и искажает картину
            # («Сбер #2 на рынке кредитов» из-за образовательного под 3%).
            subsidized[r["category"]] = subsidized.get(r["category"], 0) + 1
            continue
        if r.get("implausible_reason"):
            # Сторож усомнился в числе — в распределение, медиану и выбор
            # лидера оно не идёт. Проверка стоит ПОСЛЕ господдержки не случайно:
            # сторож считает подозрительной любую ставку сильно ниже ключевой,
            # и семейная ипотека под 5,8% при ключевой 14% попадает к нему как
            # «неправдоподобная». Это не ошибка данных, а госпрограмма, и у неё
            # своя причина отсева, иначе паспорт выборки объявил бы
            # сомнительными 72 честных ипотечных предложения.
            implausible[r["category"]] = implausible.get(r["category"], 0) + 1
            continue
        val = float(val)
        # Ранг считается ВНУТРИ сопоставимой группы. Раньше группировка шла
        # только по категории, и в одном ранжире оказывались новостройка и
        # машино-место, беззалоговый кредит и кредит под залог недвижимости,
        # классическая кредитка и карта рассрочки (Халва с грейсом 1825 дней
        # стояла лидером). Группа = (категория, сегмент, подсегмент).
        seg = r.get("segment") or "mass"
        sub = r.get("sub_segment") or "_"
        gkey = (r["category"], seg, sub)
        best = by_group.setdefault(gkey, {})
        lower = meta["metric_lower_is_better"]
        cur = best.get(bkey(r))
        # При РАВНОЙ метрике банк представляет оффер с лучшими условиями. У карт
        # это не придирка: десятки банков стоят на «0 руб./год», и если у банка
        # есть и безусловно бесплатная карта, и бесплатная «при остатке 2,5 млн»,
        # то без этого правила банк представляла та, что попалась первой, —
        # и доля «бесплатных без условий» на витрине зависела бы от порядка
        # обхода строк, а не от рынка.
        def _better(cur_):
            tie_ = (cur_ is not None and val == cur_["rate"]
                    and _FREE_RANK.get(r.get("free_kind"), -1)
                    > _FREE_RANK.get(cur_.get("free_kind"), -1))
            return (cur_ is None or tie_
                    or (val < cur_["rate"] if lower else val > cur_["rate"]))
        if not (_better(cur) or (r["category"] in _TERM_CATS and r.get("term_bucket") in _TERM_RU)):
            continue
        point = {
                "slug": r["bank_slug"], "name": r["bank_name"],
                "is_sber": bool(r["is_sber"]), "rate": val,
                "offer_id": r["offer_id"], "title": r["title"],
                "rate_kind": r["rate_kind"], "term_bucket": r["term_bucket"],
                # ставка отдельно от метрики: у кредиток метрика — грейс в днях,
                # а ПСК «от» нужна в подсказке рядом с ним
                "rate_pct": (float(r["rate_pct"]) if r["rate_pct"] is not None else None),
                "secondary": (float(r[meta["secondary"]])
                              if meta.get("secondary") and r.get(meta["secondary"]) is not None
                              else None),
                "segment": r.get("segment"), "sub_segment": r.get("sub_segment"),
                "rate_min": (float(r["rate_min"]) if r.get("rate_min") is not None else None),
                "rate_max": (float(r["rate_max"]) if r.get("rate_max") is not None else None),
                "psk_min": (float(r["psk_min"]) if r.get("psk_min") is not None else None),
                # смысл условий (см. normalizer/enrich_llm): чем именно куплен
                # ноль в цене и чем — минимальная ставка
                "free_kind": r.get("free_kind"),
                "free_conditions": _jsonb(r.get("free_conditions")),
                "attain": r.get("attain"),
                "rate_requires": _jsonb(r.get("rate_requires")) or [],
                "psk_mismatch": psk_bad,
                # Ставка вклада у самой границы сторожа (ключевая + 5 п.п.):
                # такое число прошло проверку, но это почти всегда промо на
                # первые месяцы или «новые деньги» — помечаем, а не верим молча
                "near_guard": bool(
                    key_rate is not None and r["category"] in ("deposit", "savings_account")
                    and val >= key_rate + 4),
            }
        if _better(cur):
            best[bkey(r)] = point
        tb = r.get("term_bucket")
        if r["category"] in _TERM_CATS and tb in _TERM_RU:
            tslot = by_term.setdefault((r["category"], seg, sub, tb), {})
            if _better(tslot.get(bkey(r))):
                tslot[bkey(r)] = point

    def _pct(sorted_vals: list[float], p: float) -> Optional[float]:
        if not sorted_vals:
            return None
        i = (len(sorted_vals) - 1) * p
        lo, hi = int(i), min(int(i) + 1, len(sorted_vals) - 1)
        return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (i - lo), 2)

    # Из групп собираем «главную» группу категории — самую массовую среди тех,
    # где вообще есть Сбер (иначе аудитор увидел бы ранг по нише из трёх
    # банков). Остальные группы отдаём отдельным списком: по ним считается
    # позиция в сопоставимом продукте.
    groups_by_cat: dict[str, list] = {}
    for (cid_, seg_, sub_), banks_ in by_group.items():
        groups_by_cat.setdefault(cid_, []).append((seg_, sub_, list(banks_.values())))
    for cid_ in groups_by_cat:
        # при равном размере распознанный вид продукта впереди «прочих»: иначе
        # главная группа ипотеки зависела бы от порядка обхода словаря
        groups_by_cat[cid_].sort(
            key=lambda g: (any(b["is_sber"] for b in g[2]), len(g[2]), g[1] != "_"),
            reverse=True)
    overall: dict[str, dict] = {}
    main_key: dict[str, tuple] = {}
    for cid_, gs in groups_by_cat.items():
        # Банк может быть в нескольких группах (у Сбера вклады есть в массовом,
        # пенсионном и молодёжном сегментах). В общий ранг категории берём его
        # ЛУЧШИЙ оффер, а не последний по порядку обхода: иначе позиция банка
        # определялась тем, в каком порядке перебирались группы.
        lower_ = (cat_meta.CAT_META.get(cid_) or {}).get("metric_lower_is_better")
        merged: dict = {}
        for _s, _u, bl in gs:
            for b in bl:
                cur_ = merged.get(_pkey(b))
                # то же правило, что и внутри группы: при равной метрике банк
                # представляет оффер с лучшими условиями, иначе доля
                # «бесплатных без условий» зависела бы от порядка групп
                tie_ = (cur_ is not None and b["rate"] == cur_["rate"]
                        and _FREE_RANK.get(b.get("free_kind"), -1)
                        > _FREE_RANK.get(cur_.get("free_kind"), -1))
                if cur_ is None or tie_ or (b["rate"] < cur_["rate"] if lower_
                                            else b["rate"] > cur_["rate"]):
                    merged[_pkey(b)] = b
        # Головной ранг категории — по ГЛАВНОЙ группе (самой крупной, где есть
        # Сбер), а слияние всех видов — только справкой. Раньше голову давало
        # слияние: «кредиты #20 из 93, 79-й перцентиль» получались по кредиту
        # под залог недвижимости, хотя среди кредитов наличными Сбер #15 из 44,
        # а среди прочих — #39 из 42 (аудит 03.10).
        # Если Сбер есть только в нишах меньше пяти банков, голова остаётся
        # слиянием: ранг по нише из трёх банков хуже, чем по всему рынку.
        overall[cid_] = merged
        main = next((g for g in gs if len(g[2]) >= 5 and any(b["is_sber"] for b in g[2])), None)
        if main:
            by_cat[cid_] = {_pkey(b): b for b in main[2]}
            main_key[cid_] = (main[0], main[1])
        else:
            by_cat[cid_] = merged

    def _pos(bl: list, sb_: dict, lower_: bool) -> dict:
        """Место банка в выборке: competition rank (равные делят место)."""
        rank_ = sum(1 for b in bl
                    if (b["rate"] < sb_["rate"] if lower_ else b["rate"] > sb_["rate"])) + 1
        return {"rank": rank_, "tied": sum(1 for b in bl if b["rate"] == sb_["rate"]),
                "percentile": round(100 * (len(bl) - rank_) / max(len(bl) - 1, 1))}

    out = []
    for c in cat_meta.CATEGORIES:
        cid = c["id"]
        banks = list(by_cat.get(cid, {}).values())
        if not banks:
            out.append({"category": cid, "label": c["label"],
                        "lower_is_better": c["metric_lower_is_better"],
                        "metric": c["metric"], "metric_label": c["metric_label"],
                        "metric_unit": c["metric_unit"],
                        "status": "no_data", "n_banks": 0})
            continue
        lower = c["metric_lower_is_better"]
        # [0] = лидер; при равных значениях — по имени, а не по порядку скана
        # (иначе «лидер» менялся бы между вызовами)
        banks.sort(key=lambda b: (b["rate"] if lower else -b["rate"], b.get("name") or ""))
        vals = sorted(b["rate"] for b in banks)
        sber = next((b for b in banks if b["is_sber"]), None)
        entry = {
            "category": cid, "label": c["label"], "lower_is_better": lower,
            "metric": c["metric"], "metric_label": c["metric_label"],
            "metric_unit": c["metric_unit"], "rate_label": c.get("rate_label"),
            "secondary": c.get("secondary"),
            "status": "ok", "n_banks": len(banks),
            "small_n": len(banks) < 5,
            "subsidized_excluded": subsidized.get(cid, 0),
            "no_metric": no_metric.get(cid, 0),
            "teaser": teaser.get(cid, 0),
            "psk_fallback": psk_fallback.get(cid, 0),
            "non_bank_excluded": non_bank.get(cid, 0),
            # Числа, отвергнутые сторожем правдоподобия. Отсев должен быть
            # виден: «медиана посчитана без 3 сомнительных ставок» — это часть
            # методики, а не деталь реализации.
            "implausible_excluded": implausible.get(cid, 0),
            "banks_total": len(seen_banks.get(cid, ())),
            # выбывшие считаются от слияния всех видов: банки других видов
            # продукта не «выбыли», они просто вне главной группы
            "banks_dropped": max(len(seen_banks.get(cid, ()))
                                 - len(overall.get(cid) or by_cat.get(cid) or {}), 0),
            "psk_mismatch": psk_mismatch.get(cid, 0),
            "promo_period_excluded": promo_period.get(cid, 0),
            "upper_bound_excluded": upper_bound.get(cid, 0),
            # сколько банков стоит ровно на лучшем значении: «#1» при 70 таких
            # банках означает не лидерство, а что метрика не различает игроков
            "at_best": sum(1 for b in banks if b["rate"] == banks[0]["rate"]),
            "points": banks,
            "median": _pct(vals, 0.5), "p25": _pct(vals, 0.25),
            "p75": _pct(vals, 0.75),
            "min": vals[0], "max": vals[-1],
            "leader": {k: banks[0][k] for k in ("slug", "name", "rate", "title")},
        }
        # позиция в СОПОСТАВИМЫХ группах: главный ответ для аудитора —
        # «где мы среди новостроек», а не «где мы среди всей ипотеки»
        kinds = any(sub_ != "_" for _s, sub_, _b in groups_by_cat.get(cid, []))
        mk = main_key.get(cid)
        comp = []
        for seg_, sub_, bl in groups_by_cat.get(cid, []):
            if len(bl) < 5:
                continue                 # ниша из трёх банков — ранг неустойчив
            sb_ = next((b for b in bl if b["is_sber"]), None)
            if not sb_:
                continue
            vals_ = sorted(b["rate"] for b in bl)
            rank_ = sum(1 for b in bl
                        if (b["rate"] < sb_["rate"] if lower else b["rate"] > sb_["rate"])) + 1
            comp.append({
                "segment": seg_, "sub_segment": None if sub_ == "_" else sub_,
                "label": _group_label(seg_, sub_, kinds), "main": (seg_, sub_) == mk,
                "n_banks": len(bl), "rank": rank_,
                "percentile": round(100 * (len(bl) - rank_) / max(len(bl) - 1, 1)),
                "value": sb_["rate"], "title": sb_["title"],
                "median": _pct(vals_, 0.5),
                "leader": min(vals_) if lower else max(vals_),
            })
        comp.sort(key=lambda x: -x["n_banks"])
        if comp:
            entry["comparable"] = comp[:4]
        # ПОЛНЫЙ разрез категории — по нему фронт даёт выбрать подвид продукта
        # и показывает ранг ВНУТРИ него. Без этого пользователь выбирал
        # «премиальные карты», а место видел по всей категории — «#1 из 145»
        # рядом с двадцатью семью премиальными карточками.
        groups_out = []
        for seg_, sub_, bl in groups_by_cat.get(cid, []):
            vals_ = sorted(b["rate"] for b in bl)
            sb_ = next((b for b in bl if b["is_sber"]), None)
            g = {"segment": seg_, "sub_segment": None if sub_ == "_" else sub_,
                 "label": _group_label(seg_, sub_, kinds), "main": (seg_, sub_) == mk,
                 "n_banks": len(bl),
                 "median": _pct(vals_, 0.5),
                 "leader": (vals_[0] if lower else vals_[-1]),
                 "min": vals_[0], "max": vals_[-1],
                 "at_best": sum(1 for v in vals_ if v == (vals_[0] if lower else vals_[-1])),
                 "small_n": len(bl) < 5}
            if sb_:
                rank_ = sum(1 for b in bl
                            if (b["rate"] < sb_["rate"] if lower
                                else b["rate"] > sb_["rate"])) + 1
                g["sber"] = {
                    "rank": rank_, "value": sb_["rate"], "title": sb_["title"],
                    "offer_id": sb_["offer_id"],
                    "tied": sum(1 for b in bl if b["rate"] == sb_["rate"]),
                    "percentile": round(100 * (len(bl) - rank_) / max(len(bl) - 1, 1)),
                    "gap_median": (round(sb_["rate"] - g["median"], 2)
                                   if g["median"] is not None else None),
                    "gap_leader": round(sb_["rate"] - g["leader"], 2),
                }
            groups_out.append(g)
        if groups_out:
            entry["groups"] = sorted(groups_out, key=lambda x: -x["n_banks"])
        # Метрика вырождена, если на лучшем значении стоит больше трети рынка:
        # «#1 из 140» при 115 банках на нуле — не лидерство, а отсутствие
        # сигнала, и показывать такой ранг как факт нельзя (аудит 11.08.2026).
        entry["degenerate"] = bool(entry["at_best"] / max(len(banks), 1) > 0.3)
        if mk:
            entry["main_group"] = {"segment": mk[0],
                                   "sub_segment": None if mk[1] == "_" else mk[1],
                                   "label": _group_label(mk[0], mk[1], kinds),
                                   "n_groups": len(groups_by_cat.get(cid, []))}
        # Слияние всех видов — справкой: «по всем видам кредитов #20 из 93».
        ov_ = list((overall.get(cid) or {}).values())
        sb_ov = next((b for b in ov_ if b["is_sber"]), None)
        if sb_ov and mk and len(ov_) > len(banks):
            entry["overall"] = {"n_banks": len(ov_), "value": sb_ov["rate"],
                                "title": sb_ov["title"], **_pos(ov_, sb_ov, lower)}
        # Позиция по окнам срока внутри главной группы. «Сбер #1 из 133 по
        # вкладам» держался на одном 3-месячном промо 19%, а на сроке от года
        # картина другая; ранг вклада без срока — смесь разных вопросов.
        if cid in _TERM_CATS and mk:
            terms_ = []
            for tb in _TERM_RU:
                bl = list((by_term.get((cid, mk[0], mk[1], tb)) or {}).values())
                sb_t = next((b for b in bl if b["is_sber"]), None)
                if len(bl) < 5:
                    continue
                vals_t = sorted(b["rate"] for b in bl)
                t = {"term": tb, "label": _TERM_RU[tb], "n_banks": len(bl),
                     "median": _pct(vals_t, 0.5),
                     "leader": vals_t[0] if lower else vals_t[-1]}
                if sb_t:
                    t.update({"value": sb_t["rate"], "title": sb_t["title"],
                              "near_guard": sb_t.get("near_guard"),
                              **_pos(bl, sb_t, lower)})
                terms_.append(t)
            if terms_:
                entry["by_term"] = terms_
        # ── чем куплено лучшее значение ──────────────────────────────────
        # Цена обслуживания карты вырождена: 124 банка из 163 стоят на нуле.
        # Но у одних ноль безусловный, у других — «при остатке 2,5 млн руб.»
        # (ВТБ Привилегия) или «при неснижаемом остатке 100 тыс.» (Т-Банк).
        # Разбор берём из offer_enrichment; долю покрытия отдаём честно —
        # пока обогащена половина рынка, вывод «мы среди безусловно
        # бесплатных» подписывается числом, на скольких он посчитан.
        known = free_by_bank.get(cid, {})
        if cid in ("card_debit", "card_credit") and known:
            mine = next((v for v in known.values() if v["is_sber"]), None)
            entry["free_split"] = {
                "covered": len(known), "of": len(seen_banks.get(cid, ())),
                "unconditional": sum(1 for v in known.values()
                                     if v["free_kind"] == "unconditional"),
                "conditional": sum(1 for v in known.values()
                                   if v["free_kind"] == "conditional"),
                "paid": sum(1 for v in known.values() if v["free_kind"] == "paid"),
                "sber": (mine or {}).get("free_kind"),
                "sber_conditions": (mine or {}).get("conditions") or [],
            }
        prem = premium.get(cid, {})
        if cid in ("card_debit", "card_credit") and len(prem) >= 5:
            thrs = sorted(p["threshold"] for p in prem.values()
                          if p.get("threshold") is not None)
            mine = next((p for p in prem.values() if p["is_sber"]), None)
            block = {
                "n_banks": len(prem),
                "unconditional": sum(1 for p in prem.values()
                                     if p["free_kind"] == "unconditional"),
                "with_threshold": len(thrs),
                "median_threshold": (_pct(thrs, 0.5) if thrs else None),
                "min_threshold": (thrs[0] if thrs else None),
                "max_threshold": (thrs[-1] if thrs else None),
                # самые жёсткие пороги рынка — их аудитор и хочет видеть рядом
                "hardest": sorted(
                    [{"name": p["name"], "threshold": p["threshold"], "title": p["title"]}
                     for p in prem.values() if p.get("threshold") is not None],
                    key=lambda x: -x["threshold"])[:3],
            }
            if mine:
                block["sber"] = mine
                if mine.get("threshold") is not None and thrs:
                    block["sber_rank"] = sum(1 for t in thrs if t < mine["threshold"]) + 1
            entry["premium"] = block
        # Минимальная ставка кредита часто достижима не всем: у Сбера «от
        # 18,4 проц.» — строка «для зарплатных клиентов», общая ставка 20,4.
        # Сравнивать банк по такой границе с банком без оговорок нельзя.
        att = [b for b in banks if b.get("attain") in ("broad", "narrow", "promo_only")]
        if cid in ("credit", "auto_loan", "mortgage") and att:
            # Чем именно куплена минимальная ставка. Без этой раскладки число
            # «нужны условия: 38» вводит в заблуждение: в кредитах под залог
            # залог — свойство продукта, а не барьер, и смотреть надо на долю
            # страховки и зарплатного проекта.
            req_freq: dict[str, int] = {}
            for b in att:
                for x in (b.get("rate_requires") or []):
                    req_freq[x] = req_freq.get(x, 0) + 1
            entry["attainability"] = {
                "covered": len(att), "of": len(banks),
                "broad": sum(1 for b in att if b["attain"] == "broad"),
                "narrow": sum(1 for b in att if b["attain"] == "narrow"),
                "promo_only": sum(1 for b in att if b["attain"] == "promo_only"),
                "leader": banks[0].get("attain"),
                "leader_requires": banks[0].get("rate_requires") or [],
                "sber": (sber or {}).get("attain"),
                "sber_requires": (sber or {}).get("rate_requires") or [],
                "top_requires": sorted(req_freq.items(), key=lambda kv: -kv[1])[:3],
            }
        if sber:
            # ранг с учётом РАВНЫХ значений: 91 карта с «0 ₽/год» — это один
            # уровень, а не 91 разных мест (иначе Сбер выглядел «#39» с лучшей
            # из возможных цен). Классический competition rank (1,1,3…).
            rank = sum(1 for b in banks
                       if (b["rate"] < sber["rate"] if lower
                           else b["rate"] > sber["rate"])) + 1
            n_tied = sum(1 for b in banks if b["rate"] == sber["rate"])
            entry["sber"] = {**sber, "rank": rank, "tied": n_tied,
                             # перцентиль честнее ранга: «#1 из 125» при 70
                             # одинаковых значениях вводит в заблуждение
                             "percentile": round(100 * (len(banks) - rank) / max(len(banks) - 1, 1)),
                             "tied_share": round(n_tied / max(len(banks), 1), 2),
                             "gap_leader": round(sber["rate"] - banks[0]["rate"], 2),
                             "gap_median": round(sber["rate"] - entry["median"], 2),
                             # доля рынка, которую Сбер опережает (1.0 = лидер)
                             "beats_share": round(1 - (rank - 1) / max(len(banks) - 1, 1), 2)}
        out.append(entry)
    return {"term": term, "categories": out}


# требования к минимальной ставке — по-русски (совпадает со словарём фронта)
_REQ_RU = {"payroll": "зарплатный проект", "insurance": "страхование",
           "new_client": "новый клиент", "online": "онлайн-заявка",
           "promo_period": "акция или первый период",
           "category_spend": "траты в категориях", "large_amount": "крупная сумма",
           "collateral": "залог", "subsidy": "господдержка",
           "other": "особые условия"}


def market_as_of():
    """День, когда витрина «Рынок» обновлялась в последний раз.

    У предложения своя дата — valid_from: с какого дня действуют его нынешние
    условия. Это не дата сбора: вклад с неизменной ставкой носит её неделями.
    Дата самой витрины — самая поздняя смена условий среди действующих строк."""
    return scalar("SELECT max(valid_from) FROM product_terms WHERE valid_to IS NULL")


@app.get("/api/market/verdict")
def market_verdict(term: Optional[str] = None):
    """Ответ вкладки за НОЛЬ кликов: где мы отстаём и что с этим делать.

    Считается детерминированными правилами поверх атласа — никакого LLM: число
    в аудиторском выводе должно быть воспроизводимо. Отдаём и прозу, и разбор
    по категориям, чтобы фронт мог рисовать светофор.
    """
    atlas = market_atlas(term=term)
    cats = [c for c in atlas["categories"] if c.get("status") == "ok" and c.get("sber")]
    cells, weak, strong = [], [], []
    for c in cats:
        sb = c["sber"]
        pct = sb.get("percentile")
        degenerate = bool(c.get("degenerate"))
        gap = sb.get("gap_median")
        cell = {
            "category": c["category"], "label": c["label"],
            "percentile": pct, "rank": sb.get("rank"), "n_banks": c["n_banks"],
            "tied": sb.get("tied"), "tied_share": sb.get("tied_share"),
            "gap_median": gap, "gap_leader": sb.get("gap_leader"),
            "metric_label": c["metric_label"], "metric_unit": c["metric_unit"],
            "gap_unit": (" п.п." if c["metric_unit"].strip() == "%" else c["metric_unit"]),
            "value": sb.get("rate"), "title": sb.get("title"),
            "lower_is_better": c["lower_is_better"],
            # разбор условий (offer_enrichment): чем куплен ноль в цене и
            # кому доступна минимальная ставка
            "free_split": c.get("free_split"),
            "attainability": c.get("attainability"),
            # доверие к выборке: по этим числам фронт рисует бейджи
            "no_metric": c.get("no_metric", 0),
            "subsidized_excluded": c.get("subsidized_excluded", 0),
            "implausible_excluded": c.get("implausible_excluded", 0),
            "at_best": c.get("at_best", 0), "small_n": c.get("small_n", False),
            "teaser": c.get("teaser", 0), "banks_dropped": c.get("banks_dropped", 0),
            "degenerate": degenerate,
            "psk_fallback": c.get("psk_fallback", 0),
            # позиция внутри сопоставимого продукта — честнее общей по категории
            "comparable": c.get("comparable") or [],
            # голова — главная группа; слияние всех видов и окна срока справкой
            "group_label": (c.get("main_group") or {}).get("label"),
            "overall": c.get("overall"),
            "by_term": c.get("by_term") or [],
            "term": sb.get("term_bucket"),
            "near_guard": bool(sb.get("near_guard")),
            "psk_mismatch": c.get("psk_mismatch", 0),
            "promo_period_excluded": c.get("promo_period_excluded", 0),
            "upper_bound_excluded": c.get("upper_bound_excluded", 0),
        }
        cells.append(cell)
        # из выводов исключаем категории, где метрика не различает банки:
        # утверждать «отстаём» или «лидируем» по такой метрике нельзя
        if degenerate:
            continue
        if pct is not None and pct < 40:
            weak.append(cell)
        elif pct is not None and pct >= 75:
            strong.append(cell)
    # самое острое — наверх: сначала по перцентилю, при равенстве по разрыву
    weak.sort(key=lambda x: (x["percentile"] or 0, -abs(x["gap_median"] or 0)))
    cells.sort(key=lambda x: (bool(x.get("degenerate")),
                              x["percentile"] if x["percentile"] is not None else 999))

    def _ru(v, dg: int = 2) -> str:
        """Число по-русски: запятая, не больше dg знаков, без хвостовых нулей
        (было «23.305%» и «3.79 пп» рядом с «23,31%» на остальных вкладках)."""
        if v is None:
            return "—"
        t = f"{round(float(v), dg):.{dg}f}".rstrip("0").rstrip(".")
        return t.replace(".", ",")

    def _phrase(c: dict) -> str:
        unit = c["metric_unit"]
        # разрыв между ДВУМЯ ставками измеряется в процентных пунктах, а не в
        # процентах: «хуже на 4.4 проц.» звучит как относительная разница и в
        # аудиторской формулировке это ошибка
        gap_unit = " п.п." if unit.strip() == "%" else unit
        val = c["value"]
        gap = c["gap_median"]
        worse = "хуже" if (gap or 0) * (1 if c["lower_is_better"] else -1) > 0 else "лучше"
        # вид продукта в скобках: ранг посчитан внутри него, а не по смеси видов
        grp = c.get("group_label")
        what = c["label"].lower() + (f' ({grp})' if grp and grp != "массовые" else "")
        return (f'{what}: {_ru(val)}{unit} против медианы рынка '
                f'{_ru((val or 0) - (gap or 0))}{unit} — '
                f'{worse} на {_ru(abs(gap or 0))}{gap_unit}, место {c["rank"]} из {c["n_banks"]}')

    if weak:
        lead = "Отстаём — " + "; ".join(_phrase(c) for c in weak[:2]) + "."
    elif cells:
        # Явных провалов нет — но вкладка всё равно обязана дать фокус внимания:
        # называем самую слабую позицию, иначе аудитор уходит без вывода.
        worst = cells[0]
        tail = ""
        if strong:
            tail = " Сильнее всего — " + _phrase(strong[-1]) + "."
        lead = ("Слабых позиций нет. Ближе всего к рынку — "
                + _phrase(worst) + "." + tail)
    else:
        lead = "Сравнивать нечем: ни в одной категории нет сопоставимой метрики."
    # честная оговорка о качестве выборки — сразу в вердикте, а не мелким шрифтом
    doubts = []
    # Лучшее значение Сбера может держаться на одном сроке: вклад на 3 месяца
    # под 19% и вклад на год — разные продукты. Если место в окнах срока
    # расходится с головным больше чем на треть рынка, говорим об этом прямо.
    for c in cells:
        bt = [t for t in c.get("by_term") or [] if t.get("rank") is not None]
        if len(bt) < 2 or c.get("degenerate"):
            continue
        spread = max(t["percentile"] for t in bt) - min(t["percentile"] for t in bt)
        if spread >= 30:
            doubts.append(f'в «{c["label"].lower()}» место зависит от срока: '
                          + ", ".join(f'{t["label"]} — {t["rank"]} из {t["n_banks"]}' for t in bt))
            break
    ng = next((c for c in cells if c.get("near_guard")), None)
    if ng:
        doubts.append(f'лучшая ставка Сбера в «{ng["label"].lower()}» ({_ru(ng["value"])}%, '
                      f'«{ng["title"]}») у самой границы проверки правдоподобия — это почти '
                      f'всегда промо на первые месяцы или «новые деньги», условия источник не раскрывает')
    pm = max(cells, key=lambda c: c.get("psk_mismatch", 0)) if cells else None
    if pm and pm.get("psk_mismatch", 0) >= 5:
        doubts.append(f'у {pm["psk_mismatch"]} предложений в «{pm["label"].lower()}» ПСК ниже их '
                      f'же ставки — числа источника не согласованы, такие сравниваем по ставке')
    deg = [c for c in cells if c.get("degenerate")]
    if deg:
        d0 = deg[0]
        doubts.append(f'в «{d0["label"].lower()}» ранг не показываем: на лучшем '
                      f'значении стоит {d0["at_best"]} банков из {d0["n_banks"]} — '
                      f'метрика их не различает')
    # Вырожденную метрику цены разбирает смысл условий: там, где ранга нет,
    # аудитору всё равно нужен ответ «сколько банков бесплатны по-настоящему».
    fs = next((c for c in cells if (c.get("free_split") or {}).get("covered", 0) >= 5), None)
    if fs:
        f = fs["free_split"]
        mine = {"unconditional": "у нас — без условий",
                "conditional": "у нас — при условии",
                "paid": "у нас — платно"}.get(f.get("sber"))
        doubts.append(f'в категории «{fs["label"].lower()}» бесплатны без условий '
                      f'{f["unconditional"]} банков из {f["covered"]} разобранных'
                      + (f'; {mine}' if mine else ""))
    at = next((c for c in cells
               if (c.get("attainability") or {}).get("covered", 0) >= 5
               and (c.get("attainability") or {}).get("leader") in ("narrow", "promo_only")), None)
    if at:
        a = at["attainability"]
        req = ", ".join(_REQ_RU.get(x, x) for x in (a.get("leader_requires") or []))
        doubts.append(f'лидер категории «{at["label"].lower()}» показывает минимальную ставку '
                      f'{"только по акции" if a["leader"] == "promo_only" else "не всем"}'
                      + (f' ({req})' if req else "")
                      + ' — сравнение с ним по нижней границе завышает разрыв')
    tsr = max(cells, key=lambda c: c.get("teaser", 0)) if cells else None
    if tsr and tsr.get("teaser", 0) >= 5:
        doubts.append(f'в «{tsr["label"].lower()}» у {tsr["teaser"]} предложений полная '
                      f'стоимость выше заявленной ставки более чем на 5 п.п. — '
                      f'рекламная «ставка от» завышает их позицию')
    tie = next((c for c in cells if (c["tied"] or 0) > 1
                and (c["tied_share"] or 0) > 0.2), None)
    if tie:
        doubts.append(f'в категории «{tie["label"].lower()}» с нами наравне '
                      f'{tie["tied"]} банков — метрика их не различает')
    nm = max(cells, key=lambda c: c["no_metric"]) if cells else None
    if nm and nm["no_metric"] >= 20:
        doubts.append(f'у {nm["no_metric"]} предложений в «{nm["label"].lower()}» '
                      f'метрика не заполнена — они вне сравнения')
    sub = max(cells, key=lambda c: c["subsidized_excluded"]) if cells else None
    if sub and sub["subsidized_excluded"] >= 10:
        doubts.append(f'{sub["subsidized_excluded"]} льготных программ в '
                      f'«{sub["label"].lower()}» исключены: ставка там установлена '
                      f'государством и у всех одинакова')
    return {"term": term, "lead": lead, "cells": cells,
            "weak": [c["category"] for c in weak],
            "doubts": doubts,
            "as_of": market_as_of()}


# Оффер с текущими условиями без фильтра is_active (досье и снимок для дела)
_OFFER_ANY_SQL = """
    SELECT b.slug AS bank_slug, b.name AS bank_name, b.is_sber, o.offer_id, o.category,
           o.title, o.url, o.primary_source, o.segment, o.sub_segment, o.is_active,
           t.rate_pct, t.rate_kind, t.currency, t.amount_min, t.amount_max,
           t.term_months_min, t.term_months_max, t.fee_open, t.fee_service, t.grace_days,
           t.cashback_pct, t.early_withdraw, t.capitalization, t.replenishable,
           t.conditions, t.valid_from, t.raw, t.rate_min, t.rate_max, t.psk_min, t.psk_max
      FROM product_offer o JOIN bank b USING (bank_id)
      JOIN product_terms t ON t.offer_id = o.offer_id AND t.valid_to IS NULL
     WHERE o.offer_id = :o
     ORDER BY t.valid_from DESC LIMIT 1"""


@app.get("/api/market/offer/{offer_id}/history")
def market_offer_history(offer_id: int):
    """Досье оффера: паспорт текущих условий + SCD2-ряд ставки + диффы."""
    cur = q("SELECT * FROM v_market_rub_offer WHERE offer_id = :o", {"o": offer_id})
    if not cur:                       # оффер вне витрины — показываем как есть
        cur = q("SELECT * FROM v_offer_current WHERE offer_id = :o", {"o": offer_id})
    if not cur:
        # Снят с витрины (протух, старый ключ тарифа РКО): обе вью фильтруют
        # is_active, и досье — в том числе из «Аудит-дел» — отвечало 404.
        cur = q(_OFFER_ANY_SQL, {"o": offer_id})
    # ряд ставки — только в выдаче текущей версии: иначе смена выдачи рисует пилу
    versions = q("""
        WITH c AS (SELECT raw->'filter_context' AS fc FROM product_terms
                    WHERE offer_id = :o AND valid_to IS NULL
                    ORDER BY valid_from DESC LIMIT 1)
        SELECT t.rate_pct, t.valid_from, t.valid_to
          FROM product_terms t LEFT JOIN c ON true
         WHERE t.offer_id = :o
           AND (c.fc IS NULL OR t.raw->'filter_context' IS NULL
                OR t.raw->'filter_context' = c.fc)
         ORDER BY t.valid_from
    """, {"o": offer_id})
    # откаты — по всей истории оффера (дёшево: один оффер), иначе старая «пила»
    # за окном снова видна
    changes = q(f"""
        SELECT ch.change_id, ch.changed_at, ch.diff FROM change_history ch
          {_CTX_JOIN_SQL}
         WHERE ch.offer_id = :o AND {_SAME_CTX_SQL}
           AND ch.change_id NOT IN ({_revert_ids_sql("c.offer_id = :o")})
         ORDER BY ch.changed_at DESC, ch.change_id DESC LIMIT 60
    """, {"o": offer_id, "rev_days": 3650})
    for ch in changes:
        f, t = _parse_rate_move(ch.get("diff"))
        ch["rate_from"], ch["rate_to"] = f, t
        ch["rate_delta"] = round(t - f, 4) if f is not None and t is not None else None
    if not cur:
        raise HTTPException(404, "Оффер не найден")
    return {"offer": cur[0], "rate_series": versions, "changes": changes}

@app.get("/api/market/categories")
def market_categories():
    return q("""
        SELECT category, count(*) total,
               count(*) FILTER (WHERE is_sber) sber_count,
               round(avg(rate_pct),2) avg_rate,
               round(max(rate_pct),2) max_rate
          FROM v_offer_current
         GROUP BY category ORDER BY total DESC
    """)


# ── sber vs market ────────────────────────────────────────────────────────────

@app.get("/api/sber-vs-market")
def sber_vs_market():
    return q("SELECT * FROM v_sber_vs_market ORDER BY category")

@app.get("/api/sber-vs-market/top")
def sber_vs_market_top():
    # Топ-5 + лучшая строка Сбера с его ФАКТИЧЕСКИМ рангом (фидбек аналитиков:
    # «Сбер не подсвечен» — он просто не попадал в топ-5 по ставке)
    return q("""
        SELECT * FROM (
            SELECT bank_name, bank_slug, is_sber, category, title,
                   rate_pct, term_months_min, amount_min, rk
              FROM v_offer_top_by_rate WHERE rk <= 5
        ) a
        UNION ALL
        SELECT * FROM (
            SELECT DISTINCT ON (category)
                   bank_name, bank_slug, is_sber, category, title,
                   rate_pct, term_months_min, amount_min, rk
              FROM v_offer_top_by_rate
             WHERE is_sber AND rk > 5
             ORDER BY category, rk
        ) b
        ORDER BY category, rk
    """)


# ── reviews ───────────────────────────────────────────────────────────────────

@app.get("/api/reviews/topics")
def reviews_topics(bank_slug: Optional[str] = None):
    if bank_slug:
        return q("""
            SELECT rt.topic, count(*) n, round(avg(r.rating),2) avg_rating
              FROM review r JOIN bank b USING(bank_id)
              JOIN review_topic rt USING(review_id)
             WHERE b.slug = :s
             GROUP BY rt.topic ORDER BY n DESC
        """, {"s": bank_slug})
    return q("SELECT bank_slug, bank_name, topic, n, avg_rating FROM v_review_topics ORDER BY n DESC")


# ── reviews dashboard (риск-радар поверх корпуса banki.ru ~390к) ────────────
def _rd():
    from ..rag import reviews_dash
    return reviews_dash


# Период вкладки: p=7d|30d|90d|180d|365d|mtd|qtd|ytd|all или from/to (даты
# включительно), cmp=prev|yoy|none. Старый days=N — «последние N дней» (ссылки
# с «Обзора», закладки, прежний фронт в кэше браузера). У срезов («Зарплатные
# проекты» и др.) данные начинаются с их разметки — период и сравнение режутся по ней.
def _review_period(product: Optional[str] = None, p: Optional[str] = None,
                   date_from: Optional[str] = Query(None, alias="from"),
                   date_to: Optional[str] = Query(None, alias="to"),
                   cmp: Optional[str] = None, days: Optional[int] = None):
    from ..rag import review_period
    return review_period.from_request(p, date_from, date_to, cmp, days,
                                      data_start=_rd().data_start_for(product or None))


def _review_period_opt(product: Optional[str] = None, p: Optional[str] = None,
                       date_from: Optional[str] = Query(None, alias="from"),
                       date_to: Optional[str] = Query(None, alias="to"),
                       cmp: Optional[str] = None, days: Optional[int] = None):
    """То же для ленты и выгрузки: без параметров периода — весь корпус."""
    if not (p or date_from or days):
        return None
    return _review_period(product, p, date_from, date_to, cmp, days)

@app.get("/api/reviews/banks")
def reviews_banks():
    return {"items": _rd().banks()}

@app.get("/api/reviews/overview")
def reviews_overview(bank: str = "Сбербанк", product: Optional[str] = None,
                     per=Depends(_review_period),
                     user: CurrentUser = Depends(get_current_user)):
    # выбор НЕдефолтного среза — сигнал интереса (этап A): дефолтный заход
    # (Сбербанк без продукта) профиль не двигает, якорь и так у всех
    if product or (bank and bank != "Сбербанк"):
        # направление 'dir:<код>' — его название: по служебному коду темы не найти
        from .. import directions as _dirs
        d = _dirs.by_product_param(product)
        userdata.update_interests_from_signal(
            user.username, text_=f"{bank if bank != 'Сбербанк' else ''} {d.name if d else product or ''}",
            products=[d.topic] if d else None, weight=0.3)
    return _rd().overview(bank, product or None, period=per) or {}

@app.get("/api/reviews/trend")
def reviews_trend(bank: str = "Сбербанк", product: Optional[str] = None, basis: str = "pub",
                  months: int = 14):
    # basis=event — по дате самого события, а не отзыва (режим динамики);
    # months — график расширяется, когда выбранный период старше 14 месяцев
    return _rd().trend(bank, product or None, months=max(6, min(int(months), 36)),
                       basis="event" if basis == "event" else "pub") or {}

@app.get("/api/reviews/themes")
def reviews_themes(bank: str = "Сбербанк", product: Optional[str] = None,
                   per=Depends(_review_period)):
    # Период приходит из того же переключателя, что и у KPI. Раньше эндпоинт
    # его не объявлял, панель считалась по зашитым 90 дням при любом выборе —
    # отсюда «за квартал, за год и за всё время выводится одно и то же».
    return _rd().themes(bank, product or None, period=per) or {}

@app.get("/api/reviews/vs-market")
def reviews_vs_market(bank: str = "Сбербанк", product: Optional[str] = None,
                      per=Depends(_review_period)):
    return _rd().vs_market(bank, product or None, period=per) or {}

@app.get("/api/reviews/issue-index")
def reviews_issue_index(bank: str = "Сбербанк", product: Optional[str] = None,
                        per=Depends(_review_period)):
    """Где структура жалоб банка значимо отличается от остального рынка."""
    return _rd().issue_index(bank, product or None, period=per) or {}

@app.get("/api/reviews/risk-flags")
def reviews_risk_flags(bank: str = "Сбербанк", product: Optional[str] = None,
                       per=Depends(_review_period)):
    """Признаки риска из разметки: адресаты эскалации, уязвимые клиенты, практики."""
    return _rd().risk_flags(bank, product or None, period=per) or {}

@app.get("/api/reviews/changes")
def reviews_changes(bank: str = "Сбербанк", product: Optional[str] = None,
                    per=Depends(_review_period)):
    """Шапка «что изменилось»: только значимые изменения к прошлому периоду."""
    return _rd().changes(bank, product or None, period=per) or {}

@app.get("/api/reviews/daily")
def reviews_daily(bank: str = "Сбербанк", product: Optional[str] = None):
    """Жалобы по дням с начала данных — календарь выбора периода."""
    return _rd().daily(bank, product or None) or {}

def _rw():
    from ..rag import reviews_work
    return reviews_work


@app.get("/api/reviews/clusters")
def reviews_clusters(bank: str = "Сбербанк", product: Optional[str] = None,
                     per=Depends(_review_period),
                     theme: Optional[str] = None, flag: Optional[str] = None,
                     city: Optional[str] = None, source: Optional[str] = None, esc: int = 0,
                     month: Optional[str] = None):
    """Похожие жалобы группами — с теми же фильтрами, что у ленты (month=sig:… —
    неделя всплеска)."""
    return _rw().clusters(bank, product or None, per.days, theme or None, flag or None,
                          city or None, source or None, bool(esc), period=per,
                          month=month or None) or {}


@app.get("/api/reviews/stories")
def reviews_stories(bank: str = "Сбербанк", product: Optional[str] = None,
                    per=Depends(_review_period)):
    """«Сюжеты» банка (rag/review_stories.list_stories): устойчивые группы похожих
    историй с названием, значками за две недели и жалобами окна. Считаются раз в
    сутки за 90 дней — окно вкладки длиннее берёт только то, что в этих сюжетах."""
    from ..rag import review_stories as rs
    bc = _rd().resolve_bank(bank)
    if not bc:
        return {"items": [], "error": "unknown_bank"}
    b = per.binds()                       # окно выбранного периода, наивное МСК
    meta: dict = {}
    try:
        items = rs.list_stories(bc, product=product or None, limit=40, t0=b["t0"], t1=b["t1"],
                                _meta=meta)
    except Exception as e:  # noqa: BLE001 — сбой — не «сюжетов нет»
        log.warning("reviews_stories: %s", e)
        return {"items": [], "error": "failed"}
    return {"items": items, "total": meta.get("total", len(items)), "period": per.info()}


@app.get("/api/reviews/story-signals")
def reviews_story_signals(bank: str = "Сбербанк", product: Optional[str] = None):
    """Сюжеты, выросшие за неделю сигнала сверх своей нормы (то же правило V6, что у
    проблем), и та же история у рынка за неделю."""
    from ..rag import review_stories as rs
    rd = _rd()
    bc = rd.resolve_bank(bank)
    if not bc:
        return {"items": [], "error": "unknown_bank"}
    try:
        items = rd._cached(f"story_sig:{bc}:{product}",
                           lambda: rs.story_signals(bc, product=product or None), ttl=900)
    except Exception as e:  # noqa: BLE001
        log.warning("reviews_story_signals: %s", e)
        return {"items": [], "error": "failed"}
    return {"items": items}


@app.get("/api/reviews/stories/{story_id}/events")
def reviews_story_events(story_id: int):
    """Журнал сюжета человеческими словами: появился, вырос, слился, затих."""
    from ..rag import review_stories as rs
    try:
        return {"items": rs.story_events(story_id, limit=60)}
    except Exception as e:  # noqa: BLE001
        log.warning("reviews_story_events: %s", e)
        return {"items": [], "error": "failed"}


class ReviewUrls(BaseModel):
    urls: list[str]


@app.post("/api/reviews/by-urls")
def reviews_by_urls(req: ReviewUrls):
    """Карточки жалоб по списку ссылок — группа, снимок сигнала."""
    return {"items": _rw().reviews_by_urls(req.urls)}


@app.get("/api/reviews/similar")
def reviews_similar(url: str, limit: int = 3):
    """Похожие жалобы для читалки: тот же банк и главная проблема, близкое изложение."""
    return {"items": _rw().similar(url, max(1, min(limit, 6)))}


@app.get("/api/reviews/signal-journal")
def reviews_signal_journal(bank: str = "Сбербанк", product: Optional[str] = None,
                           days: int = 180):
    return _rw().journal(bank, product or None, days) or {}


@app.get("/api/reviews/signal-journal/{signal_id}/reviews")
def reviews_signal_reviews(signal_id: int):
    """Снимок жалоб, из которых сложился сигнал, — на момент пика."""
    rw = _rw()
    return {"items": rw.reviews_by_urls(rw.journal_urls(signal_id))}


class Verdict(BaseModel):
    verdict: Optional[str] = None
    note: Optional[str] = None


@app.post("/api/reviews/signal-journal/{signal_id}/verdict")
def reviews_signal_verdict(signal_id: int, req: Verdict,
                           user: CurrentUser = Depends(get_current_user)):
    if not _rw().set_verdict(signal_id, req.verdict or None, user.username, req.note):
        raise HTTPException(400, "отметка не сохранилась")
    return {"ok": True}


class SliceFlagIn(BaseModel):
    url: str
    key: str
    note: Optional[str] = None


@app.post("/api/reviews/slice-flag")
def reviews_slice_flag(req: SliceFlagIn, user: CurrentUser = Depends(get_current_user)):
    """«Не относится к срезу» — отметка аудитора. Срез снимается после проверки
    командой, а не сразу: один клик не должен менять числа у всех."""
    from ..rag import review_slices as rs
    if not rs.flag(req.url, req.key, user.username, req.note):
        raise HTTPException(400, "жалоба не найдена в этом срезе")
    try:
        from . import inbox
        inbox.notify_team("team_slice", actor=user.username, link="#pulse?tab=inbox&view=flags",
                          ref={"label": rs.LABELS.get(req.key, req.key)})
    except Exception:  # noqa: BLE001 — отметка уже сохранена
        log.warning("срезы: команда не уведомлена об отметке", exc_info=True)
    return {"ok": True}


@app.get("/api/reviews/slice-flags")
def reviews_slice_flags(user: CurrentUser = Depends(get_current_user)):
    """Отметки «не относится», ждущие решения, — только команде."""
    if user.username not in _inbox_team():
        raise HTTPException(403, "только команде AuditLens")
    from ..rag import review_slices as rs
    return {"items": rs.open_flags()}


class SliceDecisionIn(BaseModel):
    decision: str


@app.post("/api/reviews/slice-flags/{fid}")
def reviews_slice_decide(fid: int, req: SliceDecisionIn, user: CurrentUser = Depends(get_current_user)):
    if user.username not in _inbox_team():
        raise HTTPException(403, "только команде AuditLens")
    from ..rag import review_slices as rs
    got = rs.decide_flag(fid, req.decision, user.username)
    if not got:
        raise HTTPException(400, "отметка не найдена или решение неизвестно")
    if got.get("already"):
        raise HTTPException(409, "по этой отметке уже приняли решение")
    return got


class ReviewSub(BaseModel):
    bank: str
    product: Optional[str] = None


@app.get("/api/reviews/subscriptions")
def reviews_subs(user: CurrentUser = Depends(get_current_user)):
    """Подписки на сигналы с текущим состоянием — для «Для вас»."""
    return {"items": _rw().subs_status(user.username)}


@app.get("/api/reviews/subscription")
def reviews_sub_get(bank: str = "Сбербанк", product: Optional[str] = None,
                    user: CurrentUser = Depends(get_current_user)):
    return {"subscribed": _rw().is_subscribed(user.username, bank, product or None)}


@app.post("/api/reviews/subscription")
def reviews_sub_add(req: ReviewSub, user: CurrentUser = Depends(get_current_user)):
    if not _rw().subs_add(user.username, req.bank, req.product or None):
        raise HTTPException(400, "банк не найден")
    return {"subscribed": True}


@app.delete("/api/reviews/subscription")
def reviews_sub_del(bank: str, product: Optional[str] = None,
                    user: CurrentUser = Depends(get_current_user)):
    _rw().subs_del(user.username, bank, product or None)
    return {"subscribed": False}


@app.get("/api/reviews/market-events")
def reviews_market_events(bank: str = "Сбербанк", product: Optional[str] = None):
    """Изменения условий банка по продукту помесячно — метки на графике жалоб."""
    return _rw().market_events(bank, product or None)


@app.get("/api/reviews/geo")
def reviews_geo(bank: str = "Сбербанк", product: Optional[str] = None,
                per=Depends(_review_period), top: int = 8):
    return _rd().geo(bank, product or None, top=max(1, min(int(top), 80)), period=per) or {}

@app.get("/api/reviews/products")
def reviews_products(bank: str = "Сбербанк", days: int = 365):
    # все продукты кодификатора: при топ-10 вклады, страхование, инвестиции и
    # ещё полтора десятка продуктов в фильтре выбрать было нельзя
    return _rd().products(bank, days, top=60) or {}

@app.get("/api/reviews/corpus")
def reviews_corpus(bank: Optional[str] = None):
    """Реальный состав корпуса для подписи вкладки: сколько отзывов, с каких
    площадок и за какой период. Раньше подпись была зашита в вёрстку и врала,
    как только источников стало несколько."""
    return _rd().corpus_stats(bank or None) or {}

@app.get("/api/reviews/theme-defs")
def reviews_theme_defs():
    """Проблемы кодификатора LLM-разметки: ключ, подпись, группа, риск."""
    from ..rag import review_codebook as cb
    return cb.complaint_issues()

@app.get("/api/reviews/feed")
def reviews_feed(bank: str = "Сбербанк", product: Optional[str] = None,
                 theme: Optional[str] = None, q: Optional[str] = None,
                 city: Optional[str] = None, month: Optional[str] = None,
                 per=Depends(_review_period_opt), esc: int = 0,
                 sort: str = "auto", limit: int = 20, offset: int = 0,
                 flag: Optional[str] = None, source: Optional[str] = None,
                 cursor: Optional[int] = None,
                 user: CurrentUser = Depends(get_current_user)):
    # days раньше здесь ОТСУТСТВОВАЛ: переключатель периода стоял на вкладке,
    # менял верхние панели, а ленту не трогал вовсе — отсюда «сменил период на
    # 3 месяца, а в списке отзывы за прошлый год».
    t0 = time.time()
    res = _rd().list_reviews_ex(bank, product=product or None, theme=theme or None,
                                q=q or None, period=per,
                                city=city or None, month=month or None,
                                limit=limit, offset=max(0, offset),
                                esc=bool(esc), sort=sort, flag=flag or None,
                                source=source or None, cursor=cursor)
    if (q or "").strip() and not offset and cursor is None:
        # журнал поиска: что ищут аудиторы и как поиск отработал — из него набираются
        # эталонные запросы для замеров поиска (только первая страница — без повторов)
        m = res.get("search") or {}
        userdata.log_event(user.username, "reviews_search", {
            "q": q.strip()[:300], "bank": bank, "product": product, "theme": theme, "flag": flag,
            "n_words": m.get("n_words"), "n_sense": m.get("n_sense"), "total": m.get("total"),
            "capped": bool(m.get("words_capped")), "words_failed": bool(m.get("words_failed")),
            "failed": m.get("failed"), "sense_checked": m.get("sense_checked"),
            "error": res.get("error"), "ms": int((time.time() - t0) * 1000)})
    # mode/error нужны вкладке, чтобы отличить «ничего не нашлось» от «упало»;
    # search — по каким словам искали на самом деле и сколько попаданий дословных
    return {"items": res["items"], "count": len(res["items"]),
            "mode": res["mode"], "error": res["error"],
            "has_more": bool(res.get("has_more")),
            "total": res.get("total"), "pending": res.get("pending"),
            "next": res.get("next"),      # курсор ленты: с какой строки продолжать
            "search": res.get("search") or None}

def _prod_name(product: Optional[str]) -> Optional[str]:
    """Продукт для имени файла: направление 'dir:<код>' — его название."""
    from ..directions import by_product_param
    d = by_product_param(product)
    return d.name if d else product


def _period_slug(per) -> str:
    """Период в имени файла выгрузки: «2026-07-18_2026-10-15» или «всё»."""
    if per is None:
        return "всё"
    i = per.info()
    return f"{i['from']}_{i['to']}"


@app.get("/api/reviews/export.csv")
def reviews_export(bank: str = "Сбербанк", product: Optional[str] = None,
                   theme: Optional[str] = None, city: Optional[str] = None,
                   month: Optional[str] = None, per=Depends(_review_period_opt),
                   esc: int = 0, limit: int = 10000, flag: Optional[str] = None,
                   source: Optional[str] = None, q: Optional[str] = None):
    """Выгрузка жалоб с разметкой ИИ в CSV (UTF-8 с BOM — открывается в Excel).
    С поиском (q) — тот же набор, что во вкладке, как и у Excel."""
    import csv
    import io
    from urllib.parse import quote as _q
    try:
        rows = _rd().export_rows(bank, product=product or None, theme=theme or None,
                                 city=city or None, month=month or None,
                                 esc=bool(esc), limit=limit, flag=flag or None,
                                 source=source or None, period=per, q=(q or "").strip() or None)
    except _rd().SearchFailed:
        raise HTTPException(503, "Поиск не отработал из-за сбоя базы — повторите выгрузку через минуту")
    if rows is None:
        raise HTTPException(404, "банк не найден")
    flag_name = _rd().flag_label(flag)
    buf = io.StringIO()
    buf.write("\ufeff")
    cols = list(rows[0].keys()) if rows else ["дата", "банк", "суть", "ссылка"]
    w = csv.DictWriter(buf, fieldnames=cols, delimiter=";")
    w.writeheader()
    # тексты отзывов чужие: «=», «+», «-», «@» в начале ячейки Excel исполнит как формулу
    w.writerows({k: ("'" + v if isinstance(v, str) and v[:1] in "=+-@" else v)
                 for k, v in r.items()} for r in rows)
    name = f"жалобы_{bank}_{theme or flag_name or _prod_name(product) or 'все'}_{_period_slug(per)}.csv"
    return Response(content=buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_q(name)}"})


@app.get("/api/reviews/export.xlsx")
def reviews_export_xlsx(bank: str = "Сбербанк", product: Optional[str] = None,
                        theme: Optional[str] = None, city: Optional[str] = None,
                        month: Optional[str] = None, per=Depends(_review_period_opt),
                        esc: int = 0, limit: int = 10000, flag: Optional[str] = None,
                        source: Optional[str] = None, q: Optional[str] = None):
    """Выгрузка жалоб в Excel в стиле AuditLens: обзор с показателями и
    графиками, полный срез с разметкой ИИ, сводки, описание выгрузки.
    q — поиск: выгружается ровно то, что вкладка показывает по этому запросу."""
    from urllib.parse import quote as _q
    from ..rag import review_codebook as _cb
    from . import reviews_export
    try:
        rows = _rd().export_rows(bank, product=product or None, theme=theme or None,
                                 city=city or None, month=month or None,
                                 esc=bool(esc), limit=limit, flag=flag or None,
                                 source=source or None, period=per, q=(q or "").strip() or None)
    except _rd().SearchFailed:
        raise HTTPException(503, "Поиск не отработал из-за сбоя базы — повторите выгрузку через минуту")
    if rows is None:
        raise HTTPException(404, "банк не найден")
    from ..rag import review_period as _rp
    theme_label = (_cb.ISSUES[theme][0] if theme and theme in _cb.ISSUES else theme) or None
    flag_name = _rd().flag_label(flag)
    body = reviews_export.to_xlsx(rows, {
        "bank": bank, "product": product or None, "theme": theme_label, "city": city or None,
        "month": month or None, "days": per.days if per else None, "esc": bool(esc),
        "period_label": _rp.label(per) if per else None, "flag": flag_name,
        "source": source or None, "q": (q or "").strip() or None}, limit=limit)
    name = (f"AuditLens_жалобы_{bank}_{theme_label or flag_name or _prod_name(product) or 'все'}_"
            f"{_period_slug(per)}.xlsx")
    return Response(content=body,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_q(name)}"})


@app.get("/api/reviews/feed-classified")
async def reviews_feed_classified(bank: str = "Сбербанк", product: Optional[str] = None,
                                  theme: Optional[str] = None, q: Optional[str] = None,
                                  city: Optional[str] = None, month: Optional[str] = None,
                                  per=Depends(_review_period_opt),
                                  limit: int = 20, offset: int = 0):
    """Прежняя кнопка «Уточнить темы»: модель на лету придумывала отзыву
    свободную тему, не совпадавшую ни с панелью, ни с фильтрами. Теперь каждый
    отзыв размечен заранее по кодификатору — отдаём ту же ленту, что /feed.
    Эндпоинт оставлен для совместимости со старым фронтом в кэше браузеров."""
    import asyncio
    import functools
    res = await asyncio.to_thread(
        functools.partial(_rd().list_reviews_ex, bank,
                          product=product or None, theme=theme or None,
                          q=q or None, period=per,
                          city=city or None, month=month or None,
                          limit=limit, offset=max(0, offset)))
    return {"items": res["items"], "count": len(res["items"]), "llm": False,
            "search": res.get("search") or None}


_ANOM_CACHE: dict[str, tuple[float, dict]] = {}


@app.get("/api/reviews/anomalies")
async def reviews_anomalies(bank: str = "Сбербанк", product: Optional[str] = None):
    """Срочные аномалии за 7 дней (audit-радар): статистически значимые
    всплески жалоб по главной проблеме + объяснение модели по жалобам самого
    сигнала. Разбор кэшируется, пока не изменился набор сигналов: раньше
    модель вызывалась на каждое открытие вкладки и каждый раз писала новый
    текст, спорящий со сводкой обзора."""
    import asyncio
    import time as _time
    from ..rag import reviews_llm
    sig = await asyncio.to_thread(_rd().weekly_signals, bank, product or None)
    if sig is None:
        # расчёт упал (weekly_signals под @_safe отдаёт None): это не «спокойно» —
        # раньше вкладка рисовала зелёную галочку «аномалий не выявлено» (аудит 03.10)
        return {"summary": None, "signals": [], "watch": [], "calm": False, "error": "signals_failed"}
    signals = (sig or {}).get("signals") or []
    if signals:
        # журнал сигналов: эпизод со снимком жалоб — для отметки аудитора
        try:
            await asyncio.to_thread(_rw().record_signals, sig, (sig or {}).get("bank") or bank,
                                    product or None)
        except Exception as e:  # noqa: BLE001 — радар не должен падать из-за журнала
            log.warning("журнал сигналов: %s", e)
    if not signals:
        wp = await asyncio.to_thread(_rd().week_pulse, bank, product or None)
        # «растут быстрее рынка» — только значимый обгон рынка (условный тест доли с
        # поправкой BH, rag/review_stats); прежний порог «×1,15» показывал шум
        watch = [d for d in ((wp or {}).get("diverge") or []) if d.get("faster_sig")]
        # «Новое» — новые сюжеты вне кодификатора, не всплески: до 04.11.2026 они
        # считались только в неделю со всплеском, и в спокойные недели их не было вовсе
        novel = await asyncio.to_thread(_rd().novel_clusters, bank, product or None)
        return {"summary": None, "signals": [], "watch": watch[:4],
                "overall": (sig or {}).get("overall"),
                "week_end": (sig or {}).get("week_end"), "calm": not watch,
                "novel": [{k: c.get(k) for k in ("n", "topic", "urls", "first", "last")}
                          for c in (novel or [])[:3]]}
    key = f"{bank}|{product}|" + ",".join(f"{s['key']}:{s['week']}" for s in signals)
    hit = _ANOM_CACHE.get(key)
    if hit and _time.time() - hit[0] < 6 * 3600:
        return hit[1]
    context = await asyncio.to_thread(reviews_llm.signal_context, sig, bank, product or None)
    brief = _rd().fix_market_claims(await reviews_llm.anomaly_brief(sig, context), signals)
    # сюжеты «Новое» в том порядке, в каком их видела модель: к пункту разбора —
    # кнопка «Жалобы сюжета» (раньше ссылок на жалобы у них не было, ОТЗ-03)
    novel = await asyncio.to_thread(_rd().novel_clusters, bank, product or None)
    out = {"summary": brief, "signals": signals, "overall": sig.get("overall"),
           "week_end": sig.get("week_end"), "calm": False,
           "novel": [{k: c.get(k) for k in ("n", "topic", "urls", "first", "last")}
                     for c in (novel or [])[:3]]}
    if brief:
        _ANOM_CACHE[key] = (_time.time(), out)
    return out

_EXPLAIN_CACHE: dict[str, tuple[float, dict]] = {}


@app.get("/api/reviews/segment-profile")
def reviews_segment_profile(bank: str = "Сбербанк", product: Optional[str] = None,
                            city: Optional[str] = None, month: Optional[str] = None,
                            per=Depends(_review_period)):
    """Чем город или месяц отличается от нормы — цифры для панели, без модели."""
    return _rd().segment_profile(bank, product or None, city or None, month or None,
                                 period=per) or {}


@app.get("/api/reviews/explain")
async def reviews_explain(bank: str = "Сбербанк", product: Optional[str] = None,
                          city: Optional[str] = None, month: Optional[str] = None,
                          per=Depends(_review_period)):
    """Разбор среза моделью (по кнопке): сначала цифры против нормы, потом
    тексты. Кэш на 6 часов — повторное открытие не ждёт модель 25 секунд."""
    import asyncio
    import functools
    import time as _time
    from ..rag import reviews_llm
    key = f"{bank}|{product}|{city}|{month}|{per.key}"
    hit = _EXPLAIN_CACHE.get(key)
    if hit and _time.time() - hit[0] < 6 * 3600:
        return hit[1]
    seg = await asyncio.to_thread(functools.partial(
        _rd().segment_reviews, bank, product or None, city or None, month or None, period=per))
    if not seg or not seg.get("n"):
        return {"summary": None, "themes": [], "samples": [], "n": 0}
    prof = await asyncio.to_thread(functools.partial(
        _rd().segment_profile, bank, product or None, city or None, month or None, period=per))
    parts = []
    if city:
        parts.append(f"г. {city}")
    if month:
        parts.append(f"события месяца {month[3:]}" if month.startswith("ev:") else f"месяц {month}")
    label = f"{bank}" + (" · " + ", ".join(parts) if parts else "")
    summary = await reviews_llm.explain_segment(seg, label=label, profile=prof)
    out = {"summary": summary, "themes": seg["themes"], "samples": seg["samples"],
           "n": seg["n"], "profile": prof}
    if summary:
        _EXPLAIN_CACHE[key] = (_time.time(), out)
    return out


# ── banks & ratings ───────────────────────────────────────────────────────────

# Свежесть рейтинга судим от последней ВЫДАЧИ, а не от часов и не от
# valid_from (дата смены чисел): строка, которой нет в последней выдаче, —
# выпавший или переименованный банк, его место уже занял другой (ДАН-14).
_BANKS_SQL = """
    -- «выпал из рейтинга» — строки не было в последнем ПОЛНОМ прогоне сборщика
    -- (как в offers.expire_rating_rows): оборванный или неизменный прогон не
    -- снимает места живым банкам
    WITH feed AS (SELECT max(started_at) AS at FROM extraction_run
                   WHERE source = 'banki_ratings' AND status = 'ok' AND items_seen >= 200)
    SELECT b.bank_id, b.slug, b.name, b.is_sber,
           t.rate_pct avg_grade,
           (t.raw->>'total_reviews')::int total_reviews,
           (t.raw->>'total_reviews_year')::int reviews_year,
           (t.raw->>'responses_all')::int responses_all,
           round((t.raw->>'solved_pct')::numeric,1) solved_pct,
           (t.raw->>'place')::int place,
           round((t.raw->>'rating_score')::numeric,1) rating_score,
           (t.raw->>'problem_count')::int problem_count,
           CASE WHEN t.terms_id IS NOT NULL THEN o.last_seen END AS rating_at,
           t.valid_from AS rating_changed_at,
           coalesce(t.terms_id IS NOT NULL
                    AND o.last_seen < feed.at, false) AS rating_stale,
           o.external_id AS rating_ext
      FROM bank b
      CROSS JOIN feed
      LEFT JOIN product_offer o ON o.bank_id = b.bank_id AND o.category = 'other'
                               AND o.is_active
      LEFT JOIN product_terms t ON t.offer_id = o.offer_id AND t.valid_to IS NULL
                               AND t.rate_kind = 'avg_grade'
"""


def _collapse_banks(rows: list[dict]) -> list[dict]:
    """Одна организация — одна строка. Ключ — общий bank_key (normalizer.rules):
    «ТОЧКА» и «Точка Банк», «Банк ТКБ» и «ТКБ Банк» — одна строка; выживает
    строка из свежей выдачи рейтинга, потом с местом, потом опознанный slug.
    Строки с РАЗНЫМИ bankId из свежей выдачи не схлопываются: это разные
    организации с похожим именем. У устаревшей строки место уходит в
    place_last — номер уже занял другой банк (52 повтора мест 03.10)."""
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(_bank_key(r.get("name")) or str(r.get("slug")), []).append(r)

    def rank(r):
        fresh = r.get("avg_grade") is not None and not r.get("rating_stale")
        return (fresh, r.get("place") is not None, not str(r.get("slug")).startswith("unknown_"),
                r.get("total_reviews") or 0, -int(r.get("bank_id") or 0))
    out = []
    for rs in groups.values():
        fresh_ext = {r.get("rating_ext") for r in rs
                     if r.get("rating_ext") and r.get("avg_grade") is not None
                     and not r.get("rating_stale")}
        if len(fresh_ext) > 1:
            # разные bankId площадки — разные организации, но одна строка
            # справочника (bank_id) — одна строка «Банков»: у «Почта Банка» два
            # рейтинговых оффера, и он выводился дважды
            best: dict = {}
            for e in fresh_ext:
                r = max((r for r in rs if r.get("rating_ext") == e), key=rank)
                k = r.get("bank_id") or r.get("slug")
                if k not in best or rank(r) > rank(best[k]):
                    best[k] = r
            out.extend(best.values())
        else:
            out.append(max(rs, key=rank))
    for r in out:
        if r.get("rating_stale") and r.get("place") is not None:
            r["place_last"], r["place"] = r["place"], None
        r.pop("rating_ext", None)
    return sorted(out, key=lambda r: -(r.get("total_reviews") or 0))


def _assign_own(rows: list[dict], own: dict, resolve) -> None:
    """Свой корпус — один к одному: один банк корпуса — одна строка «Банков».
    Раньше нечёткое сопоставление раздавало одни и те же отзывы нескольким
    строкам: «ИНГ Банк» получал 269 отзывов «Инго», «ЭКСИ-БАНК» — 5 880 отзывов
    МТС Денег (ДАН-01). Выигрывает строка, чьё имя совпадает с банком корпуса
    по ключу, затем строка с рейтингом; остальные видят, у кого числа."""
    try:
        from ..rag.reviews_dash import KNOWN_BANK_EXITS
    except Exception:  # noqa: BLE001
        KNOWN_BANK_EXITS = {}
    claim: dict[str, list[dict]] = {}
    for r in rows:
        r.update(own_reviews=0, own_last_dt=None, own_avg_rating=None)
        try:
            c = resolve(r.get("name") or r.get("slug") or "") or ""
        except Exception:  # noqa: BLE001
            c = ""
        if c and c in own:
            claim.setdefault(c, []).append(r)
    for c, rs in claim.items():
        ck = _bank_key(c)
        win = max(rs, key=lambda r: (ck in _bank_key_alts(r.get("name")),
                                     r.get("avg_grade") is not None,
                                     not str(r.get("slug")).startswith("unknown_"),
                                     r.get("total_reviews") or 0))
        h = own[c]
        win.update(own_reviews=int(h["n"]), own_canon=c,
                   own_last_dt=h["last_dt"].isoformat() if h["last_dt"] else None,
                   own_avg_rating=float(h["avg_rating"]) if h["avg_rating"] is not None else None)
        if c in KNOWN_BANK_EXITS:
            win["own_note"] = KNOWN_BANK_EXITS[c]["note"]
        for r in rs:
            if r is not win:
                r["own_shared_with"] = win.get("name")


@app.get("/api/banks")
def banks():
    """Витрина «Банки»: народный рейтинг banki.ru + НАШ корпус отзывов.

    Собственный корпус (review_index) добавлен 07.08.2026: витрина показывала
    только чужие агрегаты, хотя своих отзывов у нас 174 тыс. по 220 банкам —
    и именно их аудитор может открыть и прочитать. Соответствие имён идёт
    через resolve_bank (алиасы, слаги, строгий нечёткий поиск).
    """
    rows = _collapse_banks(q(_BANKS_SQL))
    # свой корпус: имя канона → (число отзывов, свежесть, средняя оценка)
    own: dict = {}
    try:
        for r in q("""
            SELECT bank, count(*) n, max(dt)::date last_dt,
                   round(avg(rating)::numeric, 2) avg_rating
              FROM review_index
             WHERE bank IS NOT NULL AND (dt IS NULL OR dt <= now())
               -- мусор вместо текста и копии одного отзыва — не отзывы
               AND coalesce(kind, '') NOT IN ('junk', 'dup')
             GROUP BY bank
        """):
            own[r["bank"]] = r
    except Exception as e:  # noqa: BLE001 — витрина живёт и без своего корпуса
        log.info("banks: свой корпус недоступен (%s)", e)
    if own:
        from ..rag.bankiru_reviews import resolve_bank
        _assign_own(rows, own, resolve_bank)
    return rows


# ── quality ───────────────────────────────────────────────────────────────────

@app.get("/api/quality")
def quality():
    summary_rows = q("""
        SELECT code, severity, count(*) n
          FROM quality_flag
         WHERE created_at > now()-interval '2d'
         GROUP BY code, severity ORDER BY n DESC
    """)
    flags = q("""
        SELECT qf.flag_id, qf.entity_type, qf.entity_id,
               qf.severity, qf.code,
               qf.detail::text AS detail,
               qf.created_at
          FROM quality_flag qf
         WHERE qf.created_at > now()-interval '2d'
         ORDER BY qf.severity DESC, qf.created_at DESC LIMIT 100
    """)
    # detail приходит из PG как строка-JSON; парсим в dict для удобства фронта
    import json as _json
    for f in flags:
        if isinstance(f.get("detail"), str):
            try:
                f["detail"] = _json.loads(f["detail"])
            except Exception:
                pass
    return {"summary": summary_rows, "flags": flags}


# ── sources / jobs ────────────────────────────────────────────────────────────

# ── источники: каталог доверия и заявки от аудиторов ─────────────────────────

@app.get("/api/sources/catalog")
def sources_catalog():
    """Какие источники и с каким доверием участвуют в каждом контуре."""
    from . import sources_catalog as sc
    return {"purposes": sc.catalog()}


class SourceProposal(BaseModel):
    purpose: str
    url: str
    title: Optional[str] = None
    reason: Optional[str] = None


@app.get("/api/sources/check")
def sources_check(url: str, purpose: str, user: CurrentUser = Depends(get_current_user)):
    """Проверка ДО отправки: валиден ли адрес, не используется ли уже,
    не предлагали ли его раньше. Аудитор видит вердикт сразу, а не после
    отправки формы."""
    from . import sources_catalog as sc
    dom = sc.normalize_domain(url)
    if not dom or "." not in dom:
        return {"ok": False, "state": "bad_url",
                "message": "Не похоже на адрес сайта. Пример: cbr.ru или t.me/канал"}
    if purpose not in sc.PURPOSE_IDS:
        raise HTTPException(400, "неизвестный раздел")
    used = sc.known_domains().get(purpose) or []
    if dom in used:
        return {"ok": False, "state": "already_used", "domain": dom,
                "message": f"{dom} уже используется в этом разделе"}
    other = [pid for pid, doms in sc.known_domains().items()
             if pid != purpose and dom in doms]
    row = q("""
        SELECT status, created_at, proposer_name FROM source_proposal
         WHERE purpose = :p AND domain = :d ORDER BY created_at DESC LIMIT 1
    """, {"p": purpose, "d": dom})
    if row and row[0]["status"] == "pending":
        return {"ok": False, "state": "pending", "domain": dom,
                "message": f"{dom} уже предложен и ждёт рассмотрения"}
    if row and row[0]["status"] == "rejected":
        return {"ok": True, "state": "was_rejected", "domain": dom,
                "message": f"{dom} ранее отклоняли — опишите, что изменилось"}
    msg = f"{dom} — новый источник для этого раздела"
    if other:
        from . import sources_catalog as _sc
        names = ", ".join(next(x["title"] for x in _sc.PURPOSES if x["id"] == o)
                          for o in other)
        msg += f". Уже используется в разделе «{names}» — здесь будет отдельно"
    return {"ok": True, "state": "new", "domain": dom, "message": msg}


@app.post("/api/sources/propose")
def sources_propose(req: SourceProposal, user: CurrentUser = Depends(get_current_user)):
    from . import sources_catalog as sc
    if req.purpose not in sc.PURPOSE_IDS:
        raise HTTPException(400, "неизвестный раздел")
    dom = sc.normalize_domain(req.url)
    if not dom or "." not in dom:
        raise HTTPException(400, "Не похоже на адрес сайта")
    if dom in (sc.known_domains().get(req.purpose) or []):
        raise HTTPException(409, f"{dom} уже используется в этом разделе")
    try:
        with db.session() as s:
            pid = s.execute(text("""
                INSERT INTO source_proposal(purpose, url, domain, title, reason,
                                            proposed_by, proposer_name)
                VALUES (:p, :u, :d, :t, :r, :by, :nm)
                RETURNING proposal_id
            """), {"p": req.purpose, "u": req.url.strip(), "d": dom,
                   "t": (req.title or "").strip()[:200] or None,
                   "r": (req.reason or "").strip()[:2000] or None,
                   "by": user.username, "nm": user.name}).scalar_one()
    except Exception as e:  # noqa: BLE001 — уникальный индекс по живым заявкам
        if "source_proposal_pending_uniq" in str(e):
            raise HTTPException(409, f"{dom} уже предложен и ждёт рассмотрения")
        raise
    log.info("source proposal #%s: %s → %s (%s)", pid, dom, req.purpose, user.username)
    return {"ok": True, "proposal_id": pid, "domain": dom}


@app.get("/api/sources/proposals")
def sources_proposals(user: CurrentUser = Depends(get_current_user)):
    """Свои заявки; владельцу — все, для рассмотрения."""
    admin = telemetry.is_admin(user.username)
    rows = q("""
        SELECT proposal_id, purpose, url, domain, title, reason, status,
               review_note, proposer_name, proposed_by, created_at, reviewed_at
          FROM source_proposal
         WHERE :admin OR proposed_by = :me
         ORDER BY created_at DESC LIMIT 100
    """, {"admin": admin, "me": user.username})
    return {"proposals": rows, "is_admin": admin}


class ProposalReview(BaseModel):
    status: str                      # approved | rejected
    note: Optional[str] = None


@app.post("/api/sources/proposals/{pid}/review")
def sources_review(pid: int, req: ProposalReview,
                   user: CurrentUser = Depends(get_current_user)):
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "только владелец инструмента")
    if req.status not in ("approved", "rejected"):
        raise HTTPException(400, "статус: approved | rejected")
    with db.session() as s:
        row = s.execute(text("""
            UPDATE source_proposal
               SET status = :st, review_note = :n, reviewed_by = :by, reviewed_at = now()
             WHERE proposal_id = :id
            RETURNING purpose, domain, title
        """), {"st": req.status, "n": (req.note or "").strip()[:1000] or None,
               "by": user.username, "id": pid}).mappings().first()
        if not row:
            raise HTTPException(404, "заявка не найдена")
        # одобренный веб-источник сразу получает вес доверия — попадёт в отчёты
        if req.status == "approved" and row["purpose"] == "ai":
            s.execute(text("""
                INSERT INTO source_trust(kind, domain, weight, notes)
                VALUES ('media', :d, 0.60, :n)
                ON CONFLICT (kind, domain) DO NOTHING
            """), {"d": row["domain"],
                   "n": (row["title"] or "предложен аудитором") + " · одобрен"})
    return {"ok": True}


@app.get("/api/sources")
def sources_status():
    from ..config import load_sources
    runs = q("""
        SELECT source, target_name, started_at, finished_at, status,
               items_seen, items_written, error, openclaw_job
          FROM extraction_run
         ORDER BY started_at DESC LIMIT 50
    """)
    # Список настроенных источников из sources.yaml — нужен на фронте даже
    # когда история запусков пуста (первый запуск с пустой БД).
    cfg = load_sources()
    configured = [
        {
            "name": k,
            "collector": v.get("collector", "http"),
            "targets": [t.get("name") for t in (v.get("targets") or [])],
            "enabled": bool((v or {}).get("enabled", True)),
        }
        for k, v in cfg.items()
    ]
    captcha = _load_captcha_pending()
    return {"runs": runs, "captcha_pending": captcha, "configured": configured}

def _load_captcha_pending() -> list:
    path = settings.workspace_dir / "captcha_pending.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return []


class IngestRequest(BaseModel):
    source: str
    target: Optional[str] = None

def _can_run_ingest(user: CurrentUser) -> bool:
    """Ручной сбор — владельцу (на проде) и локальной разработке. Раньше кнопки
    видел и нажимал любой аудитор (аудит 03.10, ДАН-06)."""
    from .auth import _DEV_USER
    return telemetry.is_admin(user.username) or user.username == _DEV_USER


@app.post("/api/ingest/run")
def ingest_run(req: IngestRequest, background_tasks: BackgroundTasks,
               user: CurrentUser = Depends(get_current_user)):
    if not _can_run_ingest(user):
        raise HTTPException(403, "Запускать сбор вручную может владелец инструмента")
    from ..config import load_sources
    cfg = (load_sources() or {}).get(req.source)
    if cfg is None:
        raise HTTPException(404, "Такого источника нет")
    if not (cfg or {}).get("enabled", True):
        # выключенные сборщики писали чужие отзывы (неверные адреса площадок)
        raise HTTPException(409, "Источник выключен — его сбор портит данные, запуск недоступен")
    if _CAPTCHA_LOCK:
        raise HTTPException(409, "Сейчас решается капча — дождитесь её завершения")
    background_tasks.add_task(_do_ingest, req.source, req.target)
    return {"status": "started", "source": req.source}

def _do_ingest(source: str, target: Optional[str]):
    from ..digest.scheduler import INGEST_MUTEX
    from ..orchestrator.runner import ingest
    if not INGEST_MUTEX.acquire(blocking=False):
        log.info("ingest %s: пропуск — сбор уже идёт (автосбор/другой запуск)", source)
        return
    try:
        ingest(source, target)
    except Exception:
        pass  # статус пишется в extraction_run
    finally:
        INGEST_MUTEX.release()


@app.post("/api/ingest/run-all")
def ingest_run_all(background_tasks: BackgroundTasks, user: CurrentUser = Depends(get_current_user)):
    """Запускает все настроенные источники последовательно в фоне.
    Используется кнопкой «Запустить весь сбор» на пустой БД.
    """
    if not _can_run_ingest(user):
        raise HTTPException(403, "Запускать сбор вручную может владелец инструмента")
    if _CAPTCHA_LOCK:
        raise HTTPException(409, "Сейчас решается капча — дождитесь её завершения")
    from ..config import load_sources
    sources = [k for k, v in load_sources().items() if (v or {}).get("enabled", True)]
    background_tasks.add_task(_do_ingest_all, sources)
    return {"status": "started", "sources": sources}


def _do_ingest_all(sources: list[str]):
    from ..digest.scheduler import INGEST_MUTEX
    from ..orchestrator.runner import ingest
    if not INGEST_MUTEX.acquire(blocking=False):
        log.info("ingest_all: пропуск — сбор уже идёт (автосбор/другой запуск)")
        return
    try:
        for src in sources:
            try:
                ingest(src, None)
            except Exception:
                pass  # каждый источник пишет свой статус в extraction_run
    finally:
        INGEST_MUTEX.release()

@app.delete("/api/captcha/{idx}")
def dismiss_captcha(idx: int):
    path = settings.workspace_dir / "captcha_pending.json"
    items = _load_captcha_pending()
    if 0 <= idx < len(items):
        items.pop(idx)
        path.write_text(json.dumps(items, ensure_ascii=False))
    return {"ok": True}


_CAPTCHA_LOCK = False  # in-process flag — нельзя запустить ingest пока решается капча

@app.post("/api/captcha/solve/{idx}")
async def solve_captcha(idx: int, background_tasks: BackgroundTasks):
    """Открывает URL капчи в headed-браузере с тем же профилем.
    После решения автоматически перезапускает упавший target в фоне:
      • cookies уже сохранены в OPENCLAW-профиль
      • профиль освобождается перед повторным запуском (lock-flag сбрасывается)
    Endpoint блокируется до решения (макс. 3 минуты).
    """
    import asyncio, concurrent.futures, time as _t
    from ..collectors.browser import BrowserCollector
    global _CAPTCHA_LOCK

    items = _load_captcha_pending()
    if not (0 <= idx < len(items)):
        raise HTTPException(404, "Captcha entry not found")

    item = items[idx]
    url     = item.get("url")
    src     = item.get("source")
    tgt     = item.get("target")

    if _CAPTCHA_LOCK:
        raise HTTPException(409, "Уже решается другая капча — дождитесь")
    _CAPTCHA_LOCK = True
    try:
        browser = BrowserCollector(
            headless=False,
            profile_dir=settings.browser_profile,
            nav_timeout_s=180,
        )
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            solved = await loop.run_in_executor(pool, browser.open_for_captcha, url)
    finally:
        # Дать ОС время освободить файловые блокировки persistent-профиля
        _t.sleep(1.0)
        _CAPTCHA_LOCK = False

    resumed = False
    if solved:
        # Убираем из pending
        path = settings.workspace_dir / "captcha_pending.json"
        items_now = _load_captcha_pending()
        items_now = [i for i in items_now if i.get("url") != url]
        path.write_text(json.dumps(items_now, ensure_ascii=False))

        # Авто-возобновление упавшего target. Если target неизвестен —
        # перезапускаем весь источник (другие таргеты идемпотентны).
        if src:
            background_tasks.add_task(_do_ingest, src, tgt)
            resumed = True

    return {"solved": solved, "url": url, "resumed": resumed,
            "source": src, "target": tgt}


# ── Email alerts ──────────────────────────────────────────────────────────────

@app.get("/api/alerts/status")
def alerts_status():
    """Эксплуатационные алерты: настроена ли почта, кому уходят, что сейчас
    сломано (аудит 03.10, ПЛТ-01)."""
    from . import mailer
    from ..notifier import alerts
    try:
        events = [e["title"] for e in alerts.ops_events()]
    except Exception as e:  # noqa: BLE001
        events = [f"проверка не удалась: {type(e).__name__}"]
    return {"configured": mailer.configured(), "to": ", ".join(alerts.recipients()),
            "from": (os.getenv("SMTP_FROM") or os.getenv("SMTP_USER") or ""),
            "events": events}


@app.post("/api/alerts/send-test")
def alerts_send_test():
    """Тестовое письмо получателям алертов."""
    from . import mailer
    from ..notifier import alerts
    to = alerts.recipients()
    if not (mailer.configured() and to):
        raise HTTPException(400, "почта или получатели алертов не настроены (SMTP_*, ALERTS_TO или MAIL_TEST_TO)")
    mail = {"subject": "AuditLens: тестовый алерт",
            "text": "Это тестовое письмо эксплуатационных алертов AuditLens.",
            "html": "<p>Это тестовое письмо эксплуатационных алертов AuditLens.</p>",
            "thread": "ops-alerts"}
    errors = []
    for addr in to:
        try:
            mailer.send(addr, mail)
        except mailer.MailError as e:
            errors.append(f"{addr}: {e}")
    return {"ok": not errors, "error": "; ".join(errors) or None}


@app.post("/api/alerts/run-now")
def alerts_run_now():
    """Принудительный прогон: собрать сбои и отправить, даже если сегодня уже слали."""
    from ..notifier import alerts
    return alerts.run_once(force=True)


# ── RAG / knowledge layer ────────────────────────────────────────────────────

@app.post("/api/rag/rebuild-summaries")
def rag_rebuild_summaries(period: str = "all", background_tasks: BackgroundTasks = None):
    """Перестроить review_summary для всех банков.
    Запускается в фоне — на 100+ банков может занять 1-2 мин."""
    from ..rag.summarizer import rebuild_all
    if period not in ("all", "last_30d", "last_90d"):
        raise HTTPException(400, "period must be one of all|last_30d|last_90d")

    def _do():
        try:
            rebuild_all(period)
        except Exception as e:
            log.warning("rebuild_summaries failed: %s", e)

    if background_tasks:
        background_tasks.add_task(_do)
    else:
        _do()
    return {"started": True, "period": period}


@app.get("/api/rag/coverage")
def rag_coverage():
    """Сводка по knowledge layer: сколько документов/chunks/features per bank."""
    return q("""
        SELECT slug, name, documents, chunks, features,
               last_doc_fetch, last_feature_extract
          FROM v_bank_knowledge_coverage
         WHERE documents > 0 OR features > 0
         ORDER BY documents DESC NULLS LAST
         LIMIT 50
    """)


class IngestUrlRequest(BaseModel):
    url: str
    bank_slug: Optional[str] = None
    use_browser: bool = False


@app.post("/api/rag/ingest-url")
def rag_ingest_url(req: IngestUrlRequest):
    """Ручной ingest конкретного URL (для проверки парсера/индексера).
    Можно использовать для bootstrap'а: подсунуть PDF тарифа, получить chunks."""
    result = ingest_document_from_url(
        req.url, bank_slug_hint=req.bank_slug, prefer_browser=req.use_browser
    )
    return {
        "document_id":    result.document_id,
        "url":            result.url,
        "doc_type":       result.doc_type,
        "trust_score":    result.trust_score,
        "is_sponsored":   result.is_sponsored,
        "is_new":         result.is_new,
        "chunks_added":   result.chunks_added,
        "skipped_reason": result.skipped_reason,
    }


@app.post("/api/rag/bootstrap-bank/{bank_slug}")
def rag_bootstrap_bank(bank_slug: str, background_tasks: BackgroundTasks = None):
    """Discover sitemap + key_pages + сохранить bank_profile.
    Запускает фоном если background_tasks доступен."""
    if bank_slug not in TOP_BANK_SITES:
        raise HTTPException(404, f"bank_slug {bank_slug} not in TOP_BANK_SITES")

    def _do():
        try:
            profile = bootstrap_bank_profile(bank_slug)
            if "error" in profile:
                log.warning("bootstrap %s: %s", bank_slug, profile["error"])
                return
            with db.session() as s:
                row = s.execute(text("SELECT bank_id FROM bank WHERE slug=:s"),
                                {"s": bank_slug}).first()
                if not row:
                    log.warning("bootstrap %s: bank not in DB", bank_slug)
                    return
                bank_id = row[0]
                s.execute(text("""
                    INSERT INTO bank_profile(bank_id, official_url, sitemap_url,
                                              robots_url, key_pages,
                                              last_crawled_at, crawl_status)
                    VALUES (:b, :ou, :su, :ru, CAST(:kp AS jsonb), now(),
                            CASE WHEN :n_topics > 0 THEN 'partial' ELSE 'pending' END)
                    ON CONFLICT (bank_id) DO UPDATE
                      SET official_url = EXCLUDED.official_url,
                          sitemap_url  = EXCLUDED.sitemap_url,
                          robots_url   = EXCLUDED.robots_url,
                          key_pages    = EXCLUDED.key_pages,
                          last_crawled_at = now(),
                          crawl_status = EXCLUDED.crawl_status
                """), {
                    "b": bank_id,
                    "ou": profile.get("official_url"),
                    "su": profile.get("sitemap_url"),
                    "ru": profile.get("robots_url"),
                    "kp": json.dumps(profile.get("key_pages") or {}, ensure_ascii=False),
                    "n_topics": profile.get("n_topics", 0),
                })
            log.info("bootstrap %s: %s topics found", bank_slug, profile.get("n_topics"))
        except Exception as e:
            log.warning("bootstrap %s failed: %s", bank_slug, e)

    if background_tasks:
        background_tasks.add_task(_do)
        return {"started": True, "bank_slug": bank_slug}
    _do()
    return {"completed": True, "bank_slug": bank_slug}


@app.post("/api/rag/bootstrap-all")
def rag_bootstrap_all(background_tasks: BackgroundTasks):
    """Bootstrap для всех TOP_BANK_SITES (последовательно, в фоне)."""
    def _do():
        for slug in TOP_BANK_SITES:
            try:
                with db.session() as s:
                    row = s.execute(text("SELECT bank_id FROM bank WHERE slug=:s"),
                                    {"s": slug}).first()
                if not row:
                    continue
                profile = bootstrap_bank_profile(slug)
                if "error" not in profile:
                    bank_id = row[0]
                    with db.session() as s:
                        s.execute(text("""
                            INSERT INTO bank_profile(bank_id, official_url, sitemap_url,
                                                      robots_url, key_pages,
                                                      last_crawled_at, crawl_status)
                            VALUES (:b, :ou, :su, :ru, CAST(:kp AS jsonb), now(),
                                    CASE WHEN :n > 0 THEN 'partial' ELSE 'pending' END)
                            ON CONFLICT (bank_id) DO UPDATE
                              SET official_url = EXCLUDED.official_url,
                                  sitemap_url  = EXCLUDED.sitemap_url,
                                  robots_url   = EXCLUDED.robots_url,
                                  key_pages    = EXCLUDED.key_pages,
                                  last_crawled_at = now(),
                                  crawl_status = EXCLUDED.crawl_status
                        """), {"b": bank_id,
                               "ou": profile.get("official_url"),
                               "su": profile.get("sitemap_url"),
                               "ru": profile.get("robots_url"),
                               "kp": json.dumps(profile.get("key_pages") or {}, ensure_ascii=False),
                               "n": profile.get("n_topics", 0)})
                log.info("bootstrap-all %s: ok (%s topics)", slug, profile.get("n_topics"))
            except Exception as e:
                log.warning("bootstrap-all %s failed: %s", slug, e)
    background_tasks.add_task(_do)
    return {"started": True, "count": len(TOP_BANK_SITES)}


@app.get("/api/knowledge/search")
def knowledge_search(
    q: str,
    bank: Optional[str] = None,
    doc_type: Optional[str] = None,
    fresh: Optional[int] = None,
    limit: int = 20,
):
    """Витрина «База знаний»: гибридный поиск, сгруппированный по документам.

    GET, а не POST: живой поиск шлёт запрос на каждое нажатие клавиши, и браузер
    должен уметь отменить предыдущий и переиспользовать кэш.
    """
    from ..rag.retriever import hybrid_search
    q = (q or "").strip()
    if len(q) < 2:
        return {"query": q, "groups": [], "total": 0, "too_short": True}
    t0 = time.time()
    try:
        res = hybrid_search(
            q, limit=max(1, min(limit, 50)),
            bank_slugs=[bank] if bank else None,
            doc_types=[doc_type] if doc_type else None,
            max_age_days=fresh or None,
        )
    except Exception as e:
        log.warning("knowledge_search %r failed: %s", q[:60], e)
        raise HTTPException(500, "поиск не отработал")
    for g in res["groups"]:
        if g.get("fetched_at"):
            g["fetched_at"] = g["fetched_at"].isoformat()
    res["query"] = q
    res["took_ms"] = int((time.time() - t0) * 1000)
    return res


@app.get("/api/knowledge/overview")
def knowledge_overview():
    """Состояние архива: что вообще можно найти, до того как что-то искать.

    Пустая страница поиска без этого — глухая стена: аудитор не знает ни объёма,
    ни свежести, ни того, по каким банкам данные есть, а по каким дыра.
    """
    stats = q("""
        SELECT count(DISTINCT d.document_id)                    AS documents,
               count(*)                                          AS fragments,
               count(DISTINCT d.bank_id)                         AS banks,
               max(d.fetched_at)                                 AS last_fetch,
               count(DISTINCT d.document_id) FILTER (
                   WHERE d.fetched_at > now() - interval '30 days'
                      -- или перечитан обходом за месяц с тем же текстом
                      OR d.document_id IN (SELECT o.document_id FROM document_origin o
                                            WHERE o.document_id IS NOT NULL
                                              AND o.created_at > now() - interval '30 days'
                                              AND (o.skipped_reason IS NULL
                                                   OR o.skipped_reason = 'duplicate'))
               ) AS fresh_30d
          FROM document d JOIN document_chunk dc USING (document_id)
         WHERE d.trust_score >= 0.5 AND d.is_sponsored = FALSE
    """)
    banks = q("""
        SELECT b.slug, b.name,
               count(DISTINCT d.document_id) documents,
               max(d.fetched_at) last_fetch
          FROM document d JOIN document_chunk dc USING (document_id)
          JOIN bank b ON b.bank_id = d.bank_id
         WHERE d.trust_score >= 0.5 AND d.is_sponsored = FALSE
         GROUP BY 1,2 ORDER BY documents DESC LIMIT 40
    """)
    kinds = q("""
        SELECT COALESCE(st.kind, 'прочее') kind,
               count(DISTINCT d.document_id) documents,
               round(avg(d.trust_score)::numeric, 2) trust
          FROM document d JOIN document_chunk dc USING (document_id)
          LEFT JOIN source_trust st ON st.source_id = d.source_id
         WHERE d.trust_score >= 0.5 AND d.is_sponsored = FALSE
         GROUP BY 1 ORDER BY documents DESC
    """)
    # Как растёт архив за 7 дней и откуда (ИИ-помощник, отчёты, обход сайтов):
    # на странице было «пополняется при ночном сборе», хотя ночной сбор архив
    # не трогал (аудит 03.10, ДАН-02).
    growth = q("""
        SELECT o.kind,
               count(DISTINCT o.url) FILTER (WHERE o.skipped_reason IS NULL) AS added,
               count(DISTINCT o.url) FILTER (WHERE o.skipped_reason = 'duplicate') AS confirmed,
               count(DISTINCT o.url) FILTER (WHERE o.skipped_reason = ANY(:fail)) AS failed,
               max(o.created_at) AS last_at
          FROM document_origin o
         WHERE o.created_at > now() - interval '7 days'
         GROUP BY 1 ORDER BY 2 DESC
    """, {"fail": list(KB_FAIL_REASONS)})
    try:
        from ..digest.scheduler import kb_crawl_status
        crawl = kb_crawl_status()
    except Exception:  # noqa: BLE001
        crawl = None
    return {"stats": (stats or [{}])[0], "banks": banks, "kinds": kinds,
            "growth": growth, "crawl": crawl}


@app.get("/api/knowledge/doc/{document_id}")
def knowledge_doc(document_id: int, user: CurrentUser = Depends(get_current_user)):
    """Карточка документа: чем он является, откуда взялся и как менялся."""
    head = q("""
        SELECT d.document_id, d.url, d.title, d.doc_type::text doc_type,
               d.trust_score, d.is_sponsored, d.fetched_at, d.bytes, d.topics,
               length(d.content_text) text_len,
               b.slug bank_slug, b.name bank_name,
               st.kind source_kind, st.domain source_domain, st.notes source_note,
               (SELECT count(*) FROM document_chunk c
                 WHERE c.document_id = d.document_id
                   AND NOT EXISTS (SELECT 1 FROM document_chunk_excluded x
                                    WHERE x.chunk_id = c.chunk_id)) chunks
          FROM document d
          LEFT JOIN bank b ON b.bank_id = d.bank_id
          LEFT JOIN source_trust st ON st.source_id = d.source_id
         WHERE d.document_id = :i
    """, {"i": document_id})
    if not head:
        raise HTTPException(404, "документ не найден")
    doc = head[0]

    # Ревизии: ingest никогда не перезаписывает — изменившийся текст даёт новую
    # строку с тем же адресом. Значит история уже накоплена, копить не нужно.
    revisions = q("""
        SELECT document_id, fetched_at, content_sha256,
               length(content_text) text_len, trust_score
          FROM document WHERE url = :u ORDER BY fetched_at DESC LIMIT 30
    """, {"u": doc["url"]})

    # ночной обход пишет строку на каждое прочтение — из него только последняя,
    # и ниже всех: «откуда документ в базе» отвечают отчёт и добавление вручную
    origins = q("""
        SELECT kind, username, question, report_id, created_at, fetch_mode,
               skipped_reason, report_title FROM (
            SELECT o.kind, o.username, o.question, o.report_id, o.created_at,
                   o.fetch_mode, o.skipped_reason, r.title report_title,
                   row_number() OVER (PARTITION BY o.kind = 'crawl'
                                      ORDER BY o.created_at DESC) AS rn
              FROM document_origin o
              LEFT JOIN report r ON r.report_id = o.report_id
             -- по адресу — только сбои: «перечитан» другой версии к этой не относится
             WHERE o.document_id = :i OR (o.url = :u AND o.document_id IS NULL)) z
         WHERE kind IS DISTINCT FROM 'crawl' OR rn = 1
         ORDER BY (kind = 'crawl'), created_at DESC LIMIT 10
    """, {"i": document_id, "u": doc["url"]})
    # Чужие вопросы не показываем дословно: отчёт коллеги — его работа.
    me = user.username
    for o in origins:
        if o.get("username") and o["username"] != me:
            o["question"] = None
            o["mine"] = False
        else:
            o["mine"] = True

    # превью — не с меню агрегатора и не с хвоста интерфейса (ДАН-04)
    preview = q("""
        SELECT c.idx, c.headings_path, left(c.text, 700) text
          FROM document_chunk c
         WHERE c.document_id = :i
           AND NOT EXISTS (SELECT 1 FROM document_chunk_excluded x WHERE x.chunk_id = c.chunk_id)
         ORDER BY c.idx LIMIT 4
    """, {"i": document_id})

    return {"doc": doc, "revisions": revisions, "origins": origins,
            "preview": preview}


# Сколько текста отдаём за один заход. Больше 200 тысяч знаков читать в модальном
# окне всё равно невозможно, а тариф на 760 тысяч знаков одним куском повесит
# вкладку — поэтому листаем.
DOC_TEXT_PAGE = 60_000


@app.get("/api/knowledge/doc/{document_id}/text")
def knowledge_doc_text(document_id: int, offset: int = 0,
                       user: CurrentUser = Depends(get_current_user)):
    """Текст документа целиком, с продолжением.

    Карточка показывала четыре фрагмента по 700 знаков — при среднем документе
    в 10 тысяч знаков и тарифах на сотни тысяч. Аудиторы так и написали:
    «документы открываются не в полном объёме». Сверять оговорку в тарифе по
    трём абзацам нельзя, а уходить на сайт банка — значит потерять ровно ту
    версию, которая лежит в архиве и на которую ссылается отчёт.
    """
    row = q("""
        SELECT length(content_text) AS total,
               substr(content_text, :off, :lim) AS chunk
          FROM document WHERE document_id = :i
    """, {"i": document_id, "off": max(0, offset) + 1, "lim": DOC_TEXT_PAGE})
    if not row:
        raise HTTPException(404, "документ не найден")
    total = int(row[0]["total"] or 0)
    text = row[0]["chunk"] or ""
    return {"document_id": document_id, "offset": max(0, offset),
            "total": total, "text": text,
            "next_offset": (max(0, offset) + len(text)) if
                           (max(0, offset) + len(text)) < total else None}


@app.get("/api/knowledge/doc/{document_id}/diff")
def knowledge_doc_diff(document_id: int, prev: int):
    """Что изменилось между двумя обходами страницы.

    Аудитору важен не текст целиком, а разница: банк поменял ставку, убрал
    оговорку, добавил комиссию. Сравниваем по абзацам — построчный дифф на
    веб-странице даёт шум из-за переносов.
    """
    import difflib
    rows = q("""
        SELECT document_id, url, fetched_at, content_text
          FROM document WHERE document_id = ANY(:ids)
    """, {"ids": [document_id, prev]})
    by_id = {r["document_id"]: r for r in rows}
    if document_id not in by_id or prev not in by_id:
        raise HTTPException(404, "версия не найдена")
    a, b = by_id[prev], by_id[document_id]
    if a["url"] != b["url"]:
        raise HTTPException(400, "это версии разных страниц")

    def paras(t: str) -> list[str]:
        out = [p.strip() for p in re.split(r"\n\s*\n|\n(?=#)", t or "")]
        return [p for p in out if len(p) > 1]

    pa, pb = paras(a["content_text"]), paras(b["content_text"])
    sm = difflib.SequenceMatcher(None, pa, pb, autojunk=False)
    added, removed = [], []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("delete", "replace"):
            removed += pa[i1:i2]
        if tag in ("insert", "replace"):
            added += pb[j1:j2]
    LIM = 40
    return {
        "url": a["url"],
        "from": {"document_id": prev, "fetched_at": a["fetched_at"]},
        "to": {"document_id": document_id, "fetched_at": b["fetched_at"]},
        "added": [x[:600] for x in added[:LIM]],
        "removed": [x[:600] for x in removed[:LIM]],
        "added_total": len(added), "removed_total": len(removed),
        "similarity": round(sm.ratio(), 3),
    }


# Настоящие сбои загрузки (не «уже было»): только они дают клетке «×»
KB_FAIL_REASONS = ("captcha", "fetch_failed", "empty_after_parse", "antibot_stub")


def _kb_failed_cells(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Сбои загрузки сайта банка → клетки «банк × тема» и строки банков.
    Банк — по домену (официальный сайт), а не по вхождению слага в адрес:
    слаг «psb» совпадал с любым адресом, где есть «psb», а сбои агрегаторов
    приписывались банкам (аудит 03.10, ДАН-03)."""
    from ..rag.trust import is_own_bank_site
    from ..rag.url_discovery import classify_url
    cells: dict[tuple, dict] = {}
    banks: dict[str, dict] = {}
    for r in rows:
        if r["skipped_reason"] not in KB_FAIL_REASONS:
            continue
        # маркетплейс экосистемы (ozon.ru, domclick.ru) — не сайт банка
        ok, slug = is_own_bank_site(r["url"])
        if not ok or not slug:
            continue
        b = banks.setdefault(slug, {"slug": slug, "n": 0, "reasons": {}})
        b["n"] += int(r["n"])
        b["reasons"][r["skipped_reason"]] = b["reasons"].get(r["skipped_reason"], 0) + int(r["n"])
        for t in [x for x in classify_url(r["url"]) if x != "document"]:
            c = cells.setdefault((slug, t), {"slug": slug, "topic": t, "n": 0,
                                             "reason": r["skipped_reason"], "last_at": None})
            c["n"] += int(r["n"])
            if r.get("last_at") and (c["last_at"] is None or r["last_at"] > c["last_at"]):
                c["last_at"] = r["last_at"]
    return list(cells.values()), list(banks.values())


_KB_LEGAL = {"regulator", "government", "legal_db"}
_KB_PRESS = {"press", "media"}


def _kb_untagged_parts(by_kind: list[dict]) -> dict:
    tot = sum(int(x["n"]) for x in by_kind)
    legal = sum(int(x["n"]) for x in by_kind if x["kind"] in _KB_LEGAL)
    press = sum(int(x["n"]) for x in by_kind if x["kind"] in _KB_PRESS)
    return {"total": tot, "legal": legal, "press": press, "rest": tot - legal - press}


@app.get("/api/knowledge/coverage")
def knowledge_coverage():
    """Карта покрытия «банк × тема» — где выводы инструмента обоснованы, а где нет.

    Тема — из адреса страницы, а если адрес её не даёт, — из заголовка
    (rag/topics.py). Клетка считает СТРАНИЦЫ (адреса), а не версии одной
    страницы, и отдельно — страницы с сайта самого банка. «Пробовали, не
    вышло» (капча, сайт не ответил) — отдельное состояние клетки: без него
    капча выглядела бы как отсутствие документов.
    """
    cells = q("""
        SELECT b.slug, b.name, t topic, count(DISTINCT d.url) n,
               count(DISTINCT d.url) FILTER (WHERE st.kind = 'bank_official') n_official,
               max(d.fetched_at) last_fetch
          FROM document d
          JOIN bank b ON b.bank_id = d.bank_id
          LEFT JOIN source_trust st ON st.source_id = d.source_id
          CROSS JOIN LATERAL unnest(d.topics) t
         WHERE d.trust_score >= 0.5 AND d.is_sponsored = FALSE
           AND EXISTS (SELECT 1 FROM document_chunk c WHERE c.document_id = d.document_id
                         AND NOT EXISTS (SELECT 1 FROM document_chunk_excluded x
                                          WHERE x.chunk_id = c.chunk_id))
         GROUP BY 1,2,3
    """)
    fail_rows = q("""
        SELECT o.url, o.skipped_reason, count(*) n, max(o.created_at) last_at
          FROM document_origin o
         WHERE o.skipped_reason = ANY(:r) AND o.created_at > now() - interval '90 days'
           AND NOT EXISTS (SELECT 1 FROM document d WHERE d.url = o.url
                            AND d.trust_score >= 0.5 AND d.fetched_at > o.created_at)
           -- позже страница отдалась: новый документ или тот же текст
           -- («duplicate»), в том числе по редиректу на другой адрес
           AND NOT EXISTS (SELECT 1 FROM document_origin o2 WHERE o2.url = o.url
                            AND o2.created_at > o.created_at
                            AND (o2.skipped_reason IS NULL OR o2.skipped_reason = 'duplicate'))
         GROUP BY 1, 2
    """, {"r": list(KB_FAIL_REASONS)})
    failed_cells, failed_banks = _kb_failed_cells(fail_rows)
    # «сайт не отдаёт» — только если за 30 дней с сайта банка не прочитано
    # ничего: единичный 404 у банка с сотнями страниц метку не ставит
    if failed_banks:
        from ..rag.trust import is_own_bank_site
        ok_slugs = {r["slug"] for r in q("""
            SELECT DISTINCT b.slug FROM document d
              JOIN bank b ON b.bank_id = d.bank_id
              JOIN source_trust st ON st.source_id = d.source_id
             WHERE st.kind = 'bank_official' AND d.fetched_at > now() - interval '30 days'""")}
        for r in q("""SELECT DISTINCT url FROM document_origin
                       WHERE created_at > now() - interval '30 days'
                         AND (skipped_reason IS NULL OR skipped_reason = 'duplicate')"""):
            ok, slug = is_own_bank_site(r["url"])
            if ok and slug:
                ok_slugs.add(slug)
        for fb in failed_banks:
            fb["blocked"] = fb["slug"] not in ok_slugs
    banks = q("""
        SELECT b.slug, b.name, count(DISTINCT d.url) n
          FROM bank b
          JOIN document d ON d.bank_id = b.bank_id AND d.trust_score >= 0.5
                         AND d.is_sponsored = FALSE
         WHERE EXISTS (SELECT 1 FROM document_chunk c WHERE c.document_id = d.document_id
                        AND NOT EXISTS (SELECT 1 FROM document_chunk_excluded x
                                         WHERE x.chunk_id = c.chunk_id))
         GROUP BY 1,2 ORDER BY n DESC LIMIT 20
    """)
    have = {b["slug"] for b in banks}
    if failed_banks:
        names = {r["slug"]: r["name"] for r in q(
            "SELECT slug, name FROM bank WHERE slug = ANY(:s)",
            {"s": [b["slug"] for b in failed_banks]})}
        for fb in failed_banks:          # банк, у которого есть только сбои, тоже в карте
            if fb["slug"] not in have and fb["slug"] in names:
                banks.append({"slug": fb["slug"], "name": names[fb["slug"]], "n": 0})
    by_kind = q("""
        SELECT COALESCE(st.kind, 'прочее') kind, count(DISTINCT d.url) n
          FROM document d LEFT JOIN source_trust st ON st.source_id = d.source_id
         WHERE d.trust_score >= 0.5 AND d.is_sponsored = FALSE
           AND (d.topics IS NULL OR d.topics = '{}')
           AND EXISTS (SELECT 1 FROM document_chunk c WHERE c.document_id = d.document_id
                         AND NOT EXISTS (SELECT 1 FROM document_chunk_excluded x
                                          WHERE x.chunk_id = c.chunk_id))
         GROUP BY 1
    """)
    parts = _kb_untagged_parts(by_kind)
    return {"cells": cells, "banks": banks,
            "failed_cells": failed_cells, "failed_banks": failed_banks,
            "topics": [{"id": k, "label": KNOWLEDGE_TOPIC_RU.get(k, k)}
                       for k in KNOWLEDGE_TOPIC_ORDER],
            "untagged": parts["total"], "untagged_parts": parts}


# Человеческие названия тем. Ключи — из classify_url (rag/url_discovery.py);
# порядок — от того, что чаще проверяет аудитор, к редкому.
KNOWLEDGE_TOPIC_RU = {
    "deposits": "Вклады", "credits": "Кредиты", "mortgage": "Ипотека",
    "cards": "Карты", "cards_credit": "Кредитные карты",
    "cards_debit": "Дебетовые карты", "auto": "Автокредиты",
    "tariffs": "Тарифы", "fees": "Комиссии", "transfers": "Переводы",
    "transfers_intl": "Переводы за рубеж", "rko": "РКО",
    "business": "Бизнесу", "investments": "Инвестиции", "premium": "Премиальным",
    "documents": "Документы и оферты", "document": "Файлы (PDF, XLS)",
    "support": "Поддержка", "mobile_app": "Мобильное приложение",
    "about": "О банке",
}
KNOWLEDGE_TOPIC_ORDER = [
    "deposits", "credits", "mortgage", "cards", "cards_credit", "cards_debit",
    "auto", "tariffs", "fees", "transfers", "transfers_intl", "rko",
    "business", "investments", "premium", "documents", "document",
    "support", "mobile_app", "about",
]


# ── Аудит-дело ───────────────────────────────────────────────────────────────

class CaseCreate(BaseModel):
    title: str
    note: Optional[str] = None


class CaseItem(BaseModel):
    kind: str = "document"
    ref_id: Optional[int] = None
    url: Optional[str] = None
    title: Optional[str] = None
    note: Optional[str] = None
    meta: Optional[dict] = None     # данные карточки новости и ответа ИИ (остальное — с сервера)


def _bell_case(case_id: int, kind: str, actor: str, users: list[str] | None = None,
               n: int = 1, link: str | None = None, **ref) -> None:
    """Уведомление участникам дела о событии (по умолчанию — всем, кроме автора).
    «Не следить за делом» глушит материалы, сообщения, статус и разбор.
    Ошибка уведомления не роняет действие — notices.notify сам её глотает."""
    from . import notices
    try:
        c = userdata.case_people(case_id)
    except Exception:  # noqa: BLE001
        log.warning("[bell] case %s: участники не прочитались", case_id, exc_info=True)
        return
    if not c:
        return
    to = c["everyone"] if users is None else users
    if kind in notices.CASE_MUTABLE:
        to = [u for u in to if u not in c.get("muted", set())]
    if link is None and kind not in ("case_removed", "case_deleted"):
        link = f"case:{case_id}"
    notices.notify(to, kind, actor=actor, link=link, ref={"case": c["title"], **ref}, n=n)


@app.get("/api/cases")
def cases_list(user: CurrentUser = Depends(get_current_user)):
    return {"cases": userdata.list_cases(user.username)}


@app.post("/api/cases")
def cases_create(req: CaseCreate, user: CurrentUser = Depends(get_current_user)):
    if not (req.title or "").strip():
        raise HTTPException(400, "нужно название дела")
    return {"case_id": userdata.create_case(user.username, req.title.strip(), req.note)}


@app.get("/api/cases/refs")
def cases_refs(user: CurrentUser = Depends(get_current_user)):
    """Что уже лежит в доступных делах — пометка «в деле» по всему инструменту."""
    return {"refs": userdata.case_refs(user.username)}


@app.get("/api/cases/review-urls")
def cases_review_urls(user: CurrentUser = Depends(get_current_user)):
    """Жалобы, уже приобщённые к доступным делам, — для пометки «в деле» в ленте."""
    return {"urls": userdata.case_review_urls(user.username)}


@app.get("/api/cases/{case_id}")
def cases_get(case_id: int, user: CurrentUser = Depends(get_current_user)):
    case = userdata.get_case(case_id, user.username)
    if not case:
        raise HTTPException(404, "дело не найдено")
    from . import notices
    notices.mark_read(user.username, link=f"case:{case_id}")
    return case


@app.post("/api/cases/{case_id}/items")
def cases_add_item(case_id: int, req: CaseItem,
                   user: CurrentUser = Depends(get_current_user)):
    if req.kind not in userdata.CASE_KINDS:
        raise HTTPException(400, "неизвестный вид материала")
    ids = userdata.add_case_items(case_id, user.username, [req.model_dump()], with_ids=True)
    if ids is None:
        raise HTTPException(403, "добавлять в дело могут владелец и участники с правом добавлять")
    if ids:
        _bell_case(case_id, "case_items", user.username, n=len(ids))
    return {"ok": True, "added": len(ids), "item_ids": ids}


class CaseItemsBulk(BaseModel):
    items: list[CaseItem]


@app.post("/api/cases/{case_id}/items/bulk")
def cases_add_items(case_id: int, req: CaseItemsBulk,
                    user: CurrentUser = Depends(get_current_user)):
    """Пачкой: группа похожих жалоб, перенос старого дела из браузера."""
    ids = userdata.add_case_items(case_id, user.username,
                                  [i.model_dump() for i in req.items if i.kind in userdata.CASE_KINDS],
                                  with_ids=True)
    if ids is None:
        raise HTTPException(403, "нет доступа к делу")
    if ids:
        _bell_case(case_id, "case_items", user.username, n=len(ids))
    return {"ok": True, "added": len(ids), "item_ids": ids}


class CaseNote(BaseModel):
    note: Optional[str] = None


@app.patch("/api/cases/{case_id}/items/{item_id}")
def cases_item_note(case_id: int, item_id: int, req: CaseNote,
                    user: CurrentUser = Depends(get_current_user)):
    if not userdata.update_case_item_note(case_id, item_id, user.username, req.note):
        raise HTTPException(403, "нет доступа к делу")
    return {"ok": True}


class CaseUpdate(BaseModel):
    title: Optional[str] = None
    note: Optional[str] = None


@app.patch("/api/cases/{case_id}")
def cases_update(case_id: int, req: CaseUpdate,
                 user: CurrentUser = Depends(get_current_user)):
    if not userdata.update_case(case_id, user.username, title=req.title, note=req.note):
        raise HTTPException(403, "менять дело может только владелец")
    return {"ok": True}


@app.post("/api/cases/{case_id}/team")
def cases_team(case_id: int, req: dict, user: CurrentUser = Depends(get_current_user)):
    """Прежнее «Открыть команде» (всем пользователям) убрано 03.10: дело
    открывают поимённо. shared=false — убрать всех участников."""
    if req.get("shared"):
        raise HTTPException(400, "Открыть дело всем больше нельзя — добавьте коллег через «Доступ»")
    c = userdata.case_people(case_id)
    if not userdata.set_case_shared(case_id, user.username, False):
        raise HTTPException(403, "управлять доступом может только владелец дела")
    if c and c["members"]:
        _bell_case(case_id, "case_removed", user.username, users=c["members"])
    return {"ok": True}


class CaseMemberIn(BaseModel):
    username: str
    role: str = "editor"


@app.get("/api/cases/{case_id}/members")
def cases_members(case_id: int, user: CurrentUser = Depends(get_current_user)):
    """Владелец и участники дела с ролями."""
    m = userdata.case_members(case_id, user.username)
    if m is None:
        raise HTTPException(404, "дело не найдено")
    return {"members": m}


@app.post("/api/cases/{case_id}/members")
def cases_member_set(case_id: int, req: CaseMemberIn, user: CurrentUser = Depends(get_current_user)):
    """Добавить коллегу в дело или сменить ему роль (только владелец)."""
    prev = userdata.case_role(case_id, req.username)
    err = userdata.set_case_member(case_id, user.username, req.username, req.role)
    if err:
        raise HTTPException(403 if "владел" in err else 400, err)
    if prev is None:
        _bell_case(case_id, "case_added", user.username, users=[req.username],
                   role=req.role, role_label=userdata.CASE_ROLE_RU.get(req.role))
    elif prev != req.role:
        _bell_case(case_id, "case_role", user.username, users=[req.username],
                   role=req.role, role_label=userdata.CASE_ROLE_RU.get(req.role))
    return {"ok": True, "members": userdata.case_members(case_id, user.username)}


@app.delete("/api/cases/{case_id}/members/{member}")
def cases_member_remove(case_id: int, member: str, user: CurrentUser = Depends(get_current_user)):
    """Владелец убирает участника; участник выходит из дела сам (member = свой логин)."""
    if member == "me":
        member = user.username
    team = userdata.member_team(case_id, member)
    if team:
        raise HTTPException(409, (f"Вы в деле через команду «{team}» — выйти можно, если её владелец уберёт вас из команды"
                                  if member == user.username else
                                  f"Участник в деле через команду «{team}» — уберите его из команды или отключите команду"))
    if not userdata.remove_case_member(case_id, user.username, member):
        raise HTTPException(403, "убрать участника может владелец дела; выйти — сам участник")
    if member == user.username:
        c = userdata.case_people(case_id)
        if c:
            _bell_case(case_id, "case_left", user.username, users=[c["owner"]])
    else:
        _bell_case(case_id, "case_removed", user.username, users=[member])
    return {"ok": True}


@app.post("/api/cases/{case_id}/owner")
def cases_transfer(case_id: int, req: CaseMemberIn, user: CurrentUser = Depends(get_current_user)):
    """Передать владение участнику дела."""
    err = userdata.transfer_case(case_id, user.username, req.username)
    if err:
        raise HTTPException(403, err)
    _bell_case(case_id, "case_owner", user.username, users=[req.username])
    return {"ok": True}


@app.post("/api/cases/{case_id}/restore")
def cases_restore(case_id: int, user: CurrentUser = Depends(get_current_user)):
    """Вернуть удалённое дело (30 дней после удаления, только владелец)."""
    if not userdata.restore_case(case_id, user.username):
        raise HTTPException(404, "дело не найдено или удалено больше 30 дней назад")
    _bell_case(case_id, "case_restored", user.username)
    return {"ok": True}


@app.post("/api/cases/{case_id}/analyze")
async def cases_analyze(case_id: int, force: int = 0,
                        user: CurrentUser = Depends(get_current_user)):
    """Разбор дела моделью: что объединяет материалы, признаки рисков, гипотезы
    о причинах, что запросить, с чего начать. Хранится при деле и считается
    заново, только если состав дела изменился (или по кнопке «обновить»)."""
    import asyncio
    from ..rag import reviews_llm
    case = await asyncio.to_thread(userdata.get_case, case_id, user.username)
    if not case:
        raise HTTPException(404, "дело не найдено")
    n = len(case.get("items") or [])
    if not n:
        raise HTTPException(400, "в деле нет материалов")
    # свежесть — по составу (какие материалы и в каком порядке), а не по числу
    if case.get("analysis") and not case.get("analysis_stale") and not force:
        return {"analysis": case["analysis"], "analysis_at": case.get("analysis_at"), "cached": True}
    if not case.get("can_add"):
        raise HTTPException(403, "разбор запускают владелец и участники с правом добавлять")
    md = await reviews_llm.case_memo(case)
    if not md:
        raise HTTPException(503, "модель не ответила — повторите позже")
    await asyncio.to_thread(userdata.save_case_analysis, case_id, user.username, md, n,
                            [it["item_id"] for it in case.get("items") or []])
    await asyncio.to_thread(_bell_case, case_id, "case_analysis", user.username,
                            link=f"case:{case_id}:analysis")
    return {"analysis": md, "analysis_at": datetime.now(timezone.utc).isoformat(), "cached": False}


# ── Письма-уведомления: галерея шаблонов и тестовая отправка (владелец) ──────
# Пока адресов сотрудников нет (nginx не передаёт X-Authentik-Email), письма
# уходят только на MAIL_TEST_TO — смотреть, как шаблоны выглядят в почте Сбера.

_MAIL_SENT: list[float] = []
_MAIL_PER_HOUR = 30


def _mail_data(tpl: str, source: str, username: str):
    """Данные письма: примеры или ваши настоящие уведомления (если они есть)."""
    from . import mail_templates as T
    from . import notices
    tpl = tpl.removesuffix("_private")
    if source != "mine" or tpl in ("welcome", "verify"):
        return None
    items = notices.items(username)
    if tpl == "digest":
        return [i for i in items if not i.get("read_at")][:30] or items[:12] or None
    personal = [i for i in items if i["kind"] in T.PERSONAL]
    if tpl == "batch":
        return personal[:5] if len(personal) > 1 else None
    want = {"event_mention": "case_mention", "event_reply": "case_reply", "event_item_comment": "case_reply",
            "event_added": "case_added", "event_report": "report_shared", "event_ticket": "ticket"}.get(tpl)
    hit = [i for i in personal if i["kind"] == want]
    return hit[:1] or None


def _mail_name(user: CurrentUser) -> str:
    """Имя для писем — из профиля, а не из текущего запроса: у рассылки по расписанию
    запроса нет, а без заголовка с именем в запросе вместо имени стоит логин."""
    row = userdata.get_user(user.username) or {}
    return row.get("display_name") or ("" if user.name == user.username else user.name)


@app.get("/api/admin/mail")
def admin_mail_gallery(source: str = "sample", user: CurrentUser = Depends(get_current_user)):
    """Галерея писем: превью каждого шаблона, текстовая версия, «Отправить себе»."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    from . import mail_templates as T
    from . import mailer
    cards = []
    for key, label in T.TEMPLATES.items():
        data = _mail_data(key, source, user.username)
        m = T.render(key, data, name=_mail_name(user))
        cards.append({"key": key, "label": label, "mine": data is not None, **m})
    from . import mail_delivery
    return HTMLResponse(T.gallery_page(cards, mailer.test_recipients(), mailer.configured(), source,
                                       stats=mail_delivery.stats()))


class MailTestIn(BaseModel):
    template: str
    source: str = "sample"


@app.post("/api/admin/mail/test")
def admin_mail_test(req: MailTestIn, user: CurrentUser = Depends(get_current_user)):
    """Отправить шаблон на тестовый адрес (MAIL_TEST_TO) — только владельцу."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    import time as _t
    from . import mail_templates as T
    from . import mailer
    if req.template not in T.TEMPLATES:
        raise HTTPException(400, "неизвестный шаблон")
    to = mailer.test_recipients()
    if not to:
        raise HTTPException(400, "не задан тестовый адрес MAIL_TEST_TO")
    now = _t.time()
    _MAIL_SENT[:] = [x for x in _MAIL_SENT if now - x < 3600]
    if len(_MAIL_SENT) >= _MAIL_PER_HOUR:
        raise HTTPException(429, "больше 30 тестовых писем за час — подождите")
    m = T.render(req.template, _mail_data(req.template, req.source, user.username), name=_mail_name(user))
    m = {**m, "subject": "[тест] " + m["subject"]}
    from . import mail_delivery
    try:
        mid = mail_delivery.deliver(user.username, "test", to[0], m, bulk=req.template.startswith("digest"))
    except mailer.MailError as e:
        raise HTTPException(502, str(e))
    _MAIL_SENT.append(now)
    userdata.log_event(user.username, "mail_test", {"template": req.template, "source": req.source})
    return {"ok": True, "to": to[0], "message_id": mid}


# ── Команды: сохранённые группы коллег, подключаются к делу «живьём» ──────────

def _bell_team_changes(changes: list[dict], actor: str) -> None:
    """Кто получил или потерял доступ к делам из-за команды — каждому уведомление."""
    for ch in changes or []:
        for u, team, role in ch.get("added") or []:
            _bell_case(ch["case_id"], "case_added", actor, users=[u], role=role,
                       role_label=userdata.CASE_ROLE_RU.get(role), team=team)
        if ch.get("removed"):
            _bell_case(ch["case_id"], "case_removed", actor, users=list(ch["removed"]))


class TeamIn(BaseModel):
    name: Optional[str] = None
    members: list[str] = []
    add: list[str] = []
    remove: list[str] = []


@app.get("/api/teams")
def teams_list(user: CurrentUser = Depends(get_current_user)):
    """Мои команды — состав и в скольких делах подключены."""
    return {"teams": userdata.list_teams(user.username)}


@app.post("/api/teams")
def teams_create(req: TeamIn, user: CurrentUser = Depends(get_current_user)):
    try:
        tid = userdata.create_team(user.username, req.name or "", req.members)
    except userdata.CaseError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "team_id": tid}


@app.patch("/api/teams/{team_id}")
def teams_update(team_id: int, req: TeamIn, user: CurrentUser = Depends(get_current_user)):
    """Переименовать, добавить или убрать людей: доступ к делам команды меняется сразу."""
    try:
        ch = userdata.update_team(user.username, team_id, name=req.name, add=req.add, remove=req.remove)
    except userdata.CaseError as e:
        raise HTTPException(403, str(e))
    _bell_team_changes(ch, user.username)
    return {"ok": True, "cases": len(ch)}


@app.delete("/api/teams/{team_id}")
def teams_delete(team_id: int, user: CurrentUser = Depends(get_current_user)):
    try:
        ch = userdata.delete_team(user.username, team_id)
    except userdata.CaseError as e:
        raise HTTPException(403, str(e))
    _bell_team_changes(ch, user.username)
    return {"ok": True}


class CaseTeamIn(BaseModel):
    team_id: int
    role: str = "editor"


@app.post("/api/cases/{case_id}/teams")
def cases_team_attach(case_id: int, req: CaseTeamIn, user: CurrentUser = Depends(get_current_user)):
    """Подключить свою команду к делу или сменить ей роль."""
    r = userdata.attach_team(case_id, user.username, req.team_id, req.role)
    if isinstance(r, str):
        raise HTTPException(403 if "владел" in r or "свою" in r else 400, r)
    added, removed = r
    _bell_team_changes([{"case_id": case_id, "added": added, "removed": removed}], user.username)
    return {"ok": True, "members": userdata.case_members(case_id, user.username),
            "teams": userdata.case_teams(case_id)}


@app.delete("/api/cases/{case_id}/teams/{team_id}")
def cases_team_detach(case_id: int, team_id: int, user: CurrentUser = Depends(get_current_user)):
    r = userdata.detach_team(case_id, user.username, team_id)
    if r is None:
        raise HTTPException(403, "отключить команду может только владелец дела")
    added, removed = r
    _bell_team_changes([{"case_id": case_id, "added": added, "removed": removed}], user.username)
    return {"ok": True, "members": userdata.case_members(case_id, user.username),
            "teams": userdata.case_teams(case_id)}


class CaseStatusIn(BaseModel):
    status: Optional[str] = None
    archived: Optional[bool] = None


@app.post("/api/cases/{case_id}/status")
def cases_status(case_id: int, req: CaseStatusIn, user: CurrentUser = Depends(get_current_user)):
    """Статус «Сбор материалов → В работе → Завершено» и архив (владелец)."""
    try:
        changes = userdata.set_case_status(case_id, user.username, req.status, req.archived)
    except userdata.CaseError as e:
        raise HTTPException(403 if "владел" in str(e) else 400, str(e))
    for ch in changes:
        if ch["kind"] == "archived":
            _bell_case(case_id, "case_status", user.username, archived=ch["on"])
        else:
            _bell_case(case_id, "case_status", user.username, status=ch["to"],
                       status_label=ch["label"])
    return {"ok": True, "changes": changes}


class CaseMsgIn(BaseModel):
    body: str
    mentions: list[str] = []
    refs: dict = {}
    reply_to: Optional[int] = None
    item_id: Optional[int] = None


def _snippet(body: str, n: int = 140) -> str:
    b = " ".join((body or "").split())
    return b if len(b) <= n else b[:n - 1].rstrip() + "…"


@app.get("/api/cases/{case_id}/talk")
def cases_talk(case_id: int, user: CurrentUser = Depends(get_current_user)):
    """Лента дела: обсуждение и комментарии к материалам."""
    t = userdata.case_talk(case_id, user.username)
    if t is None:
        raise HTTPException(404, "дело не найдено")
    return t


@app.post("/api/cases/{case_id}/talk")
def cases_talk_post(case_id: int, req: CaseMsgIn, user: CurrentUser = Depends(get_current_user)):
    """Сообщение в обсуждение или комментарий к материалу. Пишут все участники,
    включая «только смотрит». Упомянутым — «вас упомянули», автору сообщения,
    на которое ответили, и автору прокомментированного материала — «ответ»,
    остальным участникам — «новые сообщения» (склеиваются)."""
    try:
        m = userdata.add_case_msg(case_id, user.username, req.body, mentions=req.mentions,
                                  refs=req.refs, reply_to=req.reply_to, item_id=req.item_id)
    except userdata.CaseError as e:
        raise HTTPException(404 if "не найден" in str(e) else 400, str(e))
    from . import notices
    snip = _snippet(req.body)
    for kind, users, extra in notices.talk_targets(
            user.username, m["participants"], m["mentions"], m["reply_author"],
            m["item_author"] if req.item_id else None):
        # «новые сообщения» ведут в обсуждение, личное — к самому сообщению
        link = f"case:{case_id}:talk" + ("" if kind == "case_msg" else f":{m['msg_id']}")
        _bell_case(case_id, kind, user.username, users=users, link=link, snippet=snip, **extra)
    return {"ok": True, "msg_id": m["msg_id"]}


class CaseMsgEdit(BaseModel):
    body: str


@app.patch("/api/cases/{case_id}/talk/{msg_id}")
def cases_talk_edit(case_id: int, msg_id: int, req: CaseMsgEdit,
                    user: CurrentUser = Depends(get_current_user)):
    try:
        ok = userdata.edit_case_msg(case_id, msg_id, user.username, req.body)
    except userdata.CaseError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(403, "править можно только своё сообщение")
    return {"ok": True}


@app.delete("/api/cases/{case_id}/talk/{msg_id}")
def cases_talk_delete(case_id: int, msg_id: int, user: CurrentUser = Depends(get_current_user)):
    if not userdata.delete_case_msg(case_id, msg_id, user.username):
        raise HTTPException(403, "удалить можно своё сообщение; владелец дела — любое")
    return {"ok": True}


@app.post("/api/cases/{case_id}/seen")
def cases_seen(case_id: int, user: CurrentUser = Depends(get_current_user)):
    """Обсуждение прочитано: счётчик «новые» обнуляется, уведомления о нём гаснут."""
    if not userdata.mark_talk_seen(case_id, user.username):
        raise HTTPException(404, "дело не найдено")
    from . import notices
    notices.mark_read(user.username, link=f"case:{case_id}:talk", prefix=True)
    return {"ok": True}


class CaseMuteIn(BaseModel):
    muted: bool


@app.post("/api/cases/{case_id}/mute")
def cases_mute(case_id: int, req: CaseMuteIn, user: CurrentUser = Depends(get_current_user)):
    """«Не следить за делом»."""
    if not userdata.set_case_mute(case_id, user.username, req.muted):
        raise HTTPException(404, "дело не найдено")
    return {"ok": True, "muted": req.muted}


@app.get("/api/cases/{case_id}/history")
def cases_history(case_id: int, user: CurrentUser = Depends(get_current_user)):
    h = userdata.case_history(case_id, user.username)
    if h is None:
        raise HTTPException(404, "дело не найдено")
    return {"events": h}


@app.get("/api/cases/{case_id}/analysis/{analysis_id}")
def cases_analysis_version(case_id: int, analysis_id: int,
                           user: CurrentUser = Depends(get_current_user)):
    """Прошлая версия разбора — новый разбор её не затирает."""
    a = userdata.get_case_analysis(case_id, user.username, analysis_id)
    if not a:
        raise HTTPException(404, "версия не найдена")
    from . import notices
    notices.mark_read(user.username, link=f"case:{case_id}:analysis")
    return a


def _case_or_404(case_id: int, username: str) -> dict:
    case = userdata.get_case(case_id, username)
    if not case:
        raise HTTPException(404, "дело не найдено")
    return case


def _app_base(request: Request) -> str | None:
    """Адрес инструмента для ссылок в выгрузке («открыть отчёт»). Внутренний
    адрес контейнера в документ не пишем — по нему коллега ничего не откроет."""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if not host or host.split(":")[0] in ("127.0.0.1", "localhost", "0.0.0.0") or host.startswith("172."):
        return None
    proto = (request.headers.get("x-forwarded-proto") or "https").split(",")[0].strip()
    return f"{proto}://{host}"


def _export_extras(case_id: int, username: str, talk: int, hist: int):
    """Обсуждение и история для полной выгрузки — по выбору в меню «Выгрузить»."""
    t = (userdata.case_talk(case_id, username) or {}).get("messages") if talk else None
    h = userdata.case_history(case_id, username) if hist else None
    return t, h


@app.get("/api/cases/{case_id}/export.xlsx")
def cases_export_xlsx(case_id: int, request: Request, talk: int = 1, hist: int = 1,
                      user: CurrentUser = Depends(get_current_user)):
    from urllib.parse import quote as _q
    from . import case_export
    case = {**_case_or_404(case_id, user.username), "app_base": _app_base(request)}
    t, h = _export_extras(case_id, user.username, talk, hist)
    return Response(content=case_export.to_xlsx(case, talk=t, history=h),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition":
                             f"attachment; filename*=UTF-8''{_q('AuditLens_дело_' + case['title'][:60] + '.xlsx')}"})


@app.get("/api/cases/{case_id}/export.docx")
def cases_export_docx(case_id: int, request: Request, talk: int = 1, hist: int = 1,
                      user: CurrentUser = Depends(get_current_user)):
    from urllib.parse import quote as _q
    from . import case_export
    case = {**_case_or_404(case_id, user.username), "app_base": _app_base(request)}
    t, h = _export_extras(case_id, user.username, talk, hist)
    return Response(content=case_export.to_docx(case, talk=t, history=h),
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition":
                             f"attachment; filename*=UTF-8''{_q('AuditLens_дело_' + case['title'][:60] + '.docx')}"})


@app.delete("/api/cases/{case_id}/items/{item_id}")
def cases_del_item(case_id: int, item_id: int,
                   user: CurrentUser = Depends(get_current_user)):
    if not userdata.remove_case_item(case_id, item_id, user.username):
        raise HTTPException(403, "убрать материал может владелец дела или тот, кто его приобщил")
    return {"ok": True}


@app.delete("/api/cases/{case_id}")
def cases_delete(case_id: int, user: CurrentUser = Depends(get_current_user)):
    if not userdata.delete_case(case_id, user.username):
        raise HTTPException(403, "нет прав")
    _bell_case(case_id, "case_deleted", user.username)
    return {"ok": True}


@app.post("/api/cases/{case_id}/share")
def cases_share(case_id: int, req: dict,
                user: CurrentUser = Depends(get_current_user)):
    who = req.get("shared_with")
    prev = userdata.case_role(case_id, who) if who else None
    if not userdata.share_case(case_id, user.username, who):
        raise HTTPException(403, "делиться может только владелец")
    if prev is None:
        _bell_case(case_id, "case_added", user.username, users=[who],
                   role="editor", role_label=userdata.CASE_ROLE_RU["editor"])
    return {"ok": True}


@app.get("/api/cases/{case_id}/export.csv")
def cases_export(case_id: int, user: CurrentUser = Depends(get_current_user)):
    """Выгрузка дела — чтобы приложить к рабочему файлу проверки.

    Собирается на сервере, а не в браузере: у выгрузки должен быть один формат
    независимо от того, кто и откуда её взял.
    """
    import csv, io
    case = userdata.get_case(case_id, user.username)
    if not case:
        raise HTTPException(404, "дело не найдено")
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Дело", case["title"]])
    if case.get("note"):
        w.writerow(["Примечание", case["note"]])
    w.writerow(["Выгружено", datetime.now(timezone.utc).astimezone().strftime("%d.%m.%Y %H:%M")])
    w.writerow([])
    w.writerow(["№", "Тип", "Банк", "Название", "Адрес источника",
                "Доверие", "Дата обхода", "Комментарий аудитора"])
    for i, it in enumerate(case.get("items") or [], 1):
        w.writerow([i,
                    {"document": "документ", "review": "отзыв", "vsp": "сеть ВСП",
                     "offer": "продукт", "report": "отчёт"}.get(it["kind"], it["kind"]),
                    (it.get("review") or {}).get("bank") or it.get("bank_name") or "",
                    (it.get("review") or {}).get("summary") or it.get("title") or "",
                    it.get("url") or "",
                    it.get("trust_score") if it.get("trust_score") is not None else "",
                    str(it.get("fetched_at") or "")[:10],
                    it.get("note") or ""])
    # BOM: без него Excel открывает кириллицу как «РґРѕРєСѓРјРµРЅС‚»
    data = "﻿" + buf.getvalue()
    fname = f"audit-case-{case_id}.csv"
    return Response(content=data.encode("utf-8"),
                    media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.get("/api/knowledge/queue")
def knowledge_queue(user: CurrentUser = Depends(get_current_user)):
    """Состояние очереди индексации — доказательство, что фон доходит до конца.
    Внутреннее состояние процесса: отдаём владельцу (раньше было открыто всем)."""
    if not telemetry.is_admin(user.username):
        raise HTTPException(403, "admin only")
    from ..rag import ingest_queue
    return ingest_queue.stats()


class SemanticSearchRequest(BaseModel):
    query: str
    top_k: int = 8
    bank_slugs: Optional[list[str]] = None
    doc_types: Optional[list[str]] = None
    trust_min: float = 0.5


@app.post("/api/rag/semantic-search")
def rag_semantic_search(req: SemanticSearchRequest):
    """Прямой semantic-search без LLM. Возвращает топ-N фрагментов с метаданными.
    Используется в Knowledge UI для быстрого превью."""
    from ..rag.retriever import semantic_search
    if not req.query or not req.query.strip():
        raise HTTPException(400, "query пустой")
    try:
        results = semantic_search(
            req.query, top_k=req.top_k,
            bank_slugs=req.bank_slugs, doc_types=req.doc_types,
            trust_min=req.trust_min, exclude_sponsored=True,
        )
    except Exception as e:
        raise HTTPException(500, f"semantic_search failed: {e}")
    return {
        "query":   req.query,
        "results": [
            {
                "text":          r["text"][:500],
                "headings_path": r.get("headings_path"),
                "bank_slug":     r.get("bank_slug"),
                "bank_name":     r.get("bank_name"),
                "url":           r.get("url"),
                "doc_type":      r.get("doc_type"),
                "trust_score":   float(r.get("trust_score") or 0),
                "source_kind":   r.get("source_kind"),
                "fetched_at":    r["fetched_at"].isoformat() if r.get("fetched_at") else None,
                "relevance":     round(float(r.get("relevance", 0)), 3),
            } for r in results
        ],
        "count": len(results),
    }


@app.post("/api/rag/crawl-bank/{bank_slug}")
def rag_crawl_bank(bank_slug: str, background_tasks: BackgroundTasks):
    """Crawl key_pages одного банка (ingest + chunk + embed). Запускается в фоне."""
    def _do():
        try:
            r = crawl_one_bank(bank_slug)
            log.info("crawl-bank %s done: %s", bank_slug, r.get("chunks_added"))
        except Exception as e:
            log.warning("crawl-bank %s failed: %s", bank_slug, e)
    background_tasks.add_task(_do)
    return {"started": True, "bank_slug": bank_slug}


@app.post("/api/rag/crawl-all")
def rag_crawl_all(background_tasks: BackgroundTasks):
    """Crawl всех банков с заполненным bank_profile. Долгая операция (10-30 мин)."""
    def _do():
        try:
            r = crawl_all_profiles()
            log.info("crawl-all done: %s banks, %s total chunks",
                     r.get("banks"), r.get("total_chunks_added"))
        except Exception as e:
            log.warning("crawl-all failed: %s", e)
    background_tasks.add_task(_do)
    return {"started": True}


@app.get("/api/rag/review-summary/{bank_slug}")
def rag_review_summary(bank_slug: str, period: str = "all"):
    """Возвращает агрегированный review_summary для банка."""
    rows = q("""
        SELECT b.slug, b.name, rs.period, rs.total_reviews, rs.avg_rating,
               rs.sentiment_pos, rs.sentiment_neg, rs.sentiment_neu,
               rs.top_complaints, rs.top_praise, rs.by_source, rs.generated_at
          FROM review_summary rs
          JOIN bank b USING(bank_id)
         WHERE b.slug = :s AND rs.period = :p
    """, {"s": bank_slug, "p": period})
    if not rows:
        raise HTTPException(404, f"summary not built for {bank_slug}/{period}")
    return rows[0]


# ── AI chat ───────────────────────────────────────────────────────────────────

class ChatRequest(BaseModel):
    question: str
    history: list = []
    force_deep: Optional[bool] = None    # None=auto, True=force deep mode, False=force quick
    session_id: Optional[int] = None     # продолжение существующей сессии истории
    deck_report_id: Optional[int] = None  # кнопка «Презентация» под отчётом: по какому отчёту
    fresh: bool = False                  # «собрать заново»: не продолжать прошлый отчёт
    # Единое поле ввода: чем отвечать (answer | report | reply | deck) и кто
    # решил (user — человек нажал «Нужен отчёт»/«Хватит короткого», model —
    # шаг подготовки). Пусто — решит сервер (ai/router.py).
    route: Optional[str] = None
    route_by: Optional[str] = None
    resend: bool = False                 # тот же вопрос с другой глубиной: в историю дважды не писать
    # Клиент умеет подключаться к прогону заново (web/ai_runs.py): тогда обрыв
    # соединения прогон не останавливает. Вкладка со старым клиентом признака не
    # шлёт — для неё обрыв по-прежнему означает остановку (её «Остановить» — это обрыв).
    detach: bool = False


async def _title_later(report_id: int, session_id: int | None, question: str,
                       body: str) -> None:
    """Название отчёта без брифа (быстрый ответ, уточнение): быстрая модель по
    цепочке вопросов беседы. Сбой — остаётся эвристика, сохранённая сразу."""
    from ..ai import report_title as _rt
    try:
        qs = await asyncio.to_thread(userdata.session_questions, session_id)
        prior = qs[:-1] if qs and qs[-1] == question else qs
        t = await _rt.llm_title(question, body, prior)
        if not t:
            return
        await asyncio.to_thread(userdata.set_report_title, report_id, t)
        await asyncio.to_thread(userdata.title_session_from_report, session_id, t)
    except Exception:  # noqa: BLE001
        log.warning("название отчёта %s не составлено", report_id, exc_info=True)


async def _persisting_stream(inner, username: str, session_id: int, question: str, *, run=None):
    """Оборачивает stream_analysis: прозрачно проксирует SSE-события, попутно
    копит финальный ответ+источники и по завершении сохраняет сообщение ассистента
    и (для содержательных ответов) отчёт. Копим так же, как фронт: text-чанки +
    report_replace (перекрывает) + sources.

    run — прогон из реестра (web/ai_runs.py), передаётся ЯВНО: поток исполняется
    отдельной задачей и не привязан к соединению. Из него берётся причина
    остановки, в него кладётся итог (готов / остановлен / сорвался, номер отчёта).
    """
    # Метка разбора уже поставлена эндпоинтом — здесь только запоминаем её,
    # чтобы в конце привязать сохранённый отчёт к прочитанным страницам
    # (в момент чтения номера отчёта ещё не существует).
    run_id = (run.run_id if run is not None else None) or runctx.current_run_id()

    parts: list[str] = []
    lead_parts: list[str] = []   # резюме и план проверки приходят последними, а стоят первыми
    replaced: Optional[str] = None
    sources: list = []
    charts: list = []
    viz: list = []                # визуализации дизайнера, по номеру маркера [[VIZ:n]]
    mode: Optional[str] = None
    persisted = False
    # Волна 9: артефакты верификации живут в payload, а не один прогон.
    # Сохранённый/расшаренный отчёт показывал те же числа БЕЗ плашек «требует
    # ручной проверки» и без «на часть вопроса ответа нет» — коллега по ссылке
    # видел отчёт «чище», чем автор в момент прогона.
    verification: Optional[dict] = None
    gaps: Optional[dict] = None
    ranking: Optional[dict] = None
    insights: Optional[list] = None
    # Быстрый ответ: движок, шаги агента и сводка прогона — в meta сообщения,
    # чтобы качество ИИ-аналитика можно было разбирать по истории, а не по памяти.
    engine: Optional[str] = None
    tools_used: list[str] = []
    run_meta: Optional[dict] = None
    files: list = []                     # файлы, которые агент отдал в ответе (ai/agent_files.py)
    report_title: Optional[str] = None   # из брифа отчёта; у быстрых — составим после
    saved_title: Optional[str] = None
    # Как понят вопрос (задача, рамка) и сколько занял каждый шаг — в payload
    # отчёта: по ним «Пульс» видит, на что уходит время и какие задачи ставят.
    plan_info: Optional[dict] = None
    timings: Optional[dict] = None
    # Снимок фактов отчёта (служебное событие memory): сохраняется рядом с
    # отчётом, чтобы следующий вопрос разговора начал с собранного.
    memory: Optional[dict] = None
    # Чем помощник решил отвечать и кто это решил (модель, правила, человек):
    # по этому «Пульс» видит, как часто выбор глубины приходится поправлять.
    route_info: dict = {}
    t0 = time.monotonic()
    # Лента шагов и сводка прогона — «как получен ответ»: сохраняются рядом с
    # ответом, чтобы ход работы был виден и при открытии разговора из истории.
    from ..ai.run_trace import Recorder
    rec = Recorder(lambda: time.monotonic() - t0)

    def _persist(finished: bool) -> int | None:
        """Сохранить ответ (и отчёт, если тянет). Возвращает report_id или None.
        finished — пришёл done; без него прогон остановлен или оборван.
        Итог прогона (готов / остановлен / сорвался) и время пишутся в событие
        ai_run_end — по нему «Пульс» видит сорванные отчёты (аудит 03.10, ПУЛ-02);
        раньше сбой выглядел как обычный ответ, а «Ошибки» были пусты."""
        nonlocal saved_title
        body = replaced if replaced is not None else "".join(lead_parts) + "".join(parts)
        if body and "[[FILE:" in body:   # метки файлов → «имя файла» (PDF, дело, история)
            from ..ai import agent_files
            body = agent_files.replace_markers(body, files)
        elapsed = round(time.monotonic() - t0)
        rec.finish(finished)
        from ..research.gptr.stream import FAIL_PREFIXES
        failed = bool(body and body.strip()) and (
            body.strip().startswith(FAIL_PREFIXES) or (mode == "deep" and len(body.strip()) < 300))
        status = ("failed" if failed or not (body and body.strip()) and finished
                  else "ok" if finished else "stopped")
        # Почему прогон не дошёл до конца: человек остановил, сменил глубину,
        # никто не слушал дольше предела, сервис перезапускался. Без причины
        # остановку не отличить от обрыва — а человеку и «Пульсу» это разное.
        why = (run.why if run is not None else None) if not finished else None
        end = {"status": status, "mode": mode, "elapsed_s": elapsed,
               "session_id": session_id, "body_len": len((body or "").strip()),
               **route_info}
        if run_id:
            end["run_id"] = run_id
        if why:
            end["why"] = why
        if run is not None and run.listeners == 0:
            end["unattended"] = True      # дособран (или остановлен), когда никто не смотрел
        userdata.log_event(username, "ai_run_end", end)
        if run is not None:
            run.status = status
        if not (body and body.strip()):
            return None
        try:
            banks = userdata.parse_query_signals(question).get("banks", [])
            # сорванный прогон — сообщение в беседе, а не отчёт в истории;
            # остановленный — отчёт с пометкой (частичный результат не теряем)
            # ответ с файлом — всегда отчётом: им можно поделиться и приобщить к делу,
            # а файл откроется тем, кому открыт отчёт (ai/agent_files.get)
            is_report = not failed and ((mode == "deep") or (len(body) > 800) or bool(files))
            report_id = None
            if is_report:
                from ..ai import report_title as _rt
                saved_title = report_title or _rt.heuristic_title(question)
                report_id = userdata.save_report(
                    username, session_id, question, body,
                    payload={"sources": sources, "mode": mode, "charts": charts,
                             "viz": viz,
                             "verification": verification, "gaps": gaps,
                             "ranking": ranking, "insights": insights,
                             "status": status, "elapsed_s": elapsed,
                             "stop_reason": why,
                             "files": files or None,
                             "plan": plan_info, "timings": timings,
                             "trace": rec.trace or None, "run": rec.run or None,
                             "payload_v": 2},
                    banks=banks, title=saved_title)
                if run is not None:
                    run.report_id, run.title = report_id, saved_title
                if report_title:
                    userdata.title_session_from_report(session_id, report_title)
                else:
                    # Быстрый ответ и уточнение: название составит быстрая
                    # модель по цепочке вопросов — в фоне, ответ не ждёт.
                    asyncio.create_task(_title_later(report_id, session_id, question, body))
                # Само-дополняющийся профиль: каждый 3-й отчёт обновляем
                # LLM-нарратив интересов (в фоне, не блокируя ответ).
                try:
                    if userdata.count_reports(username) % 3 == 0:
                        from .profile_ai import generate_profile_note
                        asyncio.create_task(generate_profile_note(username))
                except Exception:
                    pass
            meta = {"sources": sources, "mode": mode, "report_id": report_id,
                    "status": status, "elapsed_s": elapsed}
            if why:
                meta["stop_reason"] = why
            if engine:
                meta["engine"] = engine
            if tools_used:
                meta["tools"] = tools_used[:60]
            if files:
                meta["files"] = files
            if run_meta:
                meta["run"] = run_meta
            if rec.trace:
                meta["trace"] = rec.trace
            meta.update(route_info)
            userdata.add_message(session_id, "assistant", body, meta)
            # Достраиваем связь «документ → отчёт»: страницы уже легли в базу
            # знаний с run_id, а номер отчёта появился только сейчас.
            if report_id:
                try:
                    with db.session() as s:
                        s.execute(text("""
                            UPDATE document_origin SET report_id = :r
                             WHERE run_id = :run AND report_id IS NULL
                        """), {"r": report_id, "run": run_id})
                except Exception:
                    pass
            return report_id
        except Exception:
            log.warning("[ai_analyze] persist failed", exc_info=True)
            return None

    try:
        # Сразу отдаём фронту session_id, чтобы следующий вопрос продолжил эту сессию.
        # Внутри try: остановка на первом же событии тоже должна записать итог
        # прогона — иначе заказ остаётся в журнале без конца.
        yield json.dumps({"type": "session", "session_id": session_id}, ensure_ascii=False)
        async for ev in inner:
            internal = False
            try:
                data = json.loads(ev)
                t = data.get("type")
                try:
                    rec.feed(data)
                except Exception:  # noqa: BLE001 — лента шагов не должна ронять ответ
                    log.debug("[ai_analyze] run trace", exc_info=True)
                if t == "memory":
                    # служебное: клиенту не отдаём (сотни килобайт фактов)
                    internal = True
                    if isinstance(data.get("data"), dict):
                        memory = data["data"]
                elif t == "route":
                    route_info = {"route": data.get("value"), "route_by": data.get("by")}
                elif t == "text":
                    if data.get("chunk"):
                        parts.append(data["chunk"])
                    elif isinstance(data.get("text"), str):
                        replaced = data["text"]
                elif t == "lead" and data.get("chunk"):
                    lead_parts.append(data["chunk"])
                elif t == "report_replace" and isinstance(data.get("text"), str):
                    replaced = data["text"]
                elif t == "sources" and isinstance(data.get("sources"), list):
                    sources = data["sources"]
                elif t == "viz" and data.get("html"):
                    viz.append({"n": data.get("n"), "section": data.get("section"),
                                "html": data["html"]})
                elif t == "chart" and isinstance(data.get("spec"), dict):
                    charts.append(data["spec"])   # графики — в payload отчёта
                elif t == "verification":
                    verification = {k: v for k, v in data.items() if k != "type"}
                elif t == "gaps":
                    gaps = {k: v for k, v in data.items() if k != "type"}
                elif t == "ranking" and isinstance(data.get("entries"), list):
                    ranking = {k: v for k, v in data.items() if k != "type"}
                elif t == "insights" and isinstance(data.get("items"), list):
                    insights = data["items"]
                elif t == "mode":
                    mode = data.get("value")
                elif t == "plan":
                    plan_info = {k: data.get(k) for k in ("task", "scope", "checks", "deliverable",
                                                          "period", "subjects", "question_nature",
                                                          "continues", "subject_labels")}
                elif t == "report_title" and data.get("title"):
                    report_title = str(data["title"])[:200]
                elif t == "engine":
                    engine = data.get("value")
                elif t == "tool_call" and data.get("name"):
                    tools_used.append(str(data["name"]))
                elif t == "run_meta":
                    run_meta = {k: v for k, v in data.items() if k != "type"}
                elif t == "files" and isinstance(data.get("ids"), list):
                    # Агент вставил метки [[FILE:…]] — файлы становятся этого
                    # пользователя; фронту — имена и размеры для карточек «Скачать».
                    from ..ai import agent_files
                    files = await asyncio.to_thread(agent_files.claim, data["ids"],
                                                    username, session_id)
                    ev = json.dumps({"type": "files", "files": files}, ensure_ascii=False)
                elif t == "done" and not persisted:
                    # Персистим ДО done: клиент успевает получить report_id
                    # (кнопка «Поделиться» доступна сразу после прогона).
                    if isinstance(data.get("timings"), dict):
                        timings = data["timings"]
                    persisted = True
                    rid = _persist(True)
                    if rid:
                        if memory and mode == "deep":
                            from ..research.gptr import memory as _mem
                            asyncio.create_task(asyncio.to_thread(
                                _mem.save, rid, session_id, username, memory))
                        yield json.dumps({"type": "report_saved", "report_id": rid,
                                          "title": saved_title},
                                         ensure_ascii=False)
            except Exception:
                pass
            if internal:
                continue
            yield ev
    finally:
        if not persisted:      # обрыв соединения/стрима без done — не теряем ответ
            _persist(False)


@app.post("/api/ai/analyze")
async def ai_analyze(req: ChatRequest, user: CurrentUser = Depends(get_current_user)):
    # ── Demo hook: если DEMO_MODE=1 и вопрос совпадает с trigger_keywords ──
    # одного из demo/responses/*.json — стримим заготовленный ответ за ~25-30s.
    # Любые ДРУГИЕ вопросы идут в нормальный pipeline.
    if is_demo_mode_active():
        demo_resp = find_demo_response(req.question)
        if demo_resp is not None:
            return EventSourceResponse(
                stream_demo_response(req.question, demo_resp),
                media_type="text/event-stream",
                ping=10,
                headers={
                    "Cache-Control": "no-cache, no-transform",
                    "X-Accel-Buffering": "no",
                    "Content-Encoding": "identity",
                },
            )

    if not os.getenv("LLM_API_KEY"):
        raise HTTPException(503, "LLM_API_KEY не задан в .env")

    # Запрос о частном лице — не в модель и не в поиск, в базе — без ФИО и
    # реквизитов (web/pd_guard.py). Ответ — объяснение в обычном потоке.
    from . import pd_guard
    pd_found = pd_guard.check(req.question)
    if pd_found:
        try:
            userdata.touch_user(user.username, user.name)
            userdata.log_event(user.username, "ai_query",
                               {"question": pd_guard.mask(req.question), "blocked": "personal_data",
                                "found": pd_found, "deep_requested": bool(req.force_deep)})
        except Exception:
            log.warning("[ai_analyze] blocked-query log failed", exc_info=True)
        return EventSourceResponse(pd_guard.stream_refusal(pd_found), media_type="text/event-stream",
                                   headers={"Cache-Control": "no-cache, no-transform",
                                            "X-Accel-Buffering": "no", "Content-Encoding": "identity"})

    username = user.username
    from . import ai_runs
    from ..ai import router as _ai_router
    # Чем отвечать, решаем ДО запуска: от маршрута зависит, можно ли вообще
    # начинать (не больше одного идущего отчёта на человека). Обычно маршрут
    # приходит с запросом — его выбрал шаг подготовки или человек.
    route, route_by = req.route, req.route_by
    if req.deck_report_id:
        effective = "deck"
    elif route in _ai_router.ROUTES:
        effective = _ai_router.guard(route, req.history)
    else:
        route, route_by = await resolve_route(req.question, req.history, req.force_deep)
        effective = route
    # Новый запрос в том же разговоре останавливает прежний прогон: смена
    # глубины («Нужен отчёт», «Хватит короткого»), «Собрать заново», повтор.
    # Ждём, пока он сохранит, что успел: иначе ответы в истории перепутаются.
    same = ai_runs.running_in_session(username, req.session_id)
    if effective == "report":
        busy = [r for r in ai_runs.running_reports(username) if r not in same]
        if busy:
            # Два отчёта одного человека одновременно не собираем: каждый — это
            # минуты работы и заметные деньги, а второй почти всегда запущен
            # по ошибке (не увидел, что первый ещё идёт).
            return JSONResponse(status_code=409, content={
                "detail": "У вас уже собирается отчёт. Дождитесь его или остановите.",
                "busy": busy[0].public()})
    for prev in same:
        await ai_runs.stop_and_wait(
            prev, "redo" if req.fresh else "switch" if req.resend else "superseded")

    # Персонализация: заводим/продолжаем сессию истории, сохраняем вопрос,
    # обновляем профиль интересов, логируем событие (всё best-effort — не должно
    # уронить ответ, если БД недоступна).
    session_id = req.session_id
    run_id = runctx.new_run_id()
    try:
        userdata.touch_user(username, user.name)
        session_id = userdata.get_or_create_session(username, req.session_id, req.question)
        if not (req.resend and req.session_id):
            userdata.add_message(session_id, "user", req.question,
                                 {"force_deep": req.force_deep})
        # тот же вопрос с другой глубиной — в интересы второй раз не считаем
        signals = (userdata.parse_query_signals(req.question) if req.resend else
                   userdata.update_interests_from_query(username, req.question))
        # Режим здесь ещё НЕ известен: «глубоко или быстро» решает маршрутизатор
        # уже в процессе, а флаг запроса — только пожелание. Фактический режим
        # ложится в chat_message.meta, оттуда его и читает карточка человека.
        # run_id и node — чтобы после перезапуска сервиса найти прогоны, которые
        # он оборвал (ai_query без ai_run_end с тем же run_id), и сказать о них.
        userdata.log_event(username, "ai_query",
                           {"question": req.question, "session_id": session_id,
                            "deep_requested": bool(req.force_deep),
                            "route_requested": req.route, "route_by": req.route_by,
                            "route": effective, "run_id": run_id, "node": _ai_node(),
                            **signals})
    except Exception:
        log.warning("[ai_analyze] pre-persist failed", exc_info=True)

    # Метку разбора ставим ЗДЕСЬ, до создания задачи прогона: контекст задачи
    # копируется в момент её создания, поэтому отметка, поставленная выше по
    # стеку, доходит до всех порождённых задач — включая агентов deep-research.
    runctx.set_origin(kind="report", username=username, session_id=session_id,
                      question=req.question, run_id=run_id)

    from ..research.gptr import memory as _report_memory
    inner = stream_analysis(req.question, req.history, force_deep=req.force_deep,
                            session_hint=(f"{user.username}-{session_id}"
                                          if session_id else user.username),
                            deck_report_id=req.deck_report_id, fresh=bool(req.fresh),
                            route=route, route_by=route_by)
    # Прогон идёт отдельной задачей и не зависит от этого соединения
    # (web/ai_runs.py): ответ на запрос только читает его буфер. Состояние
    # прогона передаём явно — и в сохраняющий поток, и в реестр.
    run = ai_runs.Run(run_id=run_id, username=username, session_id=session_id,
                      question=req.question, route=effective, detach=bool(req.detach))
    gen = (_persisting_stream(inner, username, session_id, req.question, run=run)
           if session_id else _report_memory.without_event(inner))
    ai_runs.start(run, gen)
    return _ai_run_response(run)


async def _ai_reconcile_later() -> None:
    try:
        n = await asyncio.to_thread(_ai_reconcile_lost)
        if n:
            log.warning("[ai_runs] прошлый перезапуск оборвал прогонов: %d — людям сказано", n)
    except Exception:  # noqa: BLE001 — нет базы или миграций: старту это не мешает
        log.info("[ai_runs] сверка оборванных прогонов не выполнена", exc_info=True)


def _ai_node() -> str:
    """Отметка «этот экземпляр сервиса»: по ней после перезапуска ищем только
    свои оборванные прогоны, а не прогоны соседнего стенда с той же базой."""
    import hashlib
    import socket
    return hashlib.sha1(f"{socket.gethostname()}|{os.getcwd()}".encode()).hexdigest()[:10]


def _ai_run_response(run, after: int = 0):
    """Поток событий прогона, начиная с события № after.

    Deep-research pipeline идёт 90-300s. Между phase-событиями могут быть
    длинные паузы (LLM-запросы по 30-60s). Без keep-alive проксики/браузер
    рвут idle-соединение. ping=10 шлёт SSE-комментарий ':\n\n' каждые 10s —
    это валидный SSE no-op, фронт игнорирует, прокси-таймауты не срабатывают;
    по тем же пингам клиент понимает, что соединение живо.
    """
    from starlette.background import BackgroundTask
    from . import ai_runs
    sub = ai_runs.subscribe(run, after)
    return EventSourceResponse(
        sub,
        media_type="text/event-stream",
        ping=10,
        headers={
            "Cache-Control": "no-cache, no-transform",
            # Отключаем буферизацию у nginx/прокси (если в будущем встанут)
            "X-Accel-Buffering": "no",
            # Длинный response — гарантируем без сжатия, которое тоже буферизует
            "Content-Encoding": "identity",
        },
        # генератор, оставшийся на yield после разрыва, закрываем сразу: иначе
        # слушатель числился бы подключённым до сборки мусора
        background=BackgroundTask(sub.aclose),
    )


# ── Прогоны ИИ-помощника: подключиться заново, остановить, что идёт ──────────
# Прогон не привязан к соединению (web/ai_runs.py). Эти адреса — всё, что нужно
# клиенту, чтобы вернуться к нему после обрыва связи или перезагрузки страницы.

def _ai_run_fate(username: str, run_id: str) -> dict | None:
    """Что стало с прогоном, которого нет в памяти: окончился раньше (итог —
    в событии ai_run_end) либо оборван перезапуском сервиса (итога нет)."""
    try:
        rows = q("""
            SELECT kind, payload, ts FROM user_event
             WHERE username = :u AND kind IN ('ai_query', 'ai_run_end')
               AND payload->>'run_id' = :r
             ORDER BY ts""", {"u": username, "r": run_id})
    except Exception:  # noqa: BLE001 — нет базы: о судьбе прогона сказать нечего
        return None
    asked = next((r for r in rows if r["kind"] == "ai_query"), None)
    end = next((r for r in rows if r["kind"] == "ai_run_end"), None)
    if not asked and not end:
        return None
    ap, ep = (asked or {}).get("payload") or {}, (end or {}).get("payload") or {}
    out = {"run_id": run_id, "session_id": ap.get("session_id") or ep.get("session_id"),
           "question": ap.get("question") or "", "route": ap.get("route") or ep.get("route"),
           "report_id": None, "title": None}
    if end:
        st = ep.get("status")
        out.update(state={"ok": "done", "failed": "failed"}.get(st, "stopped"), why=ep.get("why"))
    else:
        out.update(state="stopped", why="restart")
    return out


class AiRunStopIn(BaseModel):
    why: Optional[str] = None       # user | switch | redo — что нажал человек


@app.get("/api/ai/runs")
async def ai_runs_list(mark: Optional[str] = None,
                       user: CurrentUser = Depends(get_current_user)):
    """Что показать человеку при возвращении: его прогоны, которые ещё идут, и
    окончившиеся, итог которых он не видел. mark — прогон, который помнит
    вкладка: если сервис о нём не знает, говорим, чем он кончился."""
    from . import ai_runs
    runs = ai_runs.active(user.username)
    lost = None
    if mark and not ai_runs.get(mark, user.username):
        lost = await asyncio.to_thread(_ai_run_fate, user.username, mark[:32])
    return {"runs": runs, "mark": lost}


@app.get("/api/ai/runs/{run_id}/stream")
async def ai_run_stream(run_id: str, after: int = 0,
                        user: CurrentUser = Depends(get_current_user)):
    """Подключиться к прогону: события с № after. Идущий прогон продолжает
    отдавать ход работы, оконченный — отдаёт остаток и итог."""
    from . import ai_runs
    run = ai_runs.get(run_id, user.username)
    if run is None or (not run.running and run.n_events and not run.events):
        # в памяти прогона нет (сервис перезапускался) или буфер уже сброшен:
        # итог — в истории; клиенту говорим, чем кончилось
        fate = run.public() if run is not None else await asyncio.to_thread(
            _ai_run_fate, user.username, run_id[:32])
        return JSONResponse(status_code=410 if fate else 404,
                            content={"detail": "run_gone", "run": fate})
    return _ai_run_response(run, max(0, after))


@app.post("/api/ai/runs/{run_id}/stop")
async def ai_run_stop(run_id: str, req: AiRunStopIn,
                      user: CurrentUser = Depends(get_current_user)):
    """Явная остановка прогона: «Остановить», смена глубины ответа, «Собрать
    заново». Разрыв соединения остановкой не считается."""
    from . import ai_runs
    run = ai_runs.get(run_id, user.username)
    if run is None:
        raise HTTPException(404, "прогон не найден")
    why = req.why if req.why in ("user", "switch", "redo") else "user"
    stopped = await ai_runs.stop_and_wait(run, why)
    ai_runs.ack(run)                 # человек сам остановил — напоминать не о чем
    return {"ok": True, "stopped": stopped, "state": run.state, "why": run.why,
            "report_id": run.report_id}


@app.post("/api/ai/runs/{run_id}/ack")
async def ai_run_ack(run_id: str, user: CurrentUser = Depends(get_current_user)):
    """Клиент показал итог прогона человеку: строка «отчёт готов — открыть» и
    уведомление в колокольчике больше не нужны."""
    from . import ai_runs
    run = ai_runs.get(run_id, user.username)
    if run is not None:
        await asyncio.to_thread(ai_runs.ack, run)
    return {"ok": True}


def _ai_reconcile_lost() -> int:
    """После запуска: прогоны, которые оборвал прошлый перезапуск (заказ есть,
    итога нет), получают итог «оборван обновлением сервиса», а человек, ждавший
    отчёт, — уведомление. Мягкая остановка пишет это сама (ai_runs.shutdown);
    здесь — страховка на случай, когда процесс убит без остановки."""
    from . import ai_runs, notices
    rows = q("""
        SELECT a.username, a.payload FROM user_event a
         WHERE a.kind = 'ai_query' AND a.ts > now() - interval '3 hours'
           AND a.payload->>'node' = :node AND a.payload->>'run_id' IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM user_event e
                            WHERE e.kind = 'ai_run_end' AND e.username = a.username
                              AND e.ts >= a.ts
                              AND e.payload->>'run_id' = a.payload->>'run_id')""",
             {"node": _ai_node()})
    n = 0
    for r in rows:
        p = r["payload"] or {}
        if ai_runs.get(p.get("run_id") or ""):
            continue                      # прогон этого процесса: он идёт
        route = p.get("route")
        userdata.log_event(r["username"], "ai_run_end",
                           {"status": "stopped", "why": "restart", "run_id": p.get("run_id"),
                            "session_id": p.get("session_id"), "route": route,
                            "mode": "deep" if route == "report" else None,
                            "elapsed_s": None, "body_len": 0, "unattended": True})
        if route in ai_runs.LONG_ROUTES and p.get("session_id"):
            notices.notify([r["username"]], "ai_cut", link=f"chat:{p['session_id']}",
                           ref={"what": "deck" if route == "deck" else "report",
                                "name": p.get("question") or "", "why": "restart",
                                "saved": False})
        n += 1
    return n


# ── Clarify (модуль «asking») — уточняющая воронка ПЕРЕД research ─────────────
class ClarifyRequest(BaseModel):
    question: str
    history: list = []
    answers: Optional[list] = None    # None → генерим вопросы; задан → собираем enriched
    deep: bool = False
    auto: bool = False                # единое поле ввода: заодно решить, чем отвечать

CLARIFY_TIMEOUT = float(os.getenv("CLARIFY_TIMEOUT", "40"))


@app.post("/api/ai/clarify")
async def ai_clarify(req: ClarifyRequest):
    """Синхронный JSON (НЕ SSE). Два режима:
      answers is None → {complete, reason, questions} — нужна ли воронка и какие вопросы;
      answers задан    → {enriched_question, original} — обогащённый промпт для research."""
    # Demo-режим: воронку пропускаем — переписанный промпт сломал бы trigger_keywords.
    if is_demo_mode_active() and find_demo_response(req.question) is not None:
        return {"complete": True, "questions": [], "reason": "demo"}
    if req.auto and req.answers is None:
        from . import pd_guard as _pd
        if _pd.check(req.question):      # о частном лице в модель не отправляем и здесь
            return {"complete": True, "questions": [], "reason": "personal_data"}
        from ..ai.clarify import prepare as _prepare
        return await _prepare(req.question, req.history, timeout=CLARIFY_TIMEOUT)
    # Запрос о частном лице в модель не отправляем и здесь: ответит отказом /analyze
    from . import pd_guard
    if pd_guard.check(req.question):
        if req.answers is not None:
            return {"enriched_question": req.question, "original": req.question}
        return {"complete": True, "questions": [], "reason": "personal_data"}
    # Крышка по времени. Воронка НЕОБЯЗАТЕЛЬНА (fail-open → сразу research), а
    # экран всё это время показывает «Анализирую запрос…». 04.09 один вызов ушёл
    # на резервную модель и думал 4,5 минуты — со стороны это «зависло».
    # Лучше пропустить уточнение, чем держать человека перед статичным экраном.
    try:
        if req.answers is not None:
            enriched = await asyncio.wait_for(
                build_enriched_question(req.question, req.answers), timeout=CLARIFY_TIMEOUT)
            return {"enriched_question": enriched, "original": req.question}
        return await asyncio.wait_for(
            generate_clarifications(req.question, req.history), timeout=CLARIFY_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("clarify: не уложился в %sс — идём в research без уточнения",
                    CLARIFY_TIMEOUT)
        if req.answers is not None:
            return {"enriched_question": req.question, "original": req.question}
        return {"complete": True, "questions": [], "reason": "timeout"}


# ── PDF export ───────────────────────────────────────────────────────────────

class PdfExportRequest(BaseModel):
    question: str
    report_md: str
    sources: list[dict] = []
    meta: Optional[dict] = None
    # Verification + конфликты — отдельным полем чтобы рендерить как
    # styled-секцию в PDF (как в UI), а не сырым markdown'ом.
    verification: Optional[dict] = None
    # Charts specs (тот же формат что приходит через SSE event 'chart')
    # — будут отрендерены Chart.js'ом в Playwright Chromium и снапшотнуты
    # в PDF как самостоятельная секция перед источниками.
    charts: list[dict] = []
    # Визуализации дизайнера: уже санитизированная разметка по номеру [[VIZ:n]]
    viz: list[dict] = []
    # Богатые виджеты UI, которых раньше не было в PDF — рендерятся как
    # styled-секции (рейтинг-карточки, инсайты, пробелы, claim-check).
    ranking: Optional[dict] = None
    insights: list[dict] = []
    gaps: Optional[dict] = None
    claim_check: Optional[dict] = None
    # Название и дата — из сохранённого отчёта по report_id (сервер проверяет
    # доступ); поля с клиента — только запасной вариант для несохранённого.
    report_id: Optional[int] = None
    kind: Optional[str] = None           # "quick" — быстрый ответ: компактный PDF без обложки
    title: Optional[str] = None
    report_date: Optional[str] = None
    author: Optional[str] = None

def _viz_clean(items: list) -> list[dict]:
    """Разметка визуализаций приходит от клиента — доверять ей нельзя, даже
    если когда-то её сгенерировали мы: та же финальная очистка."""
    from ..research.gptr import viz as _viz
    out = []
    for v in items[:50]:
        if not isinstance(v, dict):
            continue
        try:
            n = int(v.get("n"))
        except (TypeError, ValueError):
            continue
        if not 0 <= n < 50:
            continue
        out.append({"n": n, "section": str(v.get("section") or "")[:40],
                    "html": _viz.resanitize(str(v.get("html") or ""))})
    return out


@app.post("/api/ai/export-pdf")
async def ai_export_pdf(req: PdfExportRequest, user: CurrentUser = Depends(get_current_user)):
    """PDF отчёта: обложка-резюме с оглавлением → разделы → ограничения →
    источники. Chromium (Playwright), два прохода — ~4–6 с на отчёт."""
    if not req.report_md or len(req.report_md) < 100:
        raise HTTPException(400, "Пустой отчёт")
    from urllib.parse import quote as _quote
    from .pdf_export import _doc_title, _report_day, export_report_to_pdf, pdf_filename
    title, rdate, author, rid = req.title, req.report_date, req.author, None
    kind = "quick" if req.kind == "quick" else "report"
    if req.report_id:
        try:
            r = await asyncio.to_thread(userdata.get_report, int(req.report_id), user.username)
        except Exception:  # noqa: BLE001
            r = None
        if r:
            rid = int(req.report_id)
            if ((r.get("payload") or {}).get("mode")) == "quick":
                kind = "quick"
            title = r.get("title") or title
            rdate = r.get("created_at") or rdate
            author = r.get("owner_name") or r.get("owner") or author
    try:
        pdf_bytes = await asyncio.wait_for(asyncio.get_event_loop().run_in_executor(
            None,
            lambda: export_report_to_pdf(
                question=req.question, report_md=req.report_md,
                sources=req.sources or [], meta=req.meta or {},
                verification=req.verification,
                charts=req.charts or [], viz=_viz_clean(req.viz or []),
                ranking=req.ranking, insights=req.insights or [],
                gaps=req.gaps, claim_check=req.claim_check,
                title=title, report_id=rid, report_date=rdate, author=author, kind=kind),
        ), timeout=120)
    except Exception as e:
        logging.getLogger(__name__).warning("PDF export failed: %s", e)
        raise HTTPException(500, f"Не удалось собрать PDF: {str(e)[:200]}")
    fname = pdf_filename(_doc_title(title, req.question, req.report_md)[0], _report_day(rdate))
    ascii_name = f"auditlens_{rid or 'report'}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf",
                    headers={"Content-Disposition":
                             f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{_quote(fname)}",
                             "Access-Control-Expose-Headers": "Content-Disposition"})


# ── Файлы от ИИ-помощника (ai/agent_files.py) ──────────────────────────────────
# Агент Hermes отдаёт файл командой al-share: тело запроса — сами байты, имя — в
# X-Filename (URL-кодировано). Доступ как у /mcp/: ключ AGENT_MCP_KEY и только
# прямой локальный запрос — снаружи (через nginx) адреса нет.
@app.post("/agent-files")
async def agent_file_upload(request: Request):
    from urllib.parse import unquote
    from ..ai import agent_files, mcp_server
    st = mcp_server.access_status({k.lower(): v for k, v in request.headers.items()},
                                  request.client.host if request.client else "")
    if st != 200:
        raise HTTPException(st, "not found" if st == 404 else "unauthorized")
    try:
        if int(request.headers.get("content-length") or 0) > agent_files.MAX_BYTES:
            raise HTTPException(413, f"файл больше {agent_files.MAX_BYTES // (1024 * 1024)} МБ")
    except ValueError:
        pass
    data = await request.body()
    try:
        f = await asyncio.to_thread(agent_files.store, unquote(request.headers.get("x-filename", "")), data)
    except agent_files.FileError as e:
        raise HTTPException(400, str(e))
    log.info("[agent-files] принят %s (%d байт) → %s", f["name"], f["size"], f["id"])
    return f


@app.get("/api/agent-files/{file_id}")
def agent_file_download(file_id: str, user: CurrentUser = Depends(get_current_user)):
    """Скачать файл, который ИИ-помощник выдал этому пользователю."""
    from urllib.parse import quote as _quote
    from ..ai import agent_files
    admin = telemetry.is_admin(user.username)
    f = agent_files.get(file_id, user.username, admin)
    if not f:
        raise HTTPException(404, "файл не найден")
    if admin and f.get("username") != user.username:
        # Владелец скачивает чужой файл из «Пульса» — как и открытие чужого отчёта,
        # это служебный доступ и пишется в журнал.
        try:
            userdata.log_event(user.username, "admin_file_download",
                               {"file_id": file_id, "owner": f.get("username"),
                                "ext": agent_files.ext_of(f["name"])})
        except Exception:  # noqa: BLE001 — журнал не мешает скачиванию
            pass
    ext = agent_files.ext_of(f["name"]) or "bin"
    return Response(content=bytes(f["data"]), media_type=f["mime"], headers={
        "Content-Disposition": f"attachment; filename=\"auditlens.{ext}\"; "
                               f"filename*=UTF-8''{_quote(f['name'])}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


# ── health / readiness (для реверс-прокси и оркестратора контейнера) ─────────
# Регистрируются ДО catch-all spa_fallback (/{full_path:path}), иначе тот
# перехватил бы их и вернул 200+HTML (ложно-зелёный liveness).

@app.get("/healthz")
def healthz():
    """Liveness — процесс жив. БД НЕ трогаем: контейнер 'живой' даже если PG лежит."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    """Readiness — готов обслуживать: проверяем коннект к БД (SELECT 1)."""
    try:
        with db.session() as s:
            s.execute(text("SELECT 1"))
        return {"status": "ready"}
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"db unavailable: {e}")


# ── MCP: инструменты аналитика для агента Hermes ────────────────────────────
# Только локально и с ключом AGENT_MCP_KEY (см. ai/mcp_server.Guard). Адрес для
# Hermes — со слэшем на конце: http://127.0.0.1:8000/mcp/
if _MCP_ON:
    from ..ai import mcp_server as _mcp_server  # noqa: E402
    app.mount("/mcp", _mcp_server.asgi_app(), name="mcp")


# ── loophole module (mount router + static) ─────────────────────────────────
from ..loophole.web import router as loophole_router  # noqa: E402
app.include_router(loophole_router, prefix="/api/loophole")
from .vsp_api import router as vsp_router  # noqa: E402
app.include_router(vsp_router, prefix="/api/vsp")
LOOPHOLE_STATIC_DIR = Path(__file__).resolve().parent.parent / "loophole" / "static"


def _loophole_html_with_bust() -> str:
    """Cache-bust для loophole.jsx и loophole.css — иначе Babel/браузер держат
    старый чат-UI, а браузер — старые стили (StaticFiles не шлёт Cache-Control,
    css кэшируется эвристически и не ревалидируется)."""
    html_path = LOOPHOLE_STATIC_DIR / "loophole.html"
    html = html_path.read_text(encoding="utf-8")
    for name, attr in (("loophole.js", "src"), ("loophole.jsx", "src"), ("loophole.css", "href")):
        asset = LOOPHOLE_STATIC_DIR / name
        if asset.exists():
            v = int(asset.stat().st_mtime)
            html = html.replace(
                f'{attr}="/static/loophole/{name}"',
                f'{attr}="/static/loophole/{name}?v={v}"',
            )
    return html


@app.get("/static/loophole/loophole.html")
def loophole_page():
    return Response(
        content=_loophole_html_with_bust(),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


# Более длинный префикс — до общего /static, иначе Starlette отдаёт 404 на loophole.html.
app.mount("/static/loophole", StaticFiles(directory=LOOPHOLE_STATIC_DIR), name="loophole-static")

# ── static (SPA) ─────────────────────────────────────────────────────────────

class _GzipStatic(StaticFiles):
    """Текстовые файлы интерфейса отдаём сжатыми: прокси перед приложением ответы не сжимает, а собранный
    app.js — два мегабайта (сжатым — около пятисот килобайт). Файл с версией в адресе (?v=…) браузер может
    держать без перепроверки: при новой сборке адрес меняется."""

    _TEXT = (".js", ".css", ".json", ".svg", ".html", ".txt", ".map")
    _gz: dict = {}

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        try:
            if (resp.status_code != 200 or scope.get("method") != "GET" or not isinstance(resp, FileResponse)
                    or not str(path).lower().endswith(self._TEXT)):
                return resp
            hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
            if b"v=" in (scope.get("query_string") or b""):
                resp.headers["cache-control"] = "public, max-age=31536000, immutable"
            resp.headers["vary"] = "Accept-Encoding"
            if "range" in hdrs or "gzip" not in hdrs.get("accept-encoding", "").lower():
                return resp
            import gzip as _gzip
            st = os.stat(resp.path)
            key = (str(resp.path), st.st_mtime_ns, st.st_size)
            data = self._gz.get(key)
            if data is None:
                with open(resp.path, "rb") as f:
                    data = _gzip.compress(f.read(), compresslevel=6)
                for k in [k for k in self._gz if k[0] == key[0]]:      # прежняя версия файла больше не нужна
                    self._gz.pop(k, None)
                self._gz[key] = data
            if len(data) >= st.st_size * 0.9:
                return resp
            keep = {k: resp.headers[k] for k in ("etag", "last-modified", "cache-control", "vary") if k in resp.headers}
            return Response(content=data, media_type=resp.media_type, headers={**keep, "content-encoding": "gzip"})
        except Exception:  # noqa: BLE001 — сжатие не должно ломать раздачу файлов
            log.warning("static: файл отдан без сжатия", exc_info=True)
            return resp


app.mount("/static", _GzipStatic(directory=STATIC_DIR), name="static")


_BUILT_SHA: dict = {}


def _built_matches_jsx(built, jsx_path) -> str | None:
    """sha256 app.jsx, если app.js собран именно из него (первая строка сборки),
    иначе None. По времени файлов судить нельзя: при заливке app.jsx пишется
    позже app.js, и свежая сборка выглядела устаревшей. Кэш — по размеру и
    времени обоих файлов, чтобы не хешировать мегабайт на каждый заход."""
    import hashlib
    try:
        sb, sj = built.stat(), jsx_path.stat()
    except OSError:
        return None
    key = (sb.st_mtime_ns, sb.st_size, sj.st_mtime_ns, sj.st_size)
    if _BUILT_SHA.get("key") != key:
        sha = hashlib.sha256(jsx_path.read_bytes()).hexdigest()
        with built.open(encoding="utf-8") as f:
            head = f.readline()
        _BUILT_SHA.update(key=key, sha=sha if f"sha256 {sha}" in head else None)
    return _BUILT_SHA.get("sha")


def _index_html_with_bust() -> str:
    """Подмешиваем cache-bust к src='/static/app.jsx' по mtime файла.
    Иначе браузер мог кэшировать старый JSX без PdfExportButton и других
    новых компонентов — пользователь видел «обновили на бэке, а UI старый».
    Bust-параметр на каждый ре-deploy меняется, браузер пере-фетчит."""
    idx = STATIC_DIR / "index.html"
    html = idx.read_text(encoding="utf-8")
    built = STATIC_DIR / "app.js"
    jsx_path = STATIC_DIR / "app.jsx"
    # Собранный заранее файл избавляет браузер от компиляции на лету: раньше
    # каждый заход стоил трёх секунд неотзывчивого интерфейса и трёх мегабайт
    # компилятора. Сборка не совпала с исходником — работаем по-старому.
    sha = _built_matches_jsx(built, jsx_path)
    if sha:
        v = sha[:12]
        html = re.sub(r'<script src="[^"]*babel[^"]*"></script>\s*', "", html)
        html = re.sub(r'<script type="text/babel" src="/static/app\.jsx[^"]*"></script>',
                      f'<script src="/static/app.js?v={v}"></script>', html)
        return html
    if jsx_path.exists():
        # и поверх прописанного руками ?v=: с 26.09 в index.html стояла
        # фиксированная версия, замена её не находила, и правки app.jsx
        # 28–30.09 браузеры могли не увидеть
        v = int(jsx_path.stat().st_mtime)
        html = re.sub(r'src="/static/app\.jsx(?:\?v=[^"]*)?"',
                      f'src="/static/app.jsx?v={v}"', html)
    return html


_INDEX: dict = {}


def _index_response(request: Request) -> Response:
    """Страница приложения: 370 КБ разметки и стилей. Браузер проверяет её при каждом заходе — отвечаем
    «не изменилась» (304), а если изменилась — отдаём сжатой. Собранная страница кэшируется по времени файлов."""
    import gzip as _gzip
    import hashlib
    key = []
    for name in ("index.html", "app.js", "app.jsx"):
        try:
            st = (STATIC_DIR / name).stat()
            key.append((st.st_mtime_ns, st.st_size))
        except OSError:
            key.append(None)
    if _INDEX.get("key") != key:
        raw = _index_html_with_bust().encode("utf-8")
        _INDEX.update(key=key, raw=raw, gz=_gzip.compress(raw, compresslevel=6),
                      etag='"' + hashlib.sha1(raw).hexdigest()[:20] + '"')
    headers = {"Cache-Control": "no-cache, must-revalidate", "ETag": _INDEX["etag"], "Vary": "Accept-Encoding"}
    if _INDEX["etag"] in (request.headers.get("if-none-match") or ""):
        return Response(status_code=304, headers=headers)
    if "gzip" in (request.headers.get("accept-encoding") or "").lower():
        return Response(content=_INDEX["gz"], media_type="text/html; charset=utf-8",
                        headers={**headers, "Content-Encoding": "gzip"})
    return Response(content=_INDEX["raw"], media_type="text/html; charset=utf-8", headers=headers)


@app.get("/")
def index(request: Request):
    return _index_response(request)

@app.get("/{full_path:path}")
def spa_fallback(full_path: str, request: Request):
    return _index_response(request)
