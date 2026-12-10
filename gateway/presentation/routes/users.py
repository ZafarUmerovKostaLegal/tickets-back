import uuid
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from infrastructure.auth_upstream import (
    access_token_from_request,
    auth_service_request,
    verify_bearer_and_get_user,
)
from infrastructure.config import get_settings
from presentation.schemas.user_schemas import (
    UserResponse,
    UserDetailResponse,
    SetRoleRequest,
    BlockUserRequest,
    ArchiveUserRequest,
    TimeTrackingRoleRequest,
    SetPositionRequest,
    SetInitialsRequest,
    WeeklyCapacityPatchBody,
)
from presentation.time_tracking_capacity import fetch_weekly_capacity_hours, merge_weekly_capacity_into_user

from presentation.time_tracking_user_provision import upsert_time_tracking_user_from_auth_record
from backend_common.file_retention import retire_file
from backend_common.org_access import user_is_main_admin, user_role_allowed

router = APIRouter(prefix="/api/v1/users", tags=["users"])

MAIN_ADMIN_ROLE = "Главный администратор"
ADMIN_ROLE = "Администратор"
PARTNER_ROLE = "Партнер"
IT_ROLE = "IT отдел"
OFFICE_MANAGER_ROLE = "Офис менеджер"
OFFICE_MANAGER_ROLE_ALT = "Офис-менеджер"

ROLES_CAN_VIEW_USERS = {
    MAIN_ADMIN_ROLE,
    ADMIN_ROLE,
    PARTNER_ROLE,
    IT_ROLE,
    OFFICE_MANAGER_ROLE,
    OFFICE_MANAGER_ROLE_ALT,
}
ROLES_CAN_MANAGE_USERS = {MAIN_ADMIN_ROLE, ADMIN_ROLE, PARTNER_ROLE}


def bearer_for_upstream(request: Request, authorization: Optional[str]) -> Optional[str]:
    tok = access_token_from_request(request, authorization)
    return f"Bearer {tok}" if tok else None


def _normalize_desktop_background_url(user_payload: dict) -> dict:
    """Expose desktop background through /api/v1/media so frontend never needs root /desktop_backgrounds."""

    out = dict(user_payload)
    raw = (out.get("desktop_background") or "").strip()
    if not raw:
        return out
    if raw.startswith(("http://", "https://", "/api/v1/media/")):
        out["desktop_background"] = raw
        return out
    out["desktop_background"] = f"/api/v1/media/{raw.lstrip('/')}"
    return out


def _normalize_desktop_backgrounds(users: list[dict]) -> list[dict]:
    return [_normalize_desktop_background_url(u) for u in users]


async def _sync_time_tracking_user(user_payload: dict, authorization_header: Optional[str]) -> None:
    await upsert_time_tracking_user_from_auth_record(user_payload, authorization_header)


async def _get_current_user_optional(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
) -> dict:
    return await verify_bearer_and_get_user(request, authorization)


async def require_auth(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):

    return await _get_current_user_optional(request, authorization)


async def require_admin(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):

    user = await _get_current_user_optional(request, authorization)
    if not user_role_allowed(user, ROLES_CAN_MANAGE_USERS):
        raise HTTPException(
            status_code=403,
            detail="Only Main Administrator, Administrator or Partner can manage users",
        )
    return user


async def require_main_admin(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):

    user = await _get_current_user_optional(request, authorization)
    if not user_is_main_admin(user):
        raise HTTPException(
            status_code=403,
            detail="Only Main Administrator can assign user roles",
        )
    return user


async def require_main_admin_or_administrator(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):

    user = await _get_current_user_optional(request, authorization)
    if not user_role_allowed(user, (MAIN_ADMIN_ROLE, ADMIN_ROLE, PARTNER_ROLE)):
        raise HTTPException(
            status_code=403,
            detail="Only Main Administrator, Administrator or Partner can assign user roles",
        )
    return user


async def require_admin_or_it(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):

    user = await _get_current_user_optional(request, authorization)
    if not user_role_allowed(user, ROLES_CAN_VIEW_USERS):
        raise HTTPException(
            status_code=403,
            detail="Only Main Administrator, Administrator, Partner, IT department or Office manager can view user details",
        )
    return user


async def verify_user_detail_access(
    user_id: int,
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):

    user = await verify_bearer_and_get_user(request, authorization)
    role = (user.get("role") or "").strip()
    rid = user.get("id")
    if rid is not None and int(rid) == int(user_id):
        return user
    if role not in ROLES_CAN_VIEW_USERS:
        raise HTTPException(
            status_code=403,
            detail="Only Main Administrator, Administrator, Partner, IT department or Office manager can view other users' profiles",
        )
    return user


def _image_magic_matches_content(content: bytes, ext: str) -> bool:
    if len(content) < 12:
        return False
    e = (ext or "").lower()
    if e in (".jpg", ".jpeg"):
        return content[:3] == b"\xff\xd8\xff"
    if e == ".png":
        return content[:8] == b"\x89PNG\r\n\x1a\n"
    if e == ".gif":
        return content[:6] in (b"GIF87a", b"GIF89a")
    if e == ".webp":
        return content[:4] == b"RIFF" and len(content) >= 12 and content[8:12] == b"WEBP"
    return False


DESKTOP_BG_MAX_MB = 5
DESKTOP_BG_ALLOWED = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
DESKTOP_BG_SUBDIR = "desktop_backgrounds"


@router.get("/me", response_model=UserResponse)
async def get_me(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    user = await verify_bearer_and_get_user(request, authorization)
    merged = await merge_weekly_capacity_into_user(user, bearer_for_upstream(request, authorization))
    return _normalize_desktop_background_url(merged)


@router.post("/me/desktop-background", response_model=UserResponse)
async def upload_desktop_background(
    request: Request,
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_auth),
):

    user = await _get_current_user_optional(request, authorization)
    user_id = user.get("id")
    if not user_id:
        raise HTTPException(status_code=401, detail="User not found")

    ext = (Path(file.filename or "").suffix or "").lower()
    if ext not in DESKTOP_BG_ALLOWED:
        raise HTTPException(
            status_code=400,
            detail=f"Недопустимый формат. Разрешены: {', '.join(sorted(DESKTOP_BG_ALLOWED))}",
        )

    content = await file.read()
    if len(content) > DESKTOP_BG_MAX_MB * 1024 * 1024:
        raise HTTPException(status_code=400, detail=f"Файл превышает {DESKTOP_BG_MAX_MB} МБ")
    if not _image_magic_matches_content(content, ext):
        raise HTTPException(
            status_code=400,
            detail="Содержимое файла не совпадает с разрешённым форматом изображения",
        )

    settings = get_settings()
    from backend_common.media_path import is_path_under_media, safe_media_path

    old_path = user.get("desktop_background")
    if old_path:
        old_file = safe_media_path(settings.media_path, old_path)
        if old_file is not None and old_file.exists() and old_file.is_file():
            retire_file(old_file)
    user_dir = safe_media_path(settings.media_path, f"{DESKTOP_BG_SUBDIR}/{user_id}")
    if user_dir is None:
        raise HTTPException(status_code=500, detail="Invalid media path")
    user_dir.mkdir(parents=True, exist_ok=True)

    unique_name = f"{uuid.uuid4().hex}{ext}"
    file_path = user_dir / unique_name
    if not is_path_under_media(settings.media_path, file_path):
        raise HTTPException(status_code=500, detail="Invalid media path")
    file_path.write_bytes(content)

    rel_path = f"{DESKTOP_BG_SUBDIR}/{user_id}/{unique_name}"

    r = await auth_service_request(
        "PATCH",
        "/users/me/desktop-background",
        bearer_for_upstream(request, authorization),
        timeout=10.0,
        json={"path": rel_path},
    )
    if r.status_code != 200:
        file_path.unlink(missing_ok=True)
        raise HTTPException(status_code=r.status_code, detail=r.text or "Failed to save settings")
    merged = await merge_weekly_capacity_into_user(r.json(), bearer_for_upstream(request, authorization))
    return _normalize_desktop_background_url(merged)


@router.delete("/me/desktop-background", response_model=UserResponse)
async def delete_desktop_background(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_auth),
):

    user = await _get_current_user_optional(request, authorization)
    user_id = user.get("id")
    old_path = user.get("desktop_background")
    if not user_id:
        raise HTTPException(status_code=401, detail="User not found")

    settings = get_settings()
    from backend_common.media_path import safe_media_path

    if old_path:
        target = safe_media_path(settings.media_path, old_path)
        if target is not None and target.exists() and target.is_file():
            retire_file(target)

    r = await auth_service_request(
        "DELETE",
        "/users/me/desktop-background",
        bearer_for_upstream(request, authorization),
        timeout=10.0,
    )
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Failed to delete")
    merged = await merge_weekly_capacity_into_user(r.json(), bearer_for_upstream(request, authorization))
    return _normalize_desktop_background_url(merged)


class UserPublicResponse(BaseModel):
    id: int
    email: str
    display_name: Optional[str] = None
    picture: Optional[str] = None
    role: Optional[str] = None
    position: Optional[str] = None
    is_archived: bool = False


class UserPublicListResponse(BaseModel):
    items: list[UserPublicResponse]
    missing_ids: list[int] = []


@router.get("/public", response_model=UserPublicListResponse)
async def get_users_public_batch(
    request: Request,
    ids: str = Query(
        ...,
        description="Список ID через запятую, например ids=1,2,3 (максимум 200)",
    ),
    include_archived: bool = Query(True),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_auth),
):
    r = await auth_service_request(
        "GET",
        "/users/public",
        bearer_for_upstream(request, authorization),
        params={"ids": ids, "include_archived": include_archived},
    )
    if r.status_code == 400:
        try:
            d = r.json().get("detail", "Bad request")
        except Exception:
            d = "Bad request"
        raise HTTPException(status_code=400, detail=d)
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    return r.json()


@router.get("/colleagues", response_model=UserPublicListResponse)
async def list_colleagues(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_auth),
):
    """Каталог коллег (public projection) — для чата, контактов, выбора участников."""
    r = await auth_service_request(
        "GET",
        "/users/colleagues",
        bearer_for_upstream(request, authorization),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    return r.json()


@router.get("/partners", response_model=UserPublicListResponse)
async def list_partners(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_auth),
):
    """Список партнёров (public projection) — для выбора согласующего в заявках."""
    r = await auth_service_request(
        "GET",
        "/users/partners",
        bearer_for_upstream(request, authorization),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    return r.json()


@router.get("/{user_id}/public", response_model=UserPublicResponse)
async def get_user_public(
    request: Request,
    user_id: int,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_auth),
):
    r = await auth_service_request(
        "GET",
        f"/users/{user_id}/public",
        bearer_for_upstream(request, authorization),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User not found")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    return r.json()


@router.get("")
async def list_users(
    request: Request,
    include_archived: bool = Query(False, description="Include archived users"),
    skip: int = Query(0, ge=0),
    limit: Optional[int] = Query(
        None,
        ge=1,
        le=200,
        description="If set, returns {items,total,skip,limit,summary}; omit for full list",
    ),
    q: Optional[str] = Query(None, description="Search by name, email, or role"),
    role: Optional[str] = Query(None, description="Exact role filter"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_admin_or_it),
):
    params: dict = {"include_archived": include_archived, "skip": skip}
    if limit is not None:
        params["limit"] = limit
    if q is not None and q.strip():
        params["q"] = q.strip()
    if role is not None and role.strip() and role.strip().lower() != "all":
        params["role"] = role.strip()
    r = await auth_service_request(
        "GET",
        "/users",
        bearer_for_upstream(request, authorization),
        params=params,
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 403:
        try:
            d = r.json().get("detail", "Forbidden")
        except Exception:
            d = "Forbidden"
        raise HTTPException(status_code=403, detail=d)
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    payload = r.json()
    if isinstance(payload, list):
        return _normalize_desktop_backgrounds(payload)
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        out = dict(payload)
        out["items"] = _normalize_desktop_backgrounds(out["items"])
        return out
    return payload


@router.patch("/me/weekly-capacity-hours", response_model=UserResponse)
async def patch_me_weekly_capacity(
    request: Request,
    body: WeeklyCapacityPatchBody,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_auth),
):

    user = await verify_bearer_and_get_user(request, authorization)
    uid = user.get("id")
    if not uid:
        raise HTTPException(status_code=401, detail="User not found")
    settings = get_settings()
    base = (settings.time_tracking_service_url or "").strip().rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail="Time tracking service not configured")
    hours = float(body.weekly_capacity_hours)
    au = bearer_for_upstream(request, authorization)
    auth_headers = {"Authorization": au} if au else {}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{base}/users/{uid}", headers=auth_headers)
            if r.status_code == 200:
                r2 = await client.patch(
                    f"{base}/users/{uid}/weekly-capacity-hours",
                    json={"weekly_capacity_hours": hours},
                    headers=auth_headers,
                )
            elif r.status_code == 404:
                tt_role = (
                    (user.get("time_tracking_role") or user.get("timeTrackingRole") or "") or ""
                ).strip()
                pos = user.get("position")
                pos_s = str(pos).strip() if pos is not None and str(pos).strip() else None
                if tt_role in ("user", "manager") and not pos_s:
                    raise HTTPException(
                        status_code=400,
                        detail="Для нормы часов в учёте времени у сотрудника должна быть указана должность.",
                    )
                r2 = await client.post(
                    f"{base}/users",
                    json={
                        "auth_user_id": uid,
                        "email": user["email"],
                        "display_name": user.get("display_name"),
                        "picture": user.get("picture"),
                        "position": pos_s,
                        "role": tt_role,
                        "is_blocked": user.get("is_blocked", False),
                        "is_archived": user.get("is_archived", False),
                        "weekly_capacity_hours": hours,
                    },
                    headers=auth_headers,
                )
            else:
                raise HTTPException(status_code=503, detail="Time tracking service error")
            if r2.status_code >= 400:
                detail = (r2.text or "Time tracking error")[:500]
                raise HTTPException(status_code=r2.status_code, detail=detail)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Time tracking service unavailable")
    user["weekly_capacity_hours"] = hours
    return _normalize_desktop_background_url(user)


@router.get("/{user_id}", response_model=UserDetailResponse)
async def get_user_detail(
    request: Request,
    user_id: int,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(verify_user_detail_access),
):
    r = await auth_service_request("GET", f"/users/{user_id}", bearer_for_upstream(request, authorization))
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 403:
        try:
            d = r.json().get("detail", "Forbidden")
        except Exception:
            d = "Forbidden"
        raise HTTPException(status_code=403, detail=d)
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User not found")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    detail = r.json()
    cap = await fetch_weekly_capacity_hours(user_id, bearer_for_upstream(request, authorization))
    detail["weekly_capacity_hours"] = cap
    return _normalize_desktop_background_url(detail)


@router.patch("/{user_id}/role", response_model=UserDetailResponse)
async def set_user_role(
    request: Request,
    user_id: int,
    body: SetRoleRequest,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_main_admin_or_administrator),
):
    r = await auth_service_request(
        "PATCH",
        f"/users/{user_id}/role",
        bearer_for_upstream(request, authorization),
        json=body.model_dump(),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User not found")
    if r.status_code == 403:
        try:
            detail = r.json().get("detail", "Forbidden")
        except Exception:
            detail = "Forbidden"
        raise HTTPException(status_code=403, detail=detail)
    if r.status_code == 400:
        try:
            detail = r.json().get("detail", "Bad request")
        except Exception:
            detail = "Bad request"
        raise HTTPException(status_code=400, detail=detail)
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    return _normalize_desktop_background_url(r.json())


@router.patch("/{user_id}/block", response_model=UserDetailResponse)
async def block_user(
    request: Request,
    user_id: int,
    body: BlockUserRequest,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_admin),
):
    r = await auth_service_request(
        "PATCH",
        f"/users/{user_id}/block",
        bearer_for_upstream(request, authorization),
        json=body.model_dump(),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User not found")
    if r.status_code == 403:
        raise HTTPException(status_code=403, detail="Forbidden")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    user_payload = r.json()
    await _sync_time_tracking_user(user_payload, bearer_for_upstream(request, authorization))
    return _normalize_desktop_background_url(user_payload)


@router.patch("/{user_id}/archive", response_model=UserDetailResponse)
async def archive_user(
    request: Request,
    user_id: int,
    body: ArchiveUserRequest,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_admin),
):
    r = await auth_service_request(
        "PATCH",
        f"/users/{user_id}/archive",
        bearer_for_upstream(request, authorization),
        json=body.model_dump(),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User not found")
    if r.status_code == 403:
        raise HTTPException(status_code=403, detail="Forbidden")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    user_payload = r.json()
    await _sync_time_tracking_user(user_payload, bearer_for_upstream(request, authorization))
    return _normalize_desktop_background_url(user_payload)


@router.patch("/{user_id}/time-tracking-role", response_model=UserDetailResponse)
async def set_time_tracking_role(
    request: Request,
    user_id: int,
    body: TimeTrackingRoleRequest,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_admin),
):

    r = await auth_service_request(
        "PATCH",
        f"/users/{user_id}/time-tracking-role",
        bearer_for_upstream(request, authorization),
        json=body.model_dump(),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User not found")
    if r.status_code == 403:
        raise HTTPException(status_code=403, detail="Forbidden")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    user_payload = r.json()
    await _sync_time_tracking_user(user_payload, bearer_for_upstream(request, authorization))
    return _normalize_desktop_background_url(user_payload)


@router.patch("/{user_id}/initials", response_model=UserDetailResponse)
async def set_user_initials(
    request: Request,
    user_id: int,
    body: SetInitialsRequest,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_admin),
):
    r = await auth_service_request(
        "PATCH",
        f"/users/{user_id}/initials",
        bearer_for_upstream(request, authorization),
        json=body.model_dump(),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User not found")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Auth service error")
    user_payload = r.json()
    cap = await fetch_weekly_capacity_hours(user_id, bearer_for_upstream(request, authorization))
    user_payload["weekly_capacity_hours"] = cap
    return _normalize_desktop_background_url(user_payload)


@router.patch("/me/initials", response_model=UserResponse)
async def set_my_initials(
    request: Request,
    body: SetInitialsRequest,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_auth),
):
    r = await auth_service_request(
        "PATCH",
        "/users/me/initials",
        bearer_for_upstream(request, authorization),
        json=body.model_dump(),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text or "Auth service error")
    merged = await merge_weekly_capacity_into_user(r.json(), bearer_for_upstream(request, authorization))
    return _normalize_desktop_background_url(merged)


@router.patch("/{user_id}/position", response_model=UserDetailResponse)
async def set_position(
    request: Request,
    user_id: int,
    body: SetPositionRequest,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    _: dict = Depends(require_admin),
):

    r = await auth_service_request(
        "PATCH",
        f"/users/{user_id}/position",
        bearer_for_upstream(request, authorization),
        json=body.model_dump(),
    )
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="User not found")
    if r.status_code == 403:
        raise HTTPException(status_code=403, detail="Forbidden")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    user_payload = r.json()
    await _sync_time_tracking_user(user_payload, bearer_for_upstream(request, authorization))
    return _normalize_desktop_background_url(user_payload)
