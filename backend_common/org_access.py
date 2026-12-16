from __future__ import annotations

from typing import Any, Iterable, Optional

MAIN_ADMIN_ROLE = "Главный администратор"
PARTNER_ROLE = "Партнер"
IT_SPECIALIST_POSITION = "IT specialist"

# Должности, приравненные к партнёру (ключи после normalize_org_key).
PARTNER_EQUIVALENT_POSITION_KEYS: frozenset[str] = frozenset({"it specialist"})


def normalize_org_key(value: Optional[str]) -> str:
    """Регистр, «ё», дефисы и пробелы не важны: «Офис-менеджер» == «офис менеджер»."""
    return " ".join((value or "").strip().lower().replace("ё", "е").replace("-", " ").split())


_OFFICE_MANAGER_KEY = "офис менеджер"
_MAIN_ADMIN_KEY = normalize_org_key(MAIN_ADMIN_ROLE)


def is_main_admin(role: Optional[str]) -> bool:
    return normalize_org_key(role) == _MAIN_ADMIN_KEY


def is_office_manager(role: Optional[str]) -> bool:
    return normalize_org_key(role) == _OFFICE_MANAGER_KEY


def _mentions_partner(key: str) -> bool:
    return "партнер" in key or "partner" in key


def is_partner_role(role: Optional[str]) -> bool:
    return _mentions_partner(normalize_org_key(role))


def is_partner_position(position: Optional[str]) -> bool:
    key = normalize_org_key(position)
    return _mentions_partner(key) or key in PARTNER_EQUIVALENT_POSITION_KEYS


def is_partner_equivalent(role: Optional[str], position: Optional[str] = None) -> bool:
    """Партнёр по роли или по должности (Partner / IT specialist)."""
    return is_partner_role(role) or is_partner_position(position)


def is_partner_or_main_admin(role: Optional[str], position: Optional[str] = None) -> bool:
    return is_main_admin(role) or is_partner_equivalent(role, position)


def role_allowed(role: Optional[str], allowed: Iterable[str], position: Optional[str] = None) -> bool:
    """Роль входит в набор разрешённых с учётом главного администратора и должностей-партнёров."""
    if is_main_admin(role):
        return True
    keys = {normalize_org_key(a) for a in allowed}
    rk = normalize_org_key(role)
    if rk and rk in keys:
        return True
    if any(_mentions_partner(k) for k in keys) and is_partner_equivalent(role, position):
        return True
    return False


def _field(user: Any, name: str) -> Optional[str]:
    if user is None:
        return None
    if isinstance(user, dict):
        value = user.get(name)
    else:
        value = getattr(user, name, None)
    return value if isinstance(value, str) else None


def user_role_allowed(user: Any, allowed: Iterable[str]) -> bool:
    """То же для объекта пользователя (dict из /users/me или ORM-модель)."""
    return role_allowed(_field(user, "role"), allowed, _field(user, "position"))


def user_is_main_admin(user: Any) -> bool:
    return is_main_admin(_field(user, "role"))


def user_is_office_manager(user: Any) -> bool:
    return is_office_manager(_field(user, "role"))


def user_is_partner_equivalent(user: Any) -> bool:
    return is_partner_equivalent(_field(user, "role"), _field(user, "position"))


def user_is_partner_or_main_admin(user: Any) -> bool:
    return user_is_main_admin(user) or user_is_partner_equivalent(user)
