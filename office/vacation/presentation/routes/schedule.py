from datetime import date, datetime
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from office.vacation.application.kind_legend import KIND_LEGEND_ENTRIES, KindLegendEntry
from office.vacation.application.leave_request_service import (
    MAX_SIGNED_PDF_BYTES,
    attach_signed_pdf,
    ensure_current_pdf,
    render_and_attach_pdf,
)
from office.vacation.application.schedule_employee_sync import (
    audit_schedule_employees_for_year,
    sync_schedule_employees_for_year,
)
from backend_common.media_path import safe_media_path
from office.vacation.infrastructure.auth_lookup import list_staff_users
from office.vacation.presentation.routes.manual_entries import _resolve_uploader
from office.vacation.infrastructure.config import get_settings
from office.vacation.infrastructure.database import get_session
from office.vacation.infrastructure.models import (
    LEAVE_STATUS_APPROVED,
    AbsenceDay,
    LeaveRequest,
    ScheduleEmployee,
    ScheduleRosterHidden,
)

router = APIRouter(prefix="/schedule", tags=["schedule"])


KIND_LABELS: dict[int, str] = {
    1: "annual_vacation",
    2: "sick_leave",
    3: "day_off",
    4: "business_trip",
    5: "remote_work",
}


class EmployeeOut(BaseModel):
    id: int
    year: int
    excel_row_no: int | None = None
    auth_user_id: int | None = Field(None, alias="authUserId")
    full_name: str
    email: str | None = None
    planned_period_note: str | None = None

    model_config = {"populate_by_name": True}


class AbsenceDayOut(BaseModel):
    id: int
    absence_on: date
    kind_code: int
    kind: str = Field(description="Стабильный ключ вида отсутствия")
    leave_request_id: int | None = None


class AbsenceDayWithEmployeeOut(BaseModel):
    id: int
    employee_id: int
    full_name: str
    absence_on: date
    kind_code: int
    kind: str


class LeaveDocumentOut(BaseModel):
    leave_request_id: int
    date_from: date
    date_to: date
    kind: str
    signed: bool = False
    signed_at: datetime | None = None
    signed_by_name: str | None = None


def _leave_document_out(req: LeaveRequest) -> "LeaveDocumentOut":
    return LeaveDocumentOut(
        leave_request_id=req.id,
        date_from=req.date_from,
        date_to=req.date_to,
        kind=KIND_LABELS.get(req.kind_code, "unknown"),
        signed=req.pdf_signed_at is not None,
        signed_at=req.pdf_signed_at,
        signed_by_name=req.pdf_signed_by_name,
    )


class EmployeeWithAbsencesOut(EmployeeOut):
    absence_days: list[AbsenceDayOut]
    leave_documents: list[LeaveDocumentOut] = []


class ImportResultOut(BaseModel):
    year: int
    employees_imported: int
    absence_days_imported: int


class SyncEmployeesResultOut(BaseModel):
    year: int
    created: int = Field(..., alias="created")
    linked_orphans: int = Field(..., alias="linkedOrphans")
    updated: int
    skipped_archived: int = Field(..., alias="skippedArchived")
    skipped_hidden: int = Field(..., alias="skippedHidden")

    model_config = {"populate_by_name": True}


class SyncEmployeesAuditOut(BaseModel):
    year: int
    total_rows: int = Field(..., alias="totalRows")
    linked_to_auth: int = Field(..., alias="linkedToAuth")
    unlinked_orphans: int = Field(..., alias="unlinkedOrphans")
    duplicate_emails_among_orphans: int = Field(..., alias="duplicateEmailsAmongOrphans")
    duplicate_names_among_orphans: int = Field(..., alias="duplicateNamesAmongOrphans")
    note: str

    model_config = {"populate_by_name": True}


class EmployeeCreateBody(BaseModel):
    year: int = Field(..., ge=2000, le=2100)
    full_name: str = Field(..., min_length=1, max_length=500)
    auth_user_id: int | None = Field(None, alias="authUserId")
    email: str | None = Field(None, max_length=320)
    planned_period_note: str | None = None

    model_config = {"populate_by_name": True}


class EmployeePatchBody(BaseModel):
    full_name: str | None = Field(None, min_length=1, max_length=500)
    planned_period_note: str | None = None
    auth_user_id: int | None = Field(None, alias="authUserId")
    email: str | None = Field(None, max_length=320)

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def at_least_one(self):
        if (
            self.full_name is None
            and self.planned_period_note is None
            and "auth_user_id" not in self.model_fields_set
            and self.email is None
        ):
            raise ValueError("Укажите хотя бы одно поле для обновления")
        return self


class AbsenceDayCreateBody(BaseModel):
    absence_on: date
    kind_code: int = Field(..., ge=1, le=5)


class AbsenceDayPatchBody(BaseModel):
    absence_on: date | None = None
    kind_code: int | None = Field(None, ge=1, le=5)

    @model_validator(mode="after")
    def at_least_one(self):
        if self.absence_on is None and self.kind_code is None:
            raise ValueError("Укажите хотя бы одно поле для обновления")
        return self


def _absence_out(d: AbsenceDay) -> AbsenceDayOut:
    return AbsenceDayOut(
        id=d.id,
        absence_on=d.absence_on,
        kind_code=d.kind_code,
        kind=KIND_LABELS.get(d.kind_code, "unknown"),
        leave_request_id=d.leave_request_id,
    )


def _person_name_key(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def _request_covers_day(req: LeaveRequest, day: date) -> bool:
    return req.date_from <= day <= req.date_to


async def _leave_documents_for_employee(
    session: AsyncSession,
    employee: ScheduleEmployee,
    days: list[AbsenceDay],
) -> list[LeaveDocumentOut]:
    """Заявления, чьи дни есть в графике этого сотрудника.

    Связка по leave_request_id, по пользователю системы и по имени —
    дни, внесённые до появления связи, тоже находят свой PDF.
    """
    if not days:
        return []
    linked_ids = {d.leave_request_id for d in days if d.leave_request_id}
    year_start = date(employee.year, 1, 1)
    year_end = date(employee.year, 12, 31)
    rows = await session.execute(
        select(LeaveRequest).where(
            LeaveRequest.status == LEAVE_STATUS_APPROVED,
            LeaveRequest.date_from <= year_end,
            LeaveRequest.date_to >= year_start,
        )
    )
    name_key = _person_name_key(employee.full_name)
    found: list[LeaveDocumentOut] = []
    seen: set[int] = set()
    for req in rows.scalars():
        if req.id in seen:
            continue
        linked = req.id in linked_ids
        same_user = employee.auth_user_id is not None and req.employee_user_id == employee.auth_user_id
        same_name = bool(name_key) and _person_name_key(req.employee_full_name) == name_key
        if not (linked or same_user or same_name):
            continue
        if not any(_request_covers_day(req, d.absence_on) for d in days):
            continue
        seen.add(req.id)
        found.append(_leave_document_out(req))
    found.sort(key=lambda item: (item.date_from, item.leave_request_id))
    return found


async def _load_employee_leave_request(
    session: AsyncSession,
    employee: ScheduleEmployee,
    leave_request_id: int,
) -> LeaveRequest:
    days = list(employee.absence_days or [])
    docs = await _leave_documents_for_employee(session, employee, days)
    if not any(doc.leave_request_id == leave_request_id for doc in docs):
        raise HTTPException(status_code=404, detail="Заявление для этого сотрудника не найдено")
    row = await session.get(LeaveRequest, leave_request_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    return row


@router.post("/import", response_model=ImportResultOut)
async def import_excel_upload():
    raise HTTPException(
        status_code=410,
        detail=(
            "Импорт из Excel отключён. График заполняется автоматически: "
            "сотрудник подаёт заявку через POST /api/v1/vacations/leave-requests, "
            "после approve дни появляются в schedule_employees/absence_days."
        ),
    )


@router.get("/kind-codes", response_model=dict[str, str])
async def kind_codes() -> dict[str, str]:

    return {str(k): v for k, v in KIND_LABELS.items()}


@router.get("/kind-legend", response_model=list[KindLegendEntry])
async def kind_legend() -> list[KindLegendEntry]:

    return list(KIND_LEGEND_ENTRIES)


@router.get("/employees/sync-audit", response_model=SyncEmployeesAuditOut)
async def sync_employees_audit(
    year: int = Query(..., ge=2000, le=2100),
    session: AsyncSession = Depends(get_session),
):
    """Read-only: unlinked Excel orphans and duplicate email/name among them."""
    result = await audit_schedule_employees_for_year(session, year=year)
    return SyncEmployeesAuditOut(
        year=result.year,
        total_rows=result.totalRows,
        linked_to_auth=result.linkedToAuth,
        unlinked_orphans=result.unlinkedOrphans,
        duplicate_emails_among_orphans=result.duplicateEmailsAmongOrphans,
        duplicate_names_among_orphans=result.duplicateNamesAmongOrphans,
        note=result.note,
    )


@router.post("/employees/sync", response_model=SyncEmployeesResultOut)
async def sync_employees_from_auth(
    year: int = Query(..., ge=2000, le=2100),
    authorization: str | None = Header(default=None, alias="Authorization"),
    session: AsyncSession = Depends(get_session),
):
    """Привязать всех auth-пользователей к графику на год (активировать строки)."""
    if not authorization or not authorization.strip():
        raise HTTPException(status_code=401, detail="Authorization required")
    staff = await list_staff_users(authorization)
    try:
        result = await sync_schedule_employees_for_year(session, year=year, staff_users=staff)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="Конфликт при привязке сотрудников к графику (дубликат auth_user_id или ФИО)",
        ) from None
    return SyncEmployeesResultOut(
        year=result.year,
        created=result.created,
        linked_orphans=result.linked_orphans,
        updated=result.updated,
        skipped_archived=result.skipped_archived,
        skipped_hidden=result.skipped_hidden,
    )


class RosterHiddenOut(BaseModel):
    auth_user_ids: list[int] = Field(default_factory=list, alias="authUserIds")
    employee_ids: list[int] = Field(default_factory=list, alias="employeeIds")

    model_config = {"populate_by_name": True}


class RosterHiddenPatchBody(BaseModel):
    auth_user_id: int | None = Field(None, alias="authUserId")
    employee_id: int | None = Field(None, alias="employeeId")
    hidden: bool

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def one_target(self):
        has_user = self.auth_user_id is not None
        has_employee = self.employee_id is not None
        if has_user == has_employee:
            raise ValueError("Укажите authUserId или employeeId")
        if self.auth_user_id is not None and self.auth_user_id <= 0:
            raise ValueError("authUserId должен быть положительным")
        if self.employee_id is not None and self.employee_id <= 0:
            raise ValueError("employeeId должен быть положительным")
        return self


@router.get("/roster-hidden", response_model=RosterHiddenOut)
async def get_roster_hidden(session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(ScheduleRosterHidden))).scalars().all()
    return RosterHiddenOut(
        auth_user_ids=[row.auth_user_id for row in rows if row.auth_user_id is not None],
        employee_ids=[row.employee_id for row in rows if row.employee_id is not None],
    )


@router.patch("/roster-hidden", response_model=RosterHiddenOut)
async def patch_roster_hidden(
    body: RosterHiddenPatchBody,
    session: AsyncSession = Depends(get_session),
):
    if body.auth_user_id is not None:
        q = select(ScheduleRosterHidden).where(ScheduleRosterHidden.auth_user_id == body.auth_user_id)
    else:
        q = select(ScheduleRosterHidden).where(ScheduleRosterHidden.employee_id == body.employee_id)
    existing = (await session.execute(q)).scalar_one_or_none()
    if body.hidden and existing is None:
        session.add(ScheduleRosterHidden(
            auth_user_id=body.auth_user_id,
            employee_id=body.employee_id,
        ))
    elif not body.hidden and existing is not None:
        await session.delete(existing)
    await session.commit()
    rows = (await session.execute(select(ScheduleRosterHidden))).scalars().all()
    return RosterHiddenOut(
        auth_user_ids=[row.auth_user_id for row in rows if row.auth_user_id is not None],
        employee_ids=[row.employee_id for row in rows if row.employee_id is not None],
    )


@router.get("/employees", response_model=list[EmployeeOut])
async def list_employees(
    year: int = Query(..., ge=2000, le=2100),
    only_registered: bool = Query(
        True,
        description="Возвращать только сотрудников, привязанных к зарегистрированному auth-пользователю",
    ),
    session: AsyncSession = Depends(get_session),
):
    q = select(ScheduleEmployee).where(ScheduleEmployee.year == year)
    if only_registered:
        q = q.where(ScheduleEmployee.auth_user_id.is_not(None))
    q = q.order_by(ScheduleEmployee.full_name.asc(), ScheduleEmployee.id)
    r = await session.execute(q)
    rows = r.scalars().all()
    return [
        EmployeeOut(
            id=e.id,
            year=e.year,
            excel_row_no=e.excel_row_no,
            auth_user_id=e.auth_user_id,
            full_name=e.full_name,
            email=e.email,
            planned_period_note=e.planned_period_note,
        )
        for e in rows
    ]


@router.get("/employees/{employee_id}", response_model=EmployeeWithAbsencesOut)
async def get_employee(
    employee_id: int,
    year: int | None = Query(None, ge=2000, le=2100),
    session: AsyncSession = Depends(get_session),
):
    q = (
        select(ScheduleEmployee)
        .options(selectinload(ScheduleEmployee.absence_days))
        .where(ScheduleEmployee.id == employee_id)
    )
    r = await session.execute(q)
    e = r.scalar_one_or_none()
    if e is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    if year is not None and e.year != year:
        raise HTTPException(status_code=404, detail="Employee not found for this year")
    days = sorted(e.absence_days, key=lambda d: d.absence_on)
    documents = await _leave_documents_for_employee(session, e, days)
    return EmployeeWithAbsencesOut(
        id=e.id,
        year=e.year,
        excel_row_no=e.excel_row_no,
        auth_user_id=e.auth_user_id,
        full_name=e.full_name,
        email=e.email,
        planned_period_note=e.planned_period_note,
        absence_days=[_absence_out(d) for d in days],
        leave_documents=documents,
    )


@router.get("/employees/{employee_id}/leave-requests/{leave_request_id}/pdf")
async def download_employee_leave_request_pdf(
    employee_id: int,
    leave_request_id: int,
    session: AsyncSession = Depends(get_session),
):
    q = (
        select(ScheduleEmployee)
        .options(selectinload(ScheduleEmployee.absence_days))
        .where(ScheduleEmployee.id == employee_id)
    )
    employee = (await session.execute(q)).scalar_one_or_none()
    if employee is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    req = await _load_employee_leave_request(session, employee, leave_request_id)
    changed = await ensure_current_pdf(session, req)
    if not req.pdf_storage_key:
        await render_and_attach_pdf(session, req)
        changed = True
    if changed:
        await session.commit()
    if not req.pdf_storage_key:
        raise HTTPException(status_code=404, detail="PDF не сформирован")
    target = safe_media_path(get_settings().media_path, req.pdf_storage_key)
    if target is None or not target.is_file():
        raise HTTPException(status_code=404, detail="PDF файл недоступен")
    return FileResponse(
        target,
        media_type="application/pdf",
        filename=f"leave_request_{req.id}{'_signed' if req.pdf_signed_at is not None else ''}.pdf",
    )


@router.post(
    "/employees/{employee_id}/leave-requests/{leave_request_id}/signed-pdf",
    response_model=LeaveDocumentOut,
)
async def upload_employee_leave_request_signed_pdf(
    employee_id: int,
    leave_request_id: int,
    file: Annotated[UploadFile, File()],
    authorization: Annotated[Optional[str], Header(alias="Authorization")] = None,
    session: AsyncSession = Depends(get_session),
):
    """Replace the generated application PDF with the signed scan (only schedule managers reach this: gateway)."""
    q = (
        select(ScheduleEmployee)
        .options(selectinload(ScheduleEmployee.absence_days))
        .where(ScheduleEmployee.id == employee_id)
    )
    employee = (await session.execute(q)).scalar_one_or_none()
    if employee is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    req = await _load_employee_leave_request(session, employee, leave_request_id)
    data = await file.read(MAX_SIGNED_PDF_BYTES + 1)
    uploader = await _resolve_uploader(authorization)
    try:
        await attach_signed_pdf(
            session,
            req,
            data,
            signed_by_name=(uploader.display_name or uploader.email) if uploader else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Не удалось сохранить файл") from exc
    await session.commit()
    return _leave_document_out(req)


@router.get("/absence-days", response_model=list[AbsenceDayWithEmployeeOut])
async def list_absence_days(
    year: int = Query(..., ge=2000, le=2100),
    employee_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = Depends(get_session),
):
    q = select(AbsenceDay, ScheduleEmployee).join(ScheduleEmployee).where(ScheduleEmployee.year == year)
    if employee_id is not None:
        q = q.where(AbsenceDay.employee_id == employee_id)
    if date_from is not None:
        q = q.where(AbsenceDay.absence_on >= date_from)
    if date_to is not None:
        q = q.where(AbsenceDay.absence_on <= date_to)
    q = q.order_by(AbsenceDay.absence_on, AbsenceDay.employee_id)
    r = await session.execute(q)
    out: list[AbsenceDayWithEmployeeOut] = []
    for d, emp in r.all():
        out.append(
            AbsenceDayWithEmployeeOut(
                id=d.id,
                employee_id=emp.id,
                full_name=emp.full_name,
                absence_on=d.absence_on,
                kind_code=d.kind_code,
                kind=KIND_LABELS.get(d.kind_code, "unknown"),
            )
        )
    return out


@router.post("/employees", response_model=EmployeeOut)
async def create_employee(
    body: EmployeeCreateBody,
    session: AsyncSession = Depends(get_session),
):
    emp = ScheduleEmployee(
        year=body.year,
        excel_row_no=None,
        auth_user_id=body.auth_user_id,
        full_name=body.full_name.strip(),
        email=(body.email.strip() if body.email and body.email.strip() else None),
        planned_period_note=(body.planned_period_note.strip() if body.planned_period_note and body.planned_period_note.strip() else None),
    )
    session.add(emp)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Конфликт уникальности записи") from None
    await session.refresh(emp)
    return EmployeeOut(
        id=emp.id,
        year=emp.year,
        excel_row_no=emp.excel_row_no,
        auth_user_id=emp.auth_user_id,
        full_name=emp.full_name,
        email=emp.email,
        planned_period_note=emp.planned_period_note,
    )


@router.patch("/employees/{employee_id}", response_model=EmployeeOut)
async def patch_employee(
    employee_id: int,
    body: EmployeePatchBody,
    session: AsyncSession = Depends(get_session),
):
    r = await session.execute(select(ScheduleEmployee).where(ScheduleEmployee.id == employee_id))
    emp = r.scalar_one_or_none()
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    if body.full_name is not None:
        emp.full_name = body.full_name.strip()
    if body.planned_period_note is not None:
        emp.planned_period_note = body.planned_period_note.strip() if body.planned_period_note.strip() else None
    if "auth_user_id" in body.model_fields_set:
        emp.auth_user_id = body.auth_user_id
    if body.email is not None:
        emp.email = body.email.strip() if body.email.strip() else None
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Конфликт уникальности записи") from None
    await session.refresh(emp)
    return EmployeeOut(
        id=emp.id,
        year=emp.year,
        excel_row_no=emp.excel_row_no,
        auth_user_id=emp.auth_user_id,
        full_name=emp.full_name,
        email=emp.email,
        planned_period_note=emp.planned_period_note,
    )


@router.delete("/employees/{employee_id}", status_code=204)
async def delete_employee(
    employee_id: int,
    session: AsyncSession = Depends(get_session),
):
    r = await session.execute(select(ScheduleEmployee).where(ScheduleEmployee.id == employee_id))
    emp = r.scalar_one_or_none()
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    await session.delete(emp)
    await session.commit()


@router.post("/employees/{employee_id}/absence-days", response_model=AbsenceDayOut)
async def create_absence_day(
    employee_id: int,
    body: AbsenceDayCreateBody,
    session: AsyncSession = Depends(get_session),
):
    r = await session.execute(select(ScheduleEmployee).where(ScheduleEmployee.id == employee_id))
    emp = r.scalar_one_or_none()
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    if body.absence_on.year != emp.year:
        raise HTTPException(
            status_code=400,
            detail=f"Дата должна быть в году графика сотрудника ({emp.year})",
        )
    row = AbsenceDay(employee_id=employee_id, absence_on=body.absence_on, kind_code=body.kind_code)
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="На эту дату для сотрудника уже есть отметка",
        ) from None
    await session.refresh(row)
    return _absence_out(row)


@router.patch("/absence-days/{absence_day_id}", response_model=AbsenceDayOut)
async def patch_absence_day(
    absence_day_id: int,
    body: AbsenceDayPatchBody,
    session: AsyncSession = Depends(get_session),
):
    r = await session.execute(
        select(AbsenceDay).where(AbsenceDay.id == absence_day_id),
    )
    row = r.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Absence day not found")
    er = await session.execute(select(ScheduleEmployee).where(ScheduleEmployee.id == row.employee_id))
    emp = er.scalar_one()
    new_date = body.absence_on if body.absence_on is not None else row.absence_on
    if new_date.year != emp.year:
        raise HTTPException(
            status_code=400,
            detail=f"Дата должна быть в году графика сотрудника ({emp.year})",
        )
    if body.absence_on is not None:
        row.absence_on = body.absence_on
    if body.kind_code is not None:
        row.kind_code = body.kind_code
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="На эту дату для сотрудника уже есть другая отметка",
        ) from None
    await session.refresh(row)
    return _absence_out(row)


@router.delete("/absence-days/{absence_day_id}", status_code=204)
async def delete_absence_day(
    absence_day_id: int,
    session: AsyncSession = Depends(get_session),
):
    r = await session.execute(select(AbsenceDay).where(AbsenceDay.id == absence_day_id))
    row = r.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Absence day not found")
    await session.delete(row)
    await session.commit()
