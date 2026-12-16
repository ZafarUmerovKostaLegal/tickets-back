from typing import Optional

import httpx
from fastapi import Header, HTTPException

from infrastructure.config import get_settings
from backend_common.org_access import user_role_allowed

ROLES_VIEW = {
    "Главный администратор",
    "Администратор",
    "Партнер",
    "IT отдел",
    "Офис менеджер",
    "Офис-менеджер",
    "Сотрудник",
}
ROLES_MANAGE = {
    "Главный администратор",
    "Администратор",
    "Партнер",
    "Офис менеджер",
    "Офис-менеджер",
}


# Everyone else sees only the documents they are responsible for or assigned to.
ROLES_VIEW_ALL = ROLES_MANAGE | {"IT отдел"}


def _normalize_role_key(role: str) -> str:
    return (role or "").strip().lower().replace("ё", "е")


def _user_in_roles(user: dict, allowed: set[str]) -> bool:
    """Главный администратор — везде; должность «IT specialist» — там, где партнёр."""
    return user_role_allowed(user, allowed)


async def get_current_user(authorization: Optional[str] = Header(None, alias="Authorization")):
    if not authorization or not authorization.strip():
        raise HTTPException(status_code=401, detail="Authorization required")
    settings = get_settings()
    base = settings.auth_service_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"{base}/users/me",
                headers={"Authorization": authorization},
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Auth service unavailable")
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if r.status_code >= 400:
        raise HTTPException(status_code=503, detail="Auth service error")
    return r.json()


def check_view_role(user: dict) -> None:
    if not _user_in_roles(user, ROLES_VIEW):
        raise HTTPException(status_code=403, detail="Недостаточно прав для раздела корреспонденции")


def visible_to_user_id(user: dict) -> int | None:
    """The user whose own documents are the only visible ones; None when the whole registry is open."""
    return None if _user_in_roles(user, ROLES_VIEW_ALL) else int(user["id"])


def can_see_document(user: dict, responsible_user_id: int | None, partner_user_id: int | None) -> bool:
    uid = visible_to_user_id(user)
    return uid is None or uid in (responsible_user_id, partner_user_id)


def check_manage_role(user: dict) -> None:
    if not _user_in_roles(user, ROLES_MANAGE):
        raise HTTPException(
            status_code=403,
            detail="Действие доступно администратору, партнёру или делопроизводителю",
        )
