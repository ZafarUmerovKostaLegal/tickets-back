from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import office.vacation.application.leave_request_service as service
from office.vacation.application.kind_legend import KIND_BY_KEY
from office.vacation.infrastructure.models import LEAVE_STATUS_APPROVED, LeaveRequest
from office.vacation.infrastructure.orm_base import Base

SIGNED = b"%PDF-1.7\n% signed scan\n%%EOF"


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(media_path=str(tmp_path)))
    monkeypatch.setattr(service, "render_leave_request_pdf", lambda req: b"%PDF-1.4\n% generated\n%%EOF")
    return tmp_path


async def _approved(session: AsyncSession) -> LeaveRequest:
    req = LeaveRequest(
        employee_user_id=42,
        employee_full_name="Aziz Akhmadjanov",
        partner_user_id=7,
        kind_code=KIND_BY_KEY["annual_vacation"],
        date_from=date(2026, 12, 7),
        date_to=date(2026, 12, 21),
        days_count=15,
        status=LEAVE_STATUS_APPROVED,
        created_at=datetime.now(timezone.utc),
    )
    session.add(req)
    await session.flush()
    return req


def _file(media: Path, key: str | None) -> Path:
    assert key
    return media / key


@pytest.mark.asyncio
async def test_signed_upload_replaces_and_deletes_generated_pdf(session, media):
    req = await _approved(session)
    await service.render_and_attach_pdf(session, req)
    await session.commit()
    generated = _file(media, req.pdf_storage_key)
    assert generated.is_file()

    await service.attach_signed_pdf(session, req, SIGNED, signed_by_name="Office Manager")
    await session.commit()

    assert not generated.exists(), "the unsigned PDF must not stay on disk"
    assert not (generated.parent / ".deleted").exists()
    assert _file(media, req.pdf_storage_key).read_bytes() == SIGNED
    assert req.pdf_signed_at is not None
    assert req.pdf_signed_by_name == "Office Manager"


@pytest.mark.asyncio
async def test_signed_pdf_is_never_regenerated(session, media):
    req = await _approved(session)
    await service.attach_signed_pdf(session, req, SIGNED, signed_by_name=None)
    await session.commit()
    key = req.pdf_storage_key
    req.pdf_doc_version = 0  # an outdated template would normally trigger a rebuild

    assert await service.ensure_current_pdf(session, req) is False
    assert await service.render_and_attach_pdf(session, req) == SIGNED
    assert req.pdf_storage_key == key


@pytest.mark.asyncio
async def test_replacing_a_signed_pdf_keeps_the_old_upload_in_deleted(session, media):
    req = await _approved(session)
    await service.attach_signed_pdf(session, req, SIGNED, signed_by_name=None)
    await session.commit()
    first = _file(media, req.pdf_storage_key)

    await service.attach_signed_pdf(session, req, SIGNED + b"\n% v2", signed_by_name=None)
    await session.commit()

    assert not first.exists()
    kept = list((first.parent / ".deleted").iterdir())
    assert len(kept) == 1 and kept[0].read_bytes() == SIGNED


@pytest.mark.asyncio
async def test_rollback_keeps_the_old_file(session, media):
    req = await _approved(session)
    await service.render_and_attach_pdf(session, req)
    await session.commit()
    generated = _file(media, req.pdf_storage_key)

    await service.attach_signed_pdf(session, req, SIGNED, signed_by_name=None)
    await session.rollback()

    assert generated.is_file()


@pytest.mark.asyncio
async def test_regenerating_an_outdated_pdf_removes_the_old_copy(session, media):
    req = await _approved(session)
    await service.render_and_attach_pdf(session, req)
    await session.commit()
    old = _file(media, req.pdf_storage_key)
    req.pdf_doc_version = 0

    assert await service.ensure_current_pdf(session, req) is True
    await session.commit()

    assert not old.exists()
    assert _file(media, req.pdf_storage_key).is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "message"),
    [(b"", "пустой"), (b"PK\x03\x04 not a pdf", "PDF")],
)
async def test_rejects_non_pdf(session, media, payload, message):
    req = await _approved(session)
    with pytest.raises(ValueError, match=message):
        await service.attach_signed_pdf(session, req, payload, signed_by_name=None)
    assert req.pdf_signed_at is None
