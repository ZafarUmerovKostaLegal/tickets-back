"""Secret Santa draw: one closed loop, so every participant gives exactly one gift and gets exactly one."""

from __future__ import annotations

import secrets

ADMIN_ROLES = frozenset({"главный администратор", "администратор", "admin", "super_admin", "superadmin"})
MIN_PARTICIPANTS = 3
# Pilot: the game is open only to these logins until it is launched for everyone.
PILOT_LOGINS = frozenset({"zumerov"})


def santa_allowed(email: str | None) -> bool:
    login = (email or "").strip().lower().split("@", 1)[0]
    return login in PILOT_LOGINS


def is_santa_admin(role: str | None) -> bool:
    return (role or "").strip().lower() in ADMIN_ROLES


def draw_pairs(user_ids: list[int]) -> dict[int, int]:
    """Giver -> receiver. A random single cycle: nobody draws themselves and no closed pairs split the group."""
    people = list(dict.fromkeys(user_ids))
    if len(people) < MIN_PARTICIPANTS:
        raise ValueError(f"Нужно минимум {MIN_PARTICIPANTS} участника")
    order = people[:]
    rng = secrets.SystemRandom()
    rng.shuffle(order)
    return {order[i]: order[(i + 1) % len(order)] for i in range(len(order))}


def wheel_names(names: list[str], *, size: int = 12) -> list[str]:
    """Names on the wheel are decoration: shuffled every time, so their order tells nothing."""
    pool = [name for name in names if name.strip()]
    rng = secrets.SystemRandom()
    rng.shuffle(pool)
    return pool[:size]
