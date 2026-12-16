"""An employee sees only their own correspondence; the office manager sees the whole registry."""

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from infrastructure.database import Base, get_session
from infrastructure.repositories import CorrespondenceRepository
from presentation.deps import get_current_user
from presentation.routes import correspondence

LAWYER = {"id": 11, "role": "Сотрудник", "position": "Associate"}
OFFICE = {"id": 8, "role": "Офис-менеджер", "position": None}
PARTNER = {"id": 7, "role": "Партнер", "position": None}


@pytest.fixture()
async def call(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        repo = CorrespondenceRepository(s)
        for id_, direction, responsible, partner in (
            ("own", "incoming", 11, 7), ("assigned", "incoming", 8, 11), ("foreign", "incoming", 8, 7), ("sent", "outgoing", 8, 7),
        ):
            await repo.create_document(
                id_=id_, registry_number=id_, direction=direction, doc_type="letter", status="new",
                counterparty="Court", subject="Letter", comment=None, partner_user_id=partner, responsible_user_id=responsible)
        await s.commit()

    async def session():
        async with factory() as s:
            yield s

    async def no_profiles(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(correspondence, "fetch_users_by_ids", no_profiles)
    current = {}
    app = FastAPI()
    app.include_router(correspondence.router)
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_user] = lambda: current["user"]
    prefix = correspondence.router.prefix

    async def run(method, path, user, **kwargs):
        current["user"] = user
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            return await client.request(method, prefix + path, **kwargs)

    yield run
    await engine.dispose()


async def test_employee_sees_only_own_documents(call):
    body = (await call("GET", "", LAWYER)).json()
    assert {item["id"] for item in body["items"]} == {"own", "assigned"} and body["total"] == 2
    stats = (await call("GET", "/stats", LAWYER)).json()
    assert (stats["incomingTotal"], stats["outgoingTotal"]) == (2, 0)

    assert (await call("GET", "/own", LAWYER)).status_code == 200
    assert (await call("GET", "/assigned/comments", LAWYER)).status_code == 200
    for method, path, kwargs in (
        ("GET", "/foreign", {}),
        ("GET", "/foreign/comments", {}),
        ("POST", "/foreign/comments", {"json": {"body": "hi"}}),
        ("GET", "/foreign/attachments/a1/file", {}),
        ("GET", "/foreign/attachments/a1/preview", {}),
        ("POST", "/foreign/attachments", {"files": {"file": ("a.pdf", b"%PDF")}}),
        ("DELETE", "/foreign/attachments/a1", {}),
        ("POST", "/sent/download-qr", {"json": {}}),
        ("POST", "/foreign/acknowledge", {"json": {}}),
    ):
        response = await call(method, path, LAWYER, **kwargs)
        assert response.status_code == 404 and response.json()["detail"] == "Документ не найден", (method, path, response.text)


@pytest.mark.parametrize("user", [OFFICE, PARTNER], ids=["office", "partner"])
async def test_office_manager_and_partner_see_everything(call, user):
    assert (await call("GET", "", user)).json()["total"] == 4
    assert (await call("GET", "/own", user)).status_code == 200
    stats = (await call("GET", "/stats", user)).json()
    assert (stats["incomingTotal"], stats["outgoingTotal"]) == (3, 1)
