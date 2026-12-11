from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend_common.sql_injection_guard import SqlInjectionGuardMiddleware
from backend_common.cors_origins import resolve_cors_origins
from office.todos.infrastructure.models import (
    OutlookCalendarTokenModel,
    TodoBoardInviteModel,
    TodoBoardLabelModel,
    TodoBoardMemberModel,
    TodoBoardModel,
    TodoCardAttachmentModel,
    TodoCardCommentModel,
    TodoCardChecklistItemModel,
    TodoCardLabelModel,
    TodoCardModel,
    TodoCardParticipantModel,
    TodoColumnModel,
)
from office.todos.presentation.routes import board_routes, boards_multi_routes, calendar_routes, health, outlook_mail_routes
from office.todos.infrastructure.database import Base, async_session_factory, engine
from office.todos.infrastructure.repositories import OutlookCalendarTokenRepository
from office.todos.infrastructure.schema_patches import REGISTERED_TODO_SCHEMA_PATCHES
from backend_common.schema_patch_runner import apply_registered_schema_patches

from backend_common.http_pool import install as _install_http_pool
from backend_common.jobs import start_worker, stop_worker

_install_http_pool()
from backend_common.internal_auth import install_outbound as _install_internal_auth

_install_internal_auth()

_log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await apply_registered_schema_patches(
            conn,
            REGISTERED_TODO_SCHEMA_PATCHES,
            table_name="todos_schema_patch_log",
            log_prefix="todos",
        )
    try:
        async with async_session_factory() as session:
            n = await OutlookCalendarTokenRepository(session).reencrypt_plaintext_tokens()
            if n:
                _log.info("Re-encrypted %s Outlook calendar token row(s) at rest", n)
    except Exception:
        _log.exception("Outlook token re-encrypt on startup failed (non-fatal)")
    start_worker()
    yield
    await stop_worker()


app = FastAPI(
    title="Kosta Todos",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=resolve_cors_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SqlInjectionGuardMiddleware)
app.include_router(health.router)
app.include_router(calendar_routes.router, prefix="/api/v1/todos")
app.include_router(outlook_mail_routes.router, prefix="/api/v1/todos")
app.include_router(board_routes.router, prefix="/api/v1/todos")
app.include_router(boards_multi_routes.boards_router, prefix="/api/v1/todos")
app.include_router(boards_multi_routes.invites_router, prefix="/api/v1/todos")

from backend_common.request_timing import RequestTimingMiddleware  # noqa: E402

app.add_middleware(RequestTimingMiddleware, service_name="todos")
