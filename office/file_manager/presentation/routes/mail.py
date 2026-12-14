"""Outlook add-in support: where a message was filed and where to file the next one (MacroView-style)."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from office.file_manager.application.access import has_level, safe_name
from office.file_manager.infrastructure.database import get_session
from office.file_manager.infrastructure.graph_mail import GraphError, read_conversation
from office.file_manager.infrastructure.config import get_settings
from office.file_manager.infrastructure.models import DocumentFingerprintModel, DocumentModel, EmailFilingModel, FolderModel, VersionModel
from office.file_manager.presentation.common import (
    audit, crumbs, directory, folder_in_matter, iso, levels, matter_closed, now, doc_scope, require_matter,
)
from office.file_manager.presentation.deps import Viewer, get_viewer
from office.file_manager.presentation.versioning import version_head, subject_from_eml

router = APIRouter(tags=["file-manager"])

FILING_KINDS = frozenset({"email", "attachment", "thread"})

_GENERIC_DOMAINS = frozenset({
    "kostalegal.com",
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "icloud.com", "me.com", "yahoo.com", "aol.com", "proton.me", "protonmail.com",
    "mail.ru", "inbox.ru", "list.ru", "bk.ru", "yandex.ru", "ya.ru", "yandex.com", "rambler.ru",
})

_REASON_RANK = {"conversation": 4, "sender": 3, "domain": 2, "recent": 1}
_RECENT_DAYS = 60


def normalize_message_id(raw: str | None) -> str:
    return (raw or "").strip().strip("<>").strip().lower()[:500]


def normalize_email(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    if "<" in value and ">" in value:
        value = value[value.index("<") + 1:value.index(">")].strip()
    return value[:320]


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[1] if "@" in email else ""


MAIL_EXTENSIONS = (".eml", ".msg")
_EMAILS_FOLDER = "emails"
_CORRESPONDENCE_FOLDER = "correspondence"


def is_mail_document(name: str) -> bool:
    return (name or "").lower().endswith(MAIL_EXTENSIONS)


def is_emails_folder(folder: FolderModel | None, parent: FolderModel | None) -> bool:
    """`Correspondence/Emails` of the FM template: mail filed there is sorted by the person who filed it."""
    return (
        folder is not None
        and folder.name.strip().lower() == _EMAILS_FOLDER
        and parent is not None
        and parent.name.strip().lower() == _CORRESPONDENCE_FOLDER
    )


def person_folder_name(name: str | None) -> str:
    return safe_name(name, "Без имени").strip(" .")[:120] or "Без имени"


async def ensure_child_folder(session: AsyncSession, viewer: Viewer, matter, parent: FolderModel, name: str) -> FolderModel:
    """Find (case-insensitive) or create a live subfolder of `parent`."""
    existing = await session.scalar(select(FolderModel).where(
        FolderModel.matter_id == parent.matter_id,
        FolderModel.parent_id == parent.id,
        FolderModel.deleted_at.is_(None),
        func.lower(FolderModel.name) == name.lower(),
    ).limit(1))
    if existing is not None:
        return existing
    folder = FolderModel(
        id=str(uuid4()),
        matter_id=parent.matter_id,
        client_id=parent.client_id,
        parent_id=parent.id,
        name=name,
        created_by_user_id=viewer.user_id,
        created_at=now(),
    )
    session.add(folder)
    await session.flush()
    audit(session, viewer, "folder_create", matter=matter, kind="folder", target_id=folder.id, target_name=name,
          detail="auto: correspondence by person")
    return folder


async def mail_target_folder(session: AsyncSession, viewer: Viewer, matter, folder: FolderModel | None) -> FolderModel | None:
    """Mail filed into Correspondence/Emails goes to Correspondence/Emails/<who filed it>."""
    if folder is None or folder.parent_id is None:
        return folder
    parent = await session.get(FolderModel, folder.parent_id)
    if not is_emails_folder(folder, parent if parent and parent.deleted_at is None else None):
        return folder
    return await ensure_child_folder(session, viewer, matter, folder, person_folder_name(viewer.name))


def new_email_filing(
    viewer: Viewer,
    doc: DocumentModel,
    *,
    message_id: str,
    conversation_id: str,
    from_email: str,
    subject: str,
    kind: str,
    stamp: datetime,
) -> EmailFilingModel:
    sender = normalize_email(from_email)
    return EmailFilingModel(
        id=str(uuid4()),
        message_id=normalize_message_id(message_id),
        conversation_id=(conversation_id or "").strip()[:300],
        from_email=sender,
        from_domain=email_domain(sender)[:255],
        subject=(subject or "").strip()[:500],
        kind=kind if kind in FILING_KINDS else "email",
        document_id=doc.id,
        matter_id=doc.matter_id,
        client_id=doc.client_id,
        folder_id=doc.folder_id,
        filed_by_user_id=viewer.user_id,
        filed_by_name=viewer.name,
        filed_at=stamp,
    )


async def _folder_paths(session: AsyncSession, folder_ids: set[str]) -> dict[str, list[dict]]:
    """Breadcrumbs for live folders; deleted folders are missing from the result."""
    if not folder_ids:
        return {}
    matter_ids = set(await session.scalars(select(FolderModel.matter_id).where(FolderModel.id.in_(folder_ids))))
    if not matter_ids:
        return {}
    folders = list(await session.scalars(
        select(FolderModel).where(FolderModel.matter_id.in_(matter_ids), FolderModel.deleted_at.is_(None))
    ))
    live = {folder.id for folder in folders}
    return {fid: crumbs(folders, fid) for fid in folder_ids if fid in live}


def _location(dirx, matter_id: str, folder_id: str | None, paths: dict[str, list[dict]]) -> dict:
    matter = dirx.matters.get(matter_id)
    client = dirx.clients.get(matter.client_id) if matter else None
    return {
        "matterId": matter_id,
        "matterName": matter.name if matter else "",
        "matterCode": matter.code if matter else "",
        "clientId": matter.client_id if matter else "",
        "clientName": client.name if client else "",
        "folderId": folder_id,
        "folderPath": paths.get(folder_id, []) if folder_id else [],
    }


class LookupIn(BaseModel):
    messageIds: list[str] = Field(default_factory=list, max_length=100)
    conversationId: str = Field(default="", max_length=300)


@router.post("/mail/lookup")
async def lookup_filings(
    body: LookupIn,
    session: AsyncSession = Depends(get_session),
    viewer: Viewer = Depends(get_viewer),
):
    """
    Filings of these messages (and of their thread) — also those filed by colleagues into documents or
    matters the viewer cannot open (``visible: false``): the letter is filed only once, so the viewer sees
    where it already lives (matter name only) before filing a duplicate into another matter.
    """
    ids = sorted({normalize_message_id(raw) for raw in body.messageIds} - {""})
    conversation = body.conversationId.strip()
    if not ids and not conversation:
        return {"filings": []}
    terms = []
    if ids:
        terms.append(EmailFilingModel.message_id.in_(ids))
    if conversation:
        terms.append(EmailFilingModel.conversation_id == conversation)
    rows = (await session.execute(
        select(EmailFilingModel, DocumentModel)
        .join(DocumentModel, DocumentModel.id == EmailFilingModel.document_id)
        .where(or_(*terms), DocumentModel.deleted_at.is_(None))
        .order_by(EmailFilingModel.filed_at.desc())
        .limit(300)
    )).all()
    if ids:
        # Letters dragged into the Hub as .eml files have no filing record — their Message-ID is in the fingerprint.
        known = {doc.id for _, doc in rows}
        dropped = (await session.execute(
            select(DocumentFingerprintModel.message_id, DocumentModel)
            .join(DocumentModel, DocumentModel.id == DocumentFingerprintModel.document_id)
            .where(DocumentFingerprintModel.message_id.in_(ids), DocumentModel.deleted_at.is_(None))
            .order_by(DocumentModel.created_at.desc())
            .limit(100)
        )).all()
        rows = [*rows, *(
            (SimpleNamespace(message_id=mid, conversation_id="", kind="email",
                             filed_by_name=doc.created_by_name, filed_at=doc.created_at), doc)
            for mid, doc in dropped if doc.id not in known
        )]
    if not rows:
        return {"filings": []}
    scope = await doc_scope(session, viewer)
    visible_ids = set(await session.scalars(
        select(DocumentModel.id).where(DocumentModel.id.in_([doc.id for _, doc in rows]), *scope)
    )) if scope else {doc.id for _, doc in rows}
    # Someone else's filing the viewer cannot open is shown only for the very message they have open —
    # never the rest of the thread (letters they may not have received).
    rows = [(filing, doc) for filing, doc in rows if doc.id in visible_ids or (filing.message_id and filing.message_id in ids)]
    if not rows:
        return {"filings": []}
    dirx = await directory(viewer)
    level_map, _, _ = await levels(session, viewer, dirx)
    readable = {doc.matter_id for _, doc in rows if has_level(level_map.get(doc.matter_id), "read")}
    visible_ids &= {doc.id for _, doc in rows if doc.matter_id in readable}
    paths = await _folder_paths(session, {doc.folder_id for _, doc in rows if doc.folder_id and doc.matter_id in readable})
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for filing, doc in rows:
        key = (filing.message_id or filing.conversation_id, doc.id)
        if key in seen:
            continue
        seen.add(key)
        visible = doc.id in visible_ids
        known = doc.matter_id in readable
        # In a matter the viewer cannot read only the matter (and who filed it) is revealed — no folder, no file.
        location = _location(dirx, doc.matter_id, doc.folder_id if known else None, paths)
        out.append({
            **location,
            "messageId": filing.message_id,
            "conversationId": filing.conversation_id,
            "sameMessage": bool(filing.message_id) and filing.message_id in ids,
            "kind": filing.kind,
            "documentId": doc.id if known else "",
            "documentName": doc.name if known else "",
            "version": doc.current_version if known else 0,
            "filedBy": filing.filed_by_name,
            "filedAt": iso(filing.filed_at),
            "visible": visible,
            "matterAccess": known,
        })
    return {"filings": out}


class ConversationIn(BaseModel):
    conversationId: str = Field(default="", max_length=500)
    messageId: str = Field(default="", max_length=500)


@router.post("/mail/conversation")
async def my_conversation(
    body: ConversationIn,
    viewer: Viewer = Depends(get_viewer),
):
    """
    The whole conversation from the viewer's own mailbox (read by the server through Microsoft Graph),
    for the add-in when it has no Microsoft token of its own. Other people's mailboxes are never read.
    """
    if not viewer.email:
        raise HTTPException(status_code=400, detail="У вашей учётной записи нет почты")
    if not get_settings().graph_ready():
        raise HTTPException(status_code=503, detail="Чтение почты сервером не настроено")
    if not body.conversationId.strip() and not body.messageId.strip():
        raise HTTPException(status_code=400, detail="Не указано письмо")
    try:
        messages = await read_conversation(viewer.email, body.conversationId, body.messageId)
    except GraphError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"mailbox": viewer.email, "messages": messages}


@router.get("/mail/suggestions")
async def filing_suggestions(
    fromEmail: str = Query(default="", max_length=320),
    conversationId: str = Query(default="", max_length=300),
    limit: int = Query(default=8, ge=1, le=20),
    session: AsyncSession = Depends(get_session),
    viewer: Viewer = Depends(get_viewer),
):
    """Ranked filing locations: this thread → this sender → sender's company → my recent locations."""
    sender = normalize_email(fromEmail)
    domain = email_domain(sender)
    conversation = conversationId.strip()

    buckets: list[tuple[str, object]] = []
    if conversation:
        buckets.append(("conversation", EmailFilingModel.conversation_id == conversation))
    if sender:
        buckets.append(("sender", EmailFilingModel.from_email == sender))
    if domain and domain not in _GENERIC_DOMAINS:
        buckets.append(("domain", EmailFilingModel.from_domain == domain))
    since = now() - timedelta(days=_RECENT_DAYS)
    buckets.append(("recent", (EmailFilingModel.filed_by_user_id == viewer.user_id) & (EmailFilingModel.filed_at >= since)))

    stats: dict[tuple[str, str | None], dict] = {}
    for reason, condition in buckets:
        rows = await session.execute(
            select(EmailFilingModel.matter_id, EmailFilingModel.folder_id, EmailFilingModel.filed_at)
            .where(condition)
            .order_by(EmailFilingModel.filed_at.desc())
            .limit(400)
        )
        for matter_id, folder_id, filed_at in rows.all():
            entry = stats.setdefault((matter_id, folder_id), {
                "reason": reason, "count": 0, "last": filed_at, "counts": {},
            })
            entry["counts"][reason] = entry["counts"].get(reason, 0) + 1
            if _REASON_RANK[reason] > _REASON_RANK[entry["reason"]]:
                entry["reason"] = reason
            if reason == entry["reason"]:
                entry["count"] = entry["counts"][reason]
            if filed_at and (entry["last"] is None or filed_at > entry["last"]):
                entry["last"] = filed_at
    if not stats:
        return {"locations": []}

    dirx = await directory(viewer)
    level_map, _, _ = await levels(session, viewer, dirx)
    paths = await _folder_paths(session, {fid for _, fid in stats if fid})
    ranked: list[dict] = []
    for (matter_id, folder_id), entry in stats.items():
        matter = dirx.matters.get(matter_id)
        if matter is None or matter_closed(dirx, matter) or not has_level(level_map.get(matter_id), "edit"):
            continue
        if folder_id and folder_id not in paths:
            continue
        ranked.append({
            **_location(dirx, matter_id, folder_id, paths),
            "reason": entry["reason"],
            "count": entry["count"],
            "lastFiledAt": iso(entry["last"]),
            "_rank": (_REASON_RANK[entry["reason"]], entry["count"], entry["last"] or since),
        })
    ranked.sort(key=lambda row: row["_rank"], reverse=True)
    for row in ranked:
        row.pop("_rank")
    return {"locations": ranked[:limit]}


class OrganizeIn(BaseModel):
    folderId: str = Field(min_length=1, max_length=36)


@router.post("/matters/{matter_id}/mail/organize")
async def organize_mail_folder(
    matter_id: str,
    body: OrganizeIn,
    session: AsyncSession = Depends(get_session),
    viewer: Viewer = Depends(get_viewer),
):
    """
    Sort letters lying loose in a folder into `<folder>/<who filed it>` subfolders and fill
    the missing descriptions with the e-mail subject (for letters filed before this existed).
    """
    _, matter, _ = await require_matter(session, viewer, matter_id, "edit")
    folder = await folder_in_matter(session, matter.id, body.folderId)
    if folder is None:
        raise HTTPException(status_code=404, detail="Папка не найдена")
    docs = [
        doc for doc in await session.scalars(select(DocumentModel).where(
            DocumentModel.matter_id == matter.id,
            DocumentModel.folder_id == folder.id,
            DocumentModel.deleted_at.is_(None),
            *(await doc_scope(session, viewer, "edit", {matter.id})),
        ).limit(2000))
        if is_mail_document(doc.name)
    ]
    if not docs:
        return {"moved": 0, "folders": [], "subjects": 0}
    filers = dict((await session.execute(
        select(EmailFilingModel.document_id, EmailFilingModel.filed_by_name)
        .where(EmailFilingModel.document_id.in_([doc.id for doc in docs]))
        .order_by(EmailFilingModel.filed_at.asc())
    )).all())

    stamp = now()
    subjects = 0
    moved = 0
    created: dict[str, FolderModel] = {}
    moved_to: list[tuple[str, str]] = []
    for doc in docs:
        if not (doc.description or "").strip() and doc.name.lower().endswith(".eml"):
            version = await session.scalar(select(VersionModel).where(
                VersionModel.document_id == doc.id, VersionModel.version == doc.current_version,
            ).limit(1))
            subject = subject_from_eml(await version_head(version)) if version is not None else ""
            if subject:
                doc.description = subject
                subjects += 1
        person = person_folder_name(filers.get(doc.id) or doc.created_by_name)
        target = created.get(person.lower())
        if target is None:
            target = await ensure_child_folder(session, viewer, matter, folder, person)
            created[person.lower()] = target
        clash = await session.scalar(select(DocumentModel.id).where(
            DocumentModel.folder_id == target.id,
            DocumentModel.deleted_at.is_(None),
            func.lower(DocumentModel.name) == doc.name.lower(),
        ).limit(1))
        if clash:
            continue
        doc.folder_id = target.id
        doc.updated_at = stamp
        moved_to.append((doc.id, target.id))
        moved += 1
    for doc_id, target_id in moved_to:
        await session.execute(
            update(EmailFilingModel).where(EmailFilingModel.document_id == doc_id).values(folder_id=target_id)
        )
    audit(session, viewer, "mail_organize", matter=matter, kind="folder", target_id=folder.id,
          target_name=folder.name, detail=f"moved {moved}, subjects {subjects}")
    await session.commit()
    return {"moved": moved, "folders": sorted(target.name for target in created.values()), "subjects": subjects}
