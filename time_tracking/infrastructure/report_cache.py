"""
Simple in-process TTL cache for expensive report computations.

Two separate caches:
- `DIM_CACHE`    — dimension maps (users/projects/clients/tasks). TTL 120 s.
  Invalidated explicitly when objects are created/updated/deleted.
- `REPORT_CACHE` — full report responses keyed by query parameters. TTL 180 s.
  Evicted automatically on TTL expiry; also invalidated when
  time entries change (created / deleted / voided) or rate changes occur.

Thread-safety: asyncio single-event-loop model — no locking needed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from backend_common.shared_generation import SharedGeneration

_log = logging.getLogger(__name__)

                                                                               
                    
                                                                               

class _TTLStore:
    """Key → (value, expiry_ts) mapping with automatic eviction on get."""

    def __init__(self, name: str, ttl: float) -> None:
        self._name = name
        self._ttl = ttl
        self._data: dict[str, tuple[Any, float]] = {}
        self._gen = SharedGeneration(f"time_tracking:{name}")
        self._seen = self._gen.current()

    def _sync(self) -> None:
        gen = self._gen.current()
        if gen != self._seen:
            self._data.clear()
            self._seen = gen

    def get(self, key: str) -> Any:
        self._sync()
        entry = self._data.get(key)
        if entry is None:
            return None
        value, exp = entry
        if time.monotonic() > exp:
            del self._data[key]
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        self._sync()
        self._data[key] = (value, time.monotonic() + self._ttl)

    def delete(self, key: str) -> None:
        self._data.pop(key, None)
        self._gen.bump()
        self._seen = self._gen.current()

    def clear(self) -> None:
        n = len(self._data)
        self._data.clear()
        self._gen.bump()
        self._seen = self._gen.current()
        if n:
            _log.debug("report_cache: cleared %s entries from %s", n, self._name)

    def evict_expired(self) -> int:
        now = time.monotonic()
        expired = [k for k, (_, exp) in self._data.items() if now > exp]
        for k in expired:
            del self._data[k]
        return len(expired)

    def __len__(self) -> int:
        return len(self._data)


                                                                               
                          
                                                                               

DIM_CACHE   = _TTLStore("dim",    ttl=120.0)
REPORT_CACHE = _TTLStore("report", ttl=180.0)                        


                                                                               
                          
                                                                               

def get_dim(key: str) -> Any:
    return DIM_CACHE.get(key)


def set_dim(key: str, value: Any) -> None:
    DIM_CACHE.set(key, value)


def invalidate_dim(key: str) -> None:
    """Call when a project/client/task/user is created or updated."""
    DIM_CACHE.delete(key)


def invalidate_all_dims() -> None:
    DIM_CACHE.clear()


                                                                               
                       
                                                                               

def _report_key(params: dict[str, Any]) -> str:
    """Stable hash over report parameters."""
    canonical = json.dumps(params, sort_keys=True, default=str)
    return hashlib.sha1(canonical.encode()).hexdigest()              


def get_report(params: dict[str, Any]) -> Any:
    return REPORT_CACHE.get(_report_key(params))


def set_report(params: dict[str, Any], value: Any) -> None:
    REPORT_CACHE.set(_report_key(params), value)


def invalidate_all_reports() -> None:
    """Call when time entries or hourly rates change (reports recompute amounts from rates)."""
    REPORT_CACHE.clear()


def evict_expired_reports() -> int:
    return REPORT_CACHE.evict_expired()
