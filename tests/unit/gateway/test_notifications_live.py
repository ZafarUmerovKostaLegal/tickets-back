import json

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import presentation.routes.notifications as notifications


def _request(body: dict) -> Request:
    raw = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/live", "headers": [], "query_string": b""}, receive)


class _Settings:
    ws_internal_secret = "s3cret"


class _Socket:
    def __init__(self):
        self.sent = []

    async def send_json(self, payload):
        self.sent.append(payload)


@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setattr(notifications, "get_settings", lambda: _Settings())
    fresh = notifications.NotificationSocketHub()
    monkeypatch.setattr(notifications, "socket_hub", fresh)
    return fresh


async def test_live_event_reaches_only_listed_users(hub):
    mine, other = _Socket(), _Socket()
    hub.register(4, mine)
    hub.register(9, other)
    event = {"topic": "legal_hub", "kind": "task", "taskId": "t1"}
    result = await notifications.push_live_event(_request({"user_ids": [4, "x", 5], "event": event}), "s3cret")
    assert result == {"delivered": 2}
    assert mine.sent == [{"type": "live", "event": event}]
    assert other.sent == []


async def test_live_event_needs_the_internal_key(hub):
    with pytest.raises(HTTPException) as exc:
        await notifications.push_live_event(_request({"user_ids": [4], "event": {}}), "wrong")
    assert exc.value.status_code == 403
