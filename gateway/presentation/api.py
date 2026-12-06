from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend_common.sql_injection_guard import SqlInjectionGuardMiddleware
from backend_common.rate_limit import RateLimitMiddleware
from presentation.cors_policy import cors_origin_regex, cors_origins
from infrastructure.upstream_auth_context import IncomingAuthorizationMiddleware
from infrastructure.config import get_settings
from presentation.exception_handlers import register_exception_handlers
from presentation.middleware.path_guard import PathGuardMiddleware
from presentation.middleware.request_id import RequestIdMiddleware
from presentation.middleware.security_headers import SecurityHeadersMiddleware
from presentation.middleware.time_tracking_clients_rewrite import TimeTrackingClientsPathRewriteMiddleware
from presentation.routes import (
    desktop_backgrounds_public,
    spa_auth_callback,
    health,
    ops,
    ops_databases,
    auth_azure,
    outlook_auth_proxy,
    users,
    positions,
    tickets,
    notifications,
    notifications_rest,
    inventory_routes,
    roles,
    todos_routes,
    contacts_routes,
    correspondence_routes,
    hr_routes,
    legal_hub_routes,
    file_manager_routes,
    kosta_daily_routes,
    chat_ws,
    call_schedule_routes,
    smart_home_routes,
    media,
    attendance_routes,
    vacation_routes,
    time_tracking_routes,
    time_tracking_users_hourly_alias,
    expenses_routes,
    kosta_legal_ai_routes,
    file_guard_routes,
)

from backend_common.http_pool import install as _install_http_pool

_install_http_pool()
from backend_common.internal_auth import install_outbound as _install_internal_auth

_install_internal_auth()


@asynccontextmanager
async def _lifespan(app: FastAPI):
    from infrastructure.attendance_range_snapshot import start_snapshot_scheduler, stop_snapshot_scheduler

    s = get_settings()
    dsn = (s.sentry_dsn or "").strip()
    if dsn:
        try:
            import sentry_sdk

            sentry_sdk.init(
                dsn=dsn,
                environment=(s.environment or "development").strip(),
                traces_sample_rate=0.1,
            )
        except Exception:
            pass
    await start_snapshot_scheduler()
    try:
        yield
    finally:
        await stop_snapshot_scheduler()


app = FastAPI(
    title="Gateway",
    version="1.0.0",
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
register_exception_handlers(app)


origins = cors_origins()
_settings = get_settings()
_cors_regex = cors_origin_regex(_settings)


app.add_middleware(TimeTrackingClientsPathRewriteMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=_cors_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Location"],
)
app.add_middleware(SqlInjectionGuardMiddleware)
app.add_middleware(IncomingAuthorizationMiddleware)

app.add_middleware(RequestIdMiddleware)
app.add_middleware(RateLimitMiddleware, service_name="gateway")
# Outermost: refuse dot-segment / internal-only paths before anything else sees them.
app.add_middleware(PathGuardMiddleware)
app.include_router(spa_auth_callback.router)
app.include_router(ops.router)
app.include_router(ops_databases.router)
app.include_router(health.router)
app.include_router(desktop_backgrounds_public.router)
app.include_router(auth_azure.router)
app.include_router(outlook_auth_proxy.router)
app.include_router(users.router)
app.include_router(positions.router)
app.include_router(time_tracking_users_hourly_alias.router)
app.include_router(tickets.router)
app.include_router(notifications.router)
app.include_router(notifications_rest.router)
app.include_router(inventory_routes.router)
app.include_router(roles.router)
app.include_router(todos_routes.router)
app.include_router(chat_ws.router)
app.include_router(contacts_routes.router)
app.include_router(correspondence_routes.router)
app.include_router(hr_routes.router)
app.include_router(legal_hub_routes.router)
app.include_router(file_manager_routes.router)
app.include_router(kosta_daily_routes.router)
app.include_router(call_schedule_routes.router)
app.include_router(smart_home_routes.router)
app.include_router(media.router)
app.include_router(attendance_routes.router_compat)
app.include_router(attendance_routes.router)
app.include_router(vacation_routes.router)
app.include_router(time_tracking_routes.router)
app.include_router(expenses_routes.router)
app.include_router(kosta_legal_ai_routes.router)
app.include_router(file_guard_routes.router)

from backend_common.request_timing import RequestTimingMiddleware  # noqa: E402

app.add_middleware(RequestTimingMiddleware, service_name="gateway")
