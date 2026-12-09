from __future__ import annotations
from backend_common.org_access import is_partner_equivalent


def normalize_role_key(value: str | None) -> str:
    return (
        (value or "")
        .strip()
        .lower()
        .replace("ё", "е")
        .replace("-", " ")
        .replace("  ", " ")
    )


_ADMIN_KEYS = frozenset({"главный администратор", "администратор"})


def can_access_hr(role: str | None, position: str | None = None) -> bool:
    """Администраторы и партнёры (включая должность IT specialist). Та же граница, что у «Бухгалтерии»."""
    if is_partner_equivalent(role, position):
        return True
    for raw in (role, position):
        key = normalize_role_key(raw)
        if not key:
            continue
        if key in _ADMIN_KEYS:
            return True
        if "партнер" in key or "partner" in key:
            return True
    return False
