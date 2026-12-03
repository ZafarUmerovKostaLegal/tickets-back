import asyncio

import httpx

from support.service_path import ensure_service_in_path


def test_daily_statistics_routes_are_proxied_to_time_tracking(monkeypatch):
    ensure_service_in_path("gateway")
    from fastapi import FastAPI

    from presentation.routes import time_tracking_routes as tt

    calls = []

    async def fake_tt_json(method, path, **kwargs):
        calls.append((method, path, kwargs.get("params")))
        return {"path": path}

    monkeypatch.setattr(tt, "_tt_json", fake_tt_json)
    app = FastAPI()
    app.include_router(tt.router)
    app.dependency_overrides[tt.get_current_user] = lambda: {"id": 7, "role": "Сотрудник"}

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            daily = await client.get("/api/v1/time-tracking/teams/mine/daily", params={"date": "2026-12-02"})
            mine = await client.get("/api/v1/time-tracking/teams/mine")
            bad = await client.get("/api/v1/time-tracking/teams/mine/daily", params={"date": "02.12.2026"})
            return daily, mine, bad

    daily, mine, bad = asyncio.run(run())
    assert daily.status_code == 200 and mine.status_code == 200
    assert bad.status_code == 422
    assert calls == [
        ("GET", "/teams/mine/daily", {"date": "2026-12-02"}),
        ("GET", "/teams/mine", None),
    ]


def test_single_time_tracking_user_can_be_read(monkeypatch):
    ensure_service_in_path("gateway")
    from fastapi import FastAPI

    from presentation.routes import time_tracking_routes as tt

    manual_id = 2_000_000_039
    calls = []

    async def fake_tt_json(method, path, **kwargs):
        calls.append((method, path))
        if path.startswith("/users/managed-scope/"):
            return [{"id": 11}]
        return {"id": int(path.rsplit("/", 1)[1]), "email": "x@manual.local"}

    async def fake_role(_uid):
        return "manager"

    monkeypatch.setattr(tt, "_tt_json", fake_tt_json)
    monkeypatch.setattr(tt, "_fetch_time_tracking_user_role", fake_role)
    app = FastAPI()
    app.include_router(tt.router)
    current = {"user": {"id": 1, "role": "Администратор"}}
    app.dependency_overrides[tt.get_current_user] = lambda: current["user"]

    async def get(path):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            return await client.get(f"/api/v1/time-tracking{path}")

    admin = asyncio.run(get(f"/users/{manual_id}"))
    assert admin.status_code == 200 and admin.json()["id"] == manual_id  # was 405: only DELETE existed

    current["user"] = {"id": 5, "role": "Сотрудник"}
    assert asyncio.run(get("/users/11")).status_code == 200  # a time-tracking manager sees their people
    assert asyncio.run(get(f"/users/{manual_id}")).status_code == 403
    assert asyncio.run(get("/users/5")).status_code == 200  # everyone sees themselves
    assert asyncio.run(get("/users/partners")).status_code != 405
