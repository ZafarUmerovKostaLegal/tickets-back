from __future__ import annotations

import asyncio
import io
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response

from backend_common.archive_convert import ArchiveProblem, to_zip
from backend_common.archive_view import list_zip
from backend_common.jobs import defer
from backend_common.media_response import stored_file_headers
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer as defer_column
from starlette.concurrency import run_in_threadpool

from office.legal_hub.application import live
from office.legal_hub.application.assignees import (
    MAX_ASSIGNEES,
    responsible_ids,
    responsible_out,
    set_responsible,
    unique_people,
)
from office.legal_hub.application.reviewers import (
    MAX_REVIEWERS,
    accept,
    approved_ids,
    reset_approvals,
    reviewer_ids,
    reviewers_out,
    set_reviewers,
    several,
)
from office.legal_hub.application.archives import UploadRejected, expand_upload, is_zip
from office.legal_hub.application.task_mail import public_actor
from office.legal_hub.application.views import TASK_PRIORITIES, TASK_STATUSES, TASK_VIEWS, task_in_view
from office.legal_hub.infrastructure.database import get_session
from office.legal_hub.infrastructure.models import (
    LegalHubTaskAssigneeModel,
    LegalHubTaskCheckModel,
    LegalHubTaskCheckNoteModel,
    LegalHubTaskCommentModel,
    LegalHubTaskEventModel,
    LegalHubDeletedFileModel,
    LegalHubTaskFileModel,
    LegalHubTaskMailModel,
    LegalHubTaskModel,
    LegalHubTaskReviewerModel,
)
from office.legal_hub.application.teams import TeamScope
from office.legal_hub.presentation.deps import require_user
from office.legal_hub.presentation.routes.drive_preview import entry_response
from office.legal_hub.presentation.routes.teams import in_scope, scope_or_503, scoped_tasks

router = APIRouter(tags=["legal-hub"])


class MailRef(BaseModel):
    messageId: str = Field(min_length=1, max_length=400)
    conversationId: str = Field(default="", max_length=400)
    subject: str = Field(default="", max_length=500)
    fromEmail: str = Field(default="", max_length=320)
    fromName: str = Field(default="", max_length=200)

    @field_validator("messageId")
    @classmethod
    def _message(cls, value: str) -> str:
        value = normalize_message_id(value)
        if not value:
            raise ValueError("Пустой Message-ID")
        return value

    @field_validator("conversationId", "subject", "fromEmail", "fromName")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


def normalize_message_id(value: str) -> str:
    return value.strip().strip("<>").strip().lower()


class AssigneeIn(BaseModel):
    userId: int = Field(gt=0)
    name: str = Field(default="", max_length=200)
    code: str = Field(default="", max_length=16)

    @field_validator("name", "code")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


class TaskWrite(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    description: str = Field(default="", max_length=8000)
    status: str = "in_progress"
    assigneeUserId: int | None = None
    assignees: list[AssigneeIn] | None = Field(default=None, min_length=1, max_length=MAX_ASSIGNEES)
    reviewerUserId: int | None = None
    reviewers: list[int] | None = Field(default=None, max_length=MAX_REVIEWERS)
    projectLabel: str = Field(default="", max_length=300)
    dueOn: date | None = None
    projectId: str = Field(default="", max_length=80)
    priority: str = "normal"
    internalOn: date | None = None
    instructions: str = Field(default="", max_length=8000)
    approval: bool = False
    boardColumn: str = Field(default="", max_length=40)
    assigneeName: str = Field(default="", max_length=200)
    assigneeCode: str = Field(default="", max_length=16)
    important: bool = False
    checks: list[str] = Field(default_factory=list, max_length=50)
    mail: MailRef | None = None

    @field_validator("status")
    @classmethod
    def _status(cls, value: str) -> str:
        if value not in TASK_STATUSES:
            raise ValueError("Неизвестный статус задачи")
        return value

    @field_validator("checks")
    @classmethod
    def _checks(cls, value: list[str]) -> list[str]:
        return [item.strip()[:500] for item in value if item and item.strip()]

    @field_validator("title", "description", "projectLabel", "projectId", "instructions", "boardColumn", "assigneeName", "assigneeCode", "priority")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


class TaskPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=8000)
    status: str | None = None
    assigneeUserId: int | None = None
    assignees: list[AssigneeIn] | None = Field(default=None, min_length=1, max_length=MAX_ASSIGNEES)
    reviewerUserId: int | None = None
    reviewers: list[int] | None = Field(default=None, max_length=MAX_REVIEWERS)
    projectLabel: str | None = Field(default=None, max_length=300)
    projectId: str | None = Field(default=None, max_length=80)
    priority: str | None = Field(default=None, max_length=20)
    instructions: str | None = Field(default=None, max_length=8000)
    important: bool | None = None
    assigneeName: str | None = Field(default=None, max_length=200)
    assigneeCode: str | None = Field(default=None, max_length=16)
    dueOn: date | None = None
    internalOn: date | None = None
    reviewOn: date | None = None
    boardColumn: str | None = Field(default=None, max_length=40)
    approval: bool | None = None
    archived: bool | None = None
    clearReviewer: bool = False
    clearDueOn: bool = False
    clearInternalOn: bool = False
    clearReviewOn: bool = False
    notifyDates: bool = False
    notifyReview: bool = False

    @field_validator("status")
    @classmethod
    def _status(cls, value: str | None) -> str | None:
        if value is not None and value not in TASK_STATUSES:
            raise ValueError("Неизвестный статус задачи")
        return value

    @field_validator("priority")
    @classmethod
    def _priority(cls, value: str | None) -> str | None:
        if value is not None and value.strip() not in TASK_PRIORITIES:
            raise ValueError("Неизвестный приоритет")
        return value.strip() if value is not None else None

    @field_validator("title", "description", "projectLabel", "projectId", "instructions", "assigneeName", "assigneeCode")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) else value


class CommentIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)

    @field_validator("text")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


class CheckIn(BaseModel):
    label: str = Field(min_length=1, max_length=500)

    @field_validator("label")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


class CheckPatch(BaseModel):
    done: bool | None = None
    label: str | None = Field(default=None, max_length=500)


_background_jobs: set[asyncio.Task] = set()


def _background(work) -> None:
    """Notifications must not hold the answer: the comment is already saved."""
    task = asyncio.get_running_loop().create_task(work)
    _background_jobs.add(task)
    task.add_done_callback(_background_jobs.discard)


def _user_id(user: dict) -> int:
    return int(user["id"])


def _positive_user(value: int | None, label: str) -> int | None:
    if value is None:
        return None
    if value <= 0:
        raise HTTPException(status_code=400, detail=f"Некорректный {label}")
    return value


def _display(user: dict) -> str:
    for key in ("display_name", "name", "email"):
        value = user.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(user.get("id", ""))


def _file_kind(name: str) -> str:
    return "pdf" if name.lower().endswith(".pdf") else "docx"


def _file_size(size: int) -> str:
    if size < 1024 * 1024:
        return f"{max(1, round(size / 1024))} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _payload(row: LegalHubTaskModel) -> dict:
    return {
        "id": row.id,
        "title": row.title,
        "description": row.description,
        "status": row.status,
        "assigneeUserId": row.assignee_user_id,
        "reviewerUserId": row.reviewer_user_id,
        "reviewers": reviewers_out(row),
        "createdByUserId": row.created_by_user_id,
        "projectLabel": row.project_label,
        "projectId": row.project_id or "",
        "priority": row.priority or "normal",
        "internalOn": row.internal_on.isoformat() if row.internal_on else None,
        "reviewOn": row.review_on.isoformat() if row.review_on else None,
        "instructions": row.instructions or "",
        "approval": bool(row.approval),
        "boardColumn": row.board_column or "",
        "important": bool(row.important),
        "archived": bool(row.archived),
        "assigneeName": row.assignee_name or "",
        "assigneeCode": row.assignee_code or "",
        "assignees": responsible_out(row),
        "dueOn": row.due_on.isoformat() if row.due_on else None,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _involved(row: LegalHubTaskModel, uid: int) -> bool:
    return uid in {*responsible_ids(row), *reviewer_ids(row), row.created_by_user_id}


async def _ensure_task_access(session: AsyncSession, user: dict, row: LegalHubTaskModel) -> None:
    """Own tasks always; others only inside the viewer's teams (404, not 403: do not leak existence)."""
    if _involved(row, _user_id(user)):
        return
    if not in_scope(row, await scope_or_503(session, user)):
        raise HTTPException(status_code=404, detail="Задача не найдена")


async def _ensure_teammate(session: AsyncSession, user: dict, target: int | None, label: str, scope: TeamScope | None = None) -> TeamScope | None:
    """Tasks are assigned strictly inside the team, whatever the role of the person."""
    if target is None or target == _user_id(user):
        return scope
    scope = scope or await scope_or_503(session, user)
    if target not in scope.mates:
        raise HTTPException(status_code=403, detail=f"{label} должен быть из вашей команды")
    return scope


def _mate_name(user: dict, scope: TeamScope | None, target: int) -> str:
    if target == _user_id(user):
        return _display(user)[:200]
    members = (member for team in scope.teams for member in team.members) if scope else ()
    return next((str(member.get("name") or "")[:200] for member in members if int(member["id"]) == target), "")


async def _notify(user: dict, row: LegalHubTaskModel, people: Iterable[int], kind: str) -> None:
    for recipient in dict.fromkeys(people):
        if recipient == _user_id(user):
            continue
        await defer(
            "legal_hub.notify_assignee",
            authorization=str(user.get("authorization") or ""),
            assignee_user_id=recipient,
            actor=public_actor(user),
            title=row.title,
            project=row.project_label,
            due_on=row.due_on.isoformat() if row.due_on else None,
            kind=kind,
        )


async def _announce(session: AsyncSession, row: LegalHubTaskModel, user: dict, change: str, *, was: set[int] | None = None) -> None:
    """Push the fresh card to everyone who can see it (and to those who just lost it)."""
    counts = await _card_counts(session, [row.id])
    item = {**_payload(row), **counts.get(row.id, {})}
    await live.task_changed(session, row, actor_id=_user_id(user), change=change, item=item, extra_people=was)


async def _view_tasks(session: AsyncSession, user_id: int, view: str) -> list[LegalHubTaskModel]:
    """Only the rows of one personal view, filtered by the database (indexed columns)."""
    if view == "mine":
        condition = or_(
            LegalHubTaskModel.assignee_user_id == user_id,
            LegalHubTaskModel.co_assignees.any(LegalHubTaskAssigneeModel.user_id == user_id),
        )
    else:
        condition = or_(
            LegalHubTaskModel.reviewer_user_id == user_id,
            LegalHubTaskModel.reviewer_links.any(LegalHubTaskReviewerModel.user_id == user_id),
        )
    rows = await session.scalars(
        select(LegalHubTaskModel).where(condition)
        .order_by(LegalHubTaskModel.updated_at.desc(), LegalHubTaskModel.id.desc())
    )
    return _visible(list(rows), user_id, view)


def _visible(rows: list[LegalHubTaskModel], user_id: int, view: str) -> list[LegalHubTaskModel]:
    return [
        row for row in rows
        if task_in_view(
            assignee_user_id=row.assignee_user_id,
            reviewer_user_id=row.reviewer_user_id,
            user_id=user_id,
            view=view,
            co_assignee_ids=responsible_ids(row),
            co_reviewer_ids=reviewer_ids(row),
        )
    ]


@router.get("/summary")
async def task_summary(
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    uid = _user_id(user)
    try:
        team = len(await scoped_tasks(session, await scope_or_503(session, user)))
    except HTTPException:
        team = 0
    return {
        "mine": len(await _view_tasks(session, uid, "mine")),
        "review": len(await _view_tasks(session, uid, "review")),
        "team": team,
    }


@router.get("/tasks")
async def list_tasks(
    view: str = Query(default="mine"),
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    if view not in TASK_VIEWS:
        raise HTTPException(status_code=400, detail="Неизвестный раздел")
    if view == "team":
        rows = await scoped_tasks(session, await scope_or_503(session, user), include_archived=True)
    else:
        rows = await _view_tasks(session, _user_id(user), view)
    counts = await _card_counts(session, [row.id for row in rows])
    return {"items": [{**_payload(row), **counts.get(row.id, {})} for row in rows]}


async def _card_counts(session: AsyncSession, ids: list[str]) -> dict[str, dict]:
    """Badges for board cards: comments, files and checklist progress (one grouped query each)."""
    if not ids:
        return {}
    out: dict[str, dict] = {task_id: {"commentCount": 0, "fileCount": 0, "checkTotal": 0, "checkDone": 0} for task_id in ids}
    for model, key in ((LegalHubTaskCommentModel, "commentCount"), (LegalHubTaskFileModel, "fileCount")):
        rows = await session.execute(
            select(model.task_id, func.count()).where(model.task_id.in_(ids)).group_by(model.task_id)
        )
        for task_id, count in rows:
            out[task_id][key] = int(count)
    rows = await session.execute(
        select(LegalHubTaskCheckModel.task_id, LegalHubTaskCheckModel.done, func.count())
        .where(LegalHubTaskCheckModel.task_id.in_(ids))
        .group_by(LegalHubTaskCheckModel.task_id, LegalHubTaskCheckModel.done)
    )
    for task_id, done, count in rows:
        out[task_id]["checkTotal"] += int(count)
        if done:
            out[task_id]["checkDone"] += int(count)
    return out


@router.post("/tasks", status_code=201)
async def create_task(
    body: TaskWrite,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    if not body.title:
        raise HTTPException(status_code=400, detail="Укажите название задачи")
    uid = _user_id(user)
    if body.assignees:
        people = unique_people([person.model_dump() for person in body.assignees])
    else:
        people = [{
            "userId": _positive_user(body.assigneeUserId, "исполнитель") or uid,
            "name": body.assigneeName,
            "code": body.assigneeCode,
        }]
    responsible = [person["userId"] for person in people]
    if body.reviewers:
        reviewers = [uid for uid in dict.fromkeys(_positive_user(person, "проверяющий") for person in body.reviewers) if uid]
    else:
        reviewer = _positive_user(body.reviewerUserId, "проверяющий")
        if reviewer is None and uid not in responsible:
            reviewer = uid
        reviewers = [reviewer] if reviewer else []
    scope = None
    for target in responsible:
        scope = await _ensure_teammate(session, user, target, "Исполнитель", scope)
    for target in reviewers:
        scope = await _ensure_teammate(session, user, target, "Проверяющий", scope)
    now = datetime.now(timezone.utc)
    row = LegalHubTaskModel(
        id=str(uuid4()),
        title=body.title,
        description=body.description,
        status=body.status,
        assignee_user_id=responsible[0],
        reviewer_user_id=reviewers[0] if reviewers else None,
        created_by_user_id=uid,
        project_label=body.projectLabel,
        project_id=body.projectId,
        priority=body.priority or "normal",
        internal_on=body.internalOn,
        instructions=body.instructions or body.description,
        approval=body.approval,
        board_column=body.boardColumn,
        important=body.important,
        due_on=body.dueOn,
        created_at=now,
        updated_at=now,
    )
    set_responsible(row, people)
    set_reviewers(row, reviewers)
    session.add(row)
    for position, label in enumerate(body.checks):
        session.add(LegalHubTaskCheckModel(
            id=str(uuid4()),
            task_id=row.id,
            label=label,
            done=False,
            position=position,
            created_at=now,
        ))
    if body.mail is not None:
        session.add(_mail_row(row.id, body.mail, uid, now))
    session.add(LegalHubTaskEventModel(
        id=str(uuid4()),
        task_id=row.id,
        kind="created",
        actor_name=_display(user),
        actor_user_id=_user_id(user),
        text=body.title,
        created_at=now,
    ))
    await session.commit()
    await session.refresh(row)
    await _notify(user, row, responsible, "assigned")
    await _announce(session, row, user, "created")
    return _payload(row)


def _mail_row(task_id: str, mail: MailRef, uid: int, now: datetime) -> LegalHubTaskMailModel:
    return LegalHubTaskMailModel(
        id=str(uuid4()),
        task_id=task_id,
        message_id=mail.messageId,
        conversation_id=mail.conversationId,
        subject=mail.subject,
        from_email=mail.fromEmail,
        from_name=mail.fromName,
        linked_by_user_id=uid,
        created_at=now,
    )


def _mail_out(item: LegalHubTaskMailModel) -> dict:
    return {
        "id": item.id,
        "messageId": item.message_id,
        "conversationId": item.conversation_id,
        "subject": item.subject,
        "fromEmail": item.from_email,
        "fromName": item.from_name,
        "createdAt": item.created_at.isoformat(),
    }


@router.get("/mail-tasks")
async def mail_tasks(
    messageId: str = Query(default="", max_length=400),
    conversationId: str = Query(default="", max_length=400),
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    """Tasks linked to an Outlook message or to its conversation, limited to what the viewer may open."""
    message = normalize_message_id(messageId)
    conversation = conversationId.strip()
    if not message and not conversation:
        return {"items": []}
    clauses = []
    if message:
        clauses.append(LegalHubTaskMailModel.message_id == message)
    if conversation:
        clauses.append(LegalHubTaskMailModel.conversation_id == conversation)
    links = list(await session.scalars(
        select(LegalHubTaskMailModel).where(or_(*clauses)).order_by(LegalHubTaskMailModel.created_at.desc()).limit(200)
    ))
    if not links:
        return {"items": []}
    ids = list(dict.fromkeys(link.task_id for link in links))
    rows = {row.id: row for row in await session.scalars(select(LegalHubTaskModel).where(LegalHubTaskModel.id.in_(ids)))}
    uid = _user_id(user)
    scope: TeamScope | None = None
    visible: list[LegalHubTaskModel] = []
    for task_id in ids:
        row = rows.get(task_id)
        if row is None:
            continue
        if not _involved(row, uid):
            if scope is None:
                try:
                    scope = await scope_or_503(session, user)
                except HTTPException:
                    continue
            if not in_scope(row, scope):
                continue
        visible.append(row)
    counts = await _card_counts(session, [row.id for row in visible])
    items = []
    for row in visible:
        same = any(link.task_id == row.id and message and link.message_id == message for link in links)
        items.append({**_payload(row), **counts.get(row.id, {}), "sameMessage": same})
    return {"items": items}


@router.post("/tasks/{task_id}/mails", status_code=201)
async def link_mail(
    task_id: str,
    body: MailRef,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    row = await _task_or_404(session, task_id, user)
    existing = await session.scalar(
        select(LegalHubTaskMailModel.id).where(
            LegalHubTaskMailModel.task_id == row.id,
            LegalHubTaskMailModel.message_id == body.messageId,
        )
    )
    if existing is None:
        now = datetime.now(timezone.utc)
        session.add(_mail_row(row.id, body, _user_id(user), now))
        row.updated_at = now
        await session.commit()
        await _announce(session, row, user, "activity")
    return await _detail(session, row)


async def _detail(session: AsyncSession, row: LegalHubTaskModel) -> dict:
    comments = list(await session.scalars(
        select(LegalHubTaskCommentModel)
        .where(LegalHubTaskCommentModel.task_id == row.id)
        .order_by(LegalHubTaskCommentModel.created_at.asc())
    ))
    files = list(await session.scalars(
        select(LegalHubTaskFileModel)
        .options(defer_column(LegalHubTaskFileModel.content))
        .where(LegalHubTaskFileModel.task_id == row.id)
        .order_by(LegalHubTaskFileModel.created_at.asc())
    ))
    events = list(await session.scalars(
        select(LegalHubTaskEventModel)
        .where(LegalHubTaskEventModel.task_id == row.id)
        .order_by(LegalHubTaskEventModel.created_at.asc())
    ))
    checks = list(await session.scalars(
        select(LegalHubTaskCheckModel)
        .where(LegalHubTaskCheckModel.task_id == row.id)
        .order_by(LegalHubTaskCheckModel.position.asc(), LegalHubTaskCheckModel.created_at.asc())
    ))
    notes = list(await session.scalars(
        select(LegalHubTaskCheckNoteModel)
        .where(LegalHubTaskCheckNoteModel.check_id.in_([item.id for item in checks] or [""]))
        .order_by(LegalHubTaskCheckNoteModel.created_at.asc())
    )) if checks else []
    mails = list(await session.scalars(
        select(LegalHubTaskMailModel)
        .where(LegalHubTaskMailModel.task_id == row.id)
        .order_by(LegalHubTaskMailModel.created_at.asc())
    ))
    payload = _payload(row)
    payload["mails"] = [_mail_out(item) for item in mails]

    def _file(item: LegalHubTaskFileModel) -> dict:
        return {
            "id": item.id,
            "name": item.name,
            "kind": _file_kind(item.name),
            "size": _file_size(item.size_bytes),
            "createdAt": item.created_at.isoformat(),
            "checkId": item.check_id,
            "commentId": item.comment_id,
        }

    payload["comments"] = [
        {
            "id": item.id,
            "authorUserId": item.author_user_id,
            "author": item.author_name,
            "text": item.text,
            "createdAt": item.created_at.isoformat(),
            "files": [_file(item_file) for item_file in files if item_file.comment_id == item.id],
        }
        for item in comments
    ]
    payload["files"] = [_file(item) for item in files]
    payload["checks"] = [
        {
            "id": item.id,
            "label": item.label,
            "done": bool(item.done),
            "notes": [{"id": note.id, "text": note.text} for note in notes if note.check_id == item.id],
            "files": [{"id": item_file.id, "name": item_file.name} for item_file in files if item_file.check_id == item.id],
        }
        for item in checks
    ]
    payload["history"] = [
        {
            "id": item.id,
            "kind": item.kind,
            "actor": item.actor_name,
            "text": item.text,
            "createdAt": item.created_at.isoformat(),
        }
        for item in events
    ]
    return payload


@router.get("/tasks/{task_id}")
async def get_task(
    task_id: str,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    row = await session.get(LegalHubTaskModel, task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    await _ensure_task_access(session, user, row)
    payload = await _detail(session, row)
    uid = _user_id(user)
    lead = False
    if not _involved(row, uid):
        lead = any(team.partner_id == uid for team in (await scope_or_503(session, user)).teams)
    payload["actions"] = allowed_actions(row, uid, lead)
    return payload


FLOW_COLUMNS = frozenset({"associate", "partner", "done", "completed"})
FLOW_STATUSES = frozenset({"associate", "partner"})
FLOW_ONLY = (
    "На проверку, в «Утверждено» и в «Завершено» задача переводится через действия"
    " «На проверку», «Принять работу» и «Завершить»"
)


def _ensure_free_move(row: LegalHubTaskModel, data: dict) -> None:
    """A plain PATCH may move a card between free columns only; review and approval go through /action
    (reviewer, comment, notification and history are recorded there)."""
    column = data.get("boardColumn")
    if column in FLOW_COLUMNS and column != (row.board_column or ""):
        raise HTTPException(status_code=409, detail=FLOW_ONLY)
    status = data.get("status")
    if status in FLOW_STATUSES and status != row.status:
        raise HTTPException(status_code=409, detail=FLOW_ONLY)
    if data.get("approval") and not row.approval:
        raise HTTPException(status_code=409, detail=FLOW_ONLY)


def _patched_people(row: LegalHubTaskModel, body: TaskPatch, data: dict) -> list[dict] | None:
    """The new list of responsible people, or None when the request does not touch it."""
    if body.assignees is not None:
        return unique_people([person.model_dump() for person in body.assignees])
    if not {"assigneeUserId", "assigneeName", "assigneeCode"} & data.keys():
        return None
    main, *others = responsible_out(row)
    if "assigneeUserId" in data:
        assignee = _positive_user(data["assigneeUserId"], "исполнитель")
        if assignee is None:
            raise HTTPException(status_code=400, detail="Некорректный исполнитель")
        main["userId"] = assignee
    for key, field in (("assigneeName", "name"), ("assigneeCode", "code")):
        if data.get(key) is not None:
            main[field] = data[key]
    return unique_people([main, *others])


def _patched_reviewers(row: LegalHubTaskModel, body: TaskPatch, data: dict) -> list[int] | None:
    """The new list of reviewers, or None when the request does not touch it."""
    if body.reviewers is not None:
        return [uid for uid in dict.fromkeys(_positive_user(person, "проверяющий") for person in body.reviewers) if uid]
    if body.clearReviewer:
        return []
    if "reviewerUserId" not in data:
        return None
    # An older client knows only one reviewer: it replaces the first one and keeps the others.
    main = _positive_user(data["reviewerUserId"], "проверяющий")
    if main is None:
        return []
    return list(dict.fromkeys([main, *reviewer_ids(row)[1:]]))


@router.patch("/tasks/{task_id}")
async def patch_task(
    task_id: str,
    body: TaskPatch,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    row = await session.get(LegalHubTaskModel, task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    await _ensure_task_access(session, user, row)
    was = live.involved(row)
    data = body.model_dump(exclude_unset=True)
    _ensure_free_move(row, data)
    scope = None
    responsible_was = responsible_ids(row)
    people = _patched_people(row, body, data)
    for person in people or []:
        if person["userId"] not in responsible_was:
            scope = await _ensure_teammate(session, user, person["userId"], "Исполнитель", scope)
    reviewers_was = reviewer_ids(row)
    reviewers = _patched_reviewers(row, body, data)
    for target in reviewers or []:
        if target not in reviewers_was:
            scope = await _ensure_teammate(session, user, target, "Проверяющий", scope)
    before = (
        row.internal_on.isoformat() if row.internal_on else None,
        row.review_on.isoformat() if row.review_on else None,
        row.due_on.isoformat() if row.due_on else None,
    )
    edited: list[str] = []

    def _set(attr: str, key: str, label: str) -> None:
        if key in data and data[key] is not None and getattr(row, attr) != data[key]:
            setattr(row, attr, data[key])
            if label and label not in edited:
                edited.append(label)

    if "title" in data:
        if not data["title"]:
            raise HTTPException(status_code=400, detail="Укажите название задачи")
        _set("title", "title", "название")
    _set("description", "description", "описание")
    _set("instructions", "instructions", "инструкции")
    _set("priority", "priority", "приоритет")
    _set("important", "important", "")
    _set("project_label", "projectLabel", "проект")
    _set("project_id", "projectId", "проект")
    if people is not None:
        set_responsible(row, people)
        if responsible_ids(row) != responsible_was:
            edited.append("ответственные" if len(people) > 1 or len(responsible_was) > 1 else "исполнитель")
    if "status" in data and data["status"] is not None:
        row.status = data["status"]
    if reviewers is not None:
        set_reviewers(row, reviewers)
        if reviewer_ids(row) != reviewers_was:
            edited.append("проверяющие" if len(reviewers) > 1 or len(reviewers_was) > 1 else "проверяющий")
    if "boardColumn" in data and data["boardColumn"] is not None:
        row.board_column = data["boardColumn"]
    if "approval" in data and data["approval"] is not None:
        row.approval = bool(data["approval"])
    if "archived" in data and data["archived"] is not None:
        row.archived = bool(data["archived"])
    if body.clearInternalOn:
        row.internal_on = None
    elif "internalOn" in data:
        row.internal_on = data["internalOn"]
    if body.clearReviewOn:
        row.review_on = None
    elif "reviewOn" in data:
        row.review_on = data["reviewOn"]
    if body.clearDueOn:
        row.due_on = None
    elif "dueOn" in data:
        row.due_on = data["dueOn"]
    now = datetime.now(timezone.utc)
    if edited:
        session.add(LegalHubTaskEventModel(
            id=str(uuid4()),
            task_id=row.id,
            kind="edited",
            actor_name=_display(user),
            actor_user_id=_user_id(user),
            text=", ".join(edited).capitalize(),
            created_at=now,
        ))
    if body.notifyReview:
        file_count = len(list(await session.scalars(
            select(LegalHubTaskFileModel.id).where(LegalHubTaskFileModel.task_id == row.id)
        )))
        if file_count == 0:
            raise HTTPException(status_code=400, detail="Добавьте файл, чтобы отправить на проверку")
        if not reviewer_ids(row):
            raise HTTPException(status_code=400, detail="Назначьте проверяющего")
        reset_approvals(row)
        session.add(LegalHubTaskEventModel(
            id=str(uuid4()),
            task_id=row.id,
            kind="review",
            actor_name=_display(user),
            actor_user_id=_user_id(user),
            text=row.title,
            created_at=now,
        ))
    after = (
        row.internal_on.isoformat() if row.internal_on else None,
        row.review_on.isoformat() if row.review_on else None,
        row.due_on.isoformat() if row.due_on else None,
    )
    row.updated_at = now
    await session.commit()
    await session.refresh(row)
    await _notify(user, row, [uid for uid in responsible_ids(row) if uid not in responsible_was], "assigned")
    if body.notifyReview:
        await _notify(user, row, reviewer_ids(row), "review")
    if body.notifyDates and before != after:
        summary = "\n".join(part for part in (
            f"Внутренний срок: {after[0]}" if after[0] else "",
            f"Срок проверки: {after[1]}" if after[1] else "",
            f"Срок клиента: {after[2]}" if after[2] else "",
        ) if part)
        recipients = {*responsible_ids(row), *reviewer_ids(row)}
        recipients.discard(_user_id(user))
        recipients.discard(0)
        for recipient in recipients:
            await defer(
                "legal_hub.notify_assignee",
                authorization=str(user.get("authorization") or ""),
                assignee_user_id=recipient,
                actor=public_actor(user),
                title=row.title,
                project=row.project_label,
                due_on=summary or None,
                kind="dates",
            )
    await _announce(session, row, user, "updated", was=was)
    return _payload(row)




async def _task_or_404(session: AsyncSession, task_id: str, user: dict) -> LegalHubTaskModel:
    row = await session.get(LegalHubTaskModel, task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    await _ensure_task_access(session, user, row)
    return row


@router.post("/tasks/{task_id}/comments", status_code=201)
async def add_comment(
    task_id: str,
    body: CommentIn,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    if not body.text:
        raise HTTPException(status_code=400, detail="Напишите сообщение")
    row = await _task_or_404(session, task_id, user)
    now = datetime.now(timezone.utc)
    comment = LegalHubTaskCommentModel(
        id=str(uuid4()),
        task_id=row.id,
        author_user_id=_user_id(user),
        author_name=_display(user),
        text=body.text,
        created_at=now,
    )
    session.add(comment)
    session.add(LegalHubTaskEventModel(
        id=str(uuid4()),
        task_id=row.id,
        kind="comment",
        actor_name=_display(user),
        actor_user_id=_user_id(user),
        text=body.text[:180],
        created_at=now,
    ))
    row.updated_at = now
    await session.commit()
    recipients = {*responsible_ids(row), row.created_by_user_id}
    recipients.discard(_user_id(user))
    for recipient in recipients:
        _background(defer(
            "legal_hub.notify_assignee",
            authorization=str(user.get("authorization") or ""),
            assignee_user_id=recipient,
            actor=public_actor(user),
            title=row.title,
            project=row.project_label,
            due_on=None,
            kind="comment",
        ))
    detail = await _detail(session, row)
    detail["createdId"] = comment.id
    await _announce(session, row, user, "comment")
    return detail


@router.post("/tasks/{task_id}/files", status_code=201)
async def add_files(
    task_id: str,
    files: list[UploadFile] = File(...),
    check_id: str | None = Form(default=None),
    comment_id: str | None = Form(default=None),
    unpack: bool = Form(default=False),
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    row = await _task_or_404(session, task_id, user)
    linked_check = (check_id or "").strip() or None
    linked_comment = (comment_id or "").strip() or None
    if linked_check is not None:
        check = await session.get(LegalHubTaskCheckModel, linked_check)
        if check is None or check.task_id != row.id:
            raise HTTPException(status_code=400, detail="Пункт чеклиста не найден")
    if linked_comment is not None:
        comment = await session.get(LegalHubTaskCommentModel, linked_comment)
        if comment is None or comment.task_id != row.id:
            raise HTTPException(status_code=400, detail="Комментарий не найден")
    now = datetime.now(timezone.utc)
    stored = 0
    archives: list[dict] = []
    for upload in files:
        content = await upload.read()
        if not content:
            continue
        name = (upload.filename or "file").strip()[:300] or "file"
        try:
            expanded = await run_in_threadpool(
                expand_upload, name, content, upload.content_type or "application/octet-stream", unpack=unpack
            )
        except UploadRejected as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if expanded.archive:
            archives.append({
                "name": expanded.archive,
                "unpacked": expanded.unpacked,
                "keptWhole": expanded.kept_whole,
                "skipped": expanded.skipped,
            })
        for part in expanded.parts:
            session.add(LegalHubTaskFileModel(
                id=str(uuid4()),
                task_id=row.id,
                name=part.name,
                content_type=part.content_type[:120],
                size_bytes=len(part.content),
                content=part.content,
                created_by_user_id=_user_id(user),
                created_at=now,
                check_id=linked_check,
                comment_id=linked_comment,
            ))
            session.add(LegalHubTaskEventModel(
                id=str(uuid4()),
                task_id=row.id,
                kind="file",
                actor_name=_display(user),
                actor_user_id=_user_id(user),
                text=f"{part.name} (из {expanded.archive})" if expanded.unpacked else part.name,
                created_at=now,
            ))
            stored += 1
    if stored == 0:
        raise HTTPException(status_code=400, detail="Выберите файл")
    row.updated_at = now
    await session.commit()
    await _announce(session, row, user, "activity")
    detail = await _detail(session, row)
    if archives:
        detail["archives"] = archives
    return detail


@router.get("/tasks/{task_id}/files/{file_id}")
async def download_file(
    task_id: str,
    file_id: str,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    await _task_or_404(session, task_id, user)
    item = await session.get(LegalHubTaskFileModel, file_id)
    if item is None or item.task_id != task_id:
        raise HTTPException(status_code=404, detail="Файл не найден")
    media, headers = stored_file_headers(item.name, item.content_type, inline=False)
    return Response(content=item.content, media_type=media, headers=headers)


async def _task_archive(session: AsyncSession, task_id: str, file_id: str, user: dict) -> bytes:
    """The attached archive as ZIP bytes, whatever its own format is."""
    await _task_or_404(session, task_id, user)
    item = await session.get(LegalHubTaskFileModel, file_id)
    if item is None or item.task_id != task_id:
        raise HTTPException(status_code=404, detail="Файл не найден")
    content = item.content or b""
    if is_zip(item.name, content):
        return content
    return await run_in_threadpool(to_zip, item.name, content)


@router.get("/tasks/{task_id}/files/{file_id}/archive")
async def task_archive(
    task_id: str,
    file_id: str,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    try:
        content = await _task_archive(session, task_id, file_id, user)
    except ArchiveProblem as exc:
        reason = str(exc)
        return {"supported": False, "reason": reason[:1].upper() + reason[1:]}
    return await run_in_threadpool(list_zip, io.BytesIO(content))


@router.get("/tasks/{task_id}/files/{file_id}/archive/{index}")
async def task_archive_entry(
    task_id: str,
    file_id: str,
    index: int,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    try:
        content = await _task_archive(session, task_id, file_id, user)
    except ArchiveProblem as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return await entry_response(lambda: io.BytesIO(content), index, inline=False)


@router.delete("/tasks/{task_id}/files/{file_id}")
async def delete_file(
    task_id: str,
    file_id: str,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    row = await _task_or_404(session, task_id, user)
    item = await session.get(LegalHubTaskFileModel, file_id)
    if item is None or item.task_id != task_id:
        raise HTTPException(status_code=404, detail="Файл не найден")
    # The attachment is kept (with its bytes) in legal_hub_deleted_files; only the task loses the link.
    session.add(LegalHubDeletedFileModel(
        id=str(uuid4()), source="task", original_id=item.id, name=item.name, content_type=item.content_type,
        size_bytes=int(item.size_bytes or 0), content=item.content or b"", blob_sha=None, folder_id=None,
        folder_path="", task_id=item.task_id, created_by_user_id=int(item.created_by_user_id or 0),
        created_at=item.created_at, deleted_by_user_id=int(user.get("id") or 0),
        deleted_by_name=str(user.get("name") or user.get("display_name") or user.get("email") or "")[:200],
        deleted_at=datetime.now(timezone.utc),
    ))
    await session.delete(item)
    await session.commit()
    await _announce(session, row, user, "activity")
    return {"ok": True}


async def _check_or_404(session: AsyncSession, task_id: str, check_id: str) -> LegalHubTaskCheckModel:
    item = await session.get(LegalHubTaskCheckModel, check_id)
    if item is None or item.task_id != task_id:
        raise HTTPException(status_code=404, detail="Пункт чеклиста не найден")
    return item


@router.post("/tasks/{task_id}/checks", status_code=201)
async def add_check(
    task_id: str,
    body: CheckIn,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    if not body.label:
        raise HTTPException(status_code=400, detail="Напишите пункт")
    row = await _task_or_404(session, task_id, user)
    existing = list(await session.scalars(
        select(LegalHubTaskCheckModel.id).where(LegalHubTaskCheckModel.task_id == row.id)
    ))
    now = datetime.now(timezone.utc)
    session.add(LegalHubTaskCheckModel(
        id=str(uuid4()),
        task_id=row.id,
        label=body.label,
        done=False,
        position=len(existing),
        created_at=now,
    ))
    row.updated_at = now
    await session.commit()
    await _announce(session, row, user, "activity")
    return await _detail(session, row)


@router.patch("/tasks/{task_id}/checks/{check_id}")
async def patch_check(
    task_id: str,
    check_id: str,
    body: CheckPatch,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    await _task_or_404(session, task_id, user)
    item = await _check_or_404(session, task_id, check_id)
    if body.done is not None:
        item.done = body.done
    if body.label is not None and body.label.strip():
        item.label = body.label.strip()
    await session.commit()
    row = await _task_or_404(session, task_id, user)
    await _announce(session, row, user, "activity")
    return await _detail(session, row)


@router.delete("/tasks/{task_id}/checks/{check_id}")
async def delete_check(
    task_id: str,
    check_id: str,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    """Remove a checklist item with its comments. Files attached to it stay with the task (Files tab)."""
    row = await _task_or_404(session, task_id, user)
    item = await _check_or_404(session, task_id, check_id)
    now = datetime.now(timezone.utc)
    await session.execute(delete(LegalHubTaskCheckNoteModel).where(LegalHubTaskCheckNoteModel.check_id == item.id))
    await session.execute(
        update(LegalHubTaskFileModel)
        .where(LegalHubTaskFileModel.task_id == row.id, LegalHubTaskFileModel.check_id == item.id)
        .values(check_id=None)
    )
    session.add(LegalHubTaskEventModel(
        id=str(uuid4()),
        task_id=row.id,
        kind="edited",
        actor_name=_display(user),
        actor_user_id=_user_id(user),
        text=f"Удалил(а) пункт чеклиста: {item.label}"[:500],
        created_at=now,
    ))
    await session.delete(item)
    row.updated_at = now
    await session.commit()
    row = await _task_or_404(session, task_id, user)
    await _announce(session, row, user, "activity")
    return await _detail(session, row)


@router.post("/tasks/{task_id}/checks/{check_id}/notes", status_code=201)
async def add_check_note(
    task_id: str,
    check_id: str,
    body: CommentIn,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    if not body.text:
        raise HTTPException(status_code=400, detail="Напишите комментарий")
    await _task_or_404(session, task_id, user)
    await _check_or_404(session, task_id, check_id)
    session.add(LegalHubTaskCheckNoteModel(
        id=str(uuid4()),
        check_id=check_id,
        text=body.text,
        created_at=datetime.now(timezone.utc),
    ))
    await session.commit()
    row = await _task_or_404(session, task_id, user)
    await _announce(session, row, user, "activity")
    return await _detail(session, row)


@router.delete("/tasks/{task_id}/checks/{check_id}/notes/{note_id}")
async def delete_check_note(
    task_id: str,
    check_id: str,
    note_id: str,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    await _task_or_404(session, task_id, user)
    await _check_or_404(session, task_id, check_id)
    note = await session.get(LegalHubTaskCheckNoteModel, note_id)
    if note is None or note.check_id != check_id:
        raise HTTPException(status_code=404, detail="Комментарий не найден")
    await session.delete(note)
    await session.commit()
    row = await _task_or_404(session, task_id, user)
    await _announce(session, row, user, "activity")
    return await _detail(session, row)


class TaskAction(BaseModel):
    action: str = Field(pattern="^(take|submit|return|approve|complete|reassign)$")
    comment: str = Field(default="", max_length=8000)
    userId: int | None = None


ACTION_EVENTS = {
    "take": ("taken", "Принял(а) задачу в работу"),
    "submit": ("submitted", "Отправил(а) на проверку"),
    "return": ("returned", "Вернул(а) на доработку"),
    "approve": ("approved", "Принял(а) работу"),
    "accept": ("accepted", "Принял(а) работу, ждём остальных проверяющих"),
    "complete": ("completed", "Завершил(а) задачу: результат направлен клиенту"),
    "reassign": ("reassigned", "Передал(а) задачу"),
}


def allowed_actions(row: LegalHubTaskModel, uid: int, lead: bool = False) -> list[str]:
    """What the viewer may do with the task right now (the drawer shows exactly these buttons)."""
    column = row.board_column or ""
    assignee = uid in responsible_ids(row)
    reviewer = uid in reviewer_ids(row)
    checker = reviewer or uid == row.created_by_user_id or lead
    in_review = row.status in {"associate", "partner", "pending_review", "in_review", "reviewing"}
    # Only a reviewer accepts the work (with several, each one once); the author or the team lead accepts it
    # only when the task has no reviewer at all.
    if several(row):
        may_approve = reviewer and uid not in approved_ids(row)
    else:
        may_approve = reviewer if reviewer_ids(row) else checker
    out: list[str] = []
    if column == "completed":
        return ["return"] if checker else []
    if column == "done":
        # «Завершено» follows «Утверждено»: the result has been sent to the client.
        return (["complete"] if assignee or checker else []) + (["return"] if checker else [])
    if assignee and row.status in {"todo", "changes", "changes_required"}:
        out.append("take")
    if assignee and not in_review:
        out.append("submit")
    if checker and in_review:
        out += [*(["approve"] if may_approve else []), "return"]
    elif may_approve:
        # The checker may accept the work straight away (e.g. drag the card to «Утверждено»).
        out.append("approve")
    if assignee or checker:
        out.append("reassign")
    return out


REMIND_EVERY = timedelta(minutes=10)
REVIEW_STATUSES = frozenset({"associate", "partner", "pending_review", "in_review", "reviewing"})


def reminder_targets(row: LegalHubTaskModel) -> tuple[str, list[int]]:
    """Who is waited for: the reviewers who have not accepted yet while the task is in review, otherwise the
    responsible people. An approved or completed task needs nobody."""
    if (row.board_column or "") in {"done", "completed"}:
        return "", []
    if row.status in REVIEW_STATUSES:
        accepted = approved_ids(row)
        return "reviewer", [uid for uid in reviewer_ids(row) if uid not in accepted]
    return "assignee", responsible_ids(row)


@router.post("/tasks/{task_id}/remind")
async def remind(
    task_id: str,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    """The bell on a card: an in-app notification (and a letter) to whoever the task is waiting for."""
    row = await _task_or_404(session, task_id, user)
    uid = _user_id(user)
    to, people = reminder_targets(row)
    people = [person for person in people if person != uid]
    if not people:
        detail = "Задача уже утверждена — напоминать некому" if not to else "Некому напоминать: задача ждёт вас"
        raise HTTPException(status_code=409, detail=detail)
    now = datetime.now(timezone.utc)
    last = await session.scalar(
        select(LegalHubTaskEventModel.created_at)
        .where(
            LegalHubTaskEventModel.task_id == row.id,
            LegalHubTaskEventModel.kind == "reminded",
            LegalHubTaskEventModel.actor_user_id == uid,
        )
        .order_by(LegalHubTaskEventModel.created_at.desc())
        .limit(1)
    )
    if last is not None:
        last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
        if now - last < REMIND_EVERY:
            wait = max(1, int((REMIND_EVERY - (now - last)).total_seconds() // 60) + 1)
            raise HTTPException(status_code=429, detail=f"Напоминание уже отправлено. Повторить можно через {wait} мин.")
    whom = ("проверяющим" if len(people) > 1 else "проверяющему") if to == "reviewer" else (
        "ответственным" if len(people) > 1 else "ответственному"
    )
    session.add(LegalHubTaskEventModel(
        id=str(uuid4()),
        task_id=row.id,
        kind="reminded",
        actor_name=_display(user),
        actor_user_id=uid,
        text=f"Отправил(а) напоминание {whom}",
        created_at=now,
    ))
    await session.commit()
    await _notify(user, row, people, "reminder")
    payload = await _detail(session, row)
    payload["reminder"] = {"to": to, "count": len(people)}
    return payload


@router.post("/tasks/{task_id}/action")
async def task_action(
    task_id: str,
    body: TaskAction,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_user),
):
    """Team workflow: take a task, send it for review, return it for changes, accept the work, hand it over."""
    row = await _task_or_404(session, task_id, user)
    was = live.involved(row)
    uid = _user_id(user)
    scope = None
    lead = False
    if not _involved(row, uid):
        scope = await scope_or_503(session, user)
        lead = any(team.partner_id == uid for team in scope.teams)
    if body.action not in allowed_actions(row, uid, lead):
        raise HTTPException(status_code=409, detail="Это действие сейчас недоступно для задачи")
    comment = body.comment.strip()
    event_action = body.action
    notify_users: list[int] = []
    kind = "assigned"
    if body.action == "take":
        row.status, row.board_column = "progress", "progress"
    elif body.action == "submit":
        if not reviewer_ids(row):
            if body.userId is None:
                raise HTTPException(status_code=400, detail="Выберите проверяющего")
            await _ensure_teammate(session, user, body.userId, "Проверяющий", scope)
            set_reviewers(row, [body.userId])
        scope = scope or await scope_or_503(session, user)
        reviewer_leads = any(team.partner_id in reviewer_ids(row) for team in scope.teams)
        row.status = "partner" if reviewer_leads else "associate"
        row.board_column = row.status
        row.review_on = row.review_on or date.today()
        reset_approvals(row)
        notify_users, kind = reviewer_ids(row), "review"
    elif body.action == "return":
        if not comment:
            raise HTTPException(status_code=400, detail="Напишите, что нужно доработать")
        row.status, row.board_column = "changes", "changes"
        reset_approvals(row)
        notify_users, kind = responsible_ids(row), "returned"
    elif body.action == "approve":
        if accept(row, uid):
            row.board_column = "done"
            notify_users, kind = responsible_ids(row), "approved"
        else:
            event_action = "accept"
    elif body.action == "complete":
        row.board_column = "completed"
    elif body.action == "reassign":
        # One of several hands over only their own place; anybody else replaces the main assignee.
        people = responsible_out(row)
        leaving = uid if uid in responsible_ids(row) else row.assignee_user_id
        if body.userId is None or body.userId == leaving:
            raise HTTPException(status_code=400, detail="Выберите нового исполнителя")
        scope = await _ensure_teammate(session, user, body.userId, "Исполнитель", scope)
        if any(person["userId"] == body.userId for person in people):
            set_responsible(row, [person for person in people if person["userId"] != leaving])
        else:
            newcomer = {"userId": body.userId, "name": _mate_name(user, scope, body.userId), "code": ""}
            set_responsible(row, [newcomer if person["userId"] == leaving else person for person in people])
        if len(people) == 1:
            row.status, row.board_column = "todo", "todo"
        notify_users = [body.userId]
    now = datetime.now(timezone.utc)
    event_kind, event_text = ACTION_EVENTS[event_action]
    session.add(LegalHubTaskEventModel(
        id=str(uuid4()),
        task_id=row.id,
        kind=event_kind,
        actor_name=_display(user),
        actor_user_id=_user_id(user),
        text=f"{event_text}: {comment}"[:500] if comment else event_text,
        created_at=now,
    ))
    if comment:
        session.add(LegalHubTaskCommentModel(
            id=str(uuid4()),
            task_id=row.id,
            author_user_id=uid,
            author_name=_display(user),
            text=comment,
            created_at=now,
        ))
    row.updated_at = now
    await session.commit()
    await session.refresh(row)
    await _notify(user, row, notify_users, kind)
    payload = await _detail(session, row)
    payload["actions"] = allowed_actions(row, uid, lead)
    await _announce(session, row, user, "updated", was=was)
    return payload
