from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from backend_common.cors_origins import resolve_cors_origins

from sqlalchemy import inspect, text

from office.file_manager.infrastructure.database import Base, async_session_factory, engine
from office.file_manager.infrastructure import models as _models  # noqa: F401
from office.file_manager.presentation.routes.addin import router as addin_router
from office.file_manager.presentation.routes.admin import router as admin_router
from office.file_manager.presentation.routes.documents import router as documents_router
from office.file_manager.presentation.routes.library import router as library_router
from office.file_manager.presentation.routes.duplicates import router as duplicates_router
from office.file_manager.presentation.routes.mail import router as mail_router
from office.file_manager.presentation.routes.mail_rules import router as mail_rules_router
from office.file_manager.infrastructure import mirror
from office.file_manager.presentation.autofile import start_autofile_loop, stop_autofile_loop
from office.file_manager.presentation.routes.matters import router as matters_router
from office.file_manager.presentation.routes.document_access import router as document_access_router
from office.file_manager.presentation.routes.folder_access import router as folder_access_router
from office.file_manager.presentation.routes.preview import router as preview_router
from office.file_manager.presentation.routes.uploads import purge_stale_uploads, router as uploads_router

from backend_common.http_pool import install as _install_http_pool

_install_http_pool()
from backend_common.internal_auth import install_outbound as _install_internal_auth

_install_internal_auth()

API_PREFIX = "/api/v1/files"


async def _ensure_schema(conn) -> None:
    """Columns added after the first release (create_all does not alter existing tables)."""
    columns = await conn.run_sync(lambda sync: {col["name"] for col in inspect(sync).get_columns("fm_versions")})
    if "blob_sha" not in columns:
        await conn.execute(text("ALTER TABLE fm_versions ADD COLUMN blob_sha VARCHAR(64)"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_fm_versions_blob_sha ON fm_versions (blob_sha)"))
    for table in ("fm_folders", "fm_documents"):
        existing = await conn.run_sync(lambda sync, name=table: {col["name"] for col in inspect(sync).get_columns(name)})
        if "purged_at" not in existing:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN purged_at TIMESTAMP WITH TIME ZONE"
                                    if conn.dialect.name == "postgresql" else f"ALTER TABLE {table} ADD COLUMN purged_at DATETIME"))
    acl_columns = await conn.run_sync(lambda sync: {col["name"] for col in inspect(sync).get_columns("fm_acl")})
    stamp_type = "TIMESTAMP WITH TIME ZONE" if conn.dialect.name == "postgresql" else "DATETIME"
    for column in ("until", "suspended_until"):
        if column not in acl_columns:
            await conn.execute(text(f"ALTER TABLE fm_acl ADD COLUMN {column} {stamp_type}"))
    rule_columns = await conn.run_sync(lambda sync: {col["name"] for col in inspect(sync).get_columns("fm_mail_rules")})
    if "subject" not in rule_columns:
        await conn.execute(text("ALTER TABLE fm_mail_rules ADD COLUMN subject VARCHAR(300) NOT NULL DEFAULT ''"))
    if conn.dialect.name == "postgresql":
        # Files over 2 GB: sizes no longer fit into INTEGER.
        for table in ("fm_documents", "fm_versions"):
            await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN size_bytes TYPE BIGINT"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _ensure_schema(conn)
    async with async_session_factory() as session:
        await purge_stale_uploads(session)
    start_autofile_loop()
    mirror.start(async_session_factory)
    yield
    await mirror.stop()
    await stop_autofile_loop()


app = FastAPI(
    title="File Manager",
    version="0.1.0",
    lifespan=lifespan,
    description="Matter-centric document management: clients, matters, versions, access control, audit.",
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
app.include_router(matters_router, prefix=API_PREFIX)
app.include_router(documents_router, prefix=API_PREFIX)
app.include_router(library_router, prefix=API_PREFIX)
app.include_router(admin_router, prefix=API_PREFIX)
app.include_router(folder_access_router, prefix=API_PREFIX)
app.include_router(document_access_router, prefix=API_PREFIX)
app.include_router(mail_router, prefix=API_PREFIX)
app.include_router(mail_rules_router, prefix=API_PREFIX)
app.include_router(duplicates_router, prefix=API_PREFIX)
app.include_router(uploads_router, prefix=API_PREFIX)
app.include_router(preview_router, prefix=API_PREFIX)
app.include_router(addin_router, prefix=API_PREFIX)


@app.get("/health", tags=["health"])
async def health() -> dict:
    return {"status": "ok", "service": "file_manager"}

from backend_common.request_timing import RequestTimingMiddleware  # noqa: E402

app.add_middleware(RequestTimingMiddleware, service_name="file_manager")
