"""A counter in Redis that tells every process of a service when a local cache must be dropped.

Local caches stay in memory (fast, no serialisation); only "this cache is stale" is shared. ``bump()`` drops the
local copy at once and increments the Redis counter; other processes notice within ``_CHECK_SECONDS``. Without Redis
it is a plain local counter, i.e. the old single-process behaviour.
"""

from __future__ import annotations

import time

from backend_common.redis_conn import get_sync_redis, mark_down

_CHECK_SECONDS = 1.0


class SharedGeneration:
    def __init__(self, name: str) -> None:
        self._key = f"cachegen:{name}"
        self._remote = 0
        self._local = 0
        self._checked = 0.0

    def current(self) -> tuple[int, int]:
        now = time.monotonic()
        if now - self._checked >= _CHECK_SECONDS:
            self._checked = now
            client = get_sync_redis()
            if client is not None:
                try:
                    self._remote = int(client.get(self._key) or 0)
                except Exception as exc:  # noqa: BLE001 — local invalidation still works
                    mark_down(exc)
        return self._remote, self._local

    def bump(self) -> None:
        self._local += 1
        client = get_sync_redis()
        if client is not None:
            try:
                self._remote = int(client.incr(self._key))
                self._checked = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                mark_down(exc)
