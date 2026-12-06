import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend_common import internal_auth
from backend_common.internal_auth import InternalKeyMiddleware


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/items")
    def items():
        return []

    app.add_middleware(InternalKeyMiddleware, service_name="test")
    return app


def test_without_secret_nothing_changes(monkeypatch):
    monkeypatch.delenv("WS_INTERNAL_SECRET", raising=False)
    client = TestClient(_app())
    assert client.get("/items").status_code == 200


def test_secret_requires_key_but_health_stays_open(monkeypatch):
    monkeypatch.setenv("WS_INTERNAL_SECRET", "s3cret-value-1234")
    client = TestClient(_app())
    assert client.get("/items").status_code == 403
    assert client.get("/items", headers={"X-Internal-Key": "wrong"}).status_code == 403
    assert client.get("/items", headers={"X-Internal-Key": "s3cret-value-1234"}).status_code == 200
    assert client.get("/health").status_code == 200


def test_enforcement_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("WS_INTERNAL_SECRET", "s3cret-value-1234")
    monkeypatch.setenv("INTERNAL_AUTH_ENFORCE", "false")
    assert TestClient(_app()).get("/items").status_code == 200


@pytest.mark.parametrize(("url", "expected"), [
    ("http://tickets:1235/tickets", True),
    ("http://time_tracking:1241/x", True),
    ("http://localhost:1241/x", True),           # from TIME_TRACKING_SERVICE_URL
    ("http://localhost:8765/scenes", False),     # Smart Home on the same host, other port
    ("https://graph.microsoft.com/v1.0/me", False),
    ("http://192.168.1.10/ISAPI", False),        # cameras
])
def test_key_goes_only_to_our_services(monkeypatch, url, expected):
    monkeypatch.setenv("WS_INTERNAL_SECRET", "s3cret-value-1234")
    monkeypatch.setenv("TIME_TRACKING_SERVICE_URL", "http://localhost:1241")
    monkeypatch.setenv("SMART_HOME_SERVICE_URL", "http://localhost:8765")
    assert internal_auth._wants_key(httpx.Request("GET", url)) is expected


def test_outbound_patch_adds_key(monkeypatch):
    monkeypatch.setenv("WS_INTERNAL_SECRET", "s3cret-value-1234")
    seen = {}

    async def fake(self, request):
        seen["key"] = request.headers.get("X-Internal-Key")
        return httpx.Response(200, request=request)

    monkeypatch.setattr(internal_auth, "_outbound_installed", False)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake)
    internal_auth.install_outbound()

    import asyncio

    async def call():
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport()) as client:
            await client.get("http://vacation:1244/api")
        assert seen["key"] == "s3cret-value-1234"
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport()) as client:
            await client.get("https://example.com/")
        assert seen["key"] is None

    asyncio.run(call())
