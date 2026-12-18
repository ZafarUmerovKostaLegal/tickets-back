"""Reviewers of a task. The first one lives in the task row (`reviewer_user_id`); when there are several,
all of them, the first included, are listed in their own table together with who has accepted the work."""

from __future__ import annotations

from collections.abc import Iterable

from office.legal_hub.infrastructure.models import LegalHubTaskModel, LegalHubTaskReviewerModel

MAX_REVIEWERS = 10


def reviewer_ids(row: LegalHubTaskModel) -> list[int]:
    links = getattr(row, "reviewer_links", ())
    if links:
        return [link.user_id for link in links]
    return [row.reviewer_user_id] if row.reviewer_user_id else []


def approved_ids(row: LegalHubTaskModel) -> set[int]:
    return {link.user_id for link in getattr(row, "reviewer_links", ()) if link.approved}


def reviewers_out(row: LegalHubTaskModel) -> list[dict]:
    approved = approved_ids(row)
    return [{"userId": uid, "approved": uid in approved} for uid in reviewer_ids(row)]


def set_reviewers(row: LegalHubTaskModel, ids: Iterable[int]) -> None:
    """Replace the list; those who stay keep their decision."""
    people = list(dict.fromkeys(uid for uid in ids if uid))
    row.reviewer_user_id = people[0] if people else None
    if len(people) < 2:
        row.reviewer_links = []
        return
    known = {link.user_id: link for link in row.reviewer_links}
    links = []
    for position, uid in enumerate(people):
        link = known.get(uid) or LegalHubTaskReviewerModel(user_id=uid, approved=False)
        link.position = position
        links.append(link)
    row.reviewer_links = links


def reset_approvals(row: LegalHubTaskModel) -> None:
    """A new round of review (sent again, or returned for changes): everybody decides anew."""
    for link in row.reviewer_links:
        link.approved = False


def several(row: LegalHubTaskModel) -> bool:
    return len(reviewer_ids(row)) > 1


def accept(row: LegalHubTaskModel, uid: int) -> bool:
    """Record the acceptance of one reviewer; True once the work is accepted by everybody."""
    if not several(row):
        return True
    for link in row.reviewer_links:
        if link.user_id == uid:
            link.approved = True
    return all(link.approved for link in row.reviewer_links)
