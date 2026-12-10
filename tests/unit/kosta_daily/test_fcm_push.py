import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone

import httpx

from support.service_path import ensure_service_in_path


def _rsa_account():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    account = {"project_id": "kosta-test", "client_email": "push@kosta-test.iam", "private_key": pem}
    return key, account


def test_service_account_jwt_is_signed_for_the_fcm_scope():
    ensure_service_in_path("kosta_daily")
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    from infrastructure.fcm_push import _parse_account, service_account_jwt

    key, account = _rsa_account()
    creds = _parse_account(base64.b64encode(json.dumps(account).encode()).decode())
    assert creds is not None and creds.project_id == "kosta-test"

    token = service_account_jwt(creds, 1_000)
    head, claims, sig = token.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
    body = json.loads(base64.urlsafe_b64decode(pad(claims)))
    assert body["iss"] == "push@kosta-test.iam"
    assert body["scope"] == "https://www.googleapis.com/auth/firebase.messaging"
    assert body["exp"] - body["iat"] == 3600
    key.public_key().verify(
        base64.urlsafe_b64decode(pad(sig)),
        f"{head}.{claims}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    assert _parse_account("not json") is None


def test_message_shows_from_a_closed_app_and_dead_tokens_are_recognised():
    ensure_service_in_path("kosta_daily")
    from infrastructure.fcm_push import fcm_message, is_dead_token

    msg = fcm_message("tok", room_id=7, title="Анна", body="Привет")["message"]
    assert msg["notification"] == {"title": "Анна", "body": "Привет"}
    assert msg["data"] == {"type": "chat_message", "roomId": "7"}
    assert msg["android"]["notification"]["channel_id"] == "kosta_chat"
    assert msg["apns"]["payload"]["aps"]["thread-id"] == "room_7"

    unregistered = json.dumps(
        {"error": {"status": "NOT_FOUND", "details": [{"errorCode": "UNREGISTERED"}]}}
    )
    assert is_dead_token(404, unregistered)
    assert is_dead_token(
        400,
        json.dumps({"error": {"message": "The registration token is not a valid FCM registration token"}}),
    )
    assert not is_dead_token(400, json.dumps({"error": {"message": "Invalid JSON payload"}}))
    assert not is_dead_token(500, "")


def test_devices_register_and_receive_pushes_except_author_and_muted(monkeypatch):
    ensure_service_in_path("kosta_daily")
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import infrastructure.web_push as web_push
    from infrastructure.database import Base, get_session
    from infrastructure.fcm_push import FcmCredentials
    from infrastructure.models import ChatDeviceTokenModel, ChatRoomMemberModel, ChatRoomModel
    from infrastructure.repositories import ChatRepository
    from presentation.dependencies import get_current_user_id
    from presentation.routes.push_routes import router

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    loop = asyncio.new_event_loop()
    now = datetime.now(timezone.utc)

    async def setup():
        async with engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[ChatRoomModel.__table__, ChatRoomMemberModel.__table__, ChatDeviceTokenModel.__table__],
            )
        async with factory() as s:
            s.add(ChatRoomModel(id=7, title="Team", room_type="group", created_at=now))
            for uid in (1, 2, 3, 4):
                s.add(
                    ChatRoomMemberModel(
                        room_id=7,
                        user_id=uid,
                        role="member",
                        joined_at=now,
                        muted_until=now + timedelta(hours=1) if uid == 4 else None,
                    )
                )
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

    def call(uid, method, body):
        current["id"] = uid

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                return await client.request(method, "/api/push/device", json=body)

        return loop.run_until_complete(run())

    tok = lambda n: f"fcm-token-{n:08d}"  # noqa: E731
    assert call(1, "PUT", {"token": tok(1), "platform": "android"}).status_code == 204
    assert call(2, "PUT", {"token": tok(2), "platform": "ios"}).status_code == 204
    assert call(3, "PUT", {"token": tok(3), "platform": "android"}).status_code == 204
    assert call(4, "PUT", {"token": tok(4), "platform": "android"}).status_code == 204
    assert call(3, "PUT", {"token": tok(5), "platform": "android"}).status_code == 204
    assert call(1, "PUT", {"token": tok(6), "platform": "web"}).status_code == 422
    # Same phone, another user signed in: the token follows the new user.
    assert call(3, "PUT", {"token": tok(1), "platform": "android"}).status_code == 204
    # Someone else's token can't be removed.
    assert call(2, "DELETE", {"token": tok(5)}).status_code == 204

    sent = []

    async def fake_send(creds, tokens, *, room_id, title, body):
        sent.append((sorted(tokens), room_id, title, body))
        return [tok(5)]

    async def no_profile(_uid):
        return "Анна Петрова", None

    monkeypatch.setattr(web_push, "_vapid_ready", lambda: None)
    monkeypatch.setattr(web_push, "fcm_credentials", lambda: FcmCredentials("p", "e", "k"))
    monkeypatch.setattr(web_push, "send_fcm", fake_send)
    monkeypatch.setattr(web_push, "_sender_profile", no_profile)

    async def deliver():
        async with factory() as s:
            await web_push.deliver_chat_browser_push(
                s, room_id=7, author_user_id=2, body="Привет", message_kind="text"
            )
        async with factory() as s:
            return sorted(row.token for row in await ChatRepository(s).device_tokens_for_users([1, 2, 3, 4]))

    remaining = loop.run_until_complete(deliver())
    # Author (2) and muted (4) are skipped; user 1's old token moved to user 3.
    assert sent == [([tok(1), tok(3), tok(5)], 7, "Team", "Анна Петрова: Привет")]
    assert remaining == [tok(1), tok(2), tok(3), tok(4)]

    assert call(2, "DELETE", {"token": tok(2)}).status_code == 204

    async def owners():
        async with factory() as s:
            return sorted(row.user_id for row in await ChatRepository(s).device_tokens_for_users([1, 2, 3, 4]))

    assert loop.run_until_complete(owners()) == [3, 3, 4]
    loop.close()
