"""Run the office modules in one process: one uvicorn server per module, each on its old port.

    python -m office.main

If any module fails to start or stops, all of them stop and the process exits non-zero, so Docker
restarts the container instead of leaving part of office down.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys

import uvicorn

from backend_common.db_password_warn import warn_if_database_url_uses_default_password
from backend_common.logging import configure_logging
from backend_common.redis_url_warn import warn_if_redis_url_unauthenticated
from backend_common.ws_secret_warn import warn_if_ws_internal_secret_empty
from office import guard
from office.modules import LoadedModule, OfficeConfigError, check_no_global_per_module_vars, enabled_modules, load

log = logging.getLogger("office")

_GUARD_ATTEMPTS = 10
_GUARD_RETRY_SECONDS = 3.0


class _Server(uvicorn.Server):
    """uvicorn.Server that leaves signals to office, which stops every server together."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _warn(modules: list[LoadedModule]) -> None:
    warn_if_ws_internal_secret_empty(os.environ.get("WS_INTERNAL_SECRET"), service="office")
    warn_if_redis_url_unauthenticated(os.environ.get("REDIS_URL", ""), service="office")
    for module in modules:
        warn_if_database_url_uses_default_password(
            module.engine.url.render_as_string(hide_password=False), service=module.name
        )
        if module.name == "todos":
            from office.todos.infrastructure.config import get_settings
            from office.todos.infrastructure.token_crypto import warn_if_outlook_fernet_key_empty

            warn_if_outlook_fernet_key_empty(get_settings().outlook_token_fernet_key, service="todos")


async def _guard(module: LoadedModule) -> None:
    for attempt in range(1, _GUARD_ATTEMPTS + 1):
        try:
            found = await guard.check(module)
        except guard.DataGuardError:
            raise
        except Exception as exc:  # noqa: BLE001 — the database may still be starting
            if attempt == _GUARD_ATTEMPTS:
                raise
            log.warning("%s: database not reachable yet (%s), retrying", module.name, exc.__class__.__name__)
            await asyncio.sleep(_GUARD_RETRY_SECONDS)
            continue
        log.info("%s: %s, %d of its tables found", module.name, guard.safe_url(module.engine.url), len(found))
        return


async def _serve(modules: list[LoadedModule]) -> int:
    for module in modules:
        await _guard(module)

    level = (os.environ.get("UVICORN_LOG_LEVEL") or "info").lower()
    servers = {
        module.name: _Server(
            uvicorn.Config(
                module.app, host="0.0.0.0", port=module.port, access_log=False, log_level=level, lifespan="on"
            )
        )
        for module in modules
    }
    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True
        for server in servers.values():
            server.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop)
        except (NotImplementedError, RuntimeError):  # Windows
            signal.signal(sig, stop)

    tasks = {asyncio.create_task(server.serve(), name=name): name for name, server in servers.items()}
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    failed = not stopping
    for task in done if failed else ():
        log.error("%s stopped%s", tasks[task], "" if task.exception() is None else f": {task.exception()!r}")
    stop()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for task, result in zip(tasks, results):
        if isinstance(result, BaseException) or not servers[tasks[task]].started:
            failed = True
    return 1 if failed else 0


def main() -> int:
    configure_logging("office")
    try:
        check_no_global_per_module_vars()
        modules = [load(name) for name in enabled_modules()]
    except OfficeConfigError as exc:
        log.error("%s", exc)
        return 2
    _warn(modules)
    try:
        return asyncio.run(_serve(modules))
    except guard.DataGuardError as exc:
        log.error("NOT STARTING: %s", exc)
        return 3


if __name__ == "__main__":
    sys.exit(main())
