"""Which modules office runs, on which port, and with which settings.

Each module keeps the port it had as its own container, so its paths and behaviour do not change;
only the host name becomes ``office``.

Settings of module M come from environment variables prefixed ``M__`` (for example ``HR__DATABASE_URL``).
They are exposed unprefixed only while M is imported and its settings are read, so modules never see each
other's DATABASE_URL or MEDIA_PATH. Variables without a prefix (REDIS_URL, WS_INTERNAL_SECRET, ...) are
shared by all modules.
"""

from __future__ import annotations

import importlib
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

PORTS: dict[str, int] = {
    "tickets": 1235,
    "notifications": 1237,
    "inventory": 1238,
    "attendance": 1239,
    "todos": 1240,
    "vacation": 1244,
    "call_schedule": 1245,
    "contacts": 1248,
    "hr": 1250,
}

# Per-module names that must never be shared: a global one would point every module at the same place.
PER_MODULE_ONLY = ("DATABASE_URL", "MEDIA_PATH", "MAX_UPLOAD_MB")

_RELATIVE_SQLITE = re.compile(r"^sqlite(\+aiosqlite)?:///\./data/")


class OfficeConfigError(RuntimeError):
    pass


@dataclass
class LoadedModule:
    name: str
    port: int
    app: object
    database: object  # the module's infrastructure.database

    @property
    def engine(self):
        return self.database.engine

    @property
    def metadata(self):
        return self.database.Base.metadata


def prefix(module: str) -> str:
    return f"{module.upper()}__"


def enabled_modules() -> list[str]:
    raw = (os.environ.get("OFFICE_MODULES") or "").strip()
    if not raw or raw == "all":
        return list(PORTS)
    names = [part.strip() for part in raw.split(",") if part.strip()]
    unknown = [n for n in names if n not in PORTS]
    if unknown:
        raise OfficeConfigError(f"OFFICE_MODULES: unknown modules {unknown}; known: {list(PORTS)}")
    return names


def check_no_global_per_module_vars() -> None:
    found = [name for name in PER_MODULE_ONLY if os.environ.get(name)]
    if found:
        raise OfficeConfigError(
            f"{found} are set without a module prefix; set them per module instead (for example HR__DATABASE_URL)"
        )


def module_env(module: str) -> dict[str, str]:
    """The unprefixed variables module ``module`` gets from its ``MODULE__`` variables."""
    p = prefix(module)
    env = {key[len(p):]: value for key, value in os.environ.items() if key.startswith(p) and len(key) > len(p)}
    data_dir = (env.pop("DATA_DIR", "") or "").rstrip("/")
    url = env.get("DATABASE_URL", "")
    if data_dir and _RELATIVE_SQLITE.match(url):
        # The old container kept its SQLite file in ./data (= /app/data); office mounts that volume at DATA_DIR.
        env["DATABASE_URL"] = _RELATIVE_SQLITE.sub(f"sqlite+aiosqlite:///{data_dir}/", url)
    return env


@contextmanager
def module_environment(module: str) -> Iterator[None]:
    overlay = module_env(module)
    saved = {key: os.environ.get(key) for key in overlay}
    os.environ.update(overlay)
    try:
        yield
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def load(module: str) -> LoadedModule:
    """Import a module's app with its own settings; settings are cached, so they stay after the overlay ends."""
    if module not in PORTS:
        raise OfficeConfigError(f"unknown module {module!r}")
    with module_environment(module):
        config = importlib.import_module(f"office.{module}.infrastructure.config")
        config.get_settings()
        database = importlib.import_module(f"office.{module}.infrastructure.database")
        api = importlib.import_module(f"office.{module}.presentation.api")
    return LoadedModule(name=module, port=PORTS[module], app=api.app, database=database)
