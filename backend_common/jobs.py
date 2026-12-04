"""Durable background jobs on Redis for slow side effects (mail, push, notifications to other services).

    @job("legal_hub.notify_assignee")
    async def notify_assignee_job(**kwargs): ...

    await defer("legal_hub.notify_assignee", assignee_user_id=5, ...)   # returns at once

The request answers immediately; the service's own worker (``start_worker`` in the app lifespan) runs the job.
Jobs are routed by the prefix of their name (``legal_hub.*`` → queue ``jobs:legal_hub``), so a service only ever
pops jobs it has handlers for. Arguments must be JSON.

Delivery is at-least-once: a failed job is retried with back-off; a job held by a process that died is put back
after ``_ORPHAN_SECONDS``; after ``MAX_ATTEMPTS`` it is parked in ``jobs:<queue>:dead`` (last 1000 kept for
inspection). When Redis is not configured or does not answer, or no worker runs in this process (tests, scripts),
``defer`` simply awaits the job — exactly the old behaviour.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from backend_common.redis_conn import get_redis, mark_down

_log = logging.getLogger(__name__)

Handler = Callable[..., Awaitable[Any]]

MAX_ATTEMPTS = 6
JOB_TIMEOUT = 180.0
_ORPHAN_SECONDS = 30
_DEAD_KEEP = 1000

_handlers: dict[str, Handler] = {}
_instance = uuid.uuid4().hex[:12]
_tasks: list[asyncio.Task] = []
_running = False
_stats = {"done": 0, "retried": 0, "dead": 0, "inline": 0}



def job(name: str) -> Callable[[Handler], Handler]:
    if "." not in name:
        raise ValueError("job name must be '<queue>.<name>'")

    def register(func: Handler) -> Handler:
        _handlers[name] = func
        return func
    return register


def _queue_of(name: str) -> str:
    return name.split(".", 1)[0]


def _key(queue: str, kind: str, owner: str | None = None) -> str:
    base = f"jobs:{queue}:{kind}"
    return f"{base}:{owner}" if owner else base


def _queues() -> list[str]:
    return sorted({_queue_of(name) for name in _handlers})


def _backoff(attempt: int) -> float:
    return min(600.0, 5.0 * (3 ** (attempt - 1)))


def worker_running() -> bool:
    return _running


async def defer(name: str, /, **kwargs: Any) -> None:
    handler = _handlers.get(name)
    if handler is None:
        raise KeyError(f"unknown job {name!r}")
    redis = get_redis() if _running else None
    if redis is not None:
        payload = json.dumps({"id": uuid.uuid4().hex, "name": name, "kwargs": kwargs, "attempt": 0, "queued": time.time()},
                             ensure_ascii=False, default=str)
        try:
            await redis.lpush(_key(_queue_of(name), "ready"), payload)
            return
        except Exception as exc:  # noqa: BLE001 — fall through and run it now
            mark_down(exc)
    _stats["inline"] += 1
    await handler(**kwargs)


async def _park(redis: Any, queue: str, raw: bytes | str) -> None:
    await redis.lpush(_key(queue, "dead"), raw)
    await redis.ltrim(_key(queue, "dead"), 0, _DEAD_KEEP - 1)


async def _run_one(redis: Any, queue: str, raw: bytes) -> None:
    try:
        item = json.loads(raw)
        handler = _handlers[item["name"]]
    except (ValueError, KeyError) as exc:
        _log.error("job parked (unreadable or unknown): %r", exc)
        await _park(redis, queue, raw)
        return
    try:
        await asyncio.wait_for(handler(**item.get("kwargs", {})), timeout=JOB_TIMEOUT)
        _stats["done"] += 1
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        item["attempt"] = int(item.get("attempt", 0)) + 1
        item["error"] = repr(exc)[:500]
        encoded = json.dumps(item, ensure_ascii=False, default=str)
        if item["attempt"] < MAX_ATTEMPTS:
            _stats["retried"] += 1
            _log.warning("job %s failed (attempt %s), retrying: %r", item["name"], item["attempt"], exc)
            await redis.zadd(_key(queue, "delayed"), {encoded: time.time() + _backoff(item["attempt"])})
        else:
            _stats["dead"] += 1
            _log.error("job %s failed %s times, parked: %r", item["name"], item["attempt"], exc)
            await _park(redis, queue, encoded)


async def _consumer(queue: str) -> None:
    processing = _key(queue, "processing", _instance)
    while True:
        redis = get_redis(blocking=True)
        if redis is None:
            await asyncio.sleep(2)
            continue
        try:
            raw = await redis.blmove(_key(queue, "ready"), processing, 5, "RIGHT", "LEFT")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            mark_down(exc)
            await asyncio.sleep(2)
            continue
        if raw is None:
            await asyncio.sleep(0.05)  # never spin if the server answers an empty wait at once
            continue
        try:
            await _run_one(get_redis() or redis, queue, raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — the item stays in processing and is recovered later
            mark_down(exc)
            continue
        try:
            await redis.lrem(processing, 1, raw)
        except Exception as exc:  # noqa: BLE001
            mark_down(exc)


async def _move_due(redis: Any, queue: str) -> None:
    """Retries whose time has come go back to the ready list. ZREM answers 1 to exactly one process, so with several
    workers a job is still moved once."""
    for item in await redis.zrangebyscore(_key(queue, "delayed"), "-inf", time.time(), start=0, num=200):
        if await redis.zrem(_key(queue, "delayed"), item):
            await redis.lpush(_key(queue, "ready"), item)


async def _housekeeping(queue: str) -> None:
    while True:
        redis = get_redis()
        if redis is not None:
            try:
                await redis.set(_key(queue, "hb", _instance), "1", ex=_ORPHAN_SECONDS)
                await redis.sadd(_key(queue, "instances"), _instance)
                await _move_due(redis, queue)
                for other in await redis.smembers(_key(queue, "instances")):
                    owner = other.decode() if isinstance(other, bytes) else str(other)
                    if owner == _instance or await redis.exists(_key(queue, "hb", owner)):
                        continue
                    while await redis.rpoplpush(_key(queue, "processing", owner), _key(queue, "ready")):
                        pass
                    await redis.srem(_key(queue, "instances"), owner)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                mark_down(exc)
        await asyncio.sleep(1.0)


def start_worker(concurrency: int | None = None) -> None:
    """Start consuming this service's queues (call from the app lifespan). No-op without REDIS_URL."""
    global _running
    if _running or not (os.environ.get("REDIS_URL") or "").strip() or os.environ.get("JOBS_DISABLED", "").strip() in {"1", "true"}:
        return
    queues = _queues()
    if not queues:
        return
    count = concurrency or int(os.environ.get("JOBS_CONCURRENCY", "4") or 4)
    for queue in queues:
        _tasks.extend(asyncio.create_task(_consumer(queue), name=f"jobs-{queue}-{i}") for i in range(max(1, count)))
        _tasks.append(asyncio.create_task(_housekeeping(queue), name=f"jobs-{queue}-housekeeping"))
    _running = True
    _log.info("job worker started: queues=%s instance=%s consumers=%s", queues, _instance, count)


async def stop_worker() -> None:
    global _running
    _running = False
    for task in _tasks:
        task.cancel()
    for task in _tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    _tasks.clear()


async def queue_status() -> dict[str, Any]:
    redis = get_redis()
    out: dict[str, Any] = {"queues": _queues(), "worker": _running, **_stats}
    if redis is None:
        return {**out, "redis": False}
    try:
        out["redis"] = True
        for queue in _queues():
            out[queue] = {
                "ready": await redis.llen(_key(queue, "ready")),
                "delayed": await redis.zcard(_key(queue, "delayed")),
                "deadParked": await redis.llen(_key(queue, "dead")),
            }
    except Exception as exc:  # noqa: BLE001
        mark_down(exc)
        out["redis"] = False
    return out
