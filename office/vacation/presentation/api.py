import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend_common.sql_injection_guard import SqlInjectionGuardMiddleware
from backend_common.cors_origins import resolve_cors_origins
from office.vacation.infrastructure.config import get_settings
from office.vacation.infrastructure.database import Base, engine
from office.vacation.infrastructure.email_send import email_action_missing, email_action_ready
from office.vacation.infrastructure import models
from office.vacation.infrastructure.schema_patches import REGISTERED_VACATION_SCHEMA_PATCHES
from office.vacation.infrastructure.schema_readiness import mark_schema_ready
from backend_common.schema_patch_runner import apply_registered_schema_patches
from office.vacation.presentation.middleware.schema_readiness import SchemaReadinessMiddleware
from office.vacation.presentation.routes.health import router as health_router
from office.vacation.presentation.routes.schedule import router as schedule_router
from office.vacation.presentation.routes.leave_requests import router as leave_requests_router
from office.vacation.presentation.routes.manual_entries import router as manual_entries_router

from backend_common.http_pool import install as _install_http_pool

_install_http_pool()
from backend_common.internal_auth import install_outbound as _install_internal_auth

_install_internal_auth()

_log = logging.getLogger("vacation.startup")
_STARTUP_RETRIES = 30
_STARTUP_DELAY_SEC = 2.0


def _is_database_missing_error(exc: BaseException) -> bool:
    if type(exc).__name__ == "InvalidCatalogNameError":
        return True
    s = str(exc).lower()
    return "does not exist" in s and "database" in s


async def _ensure_schema_with_retries() -> None:

    last_exc: Exception | None = None
    for attempt in range(1, _STARTUP_RETRIES + 1):
        try:
            if engine is None:
                return
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await apply_registered_schema_patches(
                    conn,
                    REGISTERED_VACATION_SCHEMA_PATCHES,
                    table_name="vacation_schema_patch_log",
                    log_prefix="vacation",
                )
            mark_schema_ready()
            _log.info("Схема БД vacation готова")
            return
        except Exception as e:
            last_exc = e
            if attempt == 1 and _is_database_missing_error(e):
                _log.error(
                    "База с именем из VACATION_DB_NAME в Postgres не найдена. Создайте её "
                    '(CREATE DATABASE "имя"; под суперпользователем) или задайте VACATION_DB_NAME '
                    "и у контейнера vacation_db тот же POSTGRES_DB, что и у реально существующей БД. "
                    "Частая ошибка: в томе уже создана kosta_vacation, а в .env указано kosta-vacation.",
                )
            _log.warning(
                "БД недоступна для vacation (попытка %s/%s): %s",
                attempt,
                _STARTUP_RETRIES,
                e,
            )
            await asyncio.sleep(_STARTUP_DELAY_SEC)
    assert last_exc is not None
    _log.error("Не удалось подключиться к БД vacation после %s попыток", _STARTUP_RETRIES)
    raise last_exc


def _schema_task_done(task: asyncio.Task[None]) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        _log.error("Инициализация схемы vacation не удалась", exc_info=e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not email_action_ready(settings):
        _log.warning(
            "Кнопки согласования в письмах отключены — задайте в env vacation: %s",
            ", ".join(email_action_missing(settings)),
        )
    if engine is None:
        yield
        return

    task = asyncio.create_task(_ensure_schema_with_retries())
    task.add_done_callback(_schema_task_done)
    try:
        yield
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Kosta Vacation / absence schedule",
    version="0.1.0",
    description="График отсутствий (импорт из Excel).",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=resolve_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SqlInjectionGuardMiddleware)

app.add_middleware(SchemaReadinessMiddleware)
app.include_router(health_router)
app.include_router(schedule_router)
app.include_router(leave_requests_router)
app.include_router(manual_entries_router)

from backend_common.request_timing import RequestTimingMiddleware  # noqa: E402

app.add_middleware(RequestTimingMiddleware, service_name="vacation")

from backend_common.internal_auth import InternalKeyMiddleware  # noqa: E402

# Only our own services may call this one (the gateway checks users); health probes stay open.
app.add_middleware(InternalKeyMiddleware, service_name="vacation")
