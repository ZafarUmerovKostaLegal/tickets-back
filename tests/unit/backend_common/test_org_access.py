from types import SimpleNamespace

from backend_common.org_access import (
    is_main_admin,
    is_partner_equivalent,
    is_partner_or_main_admin,
    role_allowed,
    user_is_main_admin,
    user_is_partner_equivalent,
    user_role_allowed,
)
from backend_common.rbac_ui_permissions import build_ui_permissions


def test_main_admin_detection_is_lenient():
    assert is_main_admin("Главный администратор")
    assert is_main_admin("  главный  Администратор ")
    assert not is_main_admin("Администратор")
    assert not is_main_admin(None)


def test_main_admin_passes_any_role_set():
    assert role_allowed("Главный администратор", {"Партнер"})
    assert role_allowed("Главный администратор", set())
    assert user_role_allowed({"role": "Главный администратор"}, {"Бухгалтер"})


def test_it_specialist_is_partner_equivalent():
    assert is_partner_equivalent("Сотрудник", "IT specialist")
    assert is_partner_equivalent("Сотрудник", "IT-specialist")
    assert is_partner_equivalent("Сотрудник", "Partner")
    assert is_partner_equivalent("Партнёр", None)
    assert not is_partner_equivalent("Сотрудник", "Lawyer")
    assert not is_partner_equivalent("Сотрудник", "IT")


def test_role_allowed_partner_sets_admit_it_specialist():
    assert role_allowed("Сотрудник", {"Партнер", "Администратор"}, "IT specialist")
    # набор без партнёра — должность не помогает
    assert not role_allowed("Сотрудник", {"Администратор"}, "IT specialist")
    assert role_allowed("Офис-менеджер", {"Офис менеджер"})
    assert not role_allowed("Сотрудник", {"Партнер"}, "Lawyer")


def test_user_wrappers_accept_dicts_and_objects():
    assert user_is_main_admin(SimpleNamespace(role="Главный администратор"))
    assert user_is_partner_equivalent({"role": "Сотрудник", "position": "IT specialist"})
    assert user_role_allowed(SimpleNamespace(role="Сотрудник", position="IT specialist"), {"Партнер"})
    assert not user_role_allowed({"role": "Сотрудник"}, {"Партнер"})


def test_partner_or_main_admin():
    assert is_partner_or_main_admin("Главный администратор")
    assert is_partner_or_main_admin("Сотрудник", "IT specialist")
    assert not is_partner_or_main_admin("Администратор")


def test_ui_permissions_main_admin_gets_everything():
    perms = build_ui_permissions("Главный администратор", None)
    bool_flags = {k: v for k, v in perms.items() if isinstance(v, bool) and not k.startswith("time_tracking_is_")}
    denied = [k for k, v in bool_flags.items() if not v]
    assert denied == [], denied


def test_ui_permissions_it_specialist_matches_partner():
    partner = build_ui_permissions("Партнер", None)
    it = build_ui_permissions("Сотрудник", None, "IT specialist")
    diff = [k for k in partner if partner[k] is True and it.get(k) is not True]
    assert diff == [], diff
