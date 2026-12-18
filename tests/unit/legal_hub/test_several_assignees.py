import asyncio
import os
from datetime import date, timedelta

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

import httpx
import pytest

from support.service_path import ensure_service_in_path

PARTNER = {"id": 10, "role": "Партнёр", "display_name": "Partner A"}
LAWYER = {"id": 11, "role": "Сотрудник", "display_name": "Lawyer A"}
JUNIOR = {"id": 12, "role": "Сотрудник", "display_name": "Junior A"}
OUTSIDER = {"id": 20, "role": "Сотрудник", "display_name": "Lawyer B"}

TEAM_A = {"id": "team-a", "name": "Team A", "partner_auth_user_id": 10, "member_auth_user_ids": [11, 12],
          "members": [{"auth_user_id": 11, "display_name": "Lawyer A"}, {"auth_user_id": 12, "display_name": "Junior A"}]}
TEAM_B = {"id": "team-b", "name": "Team B", "partner_auth_user_id": 21, "member_auth_user_ids": [20, 12], "members": []}
MEMBERSHIP = {10: [TEAM_A], 11: [TEAM_A], 12: [TEAM_A, TEAM_B], 20: [TEAM_B]}


@pytest.fixture()
def hub(monkeypatch):
    ensure_service_in_path("legal_hub")
    from fastapi import FastAPI

    import office.legal_hub.application.task_mail as task_mail
    import office.legal_hub.application.teams as teams
    import office.legal_hub.presentation.routes.tasks as tasks_routes
    from office.legal_hub.infrastructure import models  # noqa: F401
    from office.legal_hub.infrastructure.database import Base, engine
    from office.legal_hub.presentation.deps import require_user
    from office.legal_hub.presentation.routes.tasks import router as tasks_router
    from office.legal_hub.presentation.routes.teams import router as teams_router

    async def fake_teams(user):
        return MEMBERSHIP.get(int(user["id"]), [])

    async def no_mail(*args, **kwargs):
        return None

    monkeypatch.setattr(teams, "_fetch_my_teams", fake_teams)
    monkeypatch.setattr(task_mail, "notify_assignee", no_mail)

    current = {"user": PARTNER}
    loop = asyncio.new_event_loop()
    app = FastAPI()
    app.include_router(tasks_router, prefix="/api/v1/legal-hub")
    app.include_router(teams_router, prefix="/api/v1/legal-hub")
    app.dependency_overrides[require_user] = lambda: current["user"]

    async def reset():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

    loop.run_until_complete(reset())

    class Client:
        def as_user(self, user):
            current["user"] = user
            return self

        def call(self, method, path, **kwargs):
            async def run():
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                    return await client.request(method, f"/api/v1/legal-hub{path}", **kwargs)

            return loop.run_until_complete(run())

        def ok(self, method, path, **kwargs):
            response = self.call(method, path, **kwargs)
            assert response.status_code < 300, response.text
            return response.json()

        def task(self, title, **extra):
            return self.ok("POST", "/tasks", json={"title": title, **extra})

    yield Client()

    async def dispose():
        await engine.dispose()

    loop.run_until_complete(dispose())
    loop.close()


@pytest.fixture()
def notified(monkeypatch, hub):
    import office.legal_hub.presentation.routes.tasks as tasks_routes

    calls: list[tuple[str, int]] = []

    async def fake_defer(name, **kwargs):
        calls.append((kwargs["kind"], kwargs["assignee_user_id"]))

    monkeypatch.setattr(tasks_routes, "defer", fake_defer)
    return calls


ANNA = {"userId": 11, "name": "Lawyer A", "code": "LA"}
IVAN = {"userId": 12, "name": "Junior A", "code": "JA"}


def ids(task):
    return [person["userId"] for person in task["assignees"]]


def test_every_responsible_person_gets_the_task(hub, notified):
    task = hub.as_user(PARTNER).task("SPA", assignees=[ANNA, IVAN, ANNA], status="todo")
    assert ids(task) == [11, 12] and task["assignees"][1] == IVAN
    assert (task["assigneeUserId"], task["assigneeName"], task["reviewerUserId"]) == (11, "Lawyer A", 10)
    assert notified == [("assigned", 11), ("assigned", 12)]

    for person in (LAWYER, JUNIOR):
        hub.as_user(person)
        assert [t["id"] for t in hub.ok("GET", "/tasks?view=mine")["items"]] == [task["id"]]
        assert hub.ok("GET", f"/tasks/{task['id']}")["actions"] == ["take", "submit", "reassign"]
        assert hub.ok("GET", "/summary")["mine"] == 1
    assert hub.as_user(PARTNER).ok("GET", "/tasks?view=mine")["items"] == []

    # The team of the second person sees the task as well.
    assert [t["id"] for t in hub.as_user(OUTSIDER).ok("GET", "/tasks?view=team")["items"]] == [task["id"]]


def test_list_is_edited_without_losing_the_rest(hub, notified):
    task = hub.as_user(PARTNER).task("Memo", assigneeUserId=11, assigneeName="Lawyer A", assigneeCode="LA")
    path = f"/tasks/{task['id']}"
    notified.clear()
    assert ids(hub.ok("PATCH", path, json={"assignees": [ANNA, IVAN]})) == [11, 12]
    assert notified == [("assigned", 12)]
    assert ids(hub.ok("GET", path)) == [11, 12]
    assert "ветственные" in hub.ok("GET", path)["history"][-1]["text"]

    # Other edits, and an old client that knows only one assignee, keep the second person.
    assert ids(hub.ok("PATCH", path, json={"title": "Memo 2"})) == [11, 12]
    assert ids(hub.ok("PATCH", path, json={"assigneeUserId": 10, "assigneeName": "Partner A"})) == [10, 12]
    # The second person becomes the main one: no duplicate stays behind.
    assert ids(hub.ok("PATCH", path, json={"assigneeUserId": 12})) == [12]
    assert ids(hub.ok("PATCH", path, json={"assignees": [IVAN, ANNA]})) == [12, 11]
    swapped = hub.ok("PATCH", path, json={"assignees": [ANNA, IVAN]})
    assert ids(swapped) == [11, 12] and swapped["assignees"] == [ANNA, IVAN]
    assert ids(hub.ok("PATCH", path, json={"assignees": [ANNA]})) == [11]
    assert ids(hub.ok("GET", path)) == [11]

    assert hub.call("PATCH", path, json={"assignees": []}).status_code == 422
    assert hub.call("PATCH", path, json={"assignees": [ANNA, {"userId": 20}]}).status_code == 403
    assert hub.call("POST", "/tasks", json={"title": "x", "assignees": [ANNA, {"userId": 20}]}).status_code == 403
    assert ids(hub.ok("GET", path)) == [11]


def test_review_result_reaches_everybody(hub, notified):
    task = hub.as_user(PARTNER).task("Minutes", assignees=[ANNA, IVAN], status="progress")
    action = f"/tasks/{task['id']}/action"
    notified.clear()
    hub.as_user(JUNIOR).ok("POST", action, json={"action": "submit"})
    hub.as_user(PARTNER).ok("POST", action, json={"action": "return", "comment": "Clause 4"})
    hub.ok("PATCH", f"/tasks/{task['id']}", json={"dueOn": "2026-12-30", "notifyDates": True})
    hub.ok("POST", action, json={"action": "approve"})
    assert notified[0] == ("review", 10)
    assert sorted(notified[1:]) == sorted((kind, uid) for kind in ("returned", "dates", "approved") for uid in (11, 12))


def test_one_of_several_hands_over_only_their_own_place(hub, notified):
    task = hub.as_user(PARTNER).task("Letter", assignees=[ANNA, IVAN], status="progress")
    action = f"/tasks/{task['id']}/action"
    moved = hub.as_user(JUNIOR).ok("POST", action, json={"action": "reassign", "userId": 10})
    assert ids(moved) == [11, 10] and moved["status"] == "progress"
    assert hub.as_user(LAWYER).call("POST", action, json={"action": "reassign", "userId": 11}).status_code == 400
    # Handing over to somebody already responsible simply leaves the task to them.
    left = hub.ok("POST", action, json={"action": "reassign", "userId": 10})
    assert ids(left) == [10] and left["status"] == "progress"
    alone = hub.as_user(PARTNER).ok("POST", action, json={"action": "reassign", "userId": 12})
    assert ids(alone) == [12] and alone["status"] == "todo"
    assert alone["assignees"][0]["name"] == "Junior A"


def test_dashboard_counts_the_task_once_and_for_each_person(hub):
    late = (date.today() - timedelta(days=2)).isoformat()
    hub.as_user(PARTNER).task("A1", assignees=[ANNA, IVAN], projectId="p1", status="progress", dueOn=late)
    stats = hub.ok("GET", "/stats")
    assert (stats["totals"]["open"], stats["totals"]["overdue"]) == (1, 1)
    assert {p["userId"]: (p["open"], p["overdue"]) for p in stats["people"]} | {10: 0} == {11: (1, 1), 12: (1, 1), 10: 0}
    assert hub.ok("GET", "/projects/map")["projects"][0]["people"] == [11, 12]


def test_startup_only_adds_a_table_next_to_existing_tasks():
    from sqlalchemy import create_engine, inspect

    from office.legal_hub.infrastructure import models
    from office.legal_hub.infrastructure.database import Base

    engine = create_engine("sqlite://")
    old = [table for table in Base.metadata.sorted_tables if table.name != "legal_hub_task_assignees"]
    Base.metadata.create_all(engine, tables=old)
    insert = (
        "INSERT INTO legal_hub_tasks (id, title, description, status, assignee_user_id, created_by_user_id, project_label,"
        " project_id, priority, instructions, approval, board_column, important, archived, assignee_name, assignee_code,"
        " created_at, updated_at) VALUES ('t1', 'Old', '', 'todo', 11, 10, '', '', 'normal', '', 0, '', 0, 0, 'Anna', 'AN',"
        " '2026-01-01', '2026-01-01')"
    )
    with engine.begin() as conn:
        conn.exec_driver_sql(insert)
        columns = inspect(conn).get_columns("legal_hub_tasks")
        before = conn.exec_driver_sql("SELECT * FROM legal_hub_tasks").fetchall()
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT * FROM legal_hub_tasks").fetchall() == before
        assert len(inspect(conn).get_columns("legal_hub_tasks")) == len(columns)
        assert conn.exec_driver_sql("SELECT count(*) FROM legal_hub_task_assignees").scalar() == 0
    assert models.LegalHubTaskAssigneeModel.__tablename__ in inspect(engine).get_table_names()


def test_completed_follows_approved(hub, notified):
    """«Завершено»: after «Утверждено», the result has been sent to the client."""
    task = hub.as_user(PARTNER).task("Opinion", assignees=[ANNA, IVAN], status="progress")
    path, action = f"/tasks/{task['id']}", f"/tasks/{task['id']}/action"
    assert hub.call("PATCH", path, json={"boardColumn": "completed"}).status_code == 409
    assert "complete" not in hub.as_user(LAWYER).ok("GET", path)["actions"]
    assert hub.call("POST", action, json={"action": "complete"}).status_code == 409

    hub.as_user(PARTNER).ok("POST", action, json={"action": "approve"})
    assert hub.as_user(JUNIOR).ok("GET", path)["actions"] == ["complete"]
    assert hub.as_user(PARTNER).ok("GET", path)["actions"] == ["complete", "return"]
    notified.clear()
    done = hub.as_user(JUNIOR).ok("POST", action, json={"action": "complete"})
    assert done["boardColumn"] == "completed" and done["actions"] == [] and notified == []
    assert done["history"][-1]["kind"] == "completed"
    assert hub.as_user(PARTNER).ok("GET", path)["actions"] == ["return"]
    assert hub.call("PATCH", path, json={"boardColumn": "done"}).status_code == 409
    assert hub.ok("GET", "/stats")["totals"]["open"] == 0

    returned = hub.ok("POST", action, json={"action": "return", "comment": "Клиент просит правки"})
    assert (returned["boardColumn"], returned["status"]) == ("changes", "changes")


def reviewers(task):
    return [(person["userId"], person["approved"]) for person in task["reviewers"]]


def test_every_reviewer_accepts_and_any_of_them_returns(hub, notified):
    task = hub.as_user(PARTNER).task("Due diligence", assignees=[IVAN], reviewers=[11, 10], status="progress")
    path, action = f"/tasks/{task['id']}", f"/tasks/{task['id']}/action"
    assert reviewers(task) == [(11, False), (10, False)] and task["reviewerUserId"] == 11
    assert [t["id"] for t in hub.ok("GET", "/tasks?view=review")["items"]] == [task["id"]]
    assert [t["id"] for t in hub.as_user(LAWYER).ok("GET", "/tasks?view=review")["items"]] == [task["id"]]

    notified.clear()
    sent = hub.as_user(JUNIOR).ok("POST", action, json={"action": "submit"})
    assert sent["status"] == "partner"
    assert sorted(notified) == [("review", 10), ("review", 11)]

    assert hub.as_user(LAWYER).ok("GET", path)["actions"][:2] == ["approve", "return"]
    first = hub.ok("POST", action, json={"action": "approve"})
    assert first["boardColumn"] == "partner" and reviewers(first) == [(11, True), (10, False)]
    assert first["history"][-1]["kind"] == "accepted"
    assert "approve" not in first["actions"] and "return" in first["actions"]

    # Any reviewer sends it back; after the fixes everybody decides again.
    back = hub.as_user(PARTNER).ok("POST", action, json={"action": "return", "comment": "Раздел 3"})
    assert back["status"] == "changes" and reviewers(back) == [(11, False), (10, False)]
    hub.as_user(JUNIOR).ok("POST", action, json={"action": "submit"})
    hub.as_user(LAWYER).ok("POST", action, json={"action": "approve"})
    notified.clear()
    done = hub.as_user(PARTNER).ok("POST", action, json={"action": "approve"})
    assert done["boardColumn"] == "done" and reviewers(done) == [(11, True), (10, True)]
    assert done["history"][-1]["kind"] == "approved" and notified == [("approved", 12)]


def test_nobody_accepts_for_the_reviewers(hub, notified):
    task = hub.as_user(PARTNER).task("Memo", assignees=[{"userId": 10, "name": "Partner A", "code": "PA"}], reviewers=[11, 12])
    path, action = f"/tasks/{task['id']}", f"/tasks/{task['id']}/action"
    assert "approve" not in hub.ok("GET", path)["actions"]
    hub.ok("POST", action, json={"action": "submit"})
    assert hub.ok("GET", path)["actions"] == ["return", "reassign"]
    assert hub.call("POST", action, json={"action": "approve"}).status_code == 409

    # An older client replaces only the first reviewer; the list itself can be edited and shortened.
    assert reviewers(hub.ok("PATCH", path, json={"reviewerUserId": 10})) == [(10, False), (12, False)]
    assert "роверяющ" in hub.ok("GET", path)["history"][-1]["text"]
    single = hub.ok("PATCH", path, json={"reviewers": [11]})
    assert reviewers(single) == [(11, False)] and single["reviewerUserId"] == 11
    assert hub.ok("PATCH", path, json={"reviewers": []})["reviewerUserId"] is None
    assert hub.call("PATCH", path, json={"reviewers": [11, 20]}).status_code == 403


def test_times_carry_their_zone(hub):
    """SQLite keeps no zone: a bare time was shown by the browser as local time, 5 hours early in Tashkent."""
    from datetime import datetime, timezone

    task = hub.as_user(PARTNER).task("Clock", status="todo")
    hub.ok("POST", f"/tasks/{task['id']}/comments", json={"text": "Готово"})
    detail = hub.ok("GET", f"/tasks/{task['id']}")
    stamps = [detail["createdAt"], detail["updatedAt"], *(item["createdAt"] for item in detail["history"] + detail["comments"])]
    for stamp in stamps:
        moment = datetime.fromisoformat(stamp)
        assert moment.utcoffset() is not None, stamp
        assert abs((datetime.now(timezone.utc) - moment).total_seconds()) < 120, stamp


def test_bell_reminds_whoever_the_task_waits_for(hub, notified):
    task = hub.as_user(PARTNER).task("Reminder", assignees=[ANNA, IVAN], reviewers=[10, 11], status="progress")
    remind, action = f"/tasks/{task['id']}/remind", f"/tasks/{task['id']}/action"
    notified.clear()

    sent = hub.ok("POST", remind)
    assert sent["reminder"] == {"to": "assignee", "count": 2}
    assert sorted(notified) == [("reminder", 11), ("reminder", 12)]
    assert sent["history"][-1]["kind"] == "reminded" and "ответственным" in sent["history"][-1]["text"]
    # Once in ten minutes per person and task.
    assert hub.call("POST", remind).status_code == 429

    # In review: the reviewers who have not accepted yet, never the sender.
    hub.as_user(JUNIOR).ok("POST", action, json={"action": "submit"})
    hub.as_user(LAWYER).ok("POST", action, json={"action": "approve"})
    notified.clear()
    again = hub.as_user(JUNIOR).ok("POST", remind)
    assert again["reminder"] == {"to": "reviewer", "count": 1} and notified == [("reminder", 10)]
    assert "проверяющему" in again["history"][-1]["text"]
    assert hub.as_user(PARTNER).call("POST", remind).status_code == 409

    hub.ok("POST", action, json={"action": "approve"})
    assert hub.as_user(JUNIOR).call("POST", remind).status_code == 409
    assert hub.as_user(OUTSIDER).call("POST", "/tasks/missing/remind").status_code == 404

