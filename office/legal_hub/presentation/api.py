from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from backend_common.cors_origins import resolve_cors_origins

from office.legal_hub.infrastructure.database import Base, async_session_factory, engine
from office.legal_hub.infrastructure import models as _models  # noqa: F401
from office.legal_hub.presentation.routes.board import router as board_router
from office.legal_hub.presentation.routes.drive import router as drive_router
from office.legal_hub.presentation.routes.drive_preview import router as drive_preview_router
from office.legal_hub.presentation.routes.drive_uploads import purge_stale_drive_uploads, router as drive_uploads_router
from office.legal_hub.presentation.routes.tasks import router as tasks_router
from office.legal_hub.presentation.routes.teams import router as teams_router

from backend_common.http_pool import install as _install_http_pool
from backend_common.jobs import start_worker, stop_worker

_install_http_pool()
from backend_common.internal_auth import install_outbound as _install_internal_auth

_install_internal_auth()


def _ensure_task_columns(sync_conn) -> None:
    boolean = "0" if sync_conn.dialect.name == "sqlite" else "FALSE"
    columns = {
        "project_id": "VARCHAR(80) DEFAULT ''",
        "priority": "VARCHAR(20) DEFAULT 'normal'",
        "internal_on": "DATE",
        "review_on": "DATE",
        "instructions": "TEXT DEFAULT ''",
        "approval": f"BOOLEAN DEFAULT {boolean}",
        "board_column": "VARCHAR(40) DEFAULT ''",
        "important": f"BOOLEAN DEFAULT {boolean}",
        "archived": f"BOOLEAN DEFAULT {boolean}",
        "assignee_name": "VARCHAR(200) DEFAULT ''",
        "assignee_code": "VARCHAR(16) DEFAULT ''",
    }
    if sync_conn.dialect.name == "sqlite":
        rows = sync_conn.exec_driver_sql("PRAGMA table_info(legal_hub_tasks)").fetchall()
        present = {row[1] for row in rows}
        if not rows:
            return
        for name, ddl in columns.items():
            if name not in present:
                sync_conn.exec_driver_sql(f"ALTER TABLE legal_hub_tasks ADD COLUMN {name} {ddl}")
        return
    for name, ddl in columns.items():
        sync_conn.exec_driver_sql(
            f"ALTER TABLE IF EXISTS legal_hub_tasks ADD COLUMN IF NOT EXISTS {name} {ddl}"
        )


def _ensure_file_columns(sync_conn) -> None:
    columns = {
        "check_id": "VARCHAR(36)",
        "comment_id": "VARCHAR(36)",
    }
    if sync_conn.dialect.name == "sqlite":
        rows = sync_conn.exec_driver_sql("PRAGMA table_info(legal_hub_task_files)").fetchall()
        present = {row[1] for row in rows}
        if not rows:
            return
        for name, ddl in columns.items():
            if name not in present:
                sync_conn.exec_driver_sql(f"ALTER TABLE legal_hub_task_files ADD COLUMN {name} {ddl}")
        return
    for name, ddl in columns.items():
        sync_conn.exec_driver_sql(
            f"ALTER TABLE IF EXISTS legal_hub_task_files ADD COLUMN IF NOT EXISTS {name} {ddl}"
        )


def _ensure_event_columns(sync_conn) -> None:
    if sync_conn.dialect.name == "sqlite":
        rows = sync_conn.exec_driver_sql("PRAGMA table_info(legal_hub_task_events)").fetchall()
        if rows and "actor_user_id" not in {row[1] for row in rows}:
            sync_conn.exec_driver_sql("ALTER TABLE legal_hub_task_events ADD COLUMN actor_user_id INTEGER")
        return
    sync_conn.exec_driver_sql("ALTER TABLE IF EXISTS legal_hub_task_events ADD COLUMN IF NOT EXISTS actor_user_id INTEGER")


def _ensure_folder_columns(sync_conn) -> None:
    columns = ("sidebar_order", "archived_clients", "archived_projects")
    if sync_conn.dialect.name == "sqlite":
        rows = sync_conn.exec_driver_sql("PRAGMA table_info(legal_hub_project_folders)").fetchall()
        present = {row[1] for row in rows}
        if not rows:
            return
        for name in columns:
            if name not in present:
                sync_conn.exec_driver_sql(f"ALTER TABLE legal_hub_project_folders ADD COLUMN {name} JSON")
        return
    for name in columns:
        sync_conn.exec_driver_sql(
            f"ALTER TABLE IF EXISTS legal_hub_project_folders ADD COLUMN IF NOT EXISTS {name} JSON"
        )


def _ensure_drive_columns(sync_conn) -> None:
    sqlite = sync_conn.dialect.name == "sqlite"
    columns = {
        "is_hidden": f"BOOLEAN NOT NULL DEFAULT {'0' if sqlite else 'FALSE'}",
        "updated_at": "TIMESTAMP" if sqlite else "TIMESTAMP WITH TIME ZONE",
    }
    for table in ("legal_hub_drive_folders", "legal_hub_drive_files"):
        if sqlite:
            rows = sync_conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
            present = {row[1] for row in rows}
            for name, ddl in columns.items():
                if rows and name not in present:
                    sync_conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            continue
        for name, ddl in columns.items():
            sync_conn.exec_driver_sql(f"ALTER TABLE IF EXISTS {table} ADD COLUMN IF NOT EXISTS {name} {ddl}")
    # Large files on disk: blob reference, sizes past 2 GB.
    if sqlite:
        rows = sync_conn.exec_driver_sql("PRAGMA table_info(legal_hub_drive_files)").fetchall()
        if rows and "blob_sha" not in {row[1] for row in rows}:
            sync_conn.exec_driver_sql("ALTER TABLE legal_hub_drive_files ADD COLUMN blob_sha VARCHAR(64)")
    else:
        sync_conn.exec_driver_sql("ALTER TABLE IF EXISTS legal_hub_drive_files ADD COLUMN IF NOT EXISTS blob_sha VARCHAR(64)")
        sync_conn.exec_driver_sql("ALTER TABLE IF EXISTS legal_hub_drive_files ALTER COLUMN size_bytes TYPE BIGINT")
    sync_conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_legal_hub_drive_files_blob_sha ON legal_hub_drive_files (blob_sha)")
    sync_conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_legal_hub_tasks_created_by_user_id ON legal_hub_tasks (created_by_user_id)")


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_task_columns)
        await conn.run_sync(_ensure_folder_columns)
        await conn.run_sync(_ensure_file_columns)
        await conn.run_sync(_ensure_event_columns)
        await conn.run_sync(_ensure_drive_columns)
    async with async_session_factory() as session:
        await purge_stale_drive_uploads(session)
    start_worker()
    yield
    await stop_worker()


app = FastAPI(
    title="Legal Hub",
    version="0.1.0",
    lifespan=lifespan,
    description="Задачи команды: мои задачи, очередь проверки и общая загрузка.",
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
app.include_router(board_router, prefix="/api/v1/legal-hub")
app.include_router(tasks_router, prefix="/api/v1/legal-hub")
app.include_router(drive_uploads_router, prefix="/api/v1/legal-hub")
app.include_router(drive_preview_router, prefix="/api/v1/legal-hub")
app.include_router(drive_router, prefix="/api/v1/legal-hub")
app.include_router(teams_router, prefix="/api/v1/legal-hub")


@app.get("/health", tags=["health"])
async def health() -> dict:
    return {"status": "ok", "service": "legal_hub"}

from backend_common.request_timing import RequestTimingMiddleware  # noqa: E402

app.add_middleware(RequestTimingMiddleware, service_name="legal_hub")
