from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from backend_common.sql_injection_guard import SqlInjectionGuardMiddleware
from backend_common.cors_origins import resolve_cors_origins
from office.tickets.infrastructure.database import engine, Base
from office.tickets.infrastructure.models import TicketModel, CommentModel
from office.tickets.presentation.routes import health, tickets_routes, ws_tickets

from backend_common.http_pool import install as _install_http_pool

_install_http_pool()
from backend_common.internal_auth import install_outbound as _install_internal_auth

_install_internal_auth()


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with engine.begin() as conn:
        await conn.execute(text(
            "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS is_archived BOOLEAN NOT NULL DEFAULT false"
        ))
        await conn.execute(text(
            "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS partner_user_id INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS rejection_comment TEXT"
        ))
    yield


app = FastAPI(
    title="Tickets",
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
app.include_router(tickets_routes.router)
app.include_router(ws_tickets.router)

from backend_common.request_timing import RequestTimingMiddleware  # noqa: E402

app.add_middleware(RequestTimingMiddleware, service_name="tickets")

from backend_common.internal_auth import InternalKeyMiddleware  # noqa: E402

# Only our own services may call this one (the gateway checks users); health probes stay open.
app.add_middleware(InternalKeyMiddleware, service_name="tickets")
