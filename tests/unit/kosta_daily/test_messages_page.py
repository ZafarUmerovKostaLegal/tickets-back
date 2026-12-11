import asyncio
from datetime import datetime, timezone

import httpx

from support.service_path import ensure_service_in_path


def test_pages_keep_the_newest_message_and_leave_no_gaps():
    ensure_service_in_path("kosta_daily")
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import presentation.routes.rooms_routes as rooms_routes
    from infrastructure.database import Base, get_session
    from infrastructure.models import ChatMessageModel, ChatRoomMemberModel, ChatRoomModel
    from presentation.dependencies import get_current_user_id

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    loop = asyncio.new_event_loop()
    now = datetime.now(timezone.utc)

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as s:
            s.add(ChatRoomModel(id=7, title="Team", room_type="group", created_at=now))
            s.add(ChatRoomMemberModel(room_id=7, user_id=1, role="member", joined_at=now))
            for i in range(1, 8):
                s.add(ChatMessageModel(id=i, room_id=7, author_user_id=1, body=f"m{i}", created_at=now))
            await s.commit()

    loop.run_until_complete(setup())

    async def session():
        async with factory() as s:
            yield s

    app = FastAPI()
    app.include_router(rooms_routes.router, prefix="/api")
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_user_id] = lambda: 1

    def page(before=None):
        async def run():
            params = {"limit": 3}
            if before:
                params["beforeId"] = before
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                return (await c.get("/api/rooms/7/messages", params=params)).json()

        return loop.run_until_complete(run())

    seen, before = [], None
    while True:
        body = page(before)
        ids = [m["id"] for m in body["items"]]
        seen = ids + seen
        if not body.get("hasMore", body.get("has_more")):
            break
        before = ids[0]
    assert seen == [1, 2, 3, 4, 5, 6, 7]
    loop.close()
