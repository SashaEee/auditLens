"""«Пульс» → «Охват и траты»: разбор кадровой выгрузки, сопоставление, подписи
подразделений и права на эндпоинты. Сеть и Postgres не нужны: выгрузка
собирается в тесте, имена — выдуманные."""
from __future__ import annotations

import base64
import io
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import openpyxl  # noqa: E402

from bank_audit.web import cloud_costs as CC  # noqa: E402
from bank_audit.web import org_reach as OR  # noqa: E402


def _xlsx(rows) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Табельный_номер", "Статус*", "ФИО", "Грейд", "Должность", "Подразделение",
               "Вышест_е подразд_е", "Блок", "Номер_ПП"])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


ROWS = [
    (1000001, "W", "ПЕТРОВА АННА СЕРГЕЕВНА", 9, "Эксперт", "Отдел", "Управление по ЮЗК", "Блок", 52),
    (1000002, "F", "СИДОРОВ ОЛЕГ ИВАНОВИЧ", 7, "Старший аудитор", "Отдел", "Управление", "Блок", 52),
    (4321, "W", "ЁЖИКОВА ЕЛЕНА", 11, "Менеджер направления", "Отдел", "Управление", "Блок", "-"),
]


def test_roster_parsed_without_names():
    rows = OR.parse_roster(_xlsx(ROWS))
    assert [r["tab_no"] for r in rows] == ["1000001", "1000002", "4321"]
    assert all("fio" not in r for r in rows)                       # ФИО не храним
    assert rows[0]["unit_code"] == "52" and rows[2]["unit_code"] == "-"
    assert rows[0]["grade"] == 9 and rows[1]["status"] == "F"
    # «Имя Фамилия» из системы входа совпадает с «ФАМИЛИЯ ИМЯ ОТЧЕСТВО» из выгрузки
    assert rows[0]["name_key"] == OR.name_key(*OR._words("Анна Петрова"))
    assert rows[2]["name_key"] == OR.name_key(*OR._words("Елена Ежикова"))   # ё → е


def test_roster_requires_key_columns():
    wb = openpyxl.Workbook()
    wb.active.append(["ФИО", "Должность"])
    wb.active.append(["ИВАНОВ ИВАН", "Аудитор"])
    buf = io.BytesIO()
    wb.save(buf)
    try:
        OR.parse_roster(buf.getvalue())
    except ValueError as e:
        assert "табельный номер" in str(e)
    else:
        raise AssertionError("выгрузка без табельного номера принята")


def test_unit_labels(monkeypatch):
    monkeypatch.delenv("ORG_UNIT_NAMES", raising=False)
    assert OR.unit_label("52", "Управление по ЮЗК") == "№ 52"     # не «…Б» — номер
    assert OR.unit_label("55", "Управление по НКБ") == "НКБ"
    assert OR.unit_label("-", "Управление") == "Центр"
    monkeypatch.setenv("ORG_UNIT_NAMES", '{"52": "Юг"}')
    assert OR.unit_label("52", "") == "Юг"
    monkeypatch.setenv("ORG_UNIT_NAMES", "52=Юг,-=Центр управления")
    assert OR.unit_label("52", "") == "Юг" and OR.unit_label("-", "") == "Центр управления"


def test_headcount_override(monkeypatch):
    monkeypatch.setenv("ORG_UNIT_HEADCOUNT", "52=40, 55=39,bad=x,=3")
    assert OR._headcount() == {"52": 40, "55": 39}
    monkeypatch.delenv("ORG_UNIT_HEADCOUNT")
    assert OR._headcount() == {}


def test_roles():
    assert OR._role("Менеджер направления") == "Руководители"
    assert OR._role("Главный эксперт по технологиям") == "Эксперты и специалисты"
    assert OR._role("Старший аудитор") == "Аудиторы"


def test_costs_not_configured(monkeypatch):
    for k in ("CLOUD_COSTS_URL", "CLOUD_COSTS_TOKEN", "CLOUD_COSTS_DEPARTMENT"):
        monkeypatch.delenv(k, raising=False)
    assert CC.summary() == {"configured": False}
    assert CC.sync() == 0


def test_endpoints_rights(monkeypatch):
    from fastapi.testclient import TestClient

    from bank_audit.web import app as A
    monkeypatch.setenv("ADMIN_USERS", "owner-1")
    monkeypatch.setenv("PULSE_USERS", "viewer-1")
    seen = {}
    monkeypatch.setattr(OR, "load_roster", lambda raw: seen.update(n=len(raw)) or {"rows": 3, "current": 2})
    monkeypatch.setattr(OR, "report", lambda *a, **k: {"loaded": False})
    for k in ("CLOUD_COSTS_URL", "CLOUD_COSTS_TOKEN", "CLOUD_COSTS_DEPARTMENT"):
        monkeypatch.delenv(k, raising=False)
    c = TestClient(A.app)
    h = lambda u: {"X-Authentik-Username": u, "X-Authentik-Name": u}  # noqa: E731
    body = {"name": "штат.xlsx", "data": base64.b64encode(_xlsx(ROWS)).decode()}
    assert c.get("/api/admin/pulse/reach", headers=h("user-1")).status_code == 403
    assert c.get("/api/admin/pulse/costs", headers=h("user-1")).status_code == 403
    assert c.get("/api/admin/pulse/reach", headers=h("viewer-1")).json() == {"loaded": False}
    assert c.get("/api/admin/pulse/costs", headers=h("viewer-1")).json() == {"configured": False}
    # загружает штат только владелец
    assert c.post("/api/admin/pulse/reach", json=body, headers=h("viewer-1")).status_code == 403
    r = c.post("/api/admin/pulse/reach", json=body, headers=h("owner-1"))
    assert r.status_code == 200 and r.json()["rows"] == 3 and seen["n"] > 0
    assert c.post("/api/admin/pulse/reach", json={"data": "не base64"}, headers=h("owner-1")).status_code == 400


def test_reach_counts_people_not_logins_and_skips_fired():
    """Свод охвата (13.11): человек — запись штата, а не логин; уволенный по выгрузке не
    засчитывается в «заходили»; кто не нашёлся — в «не из штата», поимённо только по запросу."""
    from datetime import date
    d = [date(2026, 11, k) for k in range(1, 14)]
    members = [
        {"tab_no": "1000001", "status": "W", "unit_code": "52", "unit_hint": None, "position": "Эксперт",
         "name_key": OR.name_key("анна", "петрова")},
        {"tab_no": "1000002", "status": "F", "unit_code": "52", "unit_hint": None, "position": "Аудитор",
         "name_key": OR.name_key("олег", "сидоров")},
        {"tab_no": "4321", "status": "W", "unit_code": "-", "unit_hint": None, "position": "Менеджер",
         "name_key": OR.name_key("елена", "ежикова")},
    ]
    logins = {
        "petrova-1000001": {"name": "Анна Петрова", "days": {d[0], d[1]}, "ai": 3, "mins": 60},
        "apetrova-7777777": {"name": "Петрова Анна", "days": {d[1], d[2], d[3], d[4]}, "ai": 2, "mins": 30},
        "sidorov-1000002": {"name": "Олег Сидоров", "days": {d[12]}, "ai": 4, "mins": 5},
        "novikov-9999999": {"name": "Иван Новиков", "days": {d[0]}, "ai": 0, "mins": 1},
        "service-1": {"name": "Служебная", "days": {d[12]}, "ai": 9, "mins": 99},
        "empty-4321": {"name": None, "days": set(), "ai": 0, "mins": 0},
    }
    r = OR._build(members, logins, {"service-1"}, {"F"}, {"52": 40}, d[12], people=True)
    u = {x["code"]: x for x in r["units"]}
    assert u["52"]["users"] == 1 and u["52"]["head"] == 40 and u["52"]["head_roster"] == 1
    assert u["52"]["regular"] == 1                      # дни двух учёток объединены: 5 разных дней
    assert u["52"]["ai"] == 5 and u["52"]["hours"] == 1.5
    assert u["52"]["active30"] == 1 and u["-"]["users"] == 0
    assert r["dup_logins"] == 1 and r["matched"] == {"tab": 1, "name": 0}
    assert r["other"] == {"users": 2, "active30": 2, "ai": 4}   # уволенный и посторонний
    assert [x["username"] for x in r["other_people"]] == ["sidorov-1000002", "novikov-9999999"]
    assert r["first_day"] == "2026-11-01" and r["hours_since"] == OR.HOURS_SINCE
    assert "other_people" not in OR._build(members, logins, set(), {"F"}, {}, d[12])


def test_reach_sql_counts_question_once_and_active_hours():
    """Вопрос, повторённый подряд в диалоге, — один; часы — с перехода на активное время;
    учётки без строки app_user не теряются."""
    import inspect
    src = inspect.getsource(OR.report)
    assert "lag(payload->>'question') OVER w IS NOT DISTINCT FROM payload->>'question'" in src
    assert "PARTITION BY username, coalesce(payload->>'session_id', '')" in src
    assert "created_at >= (CAST(:since AS timestamp) AT TIME ZONE 'Europe/Moscow')" in src
    assert "for u, d in days" in src and "names.get(u)" in src


class _Resp:
    def __init__(self, code, body):
        self.status_code, self._body = code, body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _costs_env(monkeypatch):
    monkeypatch.setenv("CLOUD_COSTS_URL", "https://costs.example/activity")
    monkeypatch.setenv("CLOUD_COSTS_TOKEN", "t")
    monkeypatch.setenv("CLOUD_COSTS_DEPARTMENT", "dep")
    monkeypatch.delenv("CLOUD_COSTS_THRESHOLD", raising=False)


def test_costs_new_api_only_period_and_own_department(monkeypatch):
    """С 13.11.2026 сервис принимает только period и отдаёт блок на каждый отдел: берём свой,
    чужие траты не попадают никуда; прежние параметры он отклонял ошибкой 422."""
    import httpx
    _costs_env(monkeypatch)
    calls = []
    body = {"period": {"start": "2026-11-12T00:00:00+03:00", "end": "2026-11-13T00:00:00+03:00"},
            "as_of": "2026-11-13T00:00:00+03:00",
            "dep": {"total": 100.5, "spend": [{"api_key": "app", "cost": 60.5, "percent": 60,
                                               "models": [{"name": "m/a", "cost": 60.5, "percent": 100}]}]},
            "other": {"total": 999.0, "spend": [{"api_key": "x", "cost": 999.0, "models": []}]}}
    monkeypatch.setattr(httpx, "get", lambda url, params, headers, timeout: calls.append(params) or _Resp(200, body))
    j = CC._get("day", "2026-11-12")
    assert calls == [{"period": "2026-11-12"}]
    assert j["total"] == {"current": 100.5, "threshold": None} and j["as_of"] == body["as_of"]
    assert [s["api_key"] for s in j["spend"]] == ["app"]


def test_costs_old_api_fallback_on_422(monkeypatch):
    import httpx
    _costs_env(monkeypatch)
    calls = []
    old = {"total": {"current": 5.0, "threshold": 2600000}, "spend": [], "as_of": "2026-11-01T00:00:00+03:00"}

    def fake(url, params, headers, timeout):
        calls.append(params)
        return _Resp(422, {}) if len(calls) == 1 else _Resp(200, old)
    monkeypatch.setattr(httpx, "get", fake)
    assert CC._get("month", "2026-10") == old
    assert calls[1] == {"aggregation": "month", "period": "2026-10", "department": "dep"}


def test_costs_threshold_when_service_stops_sending_it(monkeypatch):
    import pytest
    _costs_env(monkeypatch)
    monkeypatch.setenv("CLOUD_COSTS_THRESHOLD", "2 600 000")
    assert CC._last_threshold() == 2600000.0
    monkeypatch.delenv("CLOUD_COSTS_THRESHOLD")

    class S:                                  # в базе — дневной порог прежнего сервиса
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): return type("R", (), {"scalar": lambda self: 86666.66})()
    monkeypatch.setattr(CC.db, "session", lambda: S())
    assert CC._last_threshold() == 2600000.0
    with pytest.raises(ValueError):
        CC._normalize({"period": {}, "as_of": None, "other": {}}, "dep")
