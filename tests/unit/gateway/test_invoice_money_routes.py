"""The registry money cells need a gateway route each: without it the browser gets 404."""

from __future__ import annotations

import json

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

BASE = {"email": "u@kl.com", "position": "Associate", "permissions": {}, "is_blocked": False, "is_archived": False}
ADMIN = {**BASE, "id": 1, "role": "Главный администратор", "time_tracking_role": "manager"}
EMPLOYEE = {**BASE, "id": 7, "role": "Сотрудник", "time_tracking_role": "user"}


async def _put(monkeypatch, user: dict, path: str, body: dict):
    from presentation.api import app

    sent: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(("/users/me", "/auth/me")):
            return httpx.Response(200, json=user)
        if request.method == "PUT":
            sent.append(request)
        return httpx.Response(200, json={"id": "inv-1"})

    real_client = httpx.AsyncClient

    class StubClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            kwargs.pop("verify", None)
            super().__init__(*args, transport=httpx.MockTransport(upstream), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", StubClient)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.put(
            f"/api/v1/time-tracking/invoices/inv-1/{path}", json=body, headers={"Authorization": "Bearer t"}
        )
    return response, sent


@pytest.mark.parametrize(("path", "body"), [
    ("bank-commission", {"amount": "20"}),
    ("bank-commission", {"amount": ""}),
    ("amount", {"amount": "1500.00"}),
])
async def test_money_edit_reaches_the_service_with_the_actor(monkeypatch, path, body):
    response, sent = await _put(monkeypatch, ADMIN, path, body)
    assert response.status_code == 200, response.text
    assert len(sent) == 1
    assert sent[0].url.path.endswith(f"/invoices/inv-1/{path}")
    assert sent[0].url.params["actorAuthUserId"] == "1"
    assert json.loads(sent[0].content) == body


@pytest.mark.parametrize("path", ["bank-commission", "amount"])
async def test_plain_employee_cannot_edit_invoice_money(monkeypatch, path):
    response, sent = await _put(monkeypatch, EMPLOYEE, path, {"amount": "1"})
    assert response.status_code == 403 and sent == []
