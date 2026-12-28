from __future__ import annotations

import httpx
from httpx import ASGITransport, AsyncClient

BASE = {"email": "u@kl.com", "position": "Associate", "permissions": {}, "is_blocked": False, "is_archived": False}
ADMIN = {**BASE, "id": 1, "role": "Главный администратор", "time_tracking_role": "manager"}
EMPLOYEE = {**BASE, "id": 7, "role": "Сотрудник", "time_tracking_role": "user"}
EVENTS = [{"id": "e1", "action": "confirmed"}]


async def _history(monkeypatch, user: dict, status: int = 200):
    from presentation.api import app

    sent: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(("/users/me", "/auth/me")):
            return httpx.Response(200, json=user)
        if request.url.path.endswith("/history"):
            sent.append(request)
            if status != 200:
                return httpx.Response(status, json={"detail": "нет"})
        return httpx.Response(200, json=EVENTS)

    real_client = httpx.AsyncClient

    class StubClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            kwargs.pop("verify", None)
            super().__init__(*args, transport=httpx.MockTransport(upstream), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", StubClient)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/v1/time-tracking/reports/partner-confirmations/r1/history",
            headers={"Authorization": "Bearer t"},
        )
    return response, sent


async def test_history_reaches_the_service(monkeypatch):
    response, sent = await _history(monkeypatch, ADMIN)
    assert response.status_code == 200, response.text
    assert response.json() == EVENTS
    assert len(sent) == 1
    assert sent[0].method == "GET"
    assert sent[0].url.path.endswith("/reports/partner-confirmations/r1/history")


async def test_missing_request_keeps_its_status(monkeypatch):
    response, _ = await _history(monkeypatch, ADMIN, status=404)
    assert response.status_code == 404


async def test_plain_employee_cannot_read_history(monkeypatch):
    response, sent = await _history(monkeypatch, EMPLOYEE)
    assert response.status_code == 403 and sent == []
