from typing import Optional

import httpx
from fastapi import Header, HTTPException

from infrastructure.config import get_settings
from backend_common.org_access import user_is_main_admin, user_is_office_manager, user_role_allowed

ROLES_VIEW = {
    "Главный администратор",
    "Администратор",
    "Партнер",
    "IT отдел",
    "Офис менеджер",
    "Сотрудник",
}
ROLES_MODERATE = {"Главный администратор", "Администратор", "Партнер"}
ROLES_ADMIN_EDIT = {"Главный администратор", "Администратор"}

MAIN_ADMIN_ROLE = "Главный администратор"


def _normalize_role_key(role: str) -> str:

    r = (role or "").strip().lower().replace("ё", "е")
    return r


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
        raise HTTPException(
            status_code=403,
            detail="Недостаточно прав для раздела расходов",
        )


def check_moderate_role(user: dict) -> None:
    if not _user_in_roles(user, ROLES_MODERATE):
        raise HTTPException(
            status_code=403,
            detail="Действие доступно только ролям модерации (администратор, партнёр)",
        )


def is_admin_editor(user: dict) -> bool:
    return _user_in_roles(user, ROLES_ADMIN_EDIT)


def check_main_admin(user: dict) -> None:

    if not user_is_main_admin(user):
        raise HTTPException(
            status_code=403,
            detail="Действие доступно только главному администратору",
        )


def is_moderator(user: dict) -> bool:
    return _user_in_roles(user, ROLES_MODERATE)


def is_view_only_office_manager(user: dict) -> bool:
    """Office managers see every request and add their own, but do not act on requests already sent."""
    return user_is_office_manager(user) and not is_moderator(user)


def is_time_tracking_manager(user: dict) -> bool:

    tt = (user.get("time_tracking_role") or user.get("timeTrackingRole") or "").strip().lower()
    return tt == "manager"


def created_by_filter_for_user(user: dict) -> int | None:

    if _normalize_role_key(user.get("role") or "") == _normalize_role_key("Сотрудник"):
        return int(user["id"])
    return None


def ensure_not_moderating_own_expense(user: dict, created_by_user_id: int) -> None:

    if get_settings().expense_allow_self_moderation:
        return
    if is_moderator(user) and int(user["id"]) == int(created_by_user_id):
        raise HTTPException(
            status_code=403,
            detail="Нельзя модерировать собственную заявку",
        )


DEFAULT_PAYMENT_CONFIRMER_EMAILS = (
    "aakhmadjonov@kostalegal.com",
    "testeracc@kostalegal.com",
)


def parse_payment_confirmer_emails(raw: str | None) -> set[str]:
    text = (raw or "").replace(";", ",")
    emails = {part.strip().lower() for part in text.split(",") if part.strip()}
    emails.update(DEFAULT_PAYMENT_CONFIRMER_EMAILS)
    return emails


def is_reimbursement_payment_confirmer(user: dict) -> bool:
    settings = get_settings()
    actual = str(user.get("email") or "").strip().lower()
    display = str(user.get("display_name") or user.get("displayName") or "").strip().lower()
    allowed = parse_payment_confirmer_emails(settings.expense_payment_confirmer_email)
    allowed_locals = {email.split("@", 1)[0] for email in allowed}
    if actual:
        if actual in allowed or actual.split("@", 1)[0] in allowed_locals:
            return True
    if display:
        if display in allowed or display in allowed_locals:
            return True
        if "aakhmadjonov" in display or "akhmadjonov" in display or "testeracc" in display:
            return True
    if actual and ("aakhmadjonov" in actual or "akhmadjonov" in actual or "testeracc" in actual):
        return True
    return False


def ensure_reimbursement_payment_confirmer(user: dict) -> None:
    """Employee personal-card payout may only be confirmed by designated users."""
    if is_reimbursement_payment_confirmer(user):
        return
    raise HTTPException(
        status_code=403,
        detail="Возмещение подтверждает только назначенный сотрудник (подтверждение оплаты)",
    )
