from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend_common.sql_injection_guard import SqlInjectionGuardMiddleware
from backend_common.cors_origins import resolve_cors_origins
from application.client_expense_category_defaults import (
    seed_default_expense_categories_for_all_clients,
)
from application.client_task_defaults import seed_default_tasks_for_all_projects_missing_tasks
from infrastructure.database import Base, async_session_factory, engine
from infrastructure import models
from infrastructure import models_reports
from infrastructure import models_invoices
from infrastructure import models_invoice_registry
from infrastructure import models_firm_bank  # noqa: F401
from infrastructure.schema_patches import REGISTERED_SCHEMA_PATCHES
from infrastructure.schema_patch_runner import apply_registered_schema_patches
from application.settings_sync import renormalize_time_entries_to_minute
from presentation.deps import require_bearer_user, require_tt_reports_viewer
from presentation.exception_handlers import register_exception_handlers
from presentation.routes import (
    labor_statistics,
    integrity_audit,
    invoices,
    invoice_html_pdf,
    invoice_pdf_files,
    client_contacts,
    client_expense_categories,
    client_projects,
    client_tasks,
    clients,
    firm_bank_profiles,
    health,
    hourly_rates,
    project_access,
    report_partner_confirmations,
    report_snapshots,
    reports,
    invoice_registry,
    team_workload,
    teams,
    time_entries,
    users,
    weekly_submissions,
)

from backend_common.http_pool import install as _install_http_pool
from backend_common.jobs import start_worker, stop_worker
from infrastructure import invoice_issued_notify as _invoice_jobs  # noqa: F401 — registers queued jobs

_install_http_pool()
from backend_common.internal_auth import install_outbound as _install_internal_auth

_install_internal_auth()


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await apply_registered_schema_patches(conn, REGISTERED_SCHEMA_PATCHES)
    async with async_session_factory() as session:
        await seed_default_tasks_for_all_projects_missing_tasks(session)
        await seed_default_expense_categories_for_all_clients(session)

        await renormalize_time_entries_to_minute(session)
        await session.commit()
    start_worker()
    yield
    await stop_worker()


app = FastAPI(
    title="Time Tracking",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
register_exception_handlers(app)
app.add_middleware(
    CORSMiddleware,
    allow_origins=resolve_cors_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SqlInjectionGuardMiddleware)

_tt_auth = [Depends(require_bearer_user)]
_tt_reports_auth = [Depends(require_bearer_user), Depends(require_tt_reports_viewer)]

app.include_router(health.router)
app.include_router(integrity_audit.router, dependencies=_tt_reports_auth)
app.include_router(client_tasks.router, dependencies=_tt_auth)
app.include_router(client_expense_categories.router, dependencies=_tt_auth)
app.include_router(client_projects.router, dependencies=_tt_auth)
app.include_router(client_contacts.router, dependencies=_tt_auth)
app.include_router(clients.router, dependencies=_tt_auth)
app.include_router(team_workload.router, dependencies=_tt_auth)
app.include_router(teams.router, dependencies=_tt_auth)
app.include_router(firm_bank_profiles.router, dependencies=_tt_auth)
app.include_router(hourly_rates.router, dependencies=_tt_auth)
app.include_router(time_entries.router, dependencies=_tt_auth)
app.include_router(weekly_submissions.router, dependencies=_tt_auth)
app.include_router(project_access.router, dependencies=_tt_auth)
app.include_router(users.router, dependencies=_tt_auth)
app.include_router(reports.router, dependencies=_tt_reports_auth)
app.include_router(labor_statistics.router, dependencies=_tt_reports_auth)
app.include_router(report_partner_confirmations.router, dependencies=_tt_reports_auth)
app.include_router(report_snapshots.router, dependencies=_tt_reports_auth)
app.include_router(invoice_pdf_files.router, dependencies=_tt_auth)
app.include_router(invoice_html_pdf.router, dependencies=_tt_auth)
app.include_router(invoices.router, dependencies=_tt_auth)
app.include_router(invoice_registry.router, dependencies=_tt_auth)
app.include_router(client_projects._global_projects_router, dependencies=_tt_auth)

from backend_common.request_timing import RequestTimingMiddleware  # noqa: E402

app.add_middleware(RequestTimingMiddleware, service_name="time_tracking")

from backend_common.internal_auth import InternalKeyMiddleware  # noqa: E402

# Only our own services may call this one (the gateway checks users); health probes stay open.
app.add_middleware(InternalKeyMiddleware, service_name="time_tracking")
