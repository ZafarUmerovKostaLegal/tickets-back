import pytest
from fastapi import HTTPException
from starlette.requests import Request

import presentation.routes.tickets as tickets_routes
import presentation.routes.vacation_routes as vacation_routes
from presentation.schemas.ticket_schemas import TicketUpdateRequest

EMPLOYEE = {"id": 7, "role": "Сотрудник", "position": "Юрист"}
OFFICE = {"id": 8, "role": "Офис-менеджер", "position": "Офис-менеджер"}


def _request(method: str, path: str) -> Request:
    return Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b""})


@pytest.fixture
def as_user(monkeypatch):
    def use(user):
        async def fake_verify(request, authorization):
            return user
        monkeypatch.setattr(vacation_routes, "verify_bearer_and_get_user", fake_verify)
    return use


@pytest.mark.parametrize("path", [
    "/api/v1/vacations/schedule/manual-entries",
    "/api/v1/vacations/schedule/manual-entries/5",
    "/api/v1/vacations/schedule/manual-entries/5/documents/9/download",
])
async def test_employee_cannot_read_manual_entries(as_user, path):
    as_user(EMPLOYEE)
    with pytest.raises(HTTPException) as exc:
        await vacation_routes.vacation_access(_request("GET", path), "Bearer x")
    assert exc.value.status_code == 403


async def test_schedule_manager_reads_manual_entries(as_user):
    as_user(OFFICE)
    user = await vacation_routes.vacation_access(
        _request("GET", "/api/v1/vacations/schedule/manual-entries/5/documents/9/download"), "Bearer x")
    assert user is OFFICE


async def test_employee_still_reads_schedule(as_user):
    as_user(EMPLOYEE)
    user = await vacation_routes.vacation_access(_request("GET", "/api/v1/vacations/schedule/employees"), "Bearer x")
    assert user is EMPLOYEE


@pytest.mark.parametrize("body", [
    {"partner_user_id": 3},
    {"rejection_comment": "ok"},
    {"clear_rejection_comment": True},
    {"clear_partner_user_id": True},
])
async def test_ticket_author_cannot_touch_approval_fields(monkeypatch, body):
    async def fake_access(ticket_uuid, user):
        return {"created_by_user_id": user["id"]}
    monkeypatch.setattr(tickets_routes, "_get_ticket_and_check_access", fake_access)
    with pytest.raises(HTTPException) as exc:
        await tickets_routes.update_ticket("t-1", TicketUpdateRequest(**body), EMPLOYEE)
    assert exc.value.status_code == 403


def test_office_manager_sees_only_own_tickets():
    from application.media_access import _TICKETS_FULL_ACCESS
    from backend_common.org_access import user_role_allowed

    assert tickets_routes._can_access_ticket({"created_by_user_id": OFFICE["id"]}, OFFICE)
    assert not tickets_routes._can_access_ticket({"created_by_user_id": 7}, OFFICE)
    assert not user_role_allowed(OFFICE, _TICKETS_FULL_ACCESS)
    assert tickets_routes._can_access_ticket({"created_by_user_id": 7}, {"id": 1, "role": "IT отдел"})


async def test_office_manager_ticket_list_is_limited_to_own(monkeypatch):
    seen = {}

    async def fake_get(path, params=None):
        seen.update(params)
        return []
    monkeypatch.setattr(tickets_routes, "_tickets_get", fake_get)
    await tickets_routes.list_tickets(
        skip=0, limit=50, status=None, priority=None, category=None,
        created_by_user_id=7, include_archived=False, current_user=OFFICE)
    assert seen["created_by_user_id"] == OFFICE["id"]


@pytest.mark.parametrize("user", [
    {"id": 1, "role": "IT отдел", "position": "IT"},
    {"id": 2, "role": "Офис менеджер", "position": "Офис-менеджер"},
    {"id": 3, "role": "Сотрудник", "position": "Юрист"},
])
def test_invoices_closed_for_it_and_office(user):
    from presentation.routes.time_tracking_routes import require_invoice_role
    with pytest.raises(HTTPException) as exc:
        require_invoice_role(user)
    assert exc.value.status_code == 403


@pytest.mark.parametrize("user", [
    {"id": 1, "role": "Партнер", "position": "Партнер"},
    {"id": 2, "role": "Администратор", "position": ""},
    {"id": 3, "role": "Главный администратор", "position": ""},
    {"id": 4, "role": "Сотрудник", "position": "Accountant"},
])
def test_invoices_open_for_partners_admins_accounting(user):
    from presentation.routes.time_tracking_routes import require_invoice_role
    assert require_invoice_role(user) is user


def test_every_invoice_route_uses_invoice_role():
    import ast
    import pathlib
    import presentation.routes.time_tracking_routes as tt
    tree = ast.parse(pathlib.Path(tt.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if isinstance(deco, ast.Call) and deco.args and isinstance(deco.args[0], ast.Constant):
                path = str(deco.args[0].value)
                if path.startswith(("/invoices", "/invoice-registry", "/invoice-pdf")):
                    assert "require_invoice_role" in ast.unparse(node.args), path
