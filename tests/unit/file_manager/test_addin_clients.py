import os

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

from datetime import timedelta

import pytest
from support.service_path import ensure_service_in_path

BASE = "/api/v1/files"


@pytest.fixture()
def env():
    ensure_service_in_path("file_manager")
    from fastapi.testclient import TestClient

    from office.file_manager.presentation.api import app
    from office.file_manager.presentation.deps import Viewer, get_viewer

    state = {"viewer": Viewer(7, "Iroda T", False, False, "Bearer x")}
    app.dependency_overrides[get_viewer] = lambda: state["viewer"]
    with TestClient(app) as client:
        yield client, state, Viewer
    app.dependency_overrides.clear()


def _beat(client, **extra):
    body = {"clientId": "word-abcdef12", "host": "Word", "platform": "windows", "officeVersion": "16.0.18025",
            "addinVersion": "1.2.0", "authMethod": "sso", "ssoStatus": "ok", **extra}
    return client.post(f"{BASE}/addin/heartbeat", json=body, headers={"User-Agent": "Office", "X-Forwarded-For": "10.0.0.5, 1.1.1.1"})


def test_heartbeat_upserts_and_managers_see_who_is_online(env):
    client, state, Viewer = env
    assert _beat(client).json() == {"ok": True}
    assert _beat(client, host="weird", authMethod="dialog", ssoStatus="failed", ssoError="AADSTS50011 redirect mismatch").json() == {"ok": True}
    assert _beat(client, clientId="outlook-12345678", host="outlook", platform="mac").status_code == 200

    assert client.get(f"{BASE}/admin/addin-clients").status_code == 403

    state["viewer"] = Viewer(1, "Partner P", True, False, "Bearer y")
    data = client.get(f"{BASE}/admin/addin-clients").json()
    assert data["summary"] == {"online": 2, "onlineUsers": 1, "users": 1, "installs": 2, "ssoProblems": 1, "signinFailures": 0}
    word = next(c for c in data["clients"] if c["clientId"] == "word-abcdef12")
    assert word["host"] == "unknown"
    assert word["authMethod"] == "dialog"
    assert word["ssoError"].startswith("AADSTS50011")
    assert word["ip"] == "10.0.0.5"
    assert word["userName"] == "Iroda T"


def test_quiet_installs_are_offline_and_bad_ids_ignored(env):
    client, state, Viewer = env
    import office.file_manager.infrastructure.models as models
    import office.file_manager.presentation.routes.addin as addin

    assert _beat(client, clientId="../../etc").json() == {"ok": False}
    assert _beat(client).status_code == 200
    real_now = addin.now
    addin.now = lambda: real_now() + timedelta(minutes=30)
    try:
        state["viewer"] = Viewer(1, "Partner P", True, False, "Bearer y")
        data = client.get(f"{BASE}/admin/addin-clients").json()
    finally:
        addin.now = real_now
    assert data["summary"]["online"] == 0
    assert [c["clientId"] for c in data["clients"]] == ["word-abcdef12"]
    assert models.AddinClientModel.__tablename__ == "fm_addin_clients"


def test_failed_sign_ins_are_reported_anonymously_and_throttled(env):
    client, state, Viewer = env
    import office.file_manager.presentation.routes.addin as addin

    addin._failure_hits.clear()
    body = {"clientId": "outlook-mobile01", "email": "Iroda@Kostalegal.com", "host": "outlook", "platform": "ios",
            "officeVersion": "4.2501", "addinVersion": "1.3.1", "error": "Dialog: 12011"}
    headers = {"X-Forwarded-For": "10.9.9.9"}
    assert client.post(f"{BASE}/addin/signin-failure", json=body, headers=headers).json() == {"ok": True}
    assert client.post(f"{BASE}/addin/signin-failure", json={**body, "email": "not an email", "clientId": "../x"},
                       headers=headers).json() == {"ok": True}

    state["viewer"] = Viewer(1, "Partner P", True, False, "Bearer y")
    data = client.get(f"{BASE}/admin/addin-clients").json()
    assert data["summary"]["signinFailures"] == 2
    latest, first = data["failures"][0], data["failures"][1]
    assert first["email"] == "iroda@kostalegal.com" and first["platform"] == "ios" and first["error"] == "Dialog: 12011"
    assert latest["email"] == "" and latest["clientId"] == ""

    for _ in range(addin.FAILURE_PER_IP):
        client.post(f"{BASE}/addin/signin-failure", json=body, headers=headers)
    assert client.post(f"{BASE}/addin/signin-failure", json=body, headers=headers).json() == {"ok": False}
    addin._failure_hits.clear()
