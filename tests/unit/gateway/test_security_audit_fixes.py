import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from presentation.routes import attendance_routes, health, notifications

EMPLOYEE = {"id": 7, "role": "Сотрудник"}
OFFICE = {"id": 8, "role": "Офис-менеджер"}
ADMIN = {"id": 9, "role": "Администратор"}


class _Settings:
    attendance_service_url = "http://attendance"


def _patch_attendance(monkeypatch, mappings, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/hikvision/mappings":
            return httpx.Response(200, json=mappings)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(attendance_routes.httpx, "AsyncClient", factory)
    monkeypatch.setattr(attendance_routes, "get_settings", lambda: _Settings())


def _explanation(emp_no="100", app_user_id=None):
    return attendance_routes.AttendanceExplanationUpsertBody(
        day="2026-12-01", camera_employee_no=emp_no, status="late", explanation_text="traffic", app_user_id=app_user_id,
    )


def test_employee_cannot_file_explanation_for_someone_else(monkeypatch):
    seen: dict = {}
    _patch_attendance(monkeypatch, [{"camera_employee_no": "100", "app_user_id": 99}], seen)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(attendance_routes.upsert_attendance_explanation(_explanation("100", 99), EMPLOYEE))
    assert exc.value.status_code == 403
    assert "body" not in seen


def test_employee_files_own_explanation_with_forced_user_id(monkeypatch):
    seen: dict = {}
    _patch_attendance(monkeypatch, [{"camera_employee_no": "100", "app_user_id": 7}], seen)
    asyncio.run(attendance_routes.upsert_attendance_explanation(_explanation("100", 99), EMPLOYEE))
    assert seen["body"]["app_user_id"] == 7


def test_manager_files_explanation_for_anyone(monkeypatch):
    seen: dict = {}
    _patch_attendance(monkeypatch, [], seen)
    asyncio.run(attendance_routes.upsert_attendance_explanation(_explanation("100", 99), ADMIN))
    assert seen["body"]["app_user_id"] == 99


def test_office_manager_only_looks_at_attendance(monkeypatch):
    seen: dict = {}
    _patch_attendance(monkeypatch, [{"camera_employee_no": "100", "app_user_id": 99}], seen)
    attendance_routes._require_attendance_range_access(OFFICE)
    changes = (
        lambda: attendance_routes.upsert_attendance_explanation(_explanation("100", 99), OFFICE),
        lambda: attendance_routes.update_workday_settings(attendance_routes.WorkdaySettingsUpdateBody(), OFFICE),
        lambda: attendance_routes.delete_hikvision_mapping("100", OFFICE),
    )
    for change in changes:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(change())
        assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        attendance_routes._require_camera_data_manager(OFFICE)
    assert exc.value.status_code == 403
    assert "body" not in seen


def test_public_health_hides_internal_urls_and_errors():
    body = json.loads(health.JSONResponse(content={
        "detail": "down", "contacts_service_url": "http://contacts:1248", "upstream_error": "ConnectError",
        "upstream_message": "boom", "hint": "set X", "error": "e", "upstream_status": 500,
    }).body)
    assert body == {"detail": "down", "upstream_status": 500}


def test_ws_personal_notification_hidden_from_other_employee():
    resp = {"result": {"recipient_user_id": 5}}
    assert not notifications._ws_can_read(resp, {"id": 6, "role": "Сотрудник"})
    assert notifications._ws_can_read(resp, {"id": 5, "role": "Сотрудник"})
    assert notifications._ws_can_read(resp, {"id": 6, "role": "IT отдел"})
    assert notifications._ws_can_read({"result": {"recipient_user_id": None}}, {"id": 6, "role": "Сотрудник"})


class _Ws:
    def __init__(self, origin=None, cookie="tok"):
        self.headers = {"origin": origin} if origin else {}
        self.cookies = {"kl_access_token": cookie}


@pytest.mark.parametrize(("origin", "allowed"), [
    (None, True),                                  # non-browser client
    ("https://tickets.kostalegal.com", True),
    ("https://evil.example.com", False),
    ("https://kostalegal.com.evil.io", False),
])
def test_ws_cookie_only_from_allowed_origins(origin, allowed):
    from presentation.cors_policy import ws_cookie_allowed

    assert ws_cookie_allowed(_Ws(origin)) is allowed


def test_cross_site_ws_cannot_ride_session_cookie(monkeypatch):
    from presentation.routes import chat_ws

    calls = []

    async def verify(token):
        calls.append(token)
        return {"id": 1}

    monkeypatch.setattr(chat_ws, "verify_access_token_plain", verify)
    assert asyncio.run(chat_ws.get_user_from_token(None, _Ws("https://evil.example.com"))) is None
    assert calls == []
    # An explicit token still works whatever the origin (unchanged behaviour).
    assert asyncio.run(chat_ws.get_user_from_token("abc", _Ws("https://evil.example.com"))) == {"id": 1, "role": "Сотрудник"}
