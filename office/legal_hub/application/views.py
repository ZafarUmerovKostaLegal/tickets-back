from __future__ import annotations

from collections.abc import Iterable

TASK_PRIORITIES = frozenset({"high", "normal", "low"})

TASK_STATUSES = frozenset({
    "in_progress",
    "waiting_external",
    "pending_review",
    "in_review",
    "changes_required",
    "reviewing",
    "todo",
    "progress",
    "wait",
    "changes",
    "associate",
    "partner",
})

TASK_VIEWS = frozenset({"mine", "review", "team"})


def task_in_view(
    *,
    assignee_user_id: int,
    reviewer_user_id: int | None,
    user_id: int,
    view: str,
    co_assignee_ids: Iterable[int] = (),
    co_reviewer_ids: Iterable[int] = (),
) -> bool:
    if view == "team":
        return True
    if view == "mine":
        return assignee_user_id == user_id or user_id in co_assignee_ids
    if view == "review":
        return reviewer_user_id == user_id or user_id in co_reviewer_ids
    raise ValueError(view)
