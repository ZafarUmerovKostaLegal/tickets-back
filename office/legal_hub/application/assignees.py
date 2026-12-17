"""Responsible people of a task: the main one lives in the task row, the others in their own table."""

from __future__ import annotations

from office.legal_hub.infrastructure.models import LegalHubTaskAssigneeModel, LegalHubTaskModel

MAX_ASSIGNEES = 20


def responsible_ids(row: LegalHubTaskModel) -> list[int]:
    """The main assignee first, then the others in the order they were added."""
    return list(dict.fromkeys([row.assignee_user_id, *(extra.user_id for extra in getattr(row, "co_assignees", ()))]))


def responsible_out(row: LegalHubTaskModel) -> list[dict]:
    people = [{"userId": row.assignee_user_id, "name": row.assignee_name or "", "code": row.assignee_code or ""}]
    people += [
        {"userId": extra.user_id, "name": extra.name or "", "code": extra.code or ""}
        for extra in row.co_assignees
        if extra.user_id != row.assignee_user_id
    ]
    return people


def unique_people(people: list[dict]) -> list[dict]:
    found: dict[int, dict] = {}
    for person in people:
        found.setdefault(person["userId"], person)
    return list(found.values())


def set_responsible(row: LegalHubTaskModel, people: list[dict]) -> None:
    """Replace the whole list; links of people who stay are updated in place."""
    main, *others = unique_people(people)
    row.assignee_user_id = main["userId"]
    row.assignee_name = main["name"]
    row.assignee_code = main["code"]
    known = {extra.user_id: extra for extra in row.co_assignees}
    links = []
    for position, person in enumerate(others):
        link = known.get(person["userId"]) or LegalHubTaskAssigneeModel(user_id=person["userId"])
        link.name, link.code, link.position = person["name"], person["code"], position
        links.append(link)
    row.co_assignees = links
