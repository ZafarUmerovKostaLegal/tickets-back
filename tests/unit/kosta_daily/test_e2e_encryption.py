"""Encrypted chats: the server stores keys and ciphertext and refuses plain text."""

import asyncio
import base64
import os
from datetime import datetime, timezone

import httpx
import pytest

from support.service_path import ensure_service_in_path

PUB = base64.b64encode(b"\x04" + b"k" * 64).decode()
SEALED = base64.b64encode(b"s" * 60).decode()
OLD_TEXT = "Старое открытое сообщение"


def cipher(epoch=1, size=60):
    return f"e2e1.{epoch}.{base64.b64encode(os.urandom(size)).decode()}"


@pytest.fixture()
def chat(monkeypatch, tmp_path):
    ensure_service_in_path("kosta_daily")
    from fastapi import FastAPI
    from sqlalchemy import BigInteger, Integer, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.ext.compiler import compiles

    import presentation.routes.checklists_routes as checklists_routes
    import presentation.routes.e2e_routes as e2e_routes
    import presentation.routes.messages_routes as messages_routes
    import presentation.routes.pins_routes as pins_routes
    import presentation.routes.polls_routes as polls_routes
    import presentation.routes.rooms_routes as rooms_routes
    from infrastructure import file_storage, models
    from infrastructure.database import Base, get_session
    from presentation.dependencies import CurrentEmployee, get_current_employee

    @compiles(BigInteger, "sqlite")
    def _bigint(_type, compiler, **_kw):
        return compiler.process(Integer())

    monkeypatch.setattr(file_storage, "_media_base", lambda: tmp_path)
    pushes, events = [], []

    async def fake_push(_session, **kwargs):
        pushes.append(kwargs)

    async def fake_event(**kwargs):
        events.append(kwargs)

    routes = [rooms_routes, messages_routes, polls_routes, checklists_routes, pins_routes, e2e_routes]
    for module in routes:
        if hasattr(module, "queue_chat_browser_push"):
            monkeypatch.setattr(module, "queue_chat_browser_push", fake_push)
        if hasattr(module, "push_chat_event"):
            monkeypatch.setattr(module, "push_chat_event", fake_event)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    loop = asyncio.new_event_loop()
    now = datetime.now(timezone.utc)

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as s:
            s.add(models.ChatRoomModel(id=7, title="Дело", room_type="group", created_by_user_id=1, created_at=now))
            s.add(models.ChatRoomModel(id=8, title="Daily", slug="kosta-daily", room_type="company", created_at=now))
            for uid, role in ((1, "admin"), (2, "member"), (3, "member")):
                s.add(models.ChatRoomMemberModel(room_id=7, user_id=uid, role=role, joined_at=now))
                s.add(models.ChatRoomMemberModel(room_id=8, user_id=uid, role="member", joined_at=now))
            s.add(models.ChatMessageModel(id=1, room_id=7, author_user_id=1, body=OLD_TEXT, created_at=now))
            await s.commit()

    loop.run_until_complete(setup())
    current = {"id": 1, "role": "Главный администратор", "email": "boss@kostalegal.com"}

    async def session():
        async with factory() as s:
            yield s

    app = FastAPI()
    for module in routes:
        app.include_router(module.router, prefix="/api")
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_employee] = lambda: CurrentEmployee(
        id=current["id"], display_name="U", role=current["role"], is_archived=False, email=current["email"]
    )

    class Client:
        def __init__(self):
            self.pushes, self.events, self.models = pushes, events, models

        def call(self, uid, method, path, *, role="Сотрудник", email=None, **kwargs):
            current.update(id=uid, role=role, email=email or f"u{uid}@kostalegal.com")

            async def run():
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                    return await c.request(method, f"/api{path}", **kwargs)

            return loop.run_until_complete(run())

        def boss(self, method, path, **kwargs):
            return self.call(1, method, path, role="Главный администратор", **kwargs)

        def rows(self, model):
            async def run():
                async with factory() as s:
                    return list(await s.scalars(select(model)))

            return loop.run_until_complete(run())

        def company(self):
            assert self.boss("POST", "/e2e/company-key", json={"publicKey": PUB}).status_code == 201

        def register(self, *users):
            for uid in users:
                body = {"publicKey": PUB, "backup": SEALED, "escrow": SEALED}
                assert self.call(uid, "POST", "/e2e/me", json=body).status_code == 201

        def epoch(self, uid, epoch, users):
            keys = [{"userId": u, "wrapped": SEALED} for u in users]
            return self.call(uid, "POST", "/e2e/rooms/7/epochs", json={"epoch": epoch, "keys": keys})

        def encrypted(self):
            self.company()
            self.register(1, 2, 3)
            assert self.epoch(1, 1, [1, 2, 3]).status_code == 201

        def send(self, uid, body):
            return self.call(uid, "POST", "/rooms/7/messages", json={"body": body})

    yield Client()
    loop.run_until_complete(engine.dispose())
    loop.close()


def test_chats_stay_plain_until_the_company_key_exists(chat):
    assert chat.call(2, "GET", "/e2e/rooms/7").json()["supported"] is False
    assert chat.epoch(1, 1, [1]).status_code == 400
    body = {"publicKey": PUB, "backup": SEALED, "escrow": SEALED}
    assert chat.call(2, "POST", "/e2e/me", json=body).status_code == 409
    assert chat.send(2, "привет").status_code == 201
    assert chat.pushes[-1]["body"] == "привет"
    assert chat.send(2, "я" * 4001).status_code == 400


def test_company_key_is_created_once_and_only_by_a_manager(chat):
    for role in ("Сотрудник", "Администратор", "Партнер"):
        response = chat.call(2, "POST", "/e2e/company-key", role=role, json={"publicKey": PUB})
        assert response.status_code == 403
    chat.company()
    assert chat.boss("POST", "/e2e/company-key", json={"publicKey": PUB}).status_code == 409
    assert len(chat.rows(chat.models.ChatE2eCompanyKeyModel)) == 1


def test_a_personal_key_is_never_replaced(chat):
    chat.company()
    chat.register(2)
    other = base64.b64encode(b"\x04" + b"z" * 64).decode()
    body = {"publicKey": other, "backup": SEALED, "escrow": SEALED}
    assert chat.call(2, "POST", "/e2e/me", json=body).status_code == 409
    assert chat.call(2, "GET", "/e2e/status").json()["publicKey"] == PUB


def test_encrypted_room_refuses_plain_text_everywhere(chat):
    chat.encrypted()
    before = len(chat.rows(chat.models.ChatMessageModel))
    attempts = [
        ("POST", "/rooms/7/messages", {"json": {"body": "открыто"}}),
        ("PATCH", "/messages/1", {"json": {"body": "открыто"}}),
        ("POST", "/rooms/7/messages/upload", {"files": {"file": ("a.txt", b"x")}}),
        ("POST", "/rooms/7/messages/upload", {"files": {"file": ("a.txt", b"x")}, "data": {"body": "открыто"}}),
        ("POST", "/rooms/7/polls", {"json": {"question": "Когда?", "options": ["a", "b"]}}),
        ("POST", "/rooms/7/checklists", {"json": {"title": "Дела", "tasks": ["a"]}}),
        ("POST", "/rooms/7/checklists", {"json": {"title": "x", "tasks": ["открыто"], "cipher": cipher()}}),
    ]
    for method, path, kwargs in attempts:
        assert chat.call(1, method, path, **kwargs).status_code == 409, (method, path)
    rows = chat.rows(chat.models.ChatMessageModel)
    assert len(rows) == before
    assert rows[0].body == OLD_TEXT and rows[0].edited_at is None


def test_old_messages_stay_readable_and_old_clients_see_a_stub(chat):
    chat.encrypted()
    sealed = cipher()
    sent = chat.send(2, sealed).json()
    assert sent["cipher"] == sealed
    assert "Зашифрованное" in sent["body"]
    items = chat.call(3, "GET", "/rooms/7/messages").json()["items"]
    assert items[0]["body"] == OLD_TEXT and items[0]["cipher"] is None
    assert items[1]["cipher"] == sealed
    room = next(r for r in chat.call(3, "GET", "/rooms").json()["items"] if r["id"] == 7)
    assert room["encrypted"] is True and room["lastMessage"]["cipher"] == sealed
    company = next(r for r in chat.call(3, "GET", "/rooms").json()["items"] if r["id"] == 8)
    assert company["encrypted"] is False


def test_push_never_carries_content_of_an_encrypted_chat(chat):
    chat.encrypted()
    assert chat.send(2, cipher()).status_code == 201
    upload = {"files": {"file": ("договор.pdf", b"x" * 40, "application/pdf")}, "data": {"body": cipher()}}
    assert chat.call(2, "POST", "/rooms/7/messages/upload", **upload).status_code == 201
    poll = {"question": "секрет", "options": ["да", "нет"], "cipher": cipher()}
    assert chat.call(2, "POST", "/rooms/7/polls", json=poll).status_code == 201
    checklist = {"title": "секрет", "tasks": [cipher()], "cipher": cipher()}
    assert chat.call(2, "POST", "/rooms/7/checklists", json=checklist).status_code == 201
    assert len(chat.pushes) == 4
    for push in chat.pushes:
        assert push["body"] == "" and push["message_kind"] == "text" and not push.get("has_file")


def test_titles_options_and_file_names_are_not_stored(chat):
    chat.encrypted()
    poll = {"question": "секрет", "options": ["да", "нет"], "explanation": "секрет", "cipher": cipher()}
    chat.call(2, "POST", "/rooms/7/polls", json=poll)
    checklist = {"title": "секрет", "tasks": [cipher(), cipher()], "cipher": cipher()}
    made = chat.call(2, "POST", "/rooms/7/checklists", json=checklist).json()["checklist"]
    appended = chat.call(2, "POST", f"/checklists/{made['id']}/tasks", json={"text": cipher()}).json()["checklist"]
    assert len(appended["tasks"]) == 3 and all(t["cipher"] for t in appended["tasks"])
    assert chat.call(2, "POST", f"/checklists/{made['id']}/tasks", json={"text": "открыто"}).status_code == 409
    upload = {"files": {"file": ("секрет.pdf", b"x" * 40, "application/pdf")}, "data": {"body": cipher()}}
    chat.call(2, "POST", "/rooms/7/messages/upload", **upload)
    m = chat.models
    stored = []
    for model in (m.ChatMessageModel, m.ChatPollModel, m.ChatChecklistModel, m.ChatChecklistItemModel, m.ChatMessageAttachmentModel):
        stored += [str(getattr(row, c.name)) for row in chat.rows(model) for c in model.__table__.columns]
    assert not [value for value in stored if "секрет" in value or value == '["да", "нет"]']
    assert chat.rows(m.ChatMessageAttachmentModel)[0].content_type == "application/octet-stream"


def test_removed_member_forces_a_new_key(chat):
    chat.encrypted()
    assert chat.call(1, "DELETE", "/rooms/7/members/3").status_code == 200
    assert chat.call(1, "GET", "/e2e/rooms/7").json()["stale"] is True
    assert chat.send(1, cipher(1)).status_code == 409
    assert chat.epoch(1, 2, [1, 2, 3]).status_code == 409
    assert chat.epoch(1, 2, [1, 2]).status_code == 201
    assert chat.send(1, cipher(1)).status_code == 409
    assert chat.send(1, cipher(2)).status_code == 201
    assert chat.call(3, "GET", "/e2e/sync").json()["keys"] == []
    assert chat.call(3, "GET", "/e2e/rooms/7").status_code == 404


def test_key_generations_are_created_in_order_and_once(chat):
    chat.company()
    chat.register(1, 2)
    assert chat.epoch(3, 1, [1, 2]).status_code == 409
    assert chat.epoch(1, 2, [1, 2]).status_code == 409
    assert chat.epoch(1, 1, [1]).status_code == 409
    assert chat.epoch(1, 1, [1, 2]).status_code == 201
    assert chat.epoch(2, 1, [1, 2]).status_code == 409


def test_a_late_employee_gets_history_keys_from_colleagues(chat):
    chat.company()
    chat.register(1, 2)
    assert chat.epoch(1, 1, [1, 2]).status_code == 201
    assert chat.call(1, "GET", "/e2e/sync").json()["missing"] == []
    chat.register(3)
    expected = [{"roomId": 7, "epoch": 1, "userId": 3, "publicKey": PUB}]
    assert chat.call(2, "GET", "/e2e/sync").json()["missing"] == expected
    share = {"items": [{"roomId": 7, "epoch": 1, "userId": 3, "wrapped": SEALED}]}
    assert chat.call(3, "POST", "/e2e/shares", json=share).json() == {"added": 0}
    assert chat.call(2, "POST", "/e2e/shares", json=share).json() == {"added": 1}
    assert chat.call(1, "POST", "/e2e/shares", json=share).json() == {"added": 0}
    key = chat.call(3, "GET", "/e2e/sync").json()["keys"][0]
    assert (key["roomId"], key["epoch"], key["senderId"], key["senderKey"]) == (7, 1, 2, PUB)


def test_new_recovery_code_is_for_managers_and_keeps_old_backups(chat):
    chat.company()
    chat.register(2)
    fresh = base64.b64encode(b"n" * 60).decode()
    for method, path in (("GET", "/e2e/users"), ("GET", "/e2e/users/2/escrow"), ("POST", "/e2e/users/2/backup")):
        assert chat.call(3, method, path, json={"backup": fresh}).status_code == 403
    assert chat.boss("GET", "/e2e/users").json() == {"userIds": [2], "withoutServerKey": []}
    assert chat.boss("GET", "/e2e/users/2/escrow").json() == {"publicKey": PUB, "escrow": SEALED}
    assert chat.boss("POST", "/e2e/users/2/backup", json={"backup": fresh}).status_code == 201
    assert chat.call(2, "GET", "/e2e/status").json()["backup"] == fresh
    assert [row.backup for row in chat.rows(chat.models.ChatE2eBackupModel)] == [SEALED, fresh]


def test_company_room_is_never_encrypted(chat):
    chat.encrypted()
    assert chat.call(1, "GET", "/e2e/rooms/8").json()["supported"] is False
    body = {"epoch": 1, "keys": [{"userId": 1, "wrapped": SEALED}]}
    assert chat.call(1, "POST", "/e2e/rooms/8/epochs", json=body).status_code == 400
    assert chat.call(1, "POST", "/rooms/8/messages", json={"body": "всем привет"}).status_code == 201
    assert chat.call(1, "POST", "/rooms/8/messages", json={"body": cipher()}).status_code == 409


def test_base64_bodies_pass_the_injection_filter():
    from backend_common.sql_injection_guard import contains_sql_injection_pattern

    assert not any(contains_sql_injection_pattern(cipher(size=4000)) for _ in range(300))


def digest(char):
    return base64.b64encode(char.encode() * 32).decode()


def test_a_key_needs_no_recovery_code_and_the_employee_may_add_one_later(chat):
    chat.company()
    assert chat.call(2, "POST", "/e2e/me/backup", json={"backup": SEALED}).status_code == 404
    assert chat.call(2, "POST", "/e2e/me", json={"publicKey": PUB, "escrow": SEALED}).status_code == 201
    assert chat.call(2, "GET", "/e2e/status").json()["backup"] is None
    assert chat.call(2, "POST", "/e2e/me/backup", json={"backup": SEALED}).status_code == 201
    assert chat.call(2, "GET", "/e2e/status").json()["backup"] == SEALED


def test_company_key_tells_everyone_online_to_create_keys(chat):
    chat.company()
    event = chat.events[-1]
    assert event["event"] == "e2e_updated" and event["recipient_user_ids"] == [1, 2, 3]


def test_new_device_gets_the_key_step_by_step(chat):
    chat.company()
    chat.register(2)
    start = {"commitment": digest("c"), "label": "Chrome, Windows"}
    rid = chat.call(2, "POST", "/e2e/devices", json=start).json()["id"]
    path = f"/e2e/devices/{rid}"
    assert chat.events[-1]["event"] == "e2e_device" and chat.events[-1]["recipient_user_ids"] == [2]
    waiting = chat.call(2, "GET", "/e2e/devices/waiting").json()["request"]
    assert waiting == {"id": rid, "label": "Chrome, Windows"}

    reveal = {"requestKey": PUB, "nonce": digest("r")}
    assert chat.call(2, "POST", f"{path}/reveal", json=reveal).status_code == 409
    assert chat.call(2, "POST", f"{path}/approve", json={"sealed": SEALED}).status_code == 409
    assert chat.call(2, "POST", f"{path}/accept", json={"nonce": digest("h")}).status_code == 200
    assert chat.call(2, "POST", f"{path}/accept", json={"nonce": digest("x")}).status_code == 409
    assert chat.call(2, "GET", "/e2e/devices/waiting").json()["request"] is None
    assert chat.call(2, "POST", f"{path}/reveal", json=reveal).status_code == 200
    assert chat.call(2, "POST", f"{path}/reveal", json=reveal).status_code == 409
    assert chat.call(2, "POST", f"{path}/approve", json={"sealed": SEALED}).status_code == 200
    state = chat.call(2, "GET", path).json()
    assert (state["helperNonce"], state["requestKey"], state["sealed"]) == (digest("h"), PUB, SEALED)


def test_device_requests_are_private_and_can_be_declined_or_expire(chat):
    from datetime import timedelta

    from infrastructure import e2e_repository

    chat.company()
    chat.register(2)
    rid = chat.call(2, "POST", "/e2e/devices", json={"commitment": digest("c")}).json()["id"]
    path = f"/e2e/devices/{rid}"
    assert chat.call(3, "POST", "/e2e/devices", json={"commitment": digest("c")}).status_code == 404
    for uid, role in ((3, "Сотрудник"), (1, "Главный администратор")):
        assert chat.call(uid, "GET", path, role=role).status_code == 404
        assert chat.call(uid, "POST", f"{path}/accept", role=role, json={"nonce": digest("h")}).status_code == 404
    assert chat.call(2, "POST", f"{path}/decline").status_code == 200
    assert chat.call(2, "GET", path).json()["declined"] is True
    assert chat.call(2, "POST", f"{path}/accept", json={"nonce": digest("h")}).status_code == 409

    fresh = chat.call(2, "POST", "/e2e/devices", json={"commitment": digest("c")}).json()["id"]
    original = e2e_repository.DEVICE_REQUEST_TTL
    e2e_repository.DEVICE_REQUEST_TTL = timedelta(seconds=-1)
    try:
        assert chat.call(2, "GET", "/e2e/devices/waiting").json()["request"] is None
        assert chat.call(2, "GET", f"/e2e/devices/{fresh}").status_code == 404
    finally:
        e2e_repository.DEVICE_REQUEST_TTL = original


def test_a_cancelled_request_does_not_hide_a_live_one(chat):
    chat.company()
    chat.register(2)

    def ask():
        return chat.call(2, "POST", "/e2e/devices", json={"commitment": digest("c")}).json()["id"]

    def waiting():
        request = chat.call(2, "GET", "/e2e/devices/waiting").json()["request"]
        return request and request["id"]

    live, cancelled = ask(), ask()
    chat.call(2, "POST", f"/e2e/devices/{cancelled}/decline")
    assert waiting() == live
    newest = ask()
    assert waiting() == newest
    chat.call(2, "POST", f"/e2e/devices/{newest}/accept", json={"nonce": digest("h")})
    assert waiting() is None
    assert chat.call(2, "GET", f"/e2e/devices/{live}").json()["declined"] is True
