"""Secret Santa draw: one closed loop, so every participant gives exactly one gift and gets exactly one."""

from __future__ import annotations

import secrets

ADMIN_ROLES = frozenset({"главный администратор", "администратор", "admin", "super_admin", "superadmin"})
MIN_PARTICIPANTS = 3
# Organizers besides admins: they set the participant list and run the draw.
ORGANIZER_LOGINS = frozenset({"zumerov"})


def is_santa_organizer(email: str | None) -> bool:
    login = (email or "").strip().lower().split("@", 1)[0]
    return login in ORGANIZER_LOGINS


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


def add_late_players(pairs: dict[int, int], revealed: set[int], new_ids: list[int]) -> dict[int, int]:
    """Splice late players into the drawn cycle after givers who have not looked yet, so nobody's known receiver changes."""
    result = dict(pairs)
    rng = secrets.SystemRandom()
    for uid in dict.fromkeys(new_ids):
        if uid in result:
            continue
        open_givers = [giver for giver in result if giver not in revealed]
        if not open_givers:
            raise ValueError("Все участники уже узнали получателя — добавить игрока можно только после сброса жеребьёвки")
        giver = rng.choice(open_givers)
        result[uid] = result[giver]
        result[giver] = uid
    return result

