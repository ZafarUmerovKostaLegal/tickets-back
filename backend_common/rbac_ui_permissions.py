

from __future__ import annotations

from typing import Any, Optional

from backend_common.org_access import is_main_admin, role_allowed
from backend_common.tt_position_access import position_has_tt_full_ops_no_reports

RBAC_UI_VERSION = 1


MAIN_ADMIN = "Главный администратор"
ADMIN = "Администратор"
PARTNER = "Партнер"
IT = "IT отдел"
OFFICE_MGR_SPACE = "Офис менеджер"
OFFICE_MGR_HYPHEN = "Офис-менеджер"
EMPLOYEE = "Сотрудник"

USERS_VIEW_DIRECTORY: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        IT,
        OFFICE_MGR_SPACE,
        OFFICE_MGR_HYPHEN,
    }
)

USERS_MANAGE_BLOCK_ARCHIVE: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})


USERS_ASSIGN_ORG_ROLES: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})

TICKETS_CROSS_USER: frozenset[str] = frozenset(
    {
        IT,
        ADMIN,
        MAIN_ADMIN,
        PARTNER,
    }
)

ATTENDANCE_VIEW: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        IT,
        OFFICE_MGR_SPACE,
        OFFICE_MGR_HYPHEN,
        EMPLOYEE,
    }
)

ATTENDANCE_WORKDAY_WRITE: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        IT,
    }
)

ATTENDANCE_HIKVISION_MAPPINGS: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})

VACATION_VIEW: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        IT,
        OFFICE_MGR_SPACE,
        OFFICE_MGR_HYPHEN,
        EMPLOYEE,
    }
)

VACATION_MANAGE_SCHEDULE: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        OFFICE_MGR_SPACE,
        OFFICE_MGR_HYPHEN,
    }
)

# Who may file a leave request on behalf of any employee (with or without a portal account).
VACATION_FILE_FOR_ANY: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER, OFFICE_MGR_SPACE, OFFICE_MGR_HYPHEN})

# Whose requests for others may ignore the rule on splitting the annual leave.
VACATION_FILE_ANY_LENGTH: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})

EXPENSES_VIEW: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        IT,
        OFFICE_MGR_SPACE,
        EMPLOYEE,
    }
)

EXPENSES_MODERATE: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})

EXPENSES_ADMIN_EDIT: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})

TIME_TRACKING_VIEW_DIRECTORY: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        IT,
        OFFICE_MGR_SPACE,
    }
)

TIME_TRACKING_MANAGE_ORG: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})

_VIEW_TIME_ENTRIES: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        IT,
        OFFICE_MGR_SPACE,
    }
)

_MANAGE_TIME_ENTRIES: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})

INVENTORY_WRITE: frozenset[str] = frozenset({IT, ADMIN, OFFICE_MGR_SPACE, PARTNER})


NOTIFICATIONS_WRITE: frozenset[str] = frozenset({PARTNER, IT, OFFICE_MGR_SPACE, OFFICE_MGR_HYPHEN})

HOURLY_VIEW: frozenset[str] = frozenset(
    {
        MAIN_ADMIN,
        ADMIN,
        PARTNER,
        IT,
        OFFICE_MGR_SPACE,
    }
)

HOURLY_MANAGE: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})

HOURLY_ADMIN_RATES: frozenset[str] = frozenset({MAIN_ADMIN, ADMIN, PARTNER})


def normalize_role_key(role: str) -> str:

    return (role or "").strip().lower().replace("ё", "е")


def role_in_set(role: str, allowed: frozenset[str], position: Optional[str] = None) -> bool:
    """Главный администратор проходит любой набор; должность «IT specialist» — там, где разрешён партнёр."""
    return role_allowed(role, allowed, position)


def build_ui_permissions(
    org_role: Optional[str],
    time_tracking_role: Optional[str],
    position: Optional[str] = None,
) -> dict[str, Any]:

    r = org_role
    tt = (time_tracking_role or "").strip().lower()
    is_tt_user = tt == "user"
    is_tt_manager = tt == "manager"
    pos_tt_ops = position_has_tt_full_ops_no_reports(position)

    def role_in_set_p(allowed: frozenset[str]) -> bool:
        return role_in_set(r or "", allowed, position)

    caps: dict[str, Any] = {
        "v": RBAC_UI_VERSION,
        "can_view_user_directory": role_in_set_p(USERS_VIEW_DIRECTORY),
        "can_manage_users_block_archive": role_in_set_p(USERS_MANAGE_BLOCK_ARCHIVE),
        "can_assign_org_roles": role_in_set_p(USERS_ASSIGN_ORG_ROLES),
        "can_assign_main_administrator_role": is_main_admin(r),
        "tickets_can_view_all_org": role_in_set_p(TICKETS_CROSS_USER),
        "attendance_can_view": role_in_set_p(ATTENDANCE_VIEW),
        "attendance_can_edit_workday_settings": role_in_set_p(ATTENDANCE_WORKDAY_WRITE),
        "attendance_can_manage_hikvision_mappings": role_in_set_p(ATTENDANCE_HIKVISION_MAPPINGS),
        "vacation_can_view": role_in_set_p(VACATION_VIEW),
        "vacation_can_manage_schedule": role_in_set_p(VACATION_MANAGE_SCHEDULE)
        or position_has_tt_full_ops_no_reports(position),
        "expenses_can_view": role_in_set_p(EXPENSES_VIEW),
        "expenses_can_moderate": role_in_set_p(EXPENSES_MODERATE),
        "expenses_can_admin_edit": role_in_set_p(EXPENSES_ADMIN_EDIT),
        "time_tracking_can_view_directory": role_in_set_p(TIME_TRACKING_VIEW_DIRECTORY) or pos_tt_ops,
        "time_tracking_can_manage_org_users": role_in_set_p(TIME_TRACKING_MANAGE_ORG) or pos_tt_ops,
        "time_tracking_can_view_time_entries_scope": role_in_set_p(_VIEW_TIME_ENTRIES) or pos_tt_ops,
        "time_tracking_can_manage_time_entries_scope": role_in_set_p(_MANAGE_TIME_ENTRIES) or pos_tt_ops,
        "time_tracking_can_view_reports": (role_in_set_p(_VIEW_TIME_ENTRIES) and not pos_tt_ops),
        "time_tracking_is_tt_user": is_tt_user,
        "time_tracking_is_tt_manager": is_tt_manager,
        "inventory_can_write": role_in_set_p(INVENTORY_WRITE),
        "notifications_can_write": role_in_set_p(NOTIFICATIONS_WRITE),
        "hourly_rates_can_view": role_in_set_p(HOURLY_VIEW) or pos_tt_ops,
        "hourly_rates_can_manage": role_in_set_p(HOURLY_MANAGE) or pos_tt_ops,
        "hourly_rates_admin_only_operations": role_in_set_p(HOURLY_ADMIN_RATES),
    }
    return caps
