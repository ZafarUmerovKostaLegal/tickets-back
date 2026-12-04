import asyncio
import base64
import json
import time

import fakeredis
import httpx
import pytest

from backend_common import http_pool, jobs


@pytest.fixture()
def fake_redis(monkeypatch):
    server = fakeredis.FakeServer()
    clients: dict = {}

    def get(*, blocking=False):
        key = (asyncio.get_running_loop(), blocking)
        if key not in clients:
            clients[key] = fakeredis.FakeAsyncRedis(server=server)
        return clients[key]

    monkeypatch.setattr(http_pool, "get_redis", get)
    monkeypatch.setattr(jobs, "get_redis", get)
    monkeypatch.setenv("AUTH_SERVICE_URL", "http://auth:1236")
    return server


def _token(exp_in: int = 3600) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'HS256'})}.{part({'sub': '7', 'exp': int(time.time()) + exp_in})}.sig"


class _CountingAuth(httpx.AsyncBaseTransport):
    def __init__(self):
        self.calls = 0

    async def handle_async_request(self, request):
        self.calls += 1
        if request.headers.get("authorization") == "Bearer bad":
            return httpx.Response(401, json={"detail": "no"})
        return httpx.Response(200, json={"id": 7, "role": "Partner", "n": self.calls})


def _transport_with(inner) -> http_pool._SharedTransport:
    transport = http_pool._SharedTransport()
    transport._inner = inner
    return transport


def test_users_me_is_cached_until_auth_epoch_changes(fake_redis):
    auth = _CountingAuth()

    async def run():
        transport = _transport_with(auth)
        async with httpx.AsyncClient(transport=transport) as client:
            headers = {"Authorization": f"Bearer {_token()}"}
            first = (await client.get("http://auth:1236/users/me", headers=headers)).json()
            second = (await client.get("http://auth:1236/users/me", headers=headers)).json()
            assert first == second and auth.calls == 1
            other = await client.get("http://auth:1236/users/me", headers={"Authorization": f"Bearer {_token(100)}x"})
            assert other.json()["n"] == 2
            await fakeredis.FakeAsyncRedis(server=fake_redis).incr(http_pool.EPOCH_KEY)
            third = (await client.get("http://auth:1236/users/me", headers=headers)).json()
            assert third["n"] == 3
            for _ in range(2):
                assert (await client.get("http://auth:1236/users/me", headers={"Authorization": "Bearer bad"})).status_code == 401
            assert auth.calls == 5
            await client.get("http://auth:1236/users/me?x=1", headers=headers)
            await client.get("http://tickets:1235/users/me", headers=headers)
            assert auth.calls == 7

    asyncio.run(run())


def test_expired_or_cache_disabled_tokens_are_not_stored(fake_redis, monkeypatch):
    auth = _CountingAuth()

    async def run():
        async with httpx.AsyncClient(transport=_transport_with(auth)) as client:
            expired = {"Authorization": f"Bearer {_token(-5)}"}
            await client.get("http://auth:1236/users/me", headers=expired)
            await client.get("http://auth:1236/users/me", headers=expired)
            assert auth.calls == 2
            monkeypatch.setenv("AUTH_ME_CACHE_SECONDS", "0")
            fresh = {"Authorization": f"Bearer {_token()}"}
            await client.get("http://auth:1236/users/me", headers=fresh)
            await client.get("http://auth:1236/users/me", headers=fresh)
            assert auth.calls == 4

    asyncio.run(run())


def test_pooled_client_shares_one_transport_and_respects_custom_ones():
    async def run():
        first = http_pool.PooledAsyncClient(timeout=5)
        second = http_pool.PooledAsyncClient()
        assert first._transport is second._transport is http_pool.shared_transport()
        await first.aclose()
        assert second._transport is http_pool.shared_transport()
        own = httpx.MockTransport(lambda r: httpx.Response(204))
        assert http_pool.PooledAsyncClient(transport=own)._transport is own
        assert http_pool.PooledAsyncClient(verify=False)._transport is not http_pool.shared_transport()

    asyncio.run(run())
    assert http_pool.PooledAsyncClient()._transport is not None


def test_auth_signal_bumps_epoch_on_access_changes_but_not_on_last_seen(monkeypatch):
    from support.service_path import ensure_service_in_path

    ensure_service_in_path("auth")
    from sqlalchemy import update
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from infrastructure import auth_cache_signal
    from infrastructure.database import Base
    from infrastructure.models import UserAuthSessionModel, UserModel

    server = fakeredis.FakeServer()
    sync = fakeredis.FakeRedis(server=server)
    monkeypatch.setattr(auth_cache_signal, "get_sync_redis", lambda: sync)
    auth_cache_signal.install()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)

    def epoch() -> int:
        return int(sync.get(http_pool.EPOCH_KEY) or 0)

    async def run():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[UserModel.__table__, UserAuthSessionModel.__table__])
        async with factory() as session:
            columns = {c.name for c in UserModel.__table__.columns}
            user = UserModel(**{k: v for k, v in {"azure_oid": "oid-1", "email": "a@b.c", "display_name": "A", "role": "x"}.items() if k in columns})
            session.add(user)
            await session.commit()
            assert epoch() == 1
            await session.execute(update(UserAuthSessionModel).where(UserAuthSessionModel.jti == "j").values(last_seen_at=None))
            await session.commit()
            assert epoch() == 1
            user.is_blocked = True
            await session.commit()
            assert epoch() == 2
            await session.execute(update(UserModel).where(UserModel.id == user.id).values(is_archived=True))
            await session.commit()
            assert epoch() == 3
            await session.execute(update(UserModel).values(is_archived=False))
            await session.rollback()
            await session.commit()
            assert epoch() == 3
        await engine.dispose()

    asyncio.run(run())


def test_jobs_run_inline_without_a_worker():
    seen = []

    @jobs.job("testq.inline")
    async def handler(**kwargs):
        seen.append(kwargs)

    asyncio.run(jobs.defer("testq.inline", a=1))
    assert seen == [{"a": 1}]
    with pytest.raises(KeyError):
        asyncio.run(jobs.defer("testq.missing"))


def test_jobs_are_queued_retried_and_parked(fake_redis, monkeypatch):
    seen, attempts = [], {"n": 0}
    monkeypatch.setattr(jobs, "_backoff", lambda attempt: 0.0)
    monkeypatch.setattr(jobs, "MAX_ATTEMPTS", 3)

    @jobs.job("testq.ok")
    async def ok(**kwargs):
        seen.append(kwargs["x"])

    @jobs.job("testq.flaky")
    async def flaky(**kwargs):
        attempts["n"] += 1
        if attempts["n"] < 2:
            raise RuntimeError("smtp down")
        seen.append("flaky-done")

    @jobs.job("testq.broken")
    async def broken(**kwargs):
        raise RuntimeError("always")

    async def run():
        monkeypatch.setenv("REDIS_URL", "redis://fake")
        jobs.start_worker(concurrency=2)
        try:
            redis = jobs.get_redis()
            await jobs.defer("testq.ok", x=1)
            assert seen == [] and await redis.llen("jobs:testq:ready") in (0, 1)
            await jobs.defer("testq.flaky")
            await jobs.defer("testq.broken")
            for _ in range(100):
                await asyncio.sleep(0.05)
                if "flaky-done" in seen and await redis.llen("jobs:testq:dead") == 1:
                    break
            assert seen == [1, "flaky-done"]
            parked = json.loads(await redis.lindex("jobs:testq:dead", 0))
            assert parked["name"] == "testq.broken" and parked["attempt"] == 3
            status = await jobs.queue_status()
            assert status["testq"]["deadParked"] == 1 and status["redis"] is True
        finally:
            await jobs.stop_worker()

    asyncio.run(run())


def test_orphaned_jobs_of_a_dead_process_are_requeued(fake_redis, monkeypatch):
    seen = []

    @jobs.job("testq2.work")
    async def work(**kwargs):
        seen.append(kwargs["n"])

    async def run():
        redis = fakeredis.FakeAsyncRedis(server=fake_redis)
        await redis.sadd("jobs:testq2:instances", "deadproc")
        await redis.lpush("jobs:testq2:processing:deadproc", json.dumps({"name": "testq2.work", "kwargs": {"n": 9}}))
        monkeypatch.setenv("REDIS_URL", "redis://fake")
        jobs.start_worker(concurrency=1)
        try:
            for _ in range(60):
                await asyncio.sleep(0.05)
                if seen:
                    break
        finally:
            await jobs.stop_worker()
        assert seen == [9]

    asyncio.run(run())


def test_shared_generation_drops_local_caches_in_other_processes(monkeypatch):
    from backend_common import shared_generation

    server = fakeredis.FakeServer()
    monkeypatch.setattr(shared_generation, "get_sync_redis", lambda: fakeredis.FakeRedis(server=server))
    monkeypatch.setattr(shared_generation, "_CHECK_SECONDS", 0.0)
    first, second = shared_generation.SharedGeneration("t"), shared_generation.SharedGeneration("t")
    seen = second.current()
    first.bump()
    assert second.current() != seen
    monkeypatch.setattr(shared_generation, "get_sync_redis", lambda: None)
    alone = shared_generation.SharedGeneration("solo")
    before = alone.current()
    alone.bump()
    assert alone.current() != before
