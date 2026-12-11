import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone

import httpx

from support.service_path import ensure_service_in_path


def _p8():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return key, pem


def _pad(s):
    return s + "=" * (-len(s) % 4)


def test_provider_token_is_es256_with_raw_signature():
    ensure_service_in_path("kosta_daily")
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    from infrastructure.apns_push import ApnsCredentials, _read_key, provider_jwt

    key, pem = _p8()
    assert _read_key(base64.b64encode(pem.encode()).decode()) == pem
    creds = ApnsCredentials("KEY123", "TEAM456", "com.kostalegal.tickets", pem)
    token = provider_jwt(creds, 1_000)
    head, claims, sig = token.split(".")
    assert json.loads(base64.urlsafe_b64decode(_pad(head))) == {"alg": "ES256", "kid": "KEY123"}
    assert json.loads(base64.urlsafe_b64decode(_pad(claims))) == {"iss": "TEAM456", "iat": 1000}
    raw = base64.urlsafe_b64decode(_pad(sig))
    assert len(raw) == 64
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    key.public_key().verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))


def test_send_handles_dead_tokens_wrong_environment_and_expired_jwt():
    ensure_service_in_path("kosta_daily")
    import infrastructure.apns_push as apns

    _key, pem = _p8()
    creds = apns.ApnsCredentials("K", "T", "com.kostalegal.tickets", pem)
    calls = []
    expired_once = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        token = request.url.path.rsplit("/", 1)[-1]
        calls.append((host, token))
        assert request.headers["apns-topic"] == "com.kostalegal.tickets"
        assert request.headers["apns-push-type"] == "alert"
        body = json.loads(request.content)
        assert body["roomId"] == 7 and body["aps"]["alert"] == {"title": "Team", "body": "Анна: Привет"}
        if token == "ok":
            return httpx.Response(200)
        if token == "gone":
            return httpx.Response(410, json={"reason": "Unregistered"})
        if token == "dev-build":
            if host == "api.push.apple.com":
                return httpx.Response(400, json={"reason": "BadDeviceToken"})
            return httpx.Response(200)
        if token == "garbage":
            return httpx.Response(400, json={"reason": "BadDeviceToken"})
        if token == "stale-jwt" and not expired_once["done"]:
            expired_once["done"] = True
            return httpx.Response(403, json={"reason": "ExpiredProviderToken"})
        return httpx.Response(200)

    result = asyncio.run(
        apns.send_apns(
            creds,
            [
                apns.ApnsTarget("ok", "ios"),
                apns.ApnsTarget("gone", "ios-sandbox"),
                apns.ApnsTarget("dev-build", "ios"),
                apns.ApnsTarget("garbage", "ios"),
                apns.ApnsTarget("stale-jwt", "ios"),
            ],
            room_id=7,
            title="Team",
            body="Анна: Привет",
            client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
    )
    assert sorted(result.dead) == ["garbage", "gone"]
    assert result.moved == {"dev-build": "ios-sandbox"}
    assert ("api.sandbox.push.apple.com", "gone") in calls
    assert calls.count(("api.push.apple.com", "stale-jwt")) == 2


def test_devices_register_and_get_pushes_except_author_and_muted(monkeypatch):
    ensure_service_in_path("kosta_daily")
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import infrastructure.web_push as web_push
    from infrastructure.apns_push import ApnsCredentials, ApnsResult
    from infrastructure.database import Base, get_session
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

    tok = lambda n: f"apns-token-{n:08d}"  # noqa: E731
    assert call(1, "PUT", {"token": tok(1), "platform": "ios"}).status_code == 204
    assert call(2, "PUT", {"token": tok(2), "platform": "ios"}).status_code == 204
    assert call(3, "PUT", {"token": tok(3), "platform": "ios-sandbox"}).status_code == 204
    assert call(4, "PUT", {"token": tok(4), "platform": "ios"}).status_code == 204
    assert call(3, "PUT", {"token": tok(5), "platform": "ios"}).status_code == 204
    assert call(1, "PUT", {"token": tok(6), "platform": "android"}).status_code == 422
    # Same phone, another user signed in: the token follows the new user.
    assert call(3, "PUT", {"token": tok(1), "platform": "ios"}).status_code == 204
    # Someone else's token can't be removed.
    assert call(2, "DELETE", {"token": tok(5)}).status_code == 204

    sent = []

    async def fake_send(creds, targets, *, room_id, title, body):
        sent.append((sorted((t.token, t.platform) for t in targets), room_id, title, body))
        return ApnsResult(dead=[tok(5)], moved={tok(1): "ios-sandbox"})

    async def profile(_uid):
        return "Анна Петрова", None

    monkeypatch.setattr(web_push, "_vapid_ready", lambda: None)
    monkeypatch.setattr(web_push, "apns_credentials", lambda: ApnsCredentials("k", "t", "b", "pem"))
    monkeypatch.setattr(web_push, "send_apns", fake_send)
    monkeypatch.setattr(web_push, "_sender_profile", profile)

    async def deliver():
        async with factory() as s:
            await web_push.deliver_chat_browser_push(
                s, room_id=7, author_user_id=2, body="Привет", message_kind="text"
            )
        async with factory() as s:
            return sorted(
                (row.token, row.platform) for row in await ChatRepository(s).device_tokens_for_users([1, 2, 3, 4])
            )

    remaining = loop.run_until_complete(deliver())
    # Author (2) and muted (4) are skipped; user 1's old token moved to user 3.
    assert sent == [
        ([(tok(1), "ios"), (tok(3), "ios-sandbox"), (tok(5), "ios")], 7, "Team", "Анна Петрова: Привет")
    ]
    assert remaining == [
        (tok(1), "ios-sandbox"),
        (tok(2), "ios"),
        (tok(3), "ios-sandbox"),
        (tok(4), "ios"),
    ]
    loop.close()
