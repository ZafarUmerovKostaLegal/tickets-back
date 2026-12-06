

import asyncio
import time as time_module
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from infrastructure.auth_upstream import verify_bearer_and_get_user
from infrastructure.config import get_settings
from infrastructure.upstream_auth_context import merge_upstream_headers
from infrastructure.attendance_range_snapshot import (
    refresh_snapshot,
    schedule_refresh,
    try_get_snapshot_response,
)
from application.attendance_range_builder import (
    build_daily_report_items,
    build_hikvision_roster,
    build_range_roster_from_mappings,
    camera_ips_with_records,
    enrich_roster_from_events,
    fetch_attendance_events_for_range,
    fetch_attendance_range_items,
    index_first_events_by_day,
    iter_dates_inclusive,
    lookup_first_event,
    merge_camera_event_devices,
    merge_people_into_roster,
)


class WorkdaySettingsUpdateBody(BaseModel):
    workday_start: Optional[time] = None
    workday_end: Optional[time] = None
    late_threshold_minutes: Optional[int] = None
    daily_hours_norm: Optional[int] = None


class HikvisionMappingUpsertBody(BaseModel):
    camera_employee_no: str
    app_user_id: int
    camera_name: Optional[str] = None


class AttendanceExplanationUpsertBody(BaseModel):
    day: str
    camera_employee_no: str
    status: str
    explanation_text: str
    app_user_id: Optional[int] = None

router = APIRouter(prefix="/api/v1/attendance", tags=["attendance"])
router_compat = APIRouter(tags=["attendance-compat"])

ROLES_CAN_VIEW = {
    "Главный администратор",
    "Администратор",
    "Партнер",
    "IT отдел",
    "Офис менеджер",
    "Офис-менеджер",
    "Сотрудник",
}


ROLES_CAN_UPDATE_WORKDAY_SETTINGS = {
    "Главный администратор",
    "Администратор",
    "Партнер",
    "IT отдел",
    "Офис менеджер",
    "Офис-менеджер",
}


ROLES_CAN_MANAGE_HIKVISION_MAPPINGS = {
    "Главный администратор",
    "Администратор",
    "Партнер",
    "Офис менеджер",
    "Офис-менеджер",
}


ROLES_CAN_VIEW_ATTENDANCE_RANGE = ROLES_CAN_MANAGE_HIKVISION_MAPPINGS

# Loading camera history (CSV import, pulling days from the terminals) rewrites shared data.
ROLES_CAN_MANAGE_CAMERA_DATA = ROLES_CAN_MANAGE_HIKVISION_MAPPINGS | {"IT отдел"}


def _require_camera_data_manager(user: dict) -> None:
    if (user.get("role") or "").strip() not in ROLES_CAN_MANAGE_CAMERA_DATA:
        raise HTTPException(
            status_code=403,
            detail="Only administrators, partners, IT and office managers can load camera data",
        )

_RANGE_REPORT_HTTP_TIMEOUT_SEC = 300.0
_HIKVISION_USERS_CACHE_TTL_SEC = 300.0
_hikvision_users_cache: dict = {"expires_at": 0.0, "key": "", "payload": None}


async def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    user = await verify_bearer_and_get_user(request, authorization)
    role = (user.get("role") or "").strip()
    if role not in ROLES_CAN_VIEW:
        raise HTTPException(
            status_code=403,
            detail="Only administrators, IT, office managers and employees can view attendance",
        )
    return user


def _require_attendance_range_access(user: dict) -> None:
    role = (user.get("role") or "").strip()
    if role not in ROLES_CAN_VIEW_ATTENDANCE_RANGE:
        raise HTTPException(
            status_code=403,
            detail="Only administrators, partners and office managers can view attendance markers in vacation",
        )


def _allowed_camera_ips() -> list[str]:

    s = get_settings()
    allowed = (s.attendance_hikvision_allowed_ips or "").strip()
    return [h.strip() for h in allowed.split(",") if h.strip()]


def _office_today() -> date:
    """Office calendar day (UTC+5) — used to decide historical vs live fill."""
    return datetime.now(timezone(timedelta(hours=5))).date()


def _parse_iso_date(value: Optional[str]) -> date:
    if value and value.strip():
        return date.fromisoformat(value.strip())
    return _office_today()


def _parse_required_iso_date(value: str, *, field_name: str) -> date:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field_name} must be YYYY-MM-DD") from None


def _iter_dates(start: date, end: date) -> list[date]:
    days = (end - start).days
    if days < 0:
        raise HTTPException(status_code=400, detail="date_from must be before or equal to date_to")
    if days > 370:
        raise HTTPException(status_code=400, detail="Date range is too large")
    return [start + timedelta(days=i) for i in range(days + 1)]


def _parse_event_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _late_border_dt(report_day: date, workday: dict) -> datetime:
    start_val = time.fromisoformat(workday.get("workday_start", "09:00:00"))
    late_threshold = int(workday.get("late_threshold_minutes", 0) or 0)
    return datetime.combine(report_day, start_val) + timedelta(minutes=late_threshold)


def _build_roster_by_employee_no(hikvision_users_devices: list) -> dict[str, dict]:
    roster_by_employee_no: dict[str, dict] = {}
    for dev in hikvision_users_devices:
        camera_ip = dev.get("camera_ip")
        for hu in (dev.get("users") or []):
            employee_no = (hu.get("employee_no") or "").strip()
            if not employee_no:
                continue
            if employee_no not in roster_by_employee_no:
                roster_by_employee_no[employee_no] = {
                    "camera_employee_no": employee_no,
                    "camera_name": hu.get("name"),
                    "department": hu.get("department"),
                    "camera_ips": set(),
                }
            roster_by_employee_no[employee_no]["camera_ips"].add(camera_ip)
            if not roster_by_employee_no[employee_no].get("camera_name") and hu.get("name"):
                roster_by_employee_no[employee_no]["camera_name"] = hu.get("name")
            if not roster_by_employee_no[employee_no].get("department") and hu.get("department"):
                roster_by_employee_no[employee_no]["department"] = hu.get("department")
    return roster_by_employee_no


def _build_range_roster_from_mappings(mappings: list) -> dict[str, dict]:
    """Для compact range-отчёта достаточно привязок — без опроса камер Hikvision."""
    roster_by_employee_no: dict[str, dict] = {}
    for mapping in mappings:
        employee_no = (mapping.get("camera_employee_no") or "").strip()
        if not employee_no:
            continue
        roster_by_employee_no[employee_no] = {
            "camera_employee_no": employee_no,
            "camera_name": mapping.get("camera_name"),
            "department": None,
            "camera_ips": set(),
        }
    return roster_by_employee_no


def _merge_attendance_device_batches(by_ip: dict, batch: list) -> dict:
    for dev in batch:
        ip = dev.get("camera_ip")
        records = list(dev.get("records") or [])
        if ip in by_ip:
            by_ip[ip]["records"] = (by_ip[ip].get("records") or []) + records
        else:
            by_ip[ip] = {"camera_ip": ip, "records": records}
    return by_ip


def _index_first_events_by_day(
    events_devices: list,
    *,
    start: date,
    end: date,
) -> dict[str, dict[str, dict]]:
    start_s = start.isoformat()
    end_s = end.isoformat()
    result: dict[str, dict[str, dict]] = {}
    for dev in events_devices:
        for rec in (dev.get("records") or []):
            employee_no = (rec.get("person_id") or "").strip()
            if not employee_no:
                continue
            dt = _parse_event_dt(rec.get("time"))
            if not dt:
                continue
            day_key = dt.date().isoformat()
            if day_key < start_s or day_key > end_s:
                continue
            day_bucket = result.setdefault(day_key, {})
            prev = day_bucket.get(employee_no)
            if not prev:
                day_bucket[employee_no] = {"dt": dt, "last_dt": dt, "record": rec}
                continue
            if dt < prev["dt"]:
                prev["dt"] = dt
                prev["record"] = rec
            if dt > prev.get("last_dt", prev["dt"]):
                prev["last_dt"] = dt
    return result


def _build_range_report_items(
    *,
    start: date,
    end: date,
    workday: dict,
    roster_by_employee_no: dict[str, dict],
    mapping_by_employee_no: dict[str, dict],
    app_users_by_id: dict,
    first_events_by_day: dict[str, dict[str, dict]],
    explanations: list,
) -> list[dict]:
    start_s = start.isoformat()
    end_s = end.isoformat()
    explanation_by_key: dict[str, dict] = {}
    for x in explanations:
        day_str = (x.get("day") or "").strip()
        employee_no = (x.get("camera_employee_no") or "").strip()
        status = (x.get("status") or "").strip().lower()
        if not day_str or not employee_no or status not in {"late", "absent"}:
            continue
        if day_str < start_s or day_str > end_s:
            continue
        explanation_by_key[f"{day_str}|{employee_no}|{status}"] = x

    items: list[dict] = []
    for day in _iter_dates(start, end):
        day_str = day.isoformat()
        late_border = _late_border_dt(day, workday)
        first_by_emp = first_events_by_day.get(day_str, {})

        for employee_no, user in roster_by_employee_no.items():
            mapping = mapping_by_employee_no.get(employee_no)
            uid = mapping.get("app_user_id") if mapping else None
            if uid is None:
                continue

            app_user = app_users_by_id.get(uid) or {}
            display_name = (
                app_user.get("display_name")
                or app_user.get("email")
                or user.get("camera_name")
                or f"Hikvision #{employee_no}"
            )

            first = first_by_emp.get(employee_no)
            if not first:
                status = "absent"
                first_time = None
            else:
                first_dt = first["dt"]
                first_time = first_dt.isoformat()
                status = "late" if first_dt.replace(tzinfo=None) > late_border else "present_on_time"

            if status not in {"late", "absent"}:
                continue

            explanation = explanation_by_key.get(f"{day_str}|{employee_no}|{status}")
            explanation_file_path = (explanation or {}).get("explanation_file_path")
            explanation_file_url = (
                f"/api/v1/media/{explanation_file_path}" if explanation_file_path else None
            )
            items.append(
                {
                    "date": day_str,
                    "app_user_id": uid,
                    "status": status,
                    "first_event_time": first_time,
                    "camera_employee_no": employee_no,
                    "display_name": display_name,
                    "explanation_text": (explanation or {}).get("explanation_text"),
                    "explanation_file_url": explanation_file_url,
                }
            )
    return items


async def _fetch_attendance_events_for_range(
    client: httpx.AsyncClient,
    base: str,
    allowed: list[str],
    start: date,
    end: date,
    *,
    chunk_days: int = 31,
    max_records_per_device: int = 5000,
) -> list:
    by_ip: dict = {}
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=chunk_days - 1), end)
        params = {
            "date_from": chunk_start.isoformat(),
            "date_to": chunk_end.isoformat(),
            "max_records_per_device": max_records_per_device,
        }
        if allowed:
            params["camera_ip"] = ",".join(allowed)
        r = await client.get(f"{base}/hikvision/attendance", params=params)
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
        _merge_attendance_device_batches(by_ip, r.json() or [])
        chunk_start = chunk_end + timedelta(days=1)
    return list(by_ip.values())


async def _fetch_hikvision_users_devices(
    client: httpx.AsyncClient,
    base: str,
    params: dict,
) -> list:
    cache_key = str(sorted((params or {}).items()))
    now = time_module.monotonic()
    cached = _hikvision_users_cache
    if (
        cached["payload"] is not None
        and cached["key"] == cache_key
        and now < cached["expires_at"]
    ):
        return cached["payload"]

    r = await client.get(f"{base}/hikvision/users", params=params)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    payload = r.json() or []
    _hikvision_users_cache.update(
        {
            "key": cache_key,
            "payload": payload,
            "expires_at": now + _HIKVISION_USERS_CACHE_TTL_SEC,
        }
    )
    return payload


@router.get("/hikvision/attendance")
async def get_hikvision_attendance(
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    max_records_per_device: int = Query(500, ge=1, le=5000),
    person_id: Optional[str] = Query(None),
    name: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    checkpoint: Optional[str] = Query(None),
    attendance_status: Optional[str] = Query(None),
    _: dict = Depends(get_current_user),
):

    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    allowed = _allowed_camera_ips()
    params = {
        "date_from": date_from,
        "date_to": date_to,
        "max_records_per_device": max_records_per_device,
        "person_id": person_id,
        "name": name,
        "department": department,
        "checkpoint": checkpoint,
        "attendance_status": attendance_status,
    }
    if allowed:
        params["camera_ip"] = ",".join(allowed)
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.get(f"{base}/hikvision/attendance", params=params)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router.get("/hikvision/users")
async def get_hikvision_users(
    max_users_per_device: int = Query(2000, ge=1, le=20000),
    name: Optional[str] = Query(None),
    employee_no: Optional[str] = Query(None),
    _: dict = Depends(get_current_user),
):

    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    allowed = _allowed_camera_ips()
    params = {
        "max_users_per_device": max_users_per_device,
        "name": name,
        "employee_no": employee_no,
    }
    if allowed:
        params["camera_ip"] = ",".join(allowed)
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.get(f"{base}/hikvision/users", params=params)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router.get("/hikvision/mappings")
async def list_hikvision_mappings(_: dict = Depends(get_current_user)):
    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(f"{base}/hikvision/mappings")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router.put("/hikvision/mappings")
async def upsert_hikvision_mapping(
    body: HikvisionMappingUpsertBody,
    _: dict = Depends(get_current_user),
):
    user = _
    role = (user.get("role") or "").strip()
    if role not in ROLES_CAN_MANAGE_HIKVISION_MAPPINGS:
        raise HTTPException(
            status_code=403,
            detail="Only administrators, partner or office manager can manage Hikvision mappings",
        )

    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.put(
                f"{base}/hikvision/mappings",
                json=body.model_dump(exclude_none=True),
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    schedule_refresh()
    return r.json()


@router.delete("/hikvision/mappings/{camera_employee_no}")
async def delete_hikvision_mapping(
    camera_employee_no: str,
    _: dict = Depends(get_current_user),
):
    user = _
    role = (user.get("role") or "").strip()
    if role not in ROLES_CAN_MANAGE_HIKVISION_MAPPINGS:
        raise HTTPException(
            status_code=403,
            detail="Only administrators, partner or office manager can manage Hikvision mappings",
        )

    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.delete(f"{base}/hikvision/mappings/{camera_employee_no}")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    schedule_refresh()
    return r.json()


@router.get("/hikvision/ingest/status")
async def get_camera_ingest_status(_: dict = Depends(get_current_user)):
    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(f"{base}/hikvision/ingest/status")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router.post("/hikvision/ingest/backfill")
async def trigger_camera_ingest_backfill(
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    year: Optional[int] = Query(None),
    _: dict = Depends(get_current_user),
):
    _require_camera_data_manager(_)
    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    # httpx sends None as an empty value ("year="), which the service rejects with 422 —
    # forward only what was actually given.
    params = {
        key: value
        for key, value in (("date_from", date_from), ("date_to", date_to), ("year", year))
        if value is not None and value != ""
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(f"{base}/hikvision/ingest/backfill", params=params)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router.post("/hikvision/ingest/import-csv")
async def import_camera_transaction_csv(
    file: UploadFile = File(...),
    camera_ip: Optional[str] = Query(None),
    _: dict = Depends(get_current_user),
):
    """Proxy: load historical Transaction CSV into attendance_camera_events."""
    _require_camera_data_manager(_)
    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    params = {}
    if (camera_ip or "").strip():
        params["camera_ip"] = camera_ip.strip()
    content = await file.read()
    files = {
        "file": (
            file.filename or "upload.csv",
            content,
            file.content_type or "text/csv",
        )
    }
    try:
        async with httpx.AsyncClient(timeout=300.0) as client:
            r = await client.post(
                f"{base}/hikvision/ingest/import-csv",
                params=params,
                files=files,
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "CSV import failed")
    return r.json()


ROLES_CAN_EXPLAIN = ROLES_CAN_MANAGE_HIKVISION_MAPPINGS | {"Сотрудник"}


async def _explanation_owner_id(user: dict, camera_employee_no: str, app_user_id: Optional[int]) -> Optional[int]:
    """Managers may file for anyone; everyone else only for the camera number bound to themselves."""
    role = (user.get("role") or "").strip()
    if role not in ROLES_CAN_EXPLAIN:
        raise HTTPException(status_code=403, detail="Role is not allowed to submit explanations")
    if role in ROLES_CAN_MANAGE_HIKVISION_MAPPINGS:
        return app_user_id
    base = (get_settings().attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(f"{base}/hikvision/mappings")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Attendance service error")
    me = int(user["id"])
    emp_no = (camera_employee_no or "").strip()
    bound = any(
        str(m.get("camera_employee_no") or "").strip() == emp_no and int(m.get("app_user_id") or 0) == me
        for m in (r.json() or [])
        if isinstance(m, dict)
    )
    if not emp_no or not bound:
        raise HTTPException(status_code=403, detail="Объяснительную можно подать только за себя")
    return me


@router.get("/explanations")
async def list_attendance_explanations(
    day: Optional[str] = Query(None),
    app_user_id: Optional[int] = Query(None),
    camera_employee_no: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    _: dict = Depends(get_current_user),
):
    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    params = {
        "day": day,
        "app_user_id": app_user_id,
        "camera_employee_no": camera_employee_no,
        "status": status,
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(f"{base}/hikvision/explanations", params=params)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router.put("/explanations")
async def upsert_attendance_explanation(
    body: AttendanceExplanationUpsertBody,
    _: dict = Depends(get_current_user),
):
    body.app_user_id = await _explanation_owner_id(_, body.camera_employee_no, body.app_user_id)

    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.put(
                f"{base}/hikvision/explanations",
                json=body.model_dump(exclude_none=True),
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router.post("/explanations/upload")
async def upload_attendance_explanation_photo(
    day: str = Form(...),
    camera_employee_no: str = Form(...),
    status: str = Form(...),
    app_user_id: Optional[int] = Form(None),
    file: UploadFile = File(...),
    _: dict = Depends(get_current_user),
):
    app_user_id = await _explanation_owner_id(_, camera_employee_no, app_user_id)

    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")

    data = {
        "day": day,
        "camera_employee_no": camera_employee_no,
        "status": status,
    }
    if app_user_id is not None:
        data["app_user_id"] = str(app_user_id)
    files = {"file": (file.filename or "explanation.jpg", await file.read(), file.content_type or "application/octet-stream")}
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.post(
                f"{base}/hikvision/explanations/upload",
                data=data,
                files=files,
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router_compat.get("/hikvision/attendance")
async def get_hikvision_attendance_compat(
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    max_records_per_device: int = Query(500, ge=1, le=5000),
    person_id: Optional[str] = Query(None),
    name: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    checkpoint: Optional[str] = Query(None),
    attendance_status: Optional[str] = Query(None),
    _: dict = Depends(get_current_user),
):

    return await get_hikvision_attendance(
        date_from=date_from,
        date_to=date_to,
        max_records_per_device=max_records_per_device,
        person_id=person_id,
        name=name,
        department=department,
        checkpoint=checkpoint,
        attendance_status=attendance_status,
        _=_,
    )


@router.get("/settings/workday")
async def get_workday_settings(_: dict = Depends(get_current_user)):

    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{base}/settings/workday")
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()


@router.get("/report/daily")
async def get_daily_attendance_report(
    day: Optional[str] = Query(None, description="Дата отчёта в формате YYYY-MM-DD. По умолчанию сегодня."),
    _: dict = Depends(get_current_user),
):

    report_day = _parse_iso_date(day)
    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")

    allowed = _allowed_camera_ips()
    stored_params = {
        "date_from": report_day.isoformat(),
        "date_to": report_day.isoformat(),
    }
    if allowed:
        stored_params["camera_ip"] = ",".join(allowed)

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            workday_r, stored_r, mappings_r, explanations_r = await asyncio.gather(
                client.get(f"{base}/settings/workday"),
                client.get(f"{base}/hikvision/ingest/events", params=stored_params),
                client.get(f"{base}/hikvision/mappings"),
                client.get(
                    f"{base}/hikvision/explanations",
                    params={"day": report_day.isoformat()},
                ),
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")

    auth_headers = merge_upstream_headers({}) or {}
    app_users: list = []
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            users_r = await client.get(
                f"{settings.auth_service_url}/users",
                params={"include_archived": False},
                headers=auth_headers,
            )
        if users_r.status_code < 400:
            app_users = users_r.json() or []
    except httpx.RequestError:
        app_users = []

    if workday_r.status_code >= 400:
        raise HTTPException(status_code=workday_r.status_code, detail=workday_r.text or "Attendance service error")
    if mappings_r.status_code >= 400:
        raise HTTPException(status_code=mappings_r.status_code, detail=mappings_r.text or "Attendance service error")
    if explanations_r.status_code >= 400:
        raise HTTPException(status_code=explanations_r.status_code, detail=explanations_r.text or "Attendance service error")

    events_source = "db"
    events_devices: list = []
    if stored_r.status_code < 400:
        events_devices = stored_r.json() or []
    stored_count = sum(len(dev.get("records") or []) for dev in events_devices)
    stored_ips = camera_ips_with_records(events_devices)
    missing_cameras = [ip for ip in allowed if ip not in stored_ips]

    mappings = mappings_r.json() or []
    roster_probe = build_range_roster_from_mappings(mappings)
    indexed_probe = index_first_events_by_day(events_devices, start=report_day, end=report_day)
    probe_day = indexed_probe.get(report_day.isoformat(), {})
    stored_matches_roster = any(
        lookup_first_event(probe_day, emp, (row or {}).get("camera_name"))
        for emp, row in roster_probe.items()
    )
    # Live fill:
    # - today/future: also refill when a door terminal is missing from DB
    # - past days: trust DB (CSV/history); cameras often lack old logs and live calls break the UI
    is_historical = report_day < _office_today()
    if is_historical:
        need_live = stored_count == 0 or (bool(roster_probe) and not stored_matches_roster)
    else:
        need_live = (
            stored_count == 0
            or bool(missing_cameras)
            or (bool(roster_probe) and not stored_matches_roster)
        )

    if need_live:
        attendance_params = {
            "date_from": report_day.isoformat(),
            "date_to": report_day.isoformat(),
            "max_records_per_device": 5000,
        }
        if allowed:
            attendance_params["camera_ip"] = ",".join(allowed)
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                events_r = await client.get(f"{base}/hikvision/attendance", params=attendance_params)
        except httpx.RequestError:
            if stored_count == 0:
                raise HTTPException(status_code=503, detail="Attendance service unavailable")
            events_r = None
        if events_r is not None and events_r.status_code >= 400:
            if stored_count == 0:
                raise HTTPException(status_code=events_r.status_code, detail=events_r.text or "Attendance service error")
        elif events_r is not None:
            live_devices = events_r.json() or []
            live_count = sum(len(dev.get("records") or []) for dev in live_devices)
            if live_count or stored_count == 0:
                events_devices = merge_camera_event_devices(events_devices, live_devices)
                live_ips = camera_ips_with_records(live_devices)
                if stored_count == 0:
                    events_source = "live"
                elif live_ips and stored_ips and live_ips != stored_ips:
                    events_source = "mixed"
                else:
                    events_source = "live"

    app_users_by_id = {u.get("id"): u for u in app_users if u.get("id") is not None}
    workday = workday_r.json() or {}
    mapping_by_employee_no = {
        (m.get("camera_employee_no") or "").strip(): m
        for m in mappings
        if (m.get("camera_employee_no") or "").strip()
    }
    explanations = explanations_r.json() or []

    roster_by_employee_no = build_range_roster_from_mappings(mappings)
    enrich_roster_from_events(roster_by_employee_no, events_devices)

    first_events_by_day = index_first_events_by_day(
        events_devices,
        start=report_day,
        end=report_day,
    )
    first_events_for_day = first_events_by_day.get(report_day.isoformat(), {})
    items, counts, late_border_dt = build_daily_report_items(
        report_day,
        workday=workday,
        roster_by_employee_no=roster_by_employee_no,
        mapping_by_employee_no=mapping_by_employee_no,
        app_users_by_id=app_users_by_id,
        first_events_for_day=first_events_for_day,
        explanations_for_day=explanations,
    )

    flat_events: list[dict] = []
    for dev in events_devices:
        for rec in (dev.get("records") or []):
            item = dict(rec)
            item["camera_ip"] = dev.get("camera_ip")
            emp = (rec.get("person_id") or "").strip()
            mapping = mapping_by_employee_no.get(emp)
            if mapping and mapping.get("app_user_id") is not None:
                item["mapped_app_user_id"] = mapping.get("app_user_id")
            flat_events.append(item)

    unmapped_events = [e for e in flat_events if not e.get("mapped_app_user_id")]

    return {
        "date": report_day.isoformat(),
        "events_source": events_source,
        "workday": {
            "workday_start": workday.get("workday_start"),
            "workday_end": workday.get("workday_end"),
            "late_threshold_minutes": workday.get("late_threshold_minutes"),
            "daily_hours_norm": workday.get("daily_hours_norm"),
            "late_border_time": late_border_dt.time().isoformat(),
        },
        "summary": {
            "total_tracked_users": len(items),
            "present_on_time": counts["present_on_time"],
            "late": counts["late"],
            "absent": counts["absent"],
            "unmapped_events": len(unmapped_events),
        },
        "items": items,
        "unmapped_events": unmapped_events,
    }


@router.get("/report/period")
async def get_period_attendance_report(
    date_from: str = Query(..., description="YYYY-MM-DD"),
    date_to: str = Query(..., description="YYYY-MM-DD"),
    app_user_id: Optional[int] = Query(None, description="Filter by mapped app user id"),
    _: dict = Depends(get_current_user),
):
    """Day-by-day attendance rows for a period (DB-backed). Optional single-employee filter."""
    start = _parse_required_iso_date(date_from, field_name="date_from")
    end = _parse_required_iso_date(date_to, field_name="date_to")
    try:
        days = iter_dates_inclusive(start, end)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if len(days) > 366:
        raise HTTPException(status_code=400, detail="Period too long (max 366 days)")

    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")

    allowed = _allowed_camera_ips()
    stored_params: dict[str, str] = {
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
    }
    if allowed:
        stored_params["camera_ip"] = ",".join(allowed)

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            workday_r, mappings_r, explanations_r = await asyncio.gather(
                client.get(f"{base}/settings/workday"),
                client.get(f"{base}/hikvision/mappings"),
                client.get(f"{base}/hikvision/explanations"),
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")

    for label, resp in (("workday", workday_r), ("mappings", mappings_r), ("explanations", explanations_r)):
        if resp.status_code >= 400:
            raise HTTPException(status_code=resp.status_code, detail=resp.text or f"{label} error")

    workday = workday_r.json() or {}
    mappings = mappings_r.json() or []
    explanations_all = explanations_r.json() or []
    mapping_by_employee_no = {
        (m.get("camera_employee_no") or "").strip(): m
        for m in mappings
        if (m.get("camera_employee_no") or "").strip()
    }
    roster_by_employee_no = build_range_roster_from_mappings(mappings)

    if app_user_id is not None:
        keep_emp = {
            emp
            for emp, m in mapping_by_employee_no.items()
            if m.get("app_user_id") == app_user_id
        }
        roster_by_employee_no = {
            emp: row for emp, row in roster_by_employee_no.items() if emp in keep_emp
        }
        if not roster_by_employee_no and not keep_emp:
            pass
        elif not roster_by_employee_no:
            return {
                "date_from": start.isoformat(),
                "date_to": end.isoformat(),
                "app_user_id": app_user_id,
                "events_source": "db",
                "items": [],
            }
        if len(keep_emp) == 1:
            stored_params["person_id"] = next(iter(keep_emp))

    app_users: list = []
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            stored_r, users_r = await asyncio.gather(
                client.get(f"{base}/hikvision/ingest/events", params=stored_params),
                client.get(
                    f"{settings.auth_service_url}/users",
                    params={"include_archived": False},
                    headers=merge_upstream_headers({}) or {},
                ),
            )
        if users_r.status_code < 400:
            app_users = users_r.json() or []
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Upstream service unavailable")

    if stored_r.status_code >= 400:
        raise HTTPException(status_code=stored_r.status_code, detail=stored_r.text or "events error")

    events_devices = stored_r.json() or []
    app_users_by_id = {u.get("id"): u for u in app_users if u.get("id") is not None}
    stored_ips = camera_ips_with_records(events_devices)
    missing_cameras = [ip for ip in allowed if ip not in stored_ips]
    period_index = index_first_events_by_day(events_devices, start=start, end=end)
    period_has_punch = any(
        lookup_first_event(period_index.get(day.isoformat(), {}), emp, (row or {}).get("camera_name"))
        for day in days
        for emp, row in roster_by_employee_no.items()
    )
    is_historical = end < _office_today()
    stored_event_count = sum(len(dev.get("records") or []) for dev in events_devices)
    if is_historical:
        need_live = stored_event_count == 0 or (bool(roster_by_employee_no) and not period_has_punch)
    else:
        need_live = (bool(roster_by_employee_no) and not period_has_punch) or bool(missing_cameras)
    if need_live:
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                live_devices = await fetch_attendance_events_for_range(
                    client, base, allowed, start, end,
                )
            live_count = sum(len(dev.get("records") or []) for dev in live_devices)
            if live_count:
                events_devices = merge_camera_event_devices(events_devices, live_devices)
        except (httpx.RequestError, HTTPException):
            pass
    enrich_roster_from_events(roster_by_employee_no, events_devices)

    first_events_by_day = index_first_events_by_day(events_devices, start=start, end=end)
    explanations_by_day: dict[str, list] = {}
    for x in explanations_all:
        day_str = (x.get("day") or "").strip()
        if day_str:
            explanations_by_day.setdefault(day_str, []).append(x)

    items: list[dict] = []
    for day in days:
        day_str = day.isoformat()
        day_items, _, _ = build_daily_report_items(
            day,
            workday=workday,
            roster_by_employee_no=roster_by_employee_no,
            mapping_by_employee_no=mapping_by_employee_no,
            app_users_by_id=app_users_by_id,
            first_events_for_day=first_events_by_day.get(day_str, {}),
            explanations_for_day=explanations_by_day.get(day_str, []),
        )
        for it in day_items:
            if app_user_id is not None and it.get("app_user_id") != app_user_id:
                continue
            if app_user_id is None and not it.get("is_mapped") and it.get("status") == "absent":
                continue
            items.append({"date": day_str, **it})

    return {
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        "app_user_id": app_user_id,
        "events_source": "db",
        "workday": {
            "workday_start": workday.get("workday_start"),
            "workday_end": workday.get("workday_end"),
            "late_threshold_minutes": workday.get("late_threshold_minutes"),
            "daily_hours_norm": workday.get("daily_hours_norm"),
        },
        "items": items,
    }


@router.get("/report/range")
async def get_attendance_range_report(
    date_from: str = Query(..., description="Дата начала в формате YYYY-MM-DD"),
    date_to: str = Query(..., description="Дата конца в формате YYYY-MM-DD"),
    _: dict = Depends(get_current_user),
):
    user = _
    _require_attendance_range_access(user)
    start = _parse_required_iso_date(date_from, field_name="date_from")
    end = _parse_required_iso_date(date_to, field_name="date_to")
    _iter_dates(start, end)

    cached = try_get_snapshot_response(start, end)
    if cached is not None:
        return cached

    schedule_refresh()
    auth_headers = merge_upstream_headers({}) or {}
    items = await fetch_attendance_range_items(start, end, auth_headers=auth_headers)
    return {
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        "items": items,
        "snapshot": {"status": "live", "stale": False},
    }


@router.post("/report/range/refresh")
async def refresh_attendance_range_snapshot(
    _: dict = Depends(get_current_user),
):
    user = _
    _require_attendance_range_access(user)
    schedule_refresh()
    await refresh_snapshot()
    today = date.today()
    cached = try_get_snapshot_response(date(today.year, 1, 1), today)
    return {
        "ok": True,
        "snapshot": (cached or {}).get("snapshot"),
    }


@router.patch("/settings/workday")
async def update_workday_settings(
    body: WorkdaySettingsUpdateBody,
    _: dict = Depends(get_current_user),
):

    user = _
    role = (user.get("role") or "").strip()
    if role not in ROLES_CAN_UPDATE_WORKDAY_SETTINGS:
        raise HTTPException(
            status_code=403,
            detail="Нет прав на изменение настроек рабочего дня (нужна роль администратора, партнёра, IT отдела или офис-менеджера).",
        )
    settings = get_settings()
    base = (settings.attendance_service_url or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Attendance service not configured")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.patch(
                f"{base}/settings/workday",
                json=body.model_dump(mode="json", exclude_none=True),
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Attendance service unavailable")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Attendance service error")
    return r.json()
