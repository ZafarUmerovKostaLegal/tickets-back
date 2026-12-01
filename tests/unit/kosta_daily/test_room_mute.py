import asyncio
from datetime import datetime, timedelta, timezone

import httpx

from support.service_path import ensure_service_in_path


def test_muted_members_get_no_push_until_the_mute_ends():
    ensure_service_in_path("kosta_daily")
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from infrastructure.database import Base, get_session
    from infrastructure.models import ChatRoomMemberModel, ChatRoomModel
    from infrastructure.repositories import ChatRepository, mute_active
    from presentation.dependencies import get_current_user_id
    from presentation.routes.rooms_routes import router

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    loop = asyncio.new_event_loop()
    now = datetime.now(timezone.utc)

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[ChatRoomModel.__table__, ChatRoomMemberModel.__table__])
        async with factory() as s:
            s.add(ChatRoomModel(id=7, title="Team", room_type="group", created_at=now))
            for uid in (1, 2, 3):
                s.add(ChatRoomMemberModel(room_id=7, user_id=uid, role="member", joined_at=now))
            await s.commit()

    loop.run_until_complete(setup())
    current = {"id": 1}

    async def session():
        async with factory() as s:
            yield s

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_user_id] = lambda: current["id"]

    def call(uid, body, room=7):
        current["id"] = uid

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                return await client.put(f"/api/rooms/{room}/mute", json=body)
        return loop.run_until_complete(run())

    def muted():
        async def run():
            async with factory() as s:
                return await ChatRepository(s).muted_user_ids(7)
        return loop.run_until_complete(run())

    hour = call(1, {"minutes": 60})
    assert hour.status_code == 200
    until = datetime.fromisoformat(hour.json()["mutedUntil"])
    assert timedelta(minutes=59) < until - now < timedelta(minutes=61)
    forever = call(2, {"minutes": 0}).json()["mutedUntil"]
    assert forever.startswith("2100-")
    assert muted() == {1, 2}

    assert call(1, {"minutes": None}).json() == {"mutedUntil": None}
    assert muted() == {2}
    assert call(9, {"minutes": 60}).status_code == 404
    assert call(3, {"minutes": -5}).status_code == 422

    assert not mute_active(now - timedelta(minutes=1), now)
    assert mute_active((now + timedelta(minutes=1)).replace(tzinfo=None), now)
    loop.run_until_complete(engine.dispose())
    loop.close()
