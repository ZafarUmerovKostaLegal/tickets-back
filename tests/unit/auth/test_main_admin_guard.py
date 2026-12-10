from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from presentation.routes.user_routes import guard_main_admin_target


class _Repo:
    def __init__(self, role):
        self.role = role

    async def get_by_id(self, user_id):
        return SimpleNamespace(id=user_id, role=self.role)


@pytest.mark.parametrize("actor", ["Администратор", "Партнер"])
async def test_admin_or_partner_cannot_touch_main_admin(actor):
    with pytest.raises(HTTPException) as exc:
        await guard_main_admin_target(_Repo("Главный администратор"), 1, SimpleNamespace(role=actor))
    assert exc.value.status_code == 403


async def test_admin_may_manage_regular_user():
    await guard_main_admin_target(_Repo("Сотрудник"), 1, SimpleNamespace(role="Администратор"))


async def test_main_admin_may_manage_main_admin():
    await guard_main_admin_target(_Repo("Главный администратор"), 1, SimpleNamespace(role="Главный администратор"))


import presentation.routes.user_routes as user_routes  # noqa: E402
from presentation.routes.user_routes import set_user_role  # noqa: E402

MAIN = "Главный администратор"
PARTNER = "Партнер"


class _Users:
    def __init__(self, roles: dict[int, str]):
        self.roles = dict(roles)

    async def get_by_id(self, user_id):
        role = self.roles.get(user_id)
        return SimpleNamespace(id=user_id, role=role) if role else None

    async def set_role(self, user_id, role):
        if user_id not in self.roles:
            return None
        self.roles[user_id] = role
        return SimpleNamespace(id=user_id, role=role)


class _Roles:
    def __init__(self, users: _Users):
        self.users = users

    async def get_by_name(self, name):
        return {"name": name}

    async def count_users_with_role(self, role_name):
        return sum(1 for r in self.users.roles.values() if r == role_name)


class _Session:
    async def commit(self):
        pass

    async def rollback(self):
        pass


async def _assign(monkeypatch, roles, actor_id, target_id, role):
    monkeypatch.setattr(user_routes, "_user_to_detail", lambda u: u)
    users = _Users(roles)
    actor = SimpleNamespace(id=actor_id, role=users.roles[actor_id])
    out = await set_user_role(target_id, SimpleNamespace(role=role), actor, _Session(), users, _Roles(users))
    return out, users.roles


async def test_first_main_admin_can_be_assigned_once(monkeypatch):
    _, roles = await _assign(monkeypatch, {1: PARTNER, 2: PARTNER}, 1, 1, MAIN)
    assert roles == {1: MAIN, 2: PARTNER}


async def test_second_main_admin_is_refused_for_partner(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await _assign(monkeypatch, {1: MAIN, 2: PARTNER}, 2, 2, MAIN)
    assert exc.value.status_code == 403
    assert "уже назначен" in exc.value.detail


async def test_main_admin_transfers_role_and_becomes_partner(monkeypatch):
    out, roles = await _assign(monkeypatch, {1: MAIN, 2: PARTNER}, 1, 2, MAIN)
    assert out.role == MAIN
    assert roles == {1: PARTNER, 2: MAIN}


async def test_main_admin_cannot_drop_own_role(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await _assign(monkeypatch, {1: MAIN}, 1, 1, PARTNER)
    assert exc.value.status_code == 400


async def test_partner_can_change_regular_roles(monkeypatch):
    _, roles = await _assign(monkeypatch, {1: PARTNER, 2: "Сотрудник"}, 1, 2, "Администратор")
    assert roles[2] == "Администратор"


async def test_partner_cannot_demote_main_admin(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await _assign(monkeypatch, {1: MAIN, 2: PARTNER}, 2, 1, PARTNER)
    assert exc.value.status_code == 403
