import asyncio

import httpx
import pytest

from support.service_path import ensure_service_in_path

ADMIN = {"id": 1, "role": "Администратор", "name": "Admin", "email": "zumerov@kostalegal.com"}


@pytest.fixture()
def santa():
    ensure_service_in_path("kosta_daily")
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from infrastructure.database import Base, get_session
    from infrastructure.models import SecretSantaGameModel, SecretSantaParticipantModel
    from presentation.dependencies import CurrentEmployee, get_current_employee
    from presentation.routes.secret_santa_routes import router

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    loop = asyncio.new_event_loop()

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[SecretSantaGameModel.__table__, SecretSantaParticipantModel.__table__])

    loop.run_until_complete(create())
    current = {"user": ADMIN}

    async def session():
        async with factory() as s:
            yield s

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_employee] = lambda: CurrentEmployee(
        id=current["user"]["id"], display_name=current["user"]["name"], role=current["user"]["role"], is_archived=False, email=current["user"]["email"])

    class Client:
        def as_user(self, uid, role="Сотрудник", email="zumerov@kostalegal.com"):
            current["user"] = {"id": uid, "role": role, "name": f"U{uid}", "email": email}
            return self

        def call(self, method, path, **kwargs):
            async def run():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                    return await client.request(method, f"/api{path}", **kwargs)
            return loop.run_until_complete(run())

    yield Client()
    loop.run_until_complete(engine.dispose())
    loop.close()


def test_draw_is_one_cycle_without_self_gifts():
    ensure_service_in_path("kosta_daily")
    from application.secret_santa import draw_pairs

    for _ in range(50):
        pairs = draw_pairs([1, 2, 3, 4, 5])
        assert sorted(pairs) == [1, 2, 3, 4, 5] and sorted(pairs.values()) == [1, 2, 3, 4, 5]
        assert all(giver != receiver for giver, receiver in pairs.items())
        seen, cur = set(), 1
        while cur not in seen:
            seen.add(cur)
            cur = pairs[cur]
        assert len(seen) == 5


def test_late_players_join_the_cycle_without_touching_revealed_pairs():
    ensure_service_in_path("kosta_daily")
    from application.secret_santa import add_late_players

    base = {1: 2, 2: 3, 3: 4, 4: 1}
    for _ in range(50):
        pairs = add_late_players(base, {1, 3}, [7, 8])
        assert pairs[1] == 2 and pairs[3] == 4
        seen, cur = set(), 1
        while cur not in seen:
            seen.add(cur)
            cur = pairs[cur]
        assert seen == {1, 2, 3, 4, 7, 8} and sorted(pairs.values()) == [1, 2, 3, 4, 7, 8]
    with pytest.raises(ValueError):
        add_late_players(base, {1, 2, 3, 4}, [9])


def test_admin_adds_late_player_after_draw(santa):
    people = [{"userId": uid, "name": f"P{uid}"} for uid in (10, 11, 12)]
    admin = santa.as_user(1, "Администратор")
    admin.call("PUT", "/secret-santa/admin", json={"participants": people})
    admin.call("POST", "/secret-santa/admin/draw")
    first = santa.as_user(10).call("POST", "/secret-santa/reveal").json()["receiver"]
    saved = santa.as_user(1, "Администратор").call("PUT", "/secret-santa/admin", json={"participants": people + [{"userId": 13, "name": "P13"}]})
    assert saved.status_code == 200 and len(saved.json()["participants"]) == 4 and saved.json()["game"]["status"] == "drawn"
    assert santa.as_user(10).call("POST", "/secret-santa/reveal").json()["receiver"] == first
    got = {uid: santa.as_user(uid).call("POST", "/secret-santa/reveal").json()["receiver"] for uid in (11, 12, 13)}
    assert sorted([first, *got.values()]) == ["P10", "P11", "P12", "P13"]


def test_game_flow_keeps_pairs_secret(santa):
    people = [{"userId": uid, "name": name} for uid, name in [(10, "Anna"), (11, "Nail"), (12, "Zafar"), (13, "Iroda")]]
    # Open to everyone; only admins and the organizer manage the game.
    employee = santa.as_user(20, "Сотрудник", "ivan@kostalegal.com")
    assert employee.call("GET", "/secret-santa").json()["isAdmin"] is False
    for path, method in (("/admin", "GET"), ("/admin/draw", "POST"), ("/admin/reset", "POST")):
        assert employee.call(method, f"/secret-santa{path}").status_code == 403
    assert santa.as_user(10, "Администратор", "anna@kostalegal.com").call("GET", "/secret-santa").json()["isAdmin"] is True
    santa.as_user(1, "Администратор")
    saved = santa.call("PUT", "/secret-santa/admin", json={"budget": "300 000 сум", "exchangeOn": "2026-12-25", "participants": people}).json()
    assert [p["name"] for p in saved["participants"]] == ["Anna", "Iroda", "Nail", "Zafar"]

    before = santa.as_user(10).call("GET", "/secret-santa").json()
    assert before["participant"] is True and before["game"]["status"] == "draft"
    assert before["participantCount"] == 4 and "wheel" not in before
    assert santa.call("POST", "/secret-santa/reveal").status_code == 409

    assert santa.as_user(1, "Администратор").call("POST", "/secret-santa/admin/draw").json()["revealedCount"] == 0

    receivers = {}
    for uid in (10, 11, 12, 13):
        got = santa.as_user(uid).call("POST", "/secret-santa/reveal").json()["receiver"]
        assert got and got != f"U{uid}"
        assert santa.call("POST", "/secret-santa/reveal").json()["receiver"] == got
        me = santa.call("GET", "/secret-santa").json()
        assert me["revealed"] is True and me["receiver"] == got
        assert "pairs" not in me and "participants" not in me
        receivers[uid] = got
    assert sorted(receivers.values()) == ["Anna", "Iroda", "Nail", "Zafar"]

    admin = santa.as_user(1, "Администратор").call("GET", "/secret-santa/admin").json()
    assert admin["revealedCount"] == 4 and all(set(p) == {"userId", "name"} for p in admin["participants"])

    outsider = santa.as_user(99).call("GET", "/secret-santa").json()
    assert outsider["participant"] is False and outsider["participantCount"] == 0
    assert santa.call("POST", "/secret-santa/reveal").status_code == 403

    changed = santa.as_user(1, "Администратор").call("PUT", "/secret-santa/admin", json={"participants": people[:3]})
    assert changed.status_code == 409
    # Everyone has looked already, so a late player has nowhere to go without changing a known pair.
    late = santa.call("PUT", "/secret-santa/admin", json={"participants": people + [{"userId": 14, "name": "Late"}]})
    assert late.status_code == 409
    assert santa.call("POST", "/secret-santa/admin/reset").json()["game"]["status"] == "draft"
    assert santa.as_user(10).call("GET", "/secret-santa").json()["revealed"] is False
