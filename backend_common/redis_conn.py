"""Shared Redis access for every service (cache, job queue, cross-service signals).

Redis is an accelerator, never a requirement: when ``REDIS_URL`` is not set or Redis does not answer, callers get
``None`` and fall back to the old path. After a failure Redis is skipped for a few seconds so a dead Redis does not
add a timeout to every request.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import weakref
from typing import Any

_log = logging.getLogger(__name__)

_RETRY_AFTER = 10.0
_down_until = 0.0
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any]" = weakref.WeakKeyDictionary()
_blocking_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any]" = weakref.WeakKeyDictionary()
_sync_client: Any = None


def redis_url() -> str:
    return (os.environ.get("REDIS_URL") or "").strip()


def mark_down(exc: BaseException) -> None:
    global _down_until
    if time.monotonic() >= _down_until:
        _log.warning("redis unavailable, falling back for %ss: %r", int(_RETRY_AFTER), exc)
    _down_until = time.monotonic() + _RETRY_AFTER


def is_down() -> bool:
    return time.monotonic() < _down_until


def get_redis(*, blocking: bool = False) -> Any | None:
    """Async client bound to the running event loop, or None when Redis is off or recently failed.
    ``blocking=True`` gives a separate connection with a long read timeout, for BLMOVE-style waits."""
    url = redis_url()
    if not url or is_down():
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    pool = _blocking_clients if blocking else _clients
    client = pool.get(loop)
    if client is None:
        try:
            import redis.asyncio as aioredis
        except ImportError:
            return None
        client = aioredis.Redis.from_url(
            url, decode_responses=False, socket_connect_timeout=0.5, socket_timeout=15.0 if blocking else 1.0,
            health_check_interval=30,
        )
        pool[loop] = client
    return client


def get_sync_redis() -> Any | None:
    global _sync_client
    url = redis_url()
    if not url or is_down():
        return None
    if _sync_client is None:
        try:
            import redis
        except ImportError:
            return None
        _sync_client = redis.Redis.from_url(url, socket_connect_timeout=0.5, socket_timeout=1.0)
    return _sync_client

