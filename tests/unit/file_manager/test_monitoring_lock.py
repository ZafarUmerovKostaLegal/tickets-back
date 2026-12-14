import os

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

import pytest
from support.service_path import ensure_service_in_path

BASE = "/api/v1/files"


@pytest.fixture()
def env(monkeypatch):
    ensure_service_in_path("file_manager")
    from fastapi.testclient import TestClient

    import office.file_manager.presentation.monitoring_lock as lock
    from office.file_manager.presentation.api import app
    from office.file_manager.presentation.deps import Viewer, get_viewer

    state = {"viewer": Viewer(1, "Partner P", True, False, "Bearer x"), "password": "s3cret"}
    monkeypatch.setattr(lock, "configured_password", lambda: state["password"])
    lock._failures.clear()
    app.dependency_overrides[get_viewer] = lambda: state["viewer"]
    with TestClient(app) as client:
        yield client, state, Viewer, lock
    app.dependency_overrides.clear()
    lock._failures.clear()


def _unlock(client, password):
    return client.post(f"{BASE}/stats/unlock", json={"password": password})


def test_stats_closed_until_password_entered(env):
    client, _state, _Viewer, _lock = env
    assert client.get(f"{BASE}/stats").status_code == 423
    assert client.get(f"{BASE}/stats", headers={"X-Monitoring-Token": "1.9999999999.forged"}).status_code == 423
    assert client.post(f"{BASE}/stats/tree/rebuild").status_code == 423

    res = _unlock(client, "s3cret")
    assert res.status_code == 200, res.text
    token = res.json()["token"]
    stats = client.get(f"{BASE}/stats", headers={"X-Monitoring-Token": token})
    assert stats.status_code == 200 and "documents" in stats.json()


def test_wrong_password_is_refused_audited_and_throttled(env):
    client, _state, _Viewer, lock = env
    for _ in range(lock.MAX_FAILURES):
        assert _unlock(client, "guess").status_code == 403
    # Even the right password waits until the window passes.
    assert _unlock(client, "s3cret").status_code == 429

    lock._failures.clear()
    token = _unlock(client, "s3cret").json()["token"]
    audit = client.get(f"{BASE}/audit?action=denied").json()["items"]
    assert sum(1 for row in audit if row.get("targetName") == "Мониторинг") == lock.MAX_FAILURES
    assert client.get(f"{BASE}/stats", headers={"X-Monitoring-Token": token}).json()["deniedDay"] >= lock.MAX_FAILURES


def test_token_is_bound_to_user_and_password(env):
    client, state, Viewer, _lock = env
    token = _unlock(client, "s3cret").json()["token"]

    state["viewer"] = Viewer(2, "Partner Q", True, False, "Bearer y")
    assert client.get(f"{BASE}/stats", headers={"X-Monitoring-Token": token}).status_code == 423

    state["viewer"] = Viewer(1, "Partner P", True, False, "Bearer x")
    state["password"] = "rotated"
    assert client.get(f"{BASE}/stats", headers={"X-Monitoring-Token": token}).status_code == 423


def test_not_configured_and_non_manager(env):
    client, state, Viewer, _lock = env
    state["password"] = ""
    assert _unlock(client, "").status_code == 503
    assert client.get(f"{BASE}/stats").status_code == 503

    state["password"] = "s3cret"
    state["viewer"] = Viewer(3, "Lawyer L", False, False, "Bearer z")
    assert _unlock(client, "s3cret").status_code == 403
    assert client.get(f"{BASE}/stats").status_code == 403


def test_token_expires(env):
    _client, _state, _Viewer, lock = env
    token, expires = lock.issue_token(7, "pw", now=1000.0)
    assert expires == 1000 + lock.TOKEN_TTL_SECONDS
    assert lock.token_valid(token, 7, "pw", now=1000.0 + lock.TOKEN_TTL_SECONDS - 1)
    assert not lock.token_valid(token, 7, "pw", now=1000.0 + lock.TOKEN_TTL_SECONDS + 1)
    assert not lock.token_valid(token, 7, "", now=1000.0)
    assert not lock.token_valid("garbage", 7, "pw", now=1000.0)
