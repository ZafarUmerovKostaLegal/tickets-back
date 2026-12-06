"""Per-request timing: wall time, SQL query count and SQL time.

Logs a warning for every request slower than ``SLOW_REQUEST_MS`` (default 1000, 0 = off) with the route template,
so slow endpoints show up in ``docker compose logs`` without a profiler. With ``REQUEST_TIMING_HEADER=1`` the same
numbers go to the client as a ``Server-Timing`` header (visible in the browser's Network → Timing tab).
"""

from __future__ import annotations

import logging
import os
import time
from contextvars import ContextVar

_log = logging.getLogger("request_timing")
_stats: ContextVar[list[float] | None] = ContextVar("request_timing_stats", default=None)
_sql_hooked = False


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def _hook_sqlalchemy() -> None:
    global _sql_hooked
    if _sql_hooked:
        return
    try:
        from sqlalchemy import event
        from sqlalchemy.engine import Engine
    except ImportError:
        return

    @event.listens_for(Engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):
        conn.info.setdefault("request_timing_start", []).append(time.perf_counter())

    @event.listens_for(Engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):
        starts = conn.info.get("request_timing_start")
        if not starts:
            return
        spent = time.perf_counter() - starts.pop()
        stats = _stats.get()
        if stats is not None:
            stats[0] += 1
            stats[1] += spent

    _sql_hooked = True


class RequestTimingMiddleware:
    def __init__(self, app, service_name: str = "") -> None:
        self.app = app
        self.service = service_name
        self.slow_ms = _env_int("SLOW_REQUEST_MS", 1000)
        self.header = os.environ.get("REQUEST_TIMING_HEADER", "").lower() in ("1", "true", "yes")
        _hook_sqlalchemy()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        stats = [0, 0.0]
        token = _stats.set(stats)
        started = time.perf_counter()
        status = [0]

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
                if self.header:
                    total = (time.perf_counter() - started) * 1000
                    value = f'app;dur={total:.1f}, db;dur={stats[1] * 1000:.1f};desc="{stats[0]} sql"'
                    message = {**message, "headers": [*message.get("headers", []), (b"server-timing", value.encode())]}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _stats.reset(token)
            total_ms = (time.perf_counter() - started) * 1000
            if self.slow_ms and total_ms >= self.slow_ms:
                route = scope.get("route")
                path = getattr(route, "path", None) or scope.get("path", "")
                _log.warning(
                    "slow request service=%s method=%s path=%s status=%s total_ms=%.0f sql_count=%d sql_ms=%.0f",
                    self.service, scope.get("method"), path, status[0], total_ms, stats[0], stats[1] * 1000,
                )
