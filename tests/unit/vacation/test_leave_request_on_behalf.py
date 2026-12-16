import asyncio

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import office.vacation.presentation.routes.leave_requests as routes
from office.vacation.infrastructure.auth_lookup import AuthUser
from office.vacation.infrastructure.database import get_session
from office.vacation.infrastructure.models import AbsenceDay, ScheduleEmployee
from office.vacation.infrastructure.orm_base import Base

OFFICE = AuthUser(id=5, email="om@kostalegal.com", display_name="Office Manager", picture=None, role="Офис-менеджер", position=None, is_archived=False)
LAWYER = AuthUser(id=11, email="anna@kostalegal.com", display_name="Anna", picture=None, role="Сотрудник", position="Associate", is_archived=False)
PARTNER = AuthUser(id=7, email="p@kostalegal.com", display_name="Partner P", picture=None, role="Партнёр", position=None, is_archived=False)
ADMIN = AuthUser(id=3, email="admin@kostalegal.com", display_name="Admin A", picture=None, role="Администратор", position=None, is_archived=False)
GONE = AuthUser(id=12, email="gone@kostalegal.com", display_name="Gone", picture=None, role="Сотрудник", position=None, is_archived=True)
DRIVER = 2_000_000_015  # time-tracking user created by hand: no portal account


@pytest.fixture()
def api(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    loop = asyncio.new_event_loop()

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as s:
            s.add(ScheduleEmployee(year=2026, auth_user_id=DRIVER, full_name="Rustam Driver", email=None))
            await s.commit()

    loop.run_until_complete(setup())
    current = {"user": OFFICE}

    async def session():
        async with factory() as s:
            yield s

    async def partner_lookup(uid, _auth):
        return {LAWYER.id: LAWYER, GONE.id: GONE, PARTNER.id: PARTNER}.get(int(uid))

    async def no_pdf(_session, _req):
        return b"%PDF"

    async def no_mail(*_args, **_kwargs):
        return False

    monkeypatch.setattr(routes, "get_user_public", partner_lookup)
    monkeypatch.setattr(routes, "render_and_attach_pdf", no_pdf)
    monkeypatch.setattr(routes, "send_leave_request_to_partner", no_mail)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[routes.get_current_employee] = lambda: current["user"]

    def call(method, path, user, **kwargs):
        current["user"] = user

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                return await client.request(method, f"/api{path}", headers={"Authorization": "Bearer x"}, **kwargs)
        return loop.run_until_complete(run())

    yield call, factory, loop
    loop.run_until_complete(engine.dispose())
    loop.close()


def _body(**extra):
    return {"kind": "day_off", "dateFrom": "2026-07-01", "dateTo": "2026-07-02", "partnerUserId": PARTNER.id, **extra}


def test_schedule_manager_files_a_request_for_staff_without_an_account(api):
    call, factory, loop = api

    created = call("POST", "/leave-requests", OFFICE, json=_body(employeeUserId=DRIVER))
    assert created.status_code == 201, created.text
    req = created.json()
    assert req["employeeUserId"] == DRIVER and req["employeeFullName"] == "Rustam Driver"
    assert req["filedByUserId"] == OFFICE.id and req["filedByName"] == "Office Manager"
    assert req["status"] == "pending"

    mine = call("GET", "/leave-requests?scope=mine", OFFICE).json()["items"]
    assert [r["id"] for r in mine] == [req["id"]]
    assert call("GET", "/leave-requests?scope=mine", LAWYER).json()["items"] == []

    # A lawyer may not file for others.
    assert call("POST", "/leave-requests", LAWYER, json=_body(employeeUserId=DRIVER)).status_code == 403
    unknown = call("POST", "/leave-requests", OFFICE, json=_body(employeeUserId=DRIVER + 1))
    assert unknown.status_code == 404
    named = call("POST", "/leave-requests", OFFICE, json=_body(employeeUserId=DRIVER + 1, employeeFullName="Guard G"))
    assert named.status_code == 201 and named.json()["employeeFullName"] == "Guard G"

    # Only the filer (or another schedule manager) can withdraw it — the employee cannot log in.
    assert call("POST", f"/leave-requests/{req['id']}/withdraw", LAWYER, json={}).status_code == 403
    withdrawn = call("POST", f"/leave-requests/{req['id']}/withdraw", OFFICE, json={})
    assert withdrawn.status_code == 200 and withdrawn.json()["status"] == "cancelled"
    assert call("DELETE", f"/leave-requests/{req['id']}", OFFICE).status_code == 204


def test_approved_request_lands_in_the_staff_member_schedule_row(api):
    call, factory, loop = api
    from office.vacation.application.leave_request_service import apply_final_decision, apply_partner_decision
    from office.vacation.infrastructure.models import LeaveRequest
    from sqlalchemy import select

    req_id = call("POST", "/leave-requests", OFFICE, json=_body(employeeUserId=DRIVER)).json()["id"]

    async def approve():
        async with factory() as s:
            req = await s.get(LeaveRequest, req_id)
            await apply_partner_decision(s, req, decided_by_user_id=PARTNER.id, approve=True, decision_reason=None)
            await apply_final_decision(s, req, decided_by_user_id=3, approve=True, decision_reason=None)
            await s.commit()
            rows = (await s.execute(select(ScheduleEmployee).where(ScheduleEmployee.auth_user_id == DRIVER))).scalars().all()
            days = (await s.execute(select(AbsenceDay).where(AbsenceDay.leave_request_id == req_id))).scalars().all()
            return rows, days

    rows, days = loop.run_until_complete(approve())
    assert len(rows) == 1 and rows[0].full_name == "Rustam Driver"  # the existing row, not a duplicate
    assert sorted(d.absence_on.isoformat() for d in days) == ["2026-07-01", "2026-07-02"]
    assert all(d.employee_id == rows[0].id for d in days)


def _annual(date_from, date_to, **extra):
    return {"kind": "annual_vacation", "dateFrom": date_from, "dateTo": date_to, "partnerUserId": PARTNER.id, **extra}


@pytest.mark.parametrize("filer", [ADMIN, PARTNER], ids=["admin", "partner"])
def test_admin_and_partner_file_any_length_for_an_employee_with_an_account(api, filer):
    call, _factory, _loop = api

    short = call("POST", "/leave-requests", filer, json=_annual("2026-03-02", "2026-03-04", employeeUserId=LAWYER.id))
    assert short.status_code == 201, short.text
    req = short.json()
    assert req["employeeUserId"] == LAWYER.id and req["employeeFullName"] == "Anna"
    assert req["filedByUserId"] == filer.id and req["daysCount"] == 3

    # No "7 flexible days before 14 continuous" rule for them: more short parts are fine within the balance.
    for start, end in (("2026-04-06", "2026-04-10"), ("2026-05-04", "2026-05-08"), ("2026-06-01", "2026-06-05")):
        assert call("POST", "/leave-requests", filer, json=_annual(start, end, employeeUserId=LAWYER.id)).status_code == 201

    balance = call("GET", "/leave-balance?year=2026&employeeUserId=11", filer).json()
    assert balance["entitledDays"] == 21 and balance["employeeUserId"] == LAWYER.id
    assert balance["remainingDays"] == 21 - 18

    over = call("POST", "/leave-requests", filer, json=_annual("2026-07-01", "2026-07-04", employeeUserId=LAWYER.id))
    assert over.status_code == 400 and "Недостаточно дней" in over.json()["detail"]
    assert call("POST", "/leave-requests", filer, json=_annual("2026-07-01", "2026-07-03", employeeUserId=LAWYER.id)).status_code == 201

    # The employee sees the request filed for them and may withdraw it.
    mine = call("GET", "/leave-requests?scope=mine", LAWYER).json()["items"]
    assert req["id"] in [r["id"] for r in mine]
    assert call("POST", f"/leave-requests/{req['id']}/withdraw", LAWYER, json={}).status_code == 200


def test_office_manager_files_for_an_employee_with_an_account_by_the_usual_rules(api):
    call, _factory, _loop = api
    first = call("POST", "/leave-requests", OFFICE, json=_annual("2026-03-02", "2026-03-06", employeeUserId=LAWYER.id))
    assert first.status_code == 201, first.text
    assert first.json()["employeeUserId"] == LAWYER.id and first.json()["filedByUserId"] == OFFICE.id
    second = call("POST", "/leave-requests", OFFICE, json=_annual("2026-04-06", "2026-04-10", employeeUserId=LAWYER.id))
    assert second.status_code == 400 and "Дробный" in second.json()["detail"]


def test_split_rules_still_apply_to_the_employee_themself_and_limits_hold(api):
    call, _factory, _loop = api
    assert call("POST", "/leave-requests", LAWYER, json=_annual("2026-03-02", "2026-03-06")).status_code == 201
    second = call("POST", "/leave-requests", LAWYER, json=_annual("2026-04-06", "2026-04-10"))
    assert second.status_code == 400 and "Дробный" in second.json()["detail"]

    assert call("GET", "/leave-balance?employeeUserId=7", LAWYER).status_code == 403
    assert call("GET", "/leave-balance?employeeUserId=11", OFFICE).status_code == 200
    assert call("GET", f"/leave-balance?employeeUserId={DRIVER}", OFFICE).status_code == 200
    assert call("POST", "/leave-requests", ADMIN, json=_annual("2026-03-02", "2026-03-04", employeeUserId=GONE.id)).status_code == 400
    assert call("POST", "/leave-requests", ADMIN, json=_annual("2026-03-02", "2026-03-04", employeeUserId=999)).status_code == 404
