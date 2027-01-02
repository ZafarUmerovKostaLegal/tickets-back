

import json
from datetime import date
from decimal import Decimal
from typing import Literal, Optional

import httpx
from fastapi import APIRouter, Body, Depends, File, Header, HTTPException, Query, Request, UploadFile, status
from starlette.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from application.time_tracking_self_user import (
    UserUpsertBody,
    build_self_time_tracking_user_upsert_payload,
)
from infrastructure.config import get_settings
from infrastructure.upstream_auth_context import get_incoming_authorization, merge_upstream_headers
from infrastructure.upstream_http import (
    raise_for_upstream_status,
    send_upstream_request,
    service_base_url,
)
from presentation.schemas.time_manager_client_contacts import (
    TimeManagerClientContactCreateBody,
    TimeManagerClientContactPatchBody,
)
from presentation.schemas.time_manager_clients import (
    TimeManagerClientCreateBody,
    TimeManagerClientPatchBody,
)
from presentation.schemas.time_manager_client_expense_categories import (
    TimeManagerClientExpenseCategoryCreateBody,
    TimeManagerClientExpenseCategoryPatchBody,
)
from presentation.schemas.time_manager_client_projects import (
    TimeManagerClientProjectCreateBody,
    TimeManagerClientProjectPatchBody,
)
from presentation.schemas.time_manager_client_tasks import (
    TimeManagerClientTaskCreateBody,
    TimeManagerClientTaskPatchBody,
)
from presentation.schemas.time_tracking_teams import (
    TimeTrackingTeamCreateBody,
    TimeTrackingTeamPatchBody,
)

from backend_common.tt_position_access import user_has_tt_full_ops_no_reports
from presentation.routes.time_tracking_hourly_proxy import (
    HourlyRateChangeFromBody,
    HourlyRateCreateBody,
    HourlyRatePatchBody,
    get_current_user,
    hourly_rates_change_from_gateway,
    hourly_rates_create_gateway,
    hourly_rates_delete_gateway,
    hourly_rates_get_gateway,
    hourly_rates_list_gateway,
    hourly_rates_patch_gateway,
)
from presentation.time_tracking_user_provision import (
    provision_time_tracking_users_for_project_members,
)
from presentation.routes.time_tracking_te_proxy import (
    ProjectAccessPutBody,
    TimeEntryCreateBody,
    TimeEntryDeleteBody,
    TimeEntryEditUnlockBody,
    TimeEntryPatchBody,
    project_access_get_gateway,
    project_access_put_gateway,
    time_entries_create_gateway,
    time_entries_delete_gateway,
    time_entries_get_gateway,
    time_entries_list_gateway,
    time_entries_patch_gateway,
    time_entry_edit_unlock_gateway,
)
from backend_common.org_access import user_role_allowed

router = APIRouter(prefix="/api/v1/time-tracking", tags=["time_tracking"])


class ProjectScopeDefinitionBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    color: str = Field(..., min_length=7, max_length=7)
    description: str = Field(..., min_length=1, max_length=1000)


def _time_tracking_base_url() -> str:
    return service_base_url(get_settings().time_tracking_service_url, "Time tracking")


async def _tt_request(
    method: str,
    path: str,
    *,
    timeout: float = 10.0,
    **kwargs,
) -> httpx.Response:
    base = _time_tracking_base_url()
    if not path.startswith("/"):
        path = "/" + path
    headers = merge_upstream_headers(dict(kwargs.pop("headers", None) or {}))
    return await send_upstream_request(
        method,
        f"{base}{path}",
        timeout=timeout,
        unavailable_status=503,
        unavailable_detail="Time tracking service unavailable",
        headers=headers,
        **kwargs,
    )


async def _tt_json(
    method: str,
    path: str,
    *,
    timeout: float = 10.0,
    **kwargs,
):
    response = await _tt_request(method, path, timeout=timeout, **kwargs)
    raise_for_upstream_status(response, "Time tracking service error")
    if response.status_code in (204, 205) or not response.content:
        return None
    return response.json()


def _alias_free_payload(body: BaseModel, label: str, *, exclude_unset: bool = False) -> dict:
    try:
        return json.loads(body.model_dump_json(by_alias=False, exclude_unset=exclude_unset))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"Invalid {label} payload: {exc}") from exc


def _can_view_tt(user: dict) -> bool:
    if user_has_tt_full_ops_no_reports(user):
        return True
    return user_role_allowed(user, {
        "Главный администратор",
        "Администратор",
        "Партнер",
        "IT отдел",
        "Офис менеджер",
    })


def _can_manage_tt(user: dict) -> bool:
    if user_has_tt_full_ops_no_reports(user):
        return True
    return user_role_allowed(user, {"Главный администратор", "Администратор", "Партнер"})


def _can_view_tt_reports(user: dict) -> bool:
    if user_has_tt_full_ops_no_reports(user):
        return False
    return _can_view_tt(user)


def require_view_role(user: dict = Depends(get_current_user)):
    if not _can_view_tt(user):
        raise HTTPException(
            status_code=403,
            detail="Only administrators and office managers can view time tracking users",
        )
    return user


def require_invoice_role(user: dict = Depends(get_current_user)):
    if not _can_manage_tt(user):
        raise HTTPException(
            status_code=403,
            detail="Счета доступны только партнёрам, администраторам и бухгалтерии",
        )
    return user


def require_manage_role(user: dict = Depends(get_current_user)):
    if not _can_manage_tt(user):
        raise HTTPException(
            status_code=403,
            detail="Only administrators can update or delete time tracking users",
        )
    return user


def require_reports_view_role(user: dict = Depends(get_current_user)):
    if not _can_view_tt_reports(user):
        raise HTTPException(
            status_code=403,
            detail="Отчётность недоступна для вашей должности",
        )
    return user


def _time_tracking_role(user: dict) -> str:
    return (user.get("time_tracking_role") or user.get("timeTrackingRole") or "").strip()


def require_client_contacts_view(user: dict = Depends(get_current_user)):
    """Контакты клиентов: TT user/manager или админ/офис (как на странице «Контакты»)."""
    tt = _time_tracking_role(user)
    if tt in {"user", "manager"}:
        return user
    if _can_view_tt(user):
        return user
    raise HTTPException(
        status_code=403,
        detail="Доступ к контактам клиентов только для ролей учёта времени user/manager или администраторов",
    )


async def _fetch_time_tracking_user_role(auth_user_id: int) -> str | None:

    r = await _tt_request("GET", f"/users/{auth_user_id}", timeout=10.0)
    if r.status_code == 404:
        return None
    raise_for_upstream_status(r, "Time tracking service error")
    data = r.json()
    role = (data.get("role") or "").strip()
    return role or None


async def require_view_project_access(
    auth_user_id: int,
    user: dict = Depends(get_current_user),
):
    my_id = user.get("id")
    if my_id is not None and int(my_id) == auth_user_id:
        return user
    if _can_view_tt(user):
        return user
    if my_id is None:
        raise HTTPException(status_code=403, detail="Недостаточно прав")
    tt_role = await _fetch_time_tracking_user_role(int(my_id))
    if tt_role == "manager":
        scope = await _tt_managed_scope_user_ids(int(my_id))
        if auth_user_id in scope:
            return user
        raise HTTPException(
            status_code=403,
            detail="Менеджер учёта времени видит доступ к проектам только у сотрудников с общими проектами",
        )
    raise HTTPException(
        status_code=403,
        detail="Недостаточно прав для просмотра доступа к проектам",
    )


async def require_manage_project_access(
    auth_user_id: int,
    user: dict = Depends(get_current_user),
):
    if _can_manage_tt(user):
        return user
    my_id = user.get("id")
    if my_id is None:
        raise HTTPException(status_code=403, detail="Недостаточно прав")
    tt_role = await _fetch_time_tracking_user_role(int(my_id))
    if tt_role == "manager":
        scope = await _tt_managed_scope_user_ids(int(my_id))
        if auth_user_id in scope:
            return user
        raise HTTPException(
            status_code=403,
            detail="Менеджер может настраивать доступ к проектам только сотрудникам с общими проектами",
        )
    raise HTTPException(
        status_code=403,
        detail="Недостаточно прав для настройки доступа к проектам",
    )


_VIEW_ROLES_TIME_ENTRIES = {
    "Главный администратор",
    "Администратор",
    "Партнер",
    "IT отдел",
    "Офис менеджер",
}

_MANAGE_ROLES_TIME_ENTRIES = {"Главный администратор", "Администратор", "Партнер"}


def _current_auth_user_id(user: dict) -> int:
    uid = user.get("id")
    if uid is None:
        raise HTTPException(status_code=403, detail="В токене нет id пользователя")
    return int(uid)


async def _tt_managed_scope_user_ids(manager_auth_user_id: int) -> set[int]:

    r = await _tt_request("GET", f"/users/managed-scope/{manager_auth_user_id}", timeout=15.0)
    if r.status_code >= 400:
        return {int(manager_auth_user_id)}
    try:
        data = r.json()
    except (TypeError, ValueError):
        return {int(manager_auth_user_id)}
    if not isinstance(data, list):
        return {int(manager_auth_user_id)}
    out: set[int] = set()
    for u in data:
        if not isinstance(u, dict):
            continue
        try:
            out.add(int(u.get("id")))
        except (TypeError, ValueError):
            continue
    if not out:
        out.add(int(manager_auth_user_id))
    return out


async def require_view_time_tracking_user_directory(user: dict = Depends(get_current_user)):
                                                    
    return user


async def require_time_entry_read(
    auth_user_id: int,
    user: dict = Depends(get_current_user),
):

    if _current_auth_user_id(user) == auth_user_id:
        return user
    if _can_view_tt(user):
        return user
    tt_role = await _fetch_time_tracking_user_role(_current_auth_user_id(user))
    if tt_role == "manager":
        scope = await _tt_managed_scope_user_ids(_current_auth_user_id(user))
        if auth_user_id in scope:
            return user
        raise HTTPException(
            status_code=403,
            detail="Менеджер учёта времени видит записи только сотрудников с общими проектами доступа",
        )
    raise HTTPException(
        status_code=403,
        detail="Можно просматривать только свои записи времени либо нужна роль офиса или менеджера учёта времени",
    )


async def require_time_entry_write(
    auth_user_id: int,
    user: dict = Depends(get_current_user),
):

    if _current_auth_user_id(user) == auth_user_id:
        return user
    if _can_manage_tt(user):
        return user
    tt_role = await _fetch_time_tracking_user_role(_current_auth_user_id(user))
    if tt_role == "manager":
        scope = await _tt_managed_scope_user_ids(_current_auth_user_id(user))
        if auth_user_id in scope:
            return user
        raise HTTPException(
            status_code=403,
            detail="Менеджер учёта времени может менять записи только сотрудников с общими проектами доступа",
        )
    raise HTTPException(
        status_code=403,
        detail="Можно изменять только свои записи времени либо нужны права администратора или менеджера учёта времени",
    )


async def require_grant_time_entry_unlock(
    auth_user_id: int,
    user: dict = Depends(get_current_user),
):

    rid = _current_auth_user_id(user)
    if rid == auth_user_id and not _can_manage_tt(user):
        raise HTTPException(
            status_code=403,
            detail="Разблокировку может выдать только менеджер или администратор",
        )
    return await require_time_entry_write(auth_user_id, user)


class ManualTimeTrackingUserCreateBody(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    display_name: str = Field(..., min_length=1, max_length=255, alias="displayName")
    email: Optional[str] = Field(None, max_length=255)
    position: Optional[str] = Field(None, max_length=256)
    is_archived: bool = Field(False, alias="isArchived")
    weekly_capacity_hours: Optional[Decimal] = Field(None, alias="weeklyCapacityHours")


@router.get("/users/{auth_user_id}/hourly-rates")
async def list_hourly_rates(
    auth_user_id: int,
    kind: str = Query(..., description="billable | cost"),
    project_id: str | None = Query(
        None,
        alias="projectId",
        description="Ставки конкретного проекта; 'global' — только общие.",
    ),
    user: dict = Depends(get_current_user),
):
    return await hourly_rates_list_gateway(auth_user_id, kind, user, project_id=project_id)


@router.get("/users/{auth_user_id}/hourly-rates/{rate_id}")
async def get_hourly_rate(
    auth_user_id: int,
    rate_id: str,
    user: dict = Depends(get_current_user),
):
    return await hourly_rates_get_gateway(auth_user_id, rate_id, user)


@router.post("/users/{auth_user_id}/hourly-rates")
async def create_hourly_rate(
    auth_user_id: int,
    body: HourlyRateCreateBody,
    user: dict = Depends(get_current_user),
):
    return await hourly_rates_create_gateway(auth_user_id, body, user)


@router.post("/users/{auth_user_id}/hourly-rates/change-from")
async def change_hourly_rate_from(
    auth_user_id: int,
    body: HourlyRateChangeFromBody,
    user: dict = Depends(get_current_user),
):
    return await hourly_rates_change_from_gateway(auth_user_id, body, user)


@router.patch("/users/{auth_user_id}/hourly-rates/{rate_id}")
async def patch_hourly_rate(
    auth_user_id: int,
    rate_id: str,
    body: HourlyRatePatchBody,
    user: dict = Depends(get_current_user),
):
    return await hourly_rates_patch_gateway(auth_user_id, rate_id, body, user)


@router.delete("/users/{auth_user_id}/hourly-rates/{rate_id}")
async def delete_hourly_rate(
    auth_user_id: int,
    rate_id: str,
    user: dict = Depends(get_current_user),
):
    return await hourly_rates_delete_gateway(auth_user_id, rate_id, user)


@router.get("/team-workload")
async def proxy_team_workload(request: Request, _: dict = Depends(require_view_role)):
    return await _tt_json("GET", "/team-workload", timeout=20.0, params=request.query_params)


@router.get("/teams")
async def proxy_list_teams(
    include_archived: bool = Query(False, alias="includeArchived"),
    _: dict = Depends(require_view_role),
):
    qs = "?include_archived=true" if include_archived else ""
    return await _tt_json("GET", f"/teams{qs}")


@router.get("/teams/mine")
async def proxy_my_teams(_: dict = Depends(get_current_user)):
    """Teams the viewer leads or belongs to — open to every employee (Legal Hub)."""
    return await _tt_json("GET", "/teams/mine")


@router.get("/teams/mine/daily")
async def proxy_my_teams_daily(
    day: date = Query(..., alias="date"),
    _: dict = Depends(get_current_user),
):
    """Teammates' time entries for one day (Legal Hub daily statistics)."""
    return await _tt_json("GET", "/teams/mine/daily", timeout=20.0, params={"date": day.isoformat()})


@router.post("/teams", status_code=201)
async def proxy_create_team(
    body: TimeTrackingTeamCreateBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "team create")
    return await _tt_json("POST", "/teams", json=payload)


@router.patch("/teams/{team_id}")
async def proxy_patch_team(
    team_id: str,
    body: TimeTrackingTeamPatchBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "team patch", exclude_unset=True)
    return await _tt_json("PATCH", f"/teams/{team_id}", json=payload)


@router.delete("/teams/{team_id}", status_code=204)
async def proxy_delete_team(
    team_id: str,
    _: dict = Depends(require_manage_role),
):
    await _tt_json("DELETE", f"/teams/{team_id}")
    return None


@router.get("/firm-bank-profiles")
async def proxy_list_firm_bank_profiles(_: dict = Depends(require_view_role)):
    return await _tt_json("GET", "/firm-bank-profiles")


@router.post("/firm-bank-profiles", status_code=201)
async def proxy_create_firm_bank_profile(
    body: dict = Body(...),
    _: dict = Depends(require_manage_role),
):
    return await _tt_json("POST", "/firm-bank-profiles", json=body)


@router.put("/firm-bank-profiles/replace")
async def proxy_replace_firm_bank_profiles(
    body: dict = Body(...),
    _: dict = Depends(require_manage_role),
):
    return await _tt_json("PUT", "/firm-bank-profiles/replace", json=body)


@router.patch("/firm-bank-profiles/{profile_id}")
async def proxy_patch_firm_bank_profile(
    profile_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_manage_role),
):
    return await _tt_json("PATCH", f"/firm-bank-profiles/{profile_id}", json=body)


@router.post("/firm-bank-profiles/{profile_id}/set-default")
async def proxy_set_default_firm_bank_profile(
    profile_id: str,
    _: dict = Depends(require_manage_role),
):
    return await _tt_json("POST", f"/firm-bank-profiles/{profile_id}/set-default")


@router.delete("/firm-bank-profiles/{profile_id}", status_code=204)
async def proxy_delete_firm_bank_profile(
    profile_id: str,
    _: dict = Depends(require_manage_role),
):
    await _tt_json("DELETE", f"/firm-bank-profiles/{profile_id}")
    return None


@router.get("/statistics/labor/meta")
async def proxy_labor_statistics_meta(
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json("GET", "/statistics/labor/meta")


@router.get("/integrity/audit")
async def proxy_integrity_audit(
    _: dict = Depends(require_reports_view_role),
):
    """Read-only orphan counts — never mutates TT data."""
    return await _tt_json("GET", "/integrity/audit", timeout=60.0)


@router.get("/integrity/retention-dry-run")
async def proxy_retention_dry_run(
    _: dict = Depends(require_reports_view_role),
):
    """COUNT old archives/snapshots — never deletes."""
    return await _tt_json("GET", "/integrity/retention-dry-run", timeout=60.0)


@router.get("/statistics/labor")
async def proxy_labor_statistics(
    request: Request,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json("GET", "/statistics/labor", params=request.query_params, timeout=60.0)


@router.get("/statistics/labor/export")
async def proxy_labor_statistics_export(
    request: Request,
    _: dict = Depends(require_reports_view_role),
):
    r = await _tt_request(
        "GET",
        "/statistics/labor/export",
        params=request.query_params,
        timeout=120.0,
    )
    raise_for_upstream_status(r, "Time tracking service error")
    out_headers: dict[str, str] = {}
    if ct := r.headers.get("content-type"):
        out_headers["Content-Type"] = ct
    if cd := r.headers.get("content-disposition"):
        out_headers["Content-Disposition"] = cd
    return Response(content=r.content, status_code=r.status_code, headers=out_headers)


@router.get("/users/{auth_user_id}/time-entries")
async def proxy_list_time_entries(
    auth_user_id: int,
    request: Request,
    _: dict = Depends(require_time_entry_read),
):
    return await time_entries_list_gateway(auth_user_id, request)


@router.post("/users/{auth_user_id}/time-entries")
async def proxy_create_time_entry(
    auth_user_id: int,
    body: TimeEntryCreateBody,
    _: dict = Depends(require_time_entry_write),
):
    return await time_entries_create_gateway(auth_user_id, body)


@router.get("/users/{auth_user_id}/time-entries/{entry_id}")
async def proxy_get_time_entry(
    auth_user_id: int,
    entry_id: str,
    _: dict = Depends(require_time_entry_read),
):
    return await time_entries_get_gateway(auth_user_id, entry_id)


@router.patch("/users/{auth_user_id}/time-entries/{entry_id}")
async def proxy_patch_time_entry(
    auth_user_id: int,
    entry_id: str,
    body: TimeEntryPatchBody,
    _: dict = Depends(require_time_entry_write),
):
    return await time_entries_patch_gateway(auth_user_id, entry_id, body)


@router.delete(
    "/users/{auth_user_id}/time-entries/{entry_id}",
    responses={
        204: {"description": "Собственная запись удалена"},
        200: {"description": "Снятие с учёта чужой записи (менеджер)"},
    },
)
async def proxy_delete_time_entry(
    auth_user_id: int,
    entry_id: str,
    body: TimeEntryDeleteBody | None = Body(None),
    _: dict = Depends(require_time_entry_write),
):
    out = await time_entries_delete_gateway(auth_user_id, entry_id, body)
    if out is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return out


class WeeklySubmissionSubmitBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    work_date: Optional[date] = Field(None, alias="workDate")


@router.get("/users/{auth_user_id}/weekly-submissions")
async def proxy_list_weekly_submissions(
    auth_user_id: int,
    date_from: Optional[date] = Query(None, alias="from"),
    date_to: Optional[date] = Query(None, alias="to"),
    _: dict = Depends(require_time_entry_read),
):
    params: dict[str, str] = {}
    if date_from is not None:
        params["from"] = date_from.isoformat()
    if date_to is not None:
        params["to"] = date_to.isoformat()
    return await _tt_json(
        "GET",
        f"/users/{auth_user_id}/weekly-submissions",
        params=params or None,
        timeout=15.0,
    )


@router.post("/users/{auth_user_id}/weekly-submissions")
async def proxy_submit_weekly_time(
    auth_user_id: int,
    body: WeeklySubmissionSubmitBody | None = Body(None),
    _: dict = Depends(require_time_entry_write),
):
    payload = None
    if body is not None and body.work_date is not None:
        payload = {"workDate": body.work_date.isoformat()}
    return await _tt_json(
        "POST",
        f"/users/{auth_user_id}/weekly-submissions",
        json=payload,
        timeout=15.0,
    )


@router.post("/users/{auth_user_id}/time-entry-edit-unlock")
async def proxy_time_entry_edit_unlock(
    auth_user_id: int,
    body: TimeEntryEditUnlockBody,
    _: dict = Depends(require_grant_time_entry_unlock),
):
    return await time_entry_edit_unlock_gateway(auth_user_id, body)


@router.get("/users/{auth_user_id}/project-access")
async def proxy_get_project_access(
    auth_user_id: int,
    _: dict = Depends(require_view_project_access),
):
    return await project_access_get_gateway(auth_user_id)


@router.put("/users/{auth_user_id}/project-access")
async def proxy_put_project_access(
    auth_user_id: int,
    body: ProjectAccessPutBody,
    user: dict = Depends(require_manage_project_access),
):
    uid = user.get("id")
    if uid is None:
        raise HTTPException(status_code=403, detail="Недостаточно прав")
    return await project_access_put_gateway(
        auth_user_id,
        body,
        granted_by_auth_user_id=int(uid),
    )


@router.patch("/users/{auth_user_id}/transfer-without-project-access")
async def proxy_patch_transfer_without_project_access(
    auth_user_id: int,
    body: dict = Body(...),
    _: dict = Depends(require_manage_role),
):
    return await _tt_json(
        "PATCH",
        f"/users/{auth_user_id}/transfer-without-project-access",
        json=body,
        timeout=30.0,
    )


@router.patch("/users/{auth_user_id}/lifecycle-flags")
async def proxy_patch_lifecycle_flags(
    auth_user_id: int,
    body: dict = Body(...),
    _: dict = Depends(require_manage_role),
):
    return await _tt_json(
        "PATCH",
        f"/users/{auth_user_id}/lifecycle-flags",
        json=body,
        timeout=30.0,
    )


@router.patch("/users/{auth_user_id}/auth-profile")
async def proxy_patch_auth_profile(
    auth_user_id: int,
    body: dict = Body(...),
    _: dict = Depends(require_manage_role),
):
    return await _tt_json(
        "PATCH",
        f"/users/{auth_user_id}/auth-profile",
        json=body,
        timeout=30.0,
    )


@router.get("/users/partners")
async def list_partner_users(user: dict = Depends(require_view_time_tracking_user_directory)):

    if user_role_allowed(user, _VIEW_ROLES_TIME_ENTRIES):
        return await _tt_json("GET", "/users/partners")
    mid = _current_auth_user_id(user)
    tt_role = await _fetch_time_tracking_user_role(mid)
    if tt_role == "manager":
        return await _tt_json("GET", f"/users/managed-scope/{mid}/partners")
    return []


@router.get("/users")
async def list_users(user: dict = Depends(require_view_time_tracking_user_directory)):
    if user_role_allowed(user, _VIEW_ROLES_TIME_ENTRIES):
        return await _tt_json("GET", "/users")
    mid = _current_auth_user_id(user)
    tt_role = await _fetch_time_tracking_user_role(mid)
    if tt_role == "manager":
        return await _tt_json("GET", f"/users/managed-scope/{mid}")
    me = await _tt_json("GET", f"/users/{mid}")
    return [me] if isinstance(me, dict) else []


@router.get("/users/{auth_user_id:int}")
async def get_user(auth_user_id: int, user: dict = Depends(require_view_time_tracking_user_directory)):
    """One time-tracking user (also staff without a portal account): same visibility as the user list."""
    mid = _current_auth_user_id(user)
    if user_role_allowed(user, _VIEW_ROLES_TIME_ENTRIES) or auth_user_id == mid:
        return await _tt_json("GET", f"/users/{auth_user_id}")
    if await _fetch_time_tracking_user_role(mid) == "manager":
        scope = await _tt_json("GET", f"/users/managed-scope/{mid}")
        if isinstance(scope, list) and any(isinstance(row, dict) and row.get("id") == auth_user_id for row in scope):
            return await _tt_json("GET", f"/users/{auth_user_id}")
    raise HTTPException(status_code=403, detail="Нет доступа к этому пользователю учёта времени")


@router.post("/users")
async def upsert_user(
    body: UserUpsertBody,
    user: dict = Depends(get_current_user),
):
    if user_role_allowed(user, {"Главный администратор", "Администратор", "Партнер"}):
        payload = _alias_free_payload(body, "user upsert")
        return await _tt_json("POST", "/users", json=payload)

    if body.auth_user_id != _current_auth_user_id(user):
        raise HTTPException(
            status_code=403,
            detail="Синхронизировать в учёте времени другого пользователя могут только главный администратор, администратор или партнёр.",
        )

    payload = build_self_time_tracking_user_upsert_payload(user, body)
    return await _tt_json("POST", "/users", json=payload)


@router.post("/users/manual", status_code=201)
async def create_manual_time_tracking_user(
    body: ManualTimeTrackingUserCreateBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "manual tt user create")
    return await _tt_json("POST", "/users/manual", json=payload)


@router.get("/clients")
async def list_time_manager_clients(
    include_archived: bool = Query(False, alias="includeArchived"),
    limit: Optional[int] = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _: dict = Depends(require_view_time_tracking_user_directory),
):
    params: dict[str, str] = {
        "includeArchived": "true" if include_archived else "false",
    }
    if limit is not None:
        params["limit"] = str(limit)
        params["offset"] = str(offset)
    return await _tt_json("GET", "/clients", params=params)


@router.get("/clients/{client_id}/projects/{project_id}/tasks")
async def list_project_tasks(
    client_id: str,
    project_id: str,
    _: dict = Depends(require_view_time_tracking_user_directory),
):
    return await _tt_json("GET", f"/clients/{client_id}/projects/{project_id}/tasks")


@router.get("/clients/{client_id}/projects/{project_id}/tasks/{task_id}")
async def get_project_task(
    client_id: str,
    project_id: str,
    task_id: str,
    _: dict = Depends(require_view_time_tracking_user_directory),
):
    return await _tt_json("GET", f"/clients/{client_id}/projects/{project_id}/tasks/{task_id}")


@router.post("/clients/{client_id}/projects/{project_id}/tasks")
async def create_project_task(
    client_id: str,
    project_id: str,
    body: TimeManagerClientTaskCreateBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "task")
    return await _tt_json("POST", f"/clients/{client_id}/projects/{project_id}/tasks", json=payload)


@router.patch("/clients/{client_id}/projects/{project_id}/tasks/{task_id}")
async def patch_project_task(
    client_id: str,
    project_id: str,
    task_id: str,
    body: TimeManagerClientTaskPatchBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "task", exclude_unset=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No fields to update")
    return await _tt_json(
        "PATCH",
        f"/clients/{client_id}/projects/{project_id}/tasks/{task_id}",
        json=payload,
    )


@router.delete("/clients/{client_id}/projects/{project_id}/tasks/{task_id}", status_code=204)
async def delete_project_task(
    client_id: str,
    project_id: str,
    task_id: str,
    _: dict = Depends(require_manage_role),
):
    await _tt_json("DELETE", f"/clients/{client_id}/projects/{project_id}/tasks/{task_id}")
    return None


@router.get("/clients/{client_id}/contacts")
async def list_client_contacts_gateway(client_id: str, _: dict = Depends(require_client_contacts_view)):
    return await _tt_json("GET", f"/clients/{client_id}/contacts")


@router.get("/clients/{client_id}/contacts/{contact_id}")
async def get_client_contact_gateway(
    client_id: str,
    contact_id: str,
    _: dict = Depends(require_client_contacts_view),
):
    return await _tt_json("GET", f"/clients/{client_id}/contacts/{contact_id}")


@router.post("/clients/{client_id}/contacts")
async def create_client_contact_gateway(
    client_id: str,
    body: TimeManagerClientContactCreateBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "contact")
    return await _tt_json("POST", f"/clients/{client_id}/contacts", json=payload)


@router.patch("/clients/{client_id}/contacts/{contact_id}")
async def patch_client_contact_gateway(
    client_id: str,
    contact_id: str,
    body: TimeManagerClientContactPatchBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "contact", exclude_unset=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No fields to update")
    return await _tt_json("PATCH", f"/clients/{client_id}/contacts/{contact_id}", json=payload)


@router.delete("/clients/{client_id}/contacts/{contact_id}", status_code=204)
async def delete_client_contact_gateway(
    client_id: str,
    contact_id: str,
    _: dict = Depends(require_manage_role),
):
    await _tt_json("DELETE", f"/clients/{client_id}/contacts/{contact_id}")
    return None


@router.get("/clients/{client_id}/expense-categories")
async def list_client_expense_categories(
    client_id: str,
    include_archived: bool = Query(False, alias="includeArchived"),
    _: dict = Depends(require_view_role),
):
    return await _tt_json(
        "GET",
        f"/clients/{client_id}/expense-categories",
        params={"includeArchived": "true" if include_archived else "false"},
    )


@router.get("/clients/{client_id}/expense-categories/{category_id}")
async def get_client_expense_category(
    client_id: str,
    category_id: str,
    _: dict = Depends(require_view_role),
):
    return await _tt_json("GET", f"/clients/{client_id}/expense-categories/{category_id}")


@router.post("/clients/{client_id}/expense-categories")
async def create_client_expense_category(
    client_id: str,
    body: TimeManagerClientExpenseCategoryCreateBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "expense category")
    return await _tt_json("POST", f"/clients/{client_id}/expense-categories", json=payload)


@router.patch("/clients/{client_id}/expense-categories/{category_id}")
async def patch_client_expense_category(
    client_id: str,
    category_id: str,
    body: TimeManagerClientExpenseCategoryPatchBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "expense category", exclude_unset=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No fields to update")
    return await _tt_json(
        "PATCH",
        f"/clients/{client_id}/expense-categories/{category_id}",
        json=payload,
    )


@router.delete("/clients/{client_id}/expense-categories/{category_id}", status_code=204)
async def delete_client_expense_category(
    client_id: str,
    category_id: str,
    _: dict = Depends(require_manage_role),
):
    await _tt_json("DELETE", f"/clients/{client_id}/expense-categories/{category_id}")
    return None


@router.get("/clients/{client_id}/projects/code-hint")
async def get_client_project_code_hint(
    client_id: str,
    _: dict = Depends(require_view_role),
):
    return await _tt_json("GET", f"/clients/{client_id}/projects/code-hint")


@router.post("/clients/{client_id}/projects/{project_id}/duplicate")
async def duplicate_client_project(
    client_id: str,
    project_id: str,
    _: dict = Depends(require_manage_role),
):
    return await _tt_json("POST", f"/clients/{client_id}/projects/{project_id}/duplicate")


@router.get("/clients/{client_id}/projects/{project_id}/export")
async def export_client_project(
    client_id: str,
    project_id: str,
    export_format: Literal["json", "csv"] = Query("json", alias="format"),
    _: dict = Depends(require_view_role),
):
    r = await _tt_request(
        "GET",
        f"/clients/{client_id}/projects/{project_id}/export",
        params={"format": export_format},
    )
    raise_for_upstream_status(r, "Time tracking service error")
    out_headers: dict[str, str] = {}
    if ct := r.headers.get("content-type"):
        out_headers["Content-Type"] = ct
    if cd := r.headers.get("content-disposition"):
        out_headers["Content-Disposition"] = cd
    return Response(content=r.content, status_code=r.status_code, headers=out_headers)


@router.get("/projects-for-expenses")
async def list_projects_for_expenses(
    include_archived: bool = Query(False, alias="includeArchived"),
    limit: Optional[int] = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _: dict = Depends(get_current_user),
):

    params: dict[str, str] = {
        "includeArchived": "true" if include_archived else "false",
    }
    if limit is not None:
        params["limit"] = str(limit)
        params["offset"] = str(offset)
    return await _tt_json("GET", "/projects-for-expenses", params=params)


@router.get("/projects")
async def list_all_projects(
    include_archived: bool = Query(False, alias="includeArchived"),
    include_budget_metrics: bool = Query(False, alias="includeBudgetMetrics"),
    limit: Optional[int] = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _: dict = Depends(get_current_user),
):
    params: dict[str, str] = {
        "includeArchived": "true" if include_archived else "false",
        "includeBudgetMetrics": "true" if include_budget_metrics else "false",
    }
    if limit is not None:
        params["limit"] = str(limit)
        params["offset"] = str(offset)
    return await _tt_json("GET", "/projects", params=params, timeout=30.0)


@router.get("/projects/budget-metrics")
async def get_projects_budget_metrics(
    ids: str = Query(..., description="Comma-separated project ids"),
    _: dict = Depends(get_current_user),
):
    return await _tt_json(
        "GET",
        "/projects/budget-metrics",
        params={"ids": ids},
        timeout=45.0,
    )


@router.get("/projects/{project_id}/scope-definitions")
async def list_project_scope_definitions(
    project_id: str,
    _: dict = Depends(get_current_user),
):
    return await _tt_json(
        "GET",
        f"/projects/{project_id}/scope-definitions",
    )


@router.put("/projects/{project_id}/scope-definitions")
async def upsert_project_scope_definition(
    project_id: str,
    body: ProjectScopeDefinitionBody,
    _: dict = Depends(get_current_user),
):
    return await _tt_json(
        "PUT",
        f"/projects/{project_id}/scope-definitions",
        json=body.model_dump(mode="json", by_alias=False),
    )


@router.get("/projects/{project_id}/expense-categories")
async def list_expense_categories_for_project(
    project_id: str,
    include_archived: bool = Query(False, alias="includeArchived"),
    _: dict = Depends(get_current_user),
):

    return await _tt_json(
        "GET",
        f"/projects/{project_id}/expense-categories",
        params={"includeArchived": "true" if include_archived else "false"},
    )


@router.get("/projects/{project_id}/time-tracking-assignees")
async def list_time_tracking_assignees_for_project(
    project_id: str,
    _: dict = Depends(get_current_user),
):

    return await _tt_json("GET", f"/projects/{project_id}/time-tracking-assignees")


@router.get("/projects/{project_id}/participants")
async def list_project_participants_for_project(
    project_id: str,
    _: dict = Depends(require_view_time_tracking_user_directory),
):
    return await _tt_json("GET", f"/projects/{project_id}/participants")


@router.get("/clients/{client_id}/projects")
async def list_client_projects(
    client_id: str,
    include_archived: bool = Query(False, alias="includeArchived"),
    limit: Optional[int] = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _: dict = Depends(require_view_time_tracking_user_directory),
):
    params: dict[str, str] = {
        "includeArchived": "true" if include_archived else "false",
    }
    if limit is not None:
        params["limit"] = str(limit)
        params["offset"] = str(offset)
    return await _tt_json("GET", f"/clients/{client_id}/projects", params=params)


@router.get("/clients/{client_id}/projects/{project_id}")
async def get_client_project(
    client_id: str,
    project_id: str,
    _: dict = Depends(require_view_time_tracking_user_directory),
):
    return await _tt_json("GET", f"/clients/{client_id}/projects/{project_id}")


@router.get("/clients/{client_id}/projects/{project_id}/dashboard")
async def get_client_project_dashboard(
    client_id: str,
    project_id: str,
    date_from: Optional[str] = Query(None, alias="dateFrom"),
    date_to: Optional[str] = Query(None, alias="dateTo"),
    user: dict = Depends(require_view_role),
):
    params: dict[str, str] = {}
    if date_from:
        params["date_from"] = date_from
    if date_to:
        params["date_to"] = date_to
    dashboard = await _tt_json(
        "GET",
        f"/clients/{client_id}/projects/{project_id}/dashboard",
        timeout=30.0,
        params=params or None,
    )
    expense_params: dict[str, str] = {}
    if date_from:
        expense_params["dateFrom"] = date_from
    if date_to:
        expense_params["dateTo"] = date_to
    try:
        expenses_base = (get_settings().expenses_service_url or "").rstrip("/")
        if expenses_base:
            r = await send_upstream_request(
                "GET",
                f"{expenses_base}/expenses/project-totals/{project_id}",
                params=expense_params or None,
                timeout=10.0,
                unavailable_status=503,
                unavailable_detail="Expenses service unavailable",
            )
            if r.status_code == 200:
                exp = r.json()
                if isinstance(dashboard, dict) and isinstance(dashboard.get("totals"), dict):
                    dashboard["totals"]["expense_amount_uzs"] = exp.get("total_amount_uzs", 0)
                    dashboard["totals"]["expense_equivalent_total"] = float(exp.get("total_equivalent_amount") or 0)
                    dashboard["totals"]["expense_count"] = exp.get("count", 0)
    except Exception:
        pass
    if isinstance(dashboard, dict) and not _can_manage_tt(user):
        dashboard["invoices"] = []
    return dashboard


@router.get("/clients/{client_id}/projects/{project_id}/duplicate-time-entries")
async def get_project_duplicate_time_entries(
    client_id: str,
    project_id: str,
    request: Request,
    _: dict = Depends(require_manage_role),
):
    return await _tt_json(
        "GET",
        f"/clients/{client_id}/projects/{project_id}/duplicate-time-entries",
        timeout=120.0,
        params=request.query_params,
    )


@router.get("/clients/{client_id}/projects/{project_id}/archived-time-entries")
async def list_project_archived_time_entries(
    client_id: str,
    project_id: str,
    request: Request,
    _: dict = Depends(require_manage_role),
):
    return await _tt_json(
        "GET",
        f"/clients/{client_id}/projects/{project_id}/archived-time-entries",
        timeout=30.0,
        params=request.query_params,
    )


@router.post("/clients/{client_id}/projects/{project_id}/duplicate-time-entries/archive")
async def archive_project_duplicate_time_entries(
    client_id: str,
    project_id: str,
    body: dict,
    _: dict = Depends(require_manage_role),
):
    return await _tt_json(
        "POST",
        f"/clients/{client_id}/projects/{project_id}/duplicate-time-entries/archive",
        json=body,
        timeout=120.0,
    )


@router.post(
    "/clients/{client_id}/projects/{project_id}/archived-time-entries/{archive_id}/restore"
)
async def restore_project_archived_time_entry(
    client_id: str,
    project_id: str,
    archive_id: str,
    _: dict = Depends(require_manage_role),
):
    return await _tt_json(
        "POST",
        f"/clients/{client_id}/projects/{project_id}/archived-time-entries/{archive_id}/restore",
        timeout=30.0,
    )


@router.get("/clients/{client_id}/projects/{project_id}/team-workload")
async def get_project_team_workload(
    client_id: str,
    project_id: str,
    request: Request,
    _: dict = Depends(require_view_role),
):
    return await _tt_json(
        "GET",
        f"/clients/{client_id}/projects/{project_id}/team-workload",
        timeout=30.0,
        params=request.query_params,
    )


@router.post("/clients/{client_id}/projects")
async def create_client_project(
    client_id: str,
    body: TimeManagerClientProjectCreateBody,
    _: dict = Depends(require_manage_role),
):
    member_ids: list[int] = []
    if body.initial_project_access_members:
        member_ids = [int(m.auth_user_id) for m in body.initial_project_access_members]
    elif body.initial_time_tracking_user_auth_ids:
        member_ids = [int(x) for x in body.initial_time_tracking_user_auth_ids]
    if member_ids:
        await provision_time_tracking_users_for_project_members(
            member_ids,
            get_incoming_authorization(),
        )
    payload = _alias_free_payload(body, "project")
    return await _tt_json("POST", f"/clients/{client_id}/projects", json=payload)


@router.patch("/clients/{client_id}/projects/{project_id}")
async def patch_client_project(
    client_id: str,
    project_id: str,
    body: TimeManagerClientProjectPatchBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "project", exclude_unset=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No fields to update")
    return await _tt_json("PATCH", f"/clients/{client_id}/projects/{project_id}", json=payload)


@router.delete("/clients/{client_id}/projects/{project_id}", status_code=204)
async def delete_client_project(
    client_id: str,
    project_id: str,
    _: dict = Depends(require_manage_role),
):
    await _tt_json("DELETE", f"/clients/{client_id}/projects/{project_id}")
    return None


@router.get("/clients/{client_id}")
async def get_time_manager_client(
    client_id: str,
    _: dict = Depends(require_view_time_tracking_user_directory),
):
    return await _tt_json("GET", f"/clients/{client_id}")


@router.post("/clients")
async def create_time_manager_client(
    body: TimeManagerClientCreateBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "client")
    return await _tt_json("POST", "/clients", json=payload)


@router.patch("/clients/{client_id}")
async def patch_time_manager_client(
    client_id: str,
    body: TimeManagerClientPatchBody,
    _: dict = Depends(require_manage_role),
):
    payload = _alias_free_payload(body, "client", exclude_unset=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No fields to update")
    return await _tt_json("PATCH", f"/clients/{client_id}", json=payload)


@router.delete("/clients/{client_id}", status_code=204)
async def delete_time_manager_client(client_id: str, _: dict = Depends(require_manage_role)):
    await _tt_json("DELETE", f"/clients/{client_id}")
    return None


@router.delete("/users/{auth_user_id}")
async def delete_user(
    auth_user_id: int,
    _: dict = Depends(require_manage_role),
):
    return await _tt_json("DELETE", f"/users/{auth_user_id}")


@router.get("/reports/meta")
async def reports_meta(_: dict = Depends(require_reports_view_role)):
    return await _tt_json("GET", "/reports/meta")


@router.get("/reports/users-for-filter")
async def reports_users_for_filter(_: dict = Depends(require_reports_view_role)):
    return await _tt_json("GET", "/reports/users-for-filter")


@router.get("/reports/snapshots")
async def reports_snapshots_list(_: dict = Depends(require_reports_view_role)):
    return await _tt_json("GET", "/reports/snapshots", timeout=30.0)


@router.get("/reports/snapshots/{snapshot_id}")
async def reports_snapshot_detail(
    snapshot_id: str,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json("GET", f"/reports/snapshots/{snapshot_id}", timeout=30.0)


@router.patch("/reports/snapshots/{snapshot_id}/rows/{row_id}")
async def reports_snapshot_row_patch(
    snapshot_id: str,
    row_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "PATCH",
        f"/reports/snapshots/{snapshot_id}/rows/{row_id}",
        json=body,
        timeout=30.0,
    )


@router.post("/reports/partner-confirmations/submit-from-preview")
async def reports_partner_confirmation_submit_from_preview(
    body: dict = Body(...),
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "POST",
        "/reports/partner-confirmations/submit-from-preview",
        json=body,
        timeout=30.0,
    )


@router.post("/reports/partner-confirmations/submit")
async def reports_partner_confirmation_submit(
    body: dict = Body(...),
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "POST",
        "/reports/partner-confirmations/submit",
        json=body,
        timeout=30.0,
    )


@router.post("/reports/partner-confirmations/{request_id}/confirm")
async def reports_partner_confirmation_confirm(
    request_id: str,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "POST",
        f"/reports/partner-confirmations/{request_id}/confirm",
        json={},
        timeout=30.0,
    )


@router.delete("/reports/partner-confirmations/{request_id}")
async def reports_partner_confirmation_delete(
    request_id: str,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "DELETE",
        f"/reports/partner-confirmations/{request_id}",
        timeout=30.0,
    )


@router.delete("/reports/partner-confirmations/{request_id}/signatures/{partner_auth_user_id}")
async def reports_partner_confirmation_revoke_signature(
    request_id: str,
    partner_auth_user_id: int,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "DELETE",
        f"/reports/partner-confirmations/{request_id}/signatures/{partner_auth_user_id}",
        timeout=30.0,
    )


@router.patch("/reports/partner-confirmations/{request_id}")
async def reports_partner_confirmation_set_priority(
    request_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "PATCH",
        f"/reports/partner-confirmations/{request_id}",
        json=body,
        timeout=30.0,
    )


@router.get("/reports/partner-confirmations/pending/badge")
async def reports_partner_confirmation_pending_badge(
    request: Request,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "GET",
        "/reports/partner-confirmations/pending/badge",
        params=dict(request.query_params),
        timeout=30.0,
    )


@router.get("/reports/partner-confirmations/pending")
async def reports_partner_confirmation_pending(
    request: Request,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "GET",
        "/reports/partner-confirmations/pending",
        params=dict(request.query_params),
        timeout=30.0,
    )


@router.get("/reports/partner-confirmations/confirmed")
async def reports_partner_confirmation_confirmed(
    request: Request,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "GET",
        "/reports/partner-confirmations/confirmed",
        params=dict(request.query_params),
        timeout=30.0,
    )


@router.get("/reports/partner-confirmations/{request_id}/history")
async def reports_partner_confirmation_history(
    request_id: str,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "GET",
        f"/reports/partner-confirmations/{request_id}/history",
        timeout=30.0,
    )


@router.get("/reports/partner-confirmations/{request_id}/comments")
async def reports_partner_confirmation_comments_list(
    request_id: str,
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "GET",
        f"/reports/partner-confirmations/{request_id}/comments",
        timeout=30.0,
    )


@router.post("/reports/partner-confirmations/{request_id}/comments")
async def reports_partner_confirmation_comments_create(
    request_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "POST",
        f"/reports/partner-confirmations/{request_id}/comments",
        json=body,
        timeout=30.0,
    )


@router.patch("/reports/partner-confirmations/{request_id}/comments/{comment_id}")
async def reports_partner_confirmation_comments_update(
    request_id: str,
    comment_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_reports_view_role),
):
    return await _tt_json(
        "PATCH",
        f"/reports/partner-confirmations/{request_id}/comments/{comment_id}",
        json=body,
        timeout=30.0,
    )


@router.get("/reports/time/{group_by}")
async def reports_time(
    group_by: str,
    request: Request,
    user: dict = Depends(require_reports_view_role),
):
    params = dict(request.query_params)
                                                                 
                                                                
    try:
        per_page = int(str(params.get("per_page") or params.get("perPage") or "0"))
    except ValueError:
        per_page = 0
    if per_page <= 0 or per_page < 2000:
        params["per_page"] = "2000"

    payload = await _tt_json("GET", f"/reports/time/{group_by}", params=params, timeout=30.0)
    if not isinstance(payload, dict):
        return payload
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        return payload
    totals = meta.get("totals_all_groups")
    if not isinstance(totals, dict):
        return payload
                                                            
    payload.setdefault("totals", totals)
    payload["summary"] = {
        "total_hours": totals.get("total_hours", 0),
        "billable_hours": totals.get("billable_hours", 0),
        "non_billable_hours": totals.get("non_billable_hours", 0),
        "billable_percent": totals.get("billable_percent", 0),
        "billable_amount": totals.get("billable_amount"),
        "currency": totals.get("currency"),
        "currencies": totals.get("currencies", []),
        "billable_amount_by_currency": totals.get("billable_amount_by_currency", {}),
        "hours_by_currency": totals.get("hours_by_currency", {}),
    }
    return payload


@router.get("/reports/time/{group_by}/export")
async def reports_time_export(
    group_by: str,
    request: Request,
    user: dict = Depends(require_reports_view_role),
):
    r = await _tt_request(
        "GET", f"/reports/time/{group_by}/export", params=request.query_params, timeout=60.0,
    )
    raise_for_upstream_status(r, "Time tracking service error")
    out_headers: dict[str, str] = {}
    if ct := r.headers.get("content-type"):
        out_headers["Content-Type"] = ct
    if cd := r.headers.get("content-disposition"):
        out_headers["Content-Disposition"] = cd
    return Response(content=r.content, status_code=r.status_code, headers=out_headers)


@router.get("/reports/expenses/{group_by}")
async def reports_expenses(
    group_by: str,
    request: Request,
    user: dict = Depends(require_reports_view_role),
):
    return await _tt_json("GET", f"/reports/expenses/{group_by}", params=request.query_params, timeout=30.0)


@router.get("/reports/expenses/{group_by}/export")
async def reports_expenses_export(
    group_by: str,
    request: Request,
    user: dict = Depends(require_reports_view_role),
):
    r = await _tt_request(
        "GET", f"/reports/expenses/{group_by}/export", params=request.query_params, timeout=60.0,
    )
    raise_for_upstream_status(r, "Time tracking service error")
    out_headers: dict[str, str] = {}
    if ct := r.headers.get("content-type"):
        out_headers["Content-Type"] = ct
    if cd := r.headers.get("content-disposition"):
        out_headers["Content-Disposition"] = cd
    return Response(content=r.content, status_code=r.status_code, headers=out_headers)


@router.get("/reports/uninvoiced")
async def reports_uninvoiced(
    request: Request,
    user: dict = Depends(require_reports_view_role),
):
    return await _tt_json("GET", "/reports/uninvoiced", params=request.query_params, timeout=30.0)


@router.get("/reports/uninvoiced/export")
async def reports_uninvoiced_export(
    request: Request,
    user: dict = Depends(require_reports_view_role),
):
    r = await _tt_request(
        "GET", "/reports/uninvoiced/export", params=request.query_params, timeout=60.0,
    )
    raise_for_upstream_status(r, "Time tracking service error")
    out_headers: dict[str, str] = {}
    if ct := r.headers.get("content-type"):
        out_headers["Content-Type"] = ct
    if cd := r.headers.get("content-disposition"):
        out_headers["Content-Disposition"] = cd
    return Response(content=r.content, status_code=r.status_code, headers=out_headers)


@router.get("/reports/project-budget")
async def reports_project_budget(
    request: Request,
    user: dict = Depends(require_reports_view_role),
):
    return await _tt_json("GET", "/reports/project-budget", params=request.query_params, timeout=30.0)


@router.get("/reports/project-budget/export")
async def reports_project_budget_export(
    request: Request,
    user: dict = Depends(require_reports_view_role),
):
    r = await _tt_request(
        "GET", "/reports/project-budget/export", params=request.query_params, timeout=60.0,
    )
    raise_for_upstream_status(r, "Time tracking service error")
    out_headers: dict[str, str] = {}
    if ct := r.headers.get("content-type"):
        out_headers["Content-Type"] = ct
    if cd := r.headers.get("content-disposition"):
        out_headers["Content-Disposition"] = cd
    return Response(content=r.content, status_code=r.status_code, headers=out_headers)


@router.get("/invoice-registry/years")
async def invoice_registry_years(_: dict = Depends(require_invoice_role)):
    return await _tt_json("GET", "/invoice-registry/years", timeout=30.0)


@router.get("/invoice-registry/statistics")
async def invoice_registry_statistics(
    year: str = Query("2026"),
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("GET", "/invoice-registry/statistics", params={"year": year}, timeout=30.0)


@router.get("/invoice-registry/{year_id}")
async def invoice_registry_sheet(
    year_id: str,
    q: str | None = Query(None),
    _: dict = Depends(require_invoice_role),
):
    params = {"q": q} if q and q.strip() else None
    return await _tt_json("GET", f"/invoice-registry/{year_id}", params=params, timeout=45.0)


@router.post("/invoice-registry/{year_id}/rows")
async def invoice_registry_create_row(
    year_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("POST", f"/invoice-registry/{year_id}/rows", json=body, timeout=30.0)


@router.patch("/invoice-registry/{year_id}/rows/{row_id}")
async def invoice_registry_patch_row(
    year_id: str,
    row_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("PATCH", f"/invoice-registry/{year_id}/rows/{row_id}", json=body, timeout=30.0)


@router.put("/invoice-registry/{year_id}/rows/{row_id}")
async def invoice_registry_put_row(
    year_id: str,
    row_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("PUT", f"/invoice-registry/{year_id}/rows/{row_id}", json=body, timeout=30.0)


@router.delete("/invoice-registry/{year_id}/rows/{row_id}", status_code=204)
async def invoice_registry_delete_row(
    year_id: str,
    row_id: str,
    _: dict = Depends(require_invoice_role),
):
    await _tt_json("DELETE", f"/invoice-registry/{year_id}/rows/{row_id}", timeout=30.0)
    return None


@router.put("/invoice-registry/{year_id}/rows")
async def invoice_registry_replace_rows(
    year_id: str,
    request: Request,
    body: dict = Body(...),
    _: dict = Depends(require_invoice_role),
):
    params = {}
    if str(request.query_params.get("force", "")).lower() in ("1", "true", "yes"):
        params["force"] = "true"
    revision = str(request.query_params.get("seedRevision", "")).strip()
    if revision:
        params["seedRevision"] = revision
    return await _tt_json("PUT", f"/invoice-registry/{year_id}/rows", json=body, params=params or None, timeout=90.0)


@router.put("/invoice-registry/{year_id}/client-name")
async def invoice_registry_save_client_name(
    year_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("PUT", f"/invoice-registry/{year_id}/client-name", json=body, timeout=30.0)


@router.put("/invoice-registry/{year_id}/usd")
async def invoice_registry_save_usd(
    year_id: str,
    body: dict = Body(...),
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("PUT", f"/invoice-registry/{year_id}/usd", json=body, timeout=30.0)


@router.put("/invoice-registry/archive/{year_id}")
async def invoice_registry_replace_archive(
    year_id: str,
    request: Request,
    body: dict = Body(...),
    _: dict = Depends(require_invoice_role),
):
    params = {}
    if str(request.query_params.get("force", "")).lower() in ("1", "true", "yes"):
        params["force"] = "true"
    return await _tt_json(
        "PUT",
        f"/invoice-registry/archive/{year_id}",
        json=body,
        params=params or None,
        timeout=90.0,
    )


def _invoice_actor_qs(user: dict) -> dict[str, str]:
    return {"actorAuthUserId": str(_current_auth_user_id(user))}


@router.get("/invoices/unbilled-time")
async def invoices_unbilled_time(
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("GET", "/invoices/unbilled-time", params=dict(request.query_params), timeout=30.0)


@router.get("/invoices/unbilled-expenses")
async def invoices_unbilled_expenses(
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("GET", "/invoices/unbilled-expenses", params=dict(request.query_params), timeout=30.0)


@router.post("/invoices/fx-rates/ensure")
async def invoices_fx_rates_ensure(
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    body = await request.json()
    return await _tt_json("POST", "/invoices/fx-rates/ensure", json=body, timeout=60.0)


@router.get("/invoices/from-partner-period/preview")
async def invoices_partner_period_preview(
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json(
        "GET",
        "/invoices/from-partner-period/preview",
        params=dict(request.query_params),
        timeout=60.0,
    )


@router.get("/invoices/stats")
async def invoices_stats(
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("GET", "/invoices/stats", params=dict(request.query_params), timeout=30.0)


@router.get("/invoices")
async def invoices_list(
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("GET", "/invoices", params=dict(request.query_params), timeout=30.0)


@router.post("/invoices")
async def invoices_create(
    request: Request,
    user: dict = Depends(require_invoice_role),
):
    body = await request.json()
    return await _tt_json("POST", "/invoices", json=body, params=_invoice_actor_qs(user), timeout=60.0)


# Uploaded invoice PDF (registry «2026 (система)»): replaces the generated PDF in the UI.
# Replaced files stay in the time_tracking DB and are never exposed through these routes.
_INVOICE_PDF_MAX_BYTES = 25 * 1024 * 1024


@router.get("/invoices/{invoice_id}/pdf-file")
async def invoices_pdf_file_meta(
    invoice_id: str,
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("GET", f"/invoices/{invoice_id}/pdf-file", timeout=30.0)


@router.get("/invoices/{invoice_id}/pdf-file/content")
async def invoices_pdf_file_content(
    invoice_id: str,
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    r = await _tt_request(
        "GET",
        f"/invoices/{invoice_id}/pdf-file/content",
        params=dict(request.query_params),
        timeout=60.0,
    )
    raise_for_upstream_status(r, "Time tracking service error")
    out_headers: dict[str, str] = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if cd := r.headers.get("content-disposition"):
        out_headers["Content-Disposition"] = cd
    return Response(content=r.content, status_code=r.status_code, media_type="application/pdf", headers=out_headers)


@router.put("/invoices/{invoice_id}/pdf-file")
async def invoices_pdf_file_replace(
    invoice_id: str,
    file: UploadFile = File(...),
    user: dict = Depends(require_invoice_role),
):
    content = await file.read(_INVOICE_PDF_MAX_BYTES + 1)
    if len(content) > _INVOICE_PDF_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Файл больше 25 МБ")
    params = {**_invoice_actor_qs(user), "fileName": (file.filename or "").strip()}
    return await _tt_json(
        "PUT",
        f"/invoices/{invoice_id}/pdf-file",
        params=params,
        content=content,
        headers={"Content-Type": "application/pdf"},
        timeout=120.0,
    )


_INVOICE_HTML_MAX_BYTES = 40 * 1024 * 1024


@router.post("/invoice-pdf/render")
async def invoice_pdf_render(
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    body = await request.body()
    if len(body) > _INVOICE_HTML_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Страница слишком большая для PDF")
    r = await _tt_request(
        "POST",
        "/invoice-pdf/render",
        content=body,
        headers={"Content-Type": "text/html; charset=utf-8"},
        timeout=180.0,
    )
    raise_for_upstream_status(r, "Time tracking service error")
    return Response(
        content=r.content,
        status_code=r.status_code,
        media_type="application/pdf",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/invoices/{invoice_id}/audit")
async def invoices_audit(
    invoice_id: str,
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json("GET", f"/invoices/{invoice_id}/audit", timeout=30.0)


@router.get("/invoices/{invoice_id}")
async def invoices_get(
    invoice_id: str,
    request: Request,
    _: dict = Depends(require_invoice_role),
):
    return await _tt_json(
        "GET",
        f"/invoices/{invoice_id}",
        params=dict(request.query_params),
        timeout=30.0,
    )


@router.patch("/invoices/{invoice_id}")
async def invoices_patch(
    invoice_id: str,
    request: Request,
    user: dict = Depends(require_invoice_role),
):
    body = await request.json()
    return await _tt_json(
        "PATCH",
        f"/invoices/{invoice_id}",
        json=body,
        params=_invoice_actor_qs(user),
        timeout=60.0,
    )


@router.post("/invoices/{invoice_id}/send")
async def invoices_send(
    invoice_id: str,
    user: dict = Depends(require_invoice_role),
):
    return await _tt_json("POST", f"/invoices/{invoice_id}/send", params=_invoice_actor_qs(user), timeout=30.0)


@router.post("/invoices/{invoice_id}/unsend")
async def invoices_unsend(
    invoice_id: str,
    user: dict = Depends(require_invoice_role),
):
    """Proxy: clear sent mark and return invoice to draft."""
    return await _tt_json("POST", f"/invoices/{invoice_id}/unsend", params=_invoice_actor_qs(user), timeout=30.0)


@router.post("/invoices/{invoice_id}/notify-accounting-last-page")
async def invoices_notify_accounting_last_page(
    invoice_id: str,
    request: Request,
    user: dict = Depends(require_invoice_role),
):
    """Proxy: email last invoice page PDF to accounting after client send."""
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    return await _tt_json(
        "POST",
        f"/invoices/{invoice_id}/notify-accounting-last-page",
        params=_invoice_actor_qs(user),
        json=body,
        timeout=60.0,
    )


@router.post("/invoices/{invoice_id}/outlook-draft")
async def invoices_outlook_draft(
    invoice_id: str,
    request: Request,
    user: dict = Depends(require_invoice_role),
):
    """Proxy to todos Outlook mail-draft (Graph) using the caller's Outlook OAuth token."""
    _ = invoice_id
    _ = user
    settings = get_settings()
    todos_base = (settings.todos_service_url or "").rstrip("/")
    if not todos_base:
        raise HTTPException(status_code=503, detail="TODOS_SERVICE_URL not configured")
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    auth = get_incoming_authorization()
    headers = merge_upstream_headers({"Authorization": auth} if auth else {})
    url = f"{todos_base}/api/v1/todos/outlook/mail-draft"
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(url, json=body, headers=headers)
    except httpx.RequestError as e:
        raise HTTPException(status_code=503, detail=f"Todos service unavailable: {e!s}") from e
    if r.status_code >= 400:
        detail: object = (r.text or "Outlook draft error")[:2000]
        try:
            j = r.json()
            if isinstance(j, dict) and j.get("detail") is not None:
                detail = j.get("detail")
        except Exception:
            pass
        raise HTTPException(status_code=r.status_code, detail=detail)
    try:
        return r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail="Invalid JSON from todos outlook draft") from e


@router.get("/invoices/{invoice_id}/outlook-draft-status")
async def invoices_outlook_draft_status(
    invoice_id: str,
    messageId: str,
    request: Request,
    user: dict = Depends(require_invoice_role),
    subject: str | None = None,
    createdAfter: str | None = None,
):
    """Proxy to todos: whether the Outlook draft was sent or discarded."""
    _ = invoice_id
    _ = user
    _ = request
    settings = get_settings()
    todos_base = (settings.todos_service_url or "").rstrip("/")
    if not todos_base:
        raise HTTPException(status_code=503, detail="TODOS_SERVICE_URL not configured")
    mid = (messageId or "").strip()
    if not mid:
        raise HTTPException(status_code=400, detail="messageId is required")
    auth = get_incoming_authorization()
    headers = merge_upstream_headers({"Authorization": auth} if auth else {})
    params: dict[str, str] = {"messageId": mid}
    if subject is not None and str(subject).strip() != "":
        params["subject"] = str(subject).strip()
    if createdAfter is not None and str(createdAfter).strip() != "":
        params["createdAfter"] = str(createdAfter).strip()
    url = f"{todos_base}/api/v1/todos/outlook/mail-draft-status"
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            r = await client.get(url, params=params, headers=headers)
    except httpx.RequestError as e:
        raise HTTPException(status_code=503, detail=f"Todos service unavailable: {e!s}") from e
    if r.status_code >= 400:
        detail: object = (r.text or "Outlook draft status error")[:2000]
        try:
            j = r.json()
            if isinstance(j, dict) and j.get("detail") is not None:
                detail = j.get("detail")
        except Exception:
            pass
        raise HTTPException(status_code=r.status_code, detail=detail)
    try:
        return r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail="Invalid JSON from todos outlook draft status") from e


@router.post("/invoices/{invoice_id}/registry-status")
async def invoices_registry_status(
    invoice_id: str,
    request: Request,
    user: dict = Depends(require_invoice_role),
):
    body = await request.json()
    return await _tt_json(
        "POST",
        f"/invoices/{invoice_id}/registry-status",
        json=body if isinstance(body, dict) else {},
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )


@router.put("/invoices/{invoice_id}/bank-commission")
async def invoices_set_bank_commission(
    invoice_id: str,
    body: dict = Body(...),
    user: dict = Depends(require_invoice_role),
):
    return await _tt_json(
        "PUT",
        f"/invoices/{invoice_id}/bank-commission",
        json=body,
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )


@router.put("/invoices/{invoice_id}/amount")
async def invoices_set_amount(
    invoice_id: str,
    body: dict = Body(...),
    user: dict = Depends(require_invoice_role),
):
    return await _tt_json(
        "PUT",
        f"/invoices/{invoice_id}/amount",
        json=body,
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )


@router.post("/invoices/{invoice_id}/mark-viewed")
async def invoices_mark_viewed(
    invoice_id: str,
    user: dict = Depends(require_invoice_role),
):
    return await _tt_json(
        "POST",
        f"/invoices/{invoice_id}/mark-viewed",
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )


@router.post("/invoices/{invoice_id}/payments")
async def invoices_add_payment(
    invoice_id: str,
    request: Request,
    user: dict = Depends(require_invoice_role),
):
    raw = await request.body()
    if not raw.strip():
        body: dict = {}
    else:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Некорректный JSON тела запроса") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=400, detail="Тело запроса должно быть JSON-объектом")
        body = parsed
    return await _tt_json(
        "POST",
        f"/invoices/{invoice_id}/payments",
        json=body,
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )


@router.post("/invoices/{invoice_id}/payment-confirmation")
async def invoices_record_payment_confirmation(
    invoice_id: str,
    request: Request,
    user: dict = Depends(require_invoice_role),
):
    body = await request.json()
    return await _tt_json(
        "POST",
        f"/invoices/{invoice_id}/payment-confirmation",
        json=body,
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )


@router.post("/invoices/{invoice_id}/restore")
async def invoices_restore(
    invoice_id: str,
    user: dict = Depends(require_invoice_role),
):
    return await _tt_json(
        "POST",
        f"/invoices/{invoice_id}/restore",
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )


@router.post("/invoices/{invoice_id}/cancel")
async def invoices_cancel(
    invoice_id: str,
    user: dict = Depends(require_invoice_role),
):
    return await _tt_json(
        "POST",
        f"/invoices/{invoice_id}/cancel",
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )


@router.delete("/invoices/{invoice_id}", status_code=204)
async def invoices_delete_draft(
    invoice_id: str,
    user: dict = Depends(require_invoice_role),
):
    r = await _tt_request(
        "DELETE",
        f"/invoices/{invoice_id}",
        params=_invoice_actor_qs(user),
        timeout=30.0,
    )
    raise_for_upstream_status(r, "Time tracking service error")
    return None
