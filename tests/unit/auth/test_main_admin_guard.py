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
