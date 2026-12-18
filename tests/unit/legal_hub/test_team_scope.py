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
GUEST = {"id": 30, "role": "Сотрудник", "display_name": "Guest"}

TEAM_A = {"id": "team-a", "name": "Team A", "partner_auth_user_id": 10, "member_auth_user_ids": [11, 12],
          "members": [{"auth_user_id": 11, "display_name": "Lawyer A"}, {"auth_user_id": 12, "display_name": "Junior A"}]}
TEAM_B = {"id": "team-b", "name": "Team B", "partner_auth_user_id": 21, "member_auth_user_ids": [20], "members": []}
MEMBERSHIP = {10: [TEAM_A], 11: [TEAM_A], 12: [TEAM_A], 20: [TEAM_B], 30: []}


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


def test_tasks_are_visible_and_assignable_only_inside_the_team(hub):
    task = hub.as_user(PARTNER).task("SPA review", assigneeUserId=12, reviewerUserId=11, projectLabel="Falcon")

    # Any role inside the team can see it and work on it.
    assert hub.as_user(LAWYER).ok("GET", f"/tasks/{task['id']}")["title"] == "SPA review"
    assert [t["id"] for t in hub.ok("GET", "/tasks?view=team")["items"]] == [task["id"]]

    # Another team does not even learn the task exists.
    hub.as_user(OUTSIDER)
    assert hub.call("GET", f"/tasks/{task['id']}").status_code == 404
    assert hub.call("POST", f"/tasks/{task['id']}/comments", json={"text": "hi"}).status_code == 404
    assert hub.ok("GET", "/tasks?view=team")["items"] == []

    # Assigning outside the team is refused, in both directions.
    assert hub.as_user(LAWYER).call("POST", "/tasks", json={"title": "x", "assigneeUserId": 20}).status_code == 403
    assert hub.call("PATCH", f"/tasks/{task['id']}", json={"assigneeUserId": 20}).status_code == 403
    # A junior may hand work to the partner — role does not matter inside the team.
    assert hub.as_user(JUNIOR).call("POST", "/tasks", json={"title": "y", "assigneeUserId": 10}).status_code == 201


def test_temporary_member_joins_the_team_until_the_date(hub):
    hub.as_user(PARTNER)
    task = hub.task("DD memo", assigneeUserId=11)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    assert hub.as_user(LAWYER).call("POST", "/teams/team-a/temp-access",
                                    json={"userId": 30, "expiresOn": tomorrow}).status_code == 403
    grant = hub.as_user(PARTNER).ok("POST", "/teams/team-a/temp-access",
                                    json={"userId": 30, "userName": "Guest", "expiresOn": tomorrow})
    assert grant["active"] is True
    assert hub.call("POST", "/teams/team-a/temp-access",
                    json={"userId": 31, "expiresOn": "2020-01-01"}).status_code == 400

    # The guest sees the team, its tasks, and can be assigned work.
    teams = hub.as_user(GUEST).ok("GET", "/teams")["teams"]
    assert [(t["id"], t["viaTemp"]) for t in teams] == [("team-a", True)]
    assert hub.ok("GET", f"/tasks/{task['id']}")["title"] == "DD memo"
    card = next(t for t in hub.ok("GET", "/tasks?view=team")["items"] if t["id"] == task["id"])
    assert (card["commentCount"], card["fileCount"], card["checkTotal"], card["checkDone"]) == (0, 0, 0, 0)
    assert hub.as_user(LAWYER).call("PATCH", f"/tasks/{task['id']}", json={"assigneeUserId": 30}).status_code == 200
    assert 30 in hub.ok("GET", "/teams")["mates"]

    # Revoked → back outside.
    hub.as_user(PARTNER).ok("DELETE", f"/teams/team-a/temp-access/{grant['id']}")
    hub.as_user(LAWYER).ok("PATCH", f"/tasks/{task['id']}", json={"assigneeUserId": 11})
    assert hub.as_user(GUEST).call("GET", f"/tasks/{task['id']}").status_code == 404


def test_review_workflow_take_submit_return_approve_reassign(hub):
    task = hub.as_user(PARTNER).task("Board minutes", assigneeUserId=12, reviewerUserId=11, status="todo")

    junior = hub.as_user(JUNIOR)
    assert junior.ok("GET", f"/tasks/{task['id']}")["actions"] == ["take", "submit", "reassign"]
    assert junior.ok("POST", f"/tasks/{task['id']}/action", json={"action": "take"})["status"] == "progress"
    sent = junior.ok("POST", f"/tasks/{task['id']}/action", json={"action": "submit", "userId": 11})
    assert (sent["status"], sent["reviewerUserId"]) == ("associate", 11)
    assert junior.call("POST", f"/tasks/{task['id']}/action", json={"action": "approve"}).status_code == 409

    lawyer = hub.as_user(LAWYER)
    assert lawyer.call("POST", f"/tasks/{task['id']}/action", json={"action": "return"}).status_code == 400
    back = lawyer.ok("POST", f"/tasks/{task['id']}/action", json={"action": "return", "comment": "Fix clause 4"})
    assert back["status"] == "changes" and back["comments"][-1]["text"] == "Fix clause 4"

    hub.as_user(JUNIOR).ok("POST", f"/tasks/{task['id']}/action", json={"action": "submit"})
    done = hub.as_user(LAWYER).ok("POST", f"/tasks/{task['id']}/action", json={"action": "approve"})
    assert done["boardColumn"] == "done"
    assert [e["kind"] for e in done["history"]] == ["created", "taken", "submitted", "returned", "submitted", "approved"]

    other = hub.as_user(PARTNER).task("Letter", assigneeUserId=11)
    assert hub.as_user(LAWYER).call("POST", f"/tasks/{other['id']}/action",
                                    json={"action": "reassign", "userId": 20}).status_code == 403
    moved = hub.ok("POST", f"/tasks/{other['id']}/action", json={"action": "reassign", "userId": 12})
    assert (moved["assigneeUserId"], moved["status"]) == (12, "todo")


def test_board_drag_cannot_skip_review(hub):
    task = hub.as_user(PARTNER).task("Lease memo", assigneeUserId=11)
    lawyer = hub.as_user(LAWYER)
    # Free columns move freely (drag and drop on the board).
    assert lawyer.ok("PATCH", f"/tasks/{task['id']}", json={"boardColumn": "waitClient", "status": "wait"})["boardColumn"] == "waitClient"
    # Review and approval only through the workflow actions.
    for patch in ({"boardColumn": "done", "approval": True}, {"boardColumn": "associate"}, {"status": "partner"}, {"approval": True}):
        assert lawyer.call("PATCH", f"/tasks/{task['id']}", json=patch).status_code == 409, patch
    # Saving the same column again (e.g. other fields of a task already in review) is fine.
    lawyer.ok("POST", f"/tasks/{task['id']}/action", json={"action": "submit", "userId": 10})
    assert lawyer.call("PATCH", f"/tasks/{task['id']}", json={"boardColumn": "partner", "title": "Lease memo v2"}).status_code < 300


def test_task_can_be_fully_edited(hub):
    task = hub.as_user(PARTNER).task("Draft", assigneeUserId=11, projectId="p1", projectLabel="Falcon")
    lawyer = hub.as_user(LAWYER)
    edited = lawyer.ok("PATCH", f"/tasks/{task['id']}", json={
        "title": "  Share purchase agreement ", "priority": "high", "instructions": "Check the warranties",
        "important": True, "projectId": "p2", "projectLabel": "Orion",
        "assigneeUserId": 12, "assigneeName": "Junior A", "assigneeCode": "JA",
    })
    assert (edited["title"], edited["priority"], edited["instructions"], edited["important"]) == ("Share purchase agreement", "high", "Check the warranties", True)
    assert (edited["projectId"], edited["projectLabel"], edited["assigneeUserId"], edited["assigneeCode"]) == ("p2", "Orion", 12, "JA")
    assert lawyer.call("PATCH", f"/tasks/{task['id']}", json={"priority": "urgent"}).status_code == 422
    assert lawyer.call("PATCH", f"/tasks/{task['id']}", json={"title": "   "}).status_code in (400, 422)
    history = hub.as_user(PARTNER).ok("GET", f"/tasks/{task['id']}")["history"]
    assert history[-1]["kind"] == "edited" and "Название" in history[-1]["text"] and "проект" in history[-1]["text"]
    lawyer.ok("PATCH", f"/tasks/{task['id']}", json={"priority": "high"})
    assert hub.as_user(PARTNER).ok("GET", f"/tasks/{task['id']}")["history"][-1]["kind"] == "edited"
    assert len([e for e in hub.ok("GET", f"/tasks/{task['id']}")["history"] if e["kind"] == "edited"]) == 1


def test_checker_can_drag_a_card_straight_to_approved(hub):
    task = hub.as_user(PARTNER).task("Share pledge", assigneeUserId=11, status="progress")
    lawyer = hub.as_user(LAWYER)
    assert "approve" not in lawyer.ok("GET", f"/tasks/{task['id']}")["actions"]
    assert lawyer.call("POST", f"/tasks/{task['id']}/action", json={"action": "approve"}).status_code == 409

    author = hub.as_user(PARTNER)
    assert "approve" in author.ok("GET", f"/tasks/{task['id']}")["actions"]
    done = author.ok("POST", f"/tasks/{task['id']}/action", json={"action": "approve"})
    assert done["boardColumn"] == "done" and done["history"][-1]["kind"] == "approved"


def test_only_the_reviewer_accepts_the_work(hub):
    task = hub.as_user(PARTNER).task("Lease list", assigneeUserId=12, reviewerUserId=11, status="progress")
    path, action = f"/tasks/{task['id']}", f"/tasks/{task['id']}/action"
    # The author is not the reviewer: no «Принять работу», neither before nor after the work is sent.
    assert "approve" not in hub.ok("GET", path)["actions"]
    assert hub.call("POST", action, json={"action": "approve"}).status_code == 409
    hub.as_user(JUNIOR).ok("POST", action, json={"action": "submit"})
    author = hub.as_user(PARTNER).ok("GET", path)["actions"]
    assert "approve" not in author and "return" in author
    assert hub.call("POST", action, json={"action": "approve"}).status_code == 409
    assert hub.as_user(LAWYER).ok("GET", path)["actions"][:2] == ["approve", "return"]
    assert hub.ok("POST", action, json={"action": "approve"})["boardColumn"] == "done"


def test_project_map_and_stats(hub):
    hub.as_user(PARTNER)
    late = (date.today() - timedelta(days=2)).isoformat()
    a = hub.task("A1", assigneeUserId=11, projectId="p1", projectLabel="Falcon", status="progress", dueOn=late)
    hub.task("A2", assigneeUserId=12, projectId="p1", projectLabel="Falcon", status="progress")
    hub.task("A3", assigneeUserId=12, projectId="p1", projectLabel="Falcon", status="associate")
    b = hub.task("B1", assigneeUserId=11, projectId="p2", projectLabel="Orion", status="associate", reviewerUserId=10)
    hub.ok("POST", f"/tasks/{b['id']}/action", json={"action": "approve"})

    projects = {p["id"]: p for p in hub.ok("GET", "/projects/map")["projects"]}
    assert projects["p1"]["stage"] == "progress" and projects["p1"]["overdue"] == 1
    assert projects["p1"]["stages"]["review"] == 1
    assert (projects["p2"]["stage"], projects["p2"]["progress"]) == ("done", 100)

    stats = hub.ok("GET", "/stats")
    assert stats["totals"]["open"] == 3 and stats["totals"]["overdue"] == 1 and stats["totals"]["done30"] == 1
    people = {p["userId"]: p for p in stats["people"]}
    assert people[11]["overdue"] == 1 and people[12]["open"] == 2
    assert a["id"]
    # Another team sees none of it.
    assert hub.as_user(OUTSIDER).ok("GET", "/projects/map")["projects"] == []


def test_daily_activity_shows_what_teammates_did(hub):
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).date().isoformat()
    task = hub.as_user(PARTNER).task("Share pledge", assigneeUserId=11, status="todo", projectLabel="Falcon")
    hub.as_user(LAWYER).ok("POST", f"/tasks/{task['id']}/action", json={"action": "take"})
    hub.ok("POST", f"/tasks/{task['id']}/comments", json={"text": "Draft is ready"})

    day = hub.as_user(PARTNER).ok("GET", f"/daily?date={today}&tz=0")
    people = {p["userId"]: p for p in day["people"]}
    assert set(people) == {10, 11, 12}
    assert [e["kind"] for e in people[11]["events"]] == ["taken", "comment"]
    assert people[11]["name"] == "Lawyer A" and people[11]["events"][0]["projectLabel"] == "Falcon"
    assert [e["kind"] for e in people[10]["events"]] == ["created"]
    assert people[12]["events"] == []

    # A member sees colleagues, not the partner; another team sees nothing of it.
    assert {p["userId"] for p in hub.as_user(JUNIOR).ok("GET", f"/daily?date={today}")["people"]} == {11, 12}
    assert hub.as_user(OUTSIDER).ok("GET", f"/daily?date={today}")["people"] == [{"userId": 20, "name": "", "events": []}]
    assert hub.as_user(PARTNER).ok("GET", "/daily?date=2020-01-01")["people"][0]["events"] == []


@pytest.fixture()
def live_events(monkeypatch):
    import office.legal_hub.application.live as live

    events: list[tuple[set[int], dict]] = []
    monkeypatch.setattr(live, "publish", lambda user_ids, event: events.append((set(user_ids), event)))
    return events


def test_task_changes_are_pushed_live_to_the_team_only(hub, live_events):
    task = hub.as_user(PARTNER).task("SPA review", assigneeUserId=12, projectLabel="Falcon", status="todo")
    audience, event = live_events[-1]
    assert audience == {10, 11, 12}
    assert (event["change"], event["taskId"], event["actorId"]) == ("created", task["id"], 10)
    assert event["item"]["title"] == "SPA review" and event["item"]["commentCount"] == 0

    hub.as_user(LAWYER).ok("POST", f"/tasks/{task['id']}/comments", json={"text": "Looks good"})
    audience, event = live_events[-1]
    assert audience == {10, 11, 12} and 20 not in audience
    assert (event["change"], event["actorId"], event["item"]["commentCount"]) == ("comment", 11, 1)

    hub.as_user(JUNIOR).ok("POST", f"/tasks/{task['id']}/action", json={"action": "take"})
    assert live_events[-1][1]["item"]["status"] == "progress"

    hub.as_user(PARTNER).ok("POST", f"/tasks/{task['id']}/checks", json={"label": "Clause 4"})
    assert (live_events[-1][1]["change"], live_events[-1][1]["item"]["checkTotal"]) == ("activity", 1)


def test_people_who_lose_a_task_are_told_to_drop_it(hub, live_events):
    import asyncio as _asyncio

    import office.legal_hub.application.live as live
    from office.legal_hub.infrastructure.database import async_session_factory
    from office.legal_hub.infrastructure.models import LegalHubTaskModel

    task = hub.as_user(PARTNER).task("Lease memo", assigneeUserId=11)
    hub.as_user(OUTSIDER).ok("GET", "/tasks?view=team")

    async def move():
        async with async_session_factory() as session:
            row = await session.get(LegalHubTaskModel, task["id"])
            was = live.involved(row)
            row.assignee_user_id, row.created_by_user_id, row.reviewer_user_id = 20, 20, None
            await live.task_changed(session, row, actor_id=10, change="updated", item={"id": row.id}, extra_people=was)

    loop = _asyncio.new_event_loop()
    try:
        loop.run_until_complete(move())
    finally:
        loop.close()
    (now, updated), (gone, removed) = live_events[-2:]
    assert 20 in now and updated["change"] == "updated"
    assert gone == {10, 11, 12} - now and removed == {**removed, "change": "removed", "item": None}


def test_live_url_follows_the_notification_push_url(monkeypatch):
    ensure_service_in_path("legal_hub")
    import office.legal_hub.application.live as live

    class S:
        notification_push_url = "http://gateway:1234/api/v1/notifications/system"

    monkeypatch.setattr(live, "get_settings", lambda: S())
    assert live.live_url() == "http://gateway:1234/api/v1/notifications/live"


def test_task_from_outlook_mail_is_found_by_message_and_conversation(hub):
    mail = {"messageId": "<ABC@mail.example>", "conversationId": "conv-1", "subject": "SPA draft", "fromEmail": "client@x.uz"}
    task = hub.as_user(PARTNER).task(
        "Review SPA", assigneeUserId=11, important=True, checks=["Read", " ", "Comment"], mail=mail,
    )
    detail = hub.ok("GET", f"/tasks/{task['id']}")
    assert detail["important"] is True
    assert [c["label"] for c in detail["checks"]] == ["Read", "Comment"]
    assert [m["messageId"] for m in detail["mails"]] == ["abc@mail.example"]

    found = hub.as_user(LAWYER).ok("GET", "/mail-tasks", params={"messageId": "abc@mail.example"})["items"]
    assert [(t["id"], t["sameMessage"]) for t in found] == [(task["id"], True)]
    reply = hub.ok("GET", "/mail-tasks", params={"messageId": "reply@mail.example", "conversationId": "conv-1"})["items"]
    assert [(t["id"], t["sameMessage"]) for t in reply] == [(task["id"], False)]

    other = hub.as_user(PARTNER).task("Other", assigneeUserId=12)
    hub.as_user(JUNIOR).ok("POST", f"/tasks/{other['id']}/mails", json={**mail, "messageId": "reply@mail.example"})
    hub.ok("POST", f"/tasks/{other['id']}/mails", json={**mail, "messageId": "reply@mail.example"})
    assert len(hub.ok("GET", f"/tasks/{other['id']}")["mails"]) == 1
    ids = {t["id"] for t in hub.ok("GET", "/mail-tasks", params={"conversationId": "conv-1"})["items"]}
    assert ids == {task["id"], other["id"]}

    hub.as_user(OUTSIDER)
    assert hub.ok("GET", "/mail-tasks", params={"messageId": "abc@mail.example"})["items"] == []
    assert hub.call("POST", f"/tasks/{task['id']}/mails", json=mail).status_code == 404
    assert hub.ok("GET", "/mail-tasks")["items"] == []


def test_checklist_item_can_be_deleted_and_its_file_stays(hub):
    task = hub.as_user(PARTNER).task("Checklist", assigneeUserId=11, checks=["Read", "Sign"])
    path = f"/tasks/{task['id']}"
    read, sign = (item["id"] for item in hub.ok("GET", path)["checks"])
    hub.ok("POST", f"{path}/checks/{read}/notes", json={"text": "page 3"})
    hub.ok("POST", f"{path}/files", files={"files": ("memo.pdf", b"%PDF-1 data", "application/pdf")},
           data={"check_id": read})

    assert hub.as_user(GUEST).call("DELETE", f"{path}/checks/{read}").status_code == 404
    detail = hub.as_user(LAWYER).ok("DELETE", f"{path}/checks/{read}")
    assert [item["id"] for item in detail["checks"]] == [sign]
    assert [f["name"] for f in detail["files"]] == ["memo.pdf"] and detail["files"][0]["checkId"] is None
    assert detail["history"][-1]["kind"] == "edited" and detail["history"][-1]["text"].endswith("Read")
    assert hub.call("DELETE", f"{path}/checks/{read}").status_code == 404
    # An item of another task cannot be deleted through this one.
    other = hub.as_user(PARTNER).task("Other", assigneeUserId=11, checks=["X"])
    foreign = hub.ok("GET", f"/tasks/{other['id']}")["checks"][0]["id"]
    assert hub.call("DELETE", f"{path}/checks/{foreign}").status_code == 404
    assert len(hub.ok("GET", f"/tasks/{other['id']}")["checks"]) == 1


def test_comment_with_file_returns_card_and_file_downloads(hub):
    task = hub.as_user(PARTNER).task("Memo", assigneeUserId=11)
    comment = hub.ok("POST", f"/tasks/{task['id']}/comments", json={"text": "see attached"})
    detail = hub.ok("POST", f"/tasks/{task['id']}/files", files={"files": ("memo.pdf", b"%PDF-1 data", "application/pdf")},
                    data={"comment_id": comment["createdId"]})
    assert [c["text"] for c in detail["comments"]] == ["see attached"]
    assert [f["name"] for f in detail["comments"][0]["files"]] == ["memo.pdf"]
    assert hub.as_user(LAWYER).ok("GET", f"/tasks/{task['id']}")["files"][0]["size"] == "1 KB"
    file_id = detail["files"][0]["id"]
    assert hub.call("GET", f"/tasks/{task['id']}/files/{file_id}").content == b"%PDF-1 data"
    assert hub.call("DELETE", f"/tasks/{task['id']}/files/{file_id}").status_code == 200


def test_creator_reviews_when_no_reviewer_is_chosen(hub):
    hub.as_user(PARTNER)
    assert hub.task("For Anna", assigneeUserId=11)["reviewerUserId"] == 10
    assert hub.task("For Anna, Ivan checks", assigneeUserId=11, reviewerUserId=12)["reviewerUserId"] == 12
    assert hub.task("Mine", assigneeUserId=10)["reviewerUserId"] is None
    assert hub.task("Mine too")["reviewerUserId"] is None
    task = hub.task("Draft", assigneeUserId=12)
    sent = hub.as_user(JUNIOR).ok("POST", f"/tasks/{task['id']}/action", json={"action": "submit"})
    assert (sent["status"], sent["reviewerUserId"]) == ("partner", 10)


def test_zip_upload_is_unpacked_into_task_files(hub):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("memo.docx", b"doc")
        archive.writestr("scan.pdf", b"%PDF")
    task = hub.as_user(PARTNER).task("Pack", assigneeUserId=11)
    detail = hub.ok("POST", f"/tasks/{task['id']}/files", files={"files": ("pack.zip", buf.getvalue(), "application/x-zip-compressed")},
                    data={"unpack": "true"})
    assert sorted(f["name"] for f in detail["files"]) == ["memo.docx", "scan.pdf"]
    assert detail["archives"] == [{"name": "pack.zip", "unpacked": 2, "keptWhole": "", "skipped": []}]
    whole = hub.ok("POST", f"/tasks/{task['id']}/files", files={"files": ("pack.zip", buf.getvalue(), "application/zip")})
    assert "pack.zip" in [f["name"] for f in whole["files"]] and "archives" not in whole


def test_attached_archives_can_be_looked_into(hub):
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("docs/a.txt")
        info.size = 5
        archive.addfile(info, io.BytesIO(b"alpha"))
    task = hub.as_user(PARTNER).task("Archive view", assigneeUserId=12, projectLabel="Falcon")
    path = f"/tasks/{task['id']}/files"

    def attach(name, content):
        files = hub.ok("POST", path, files={"files": (name, content, "application/octet-stream")})["files"]
        return next(f["id"] for f in files if f["name"] == name)

    good, broken = attach("a.tar.gz", buf.getvalue()), attach("b.tar.gz", b"\x1f\x8bnothing")
    listing = hub.ok("GET", f"{path}/{good}/archive")
    assert [(e["path"], e["size"]) for e in listing["entries"]] == [("docs/a.txt", 5)]
    assert hub.call("GET", f"{path}/{good}/archive/0").content == b"alpha"
    assert hub.call("GET", f"{path}/{good}/archive/7").status_code == 404
    assert hub.ok("GET", f"{path}/{broken}/archive") == {"supported": False, "reason": "Архив повреждён"}
    hub.as_user(OUTSIDER)
    assert hub.call("GET", f"{path}/{good}/archive").status_code == 404
    assert hub.call("GET", f"{path}/{good}/archive/0").status_code == 404
