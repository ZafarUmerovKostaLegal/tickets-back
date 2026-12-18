from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import BigInteger, Boolean, Date, DateTime, Integer, JSON, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from office.legal_hub.infrastructure.database import Base


class UtcDateTime(TypeDecorator):
    """A moment in time, always handed out with its zone (UTC).

    SQLite keeps no zone: without this a stored 07:00 UTC came back as a bare «07:00», and the browser
    showed it as local time (5 hours early in Tashkent). The column itself stays `DateTime(timezone=True)`."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.astimezone(timezone.utc)
        return value

    def process_result_value(self, value, dialect):
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class LegalHubTaskModel(Base):
    __tablename__ = "legal_hub_tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    assignee_user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    reviewer_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    project_label: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    project_id: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    priority: Mapped[str] = mapped_column(String(20), nullable=False, default="normal")
    internal_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    review_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    approval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    board_column: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    important: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    assignee_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    assignee_code: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    due_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)

    co_assignees: Mapped[list[LegalHubTaskAssigneeModel]] = relationship(
        "LegalHubTaskAssigneeModel",
        primaryjoin="LegalHubTaskModel.id == foreign(LegalHubTaskAssigneeModel.task_id)",
        order_by="LegalHubTaskAssigneeModel.position",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    reviewer_links: Mapped[list[LegalHubTaskReviewerModel]] = relationship(
        "LegalHubTaskReviewerModel",
        primaryjoin="LegalHubTaskModel.id == foreign(LegalHubTaskReviewerModel.task_id)",
        order_by="LegalHubTaskReviewerModel.position",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class LegalHubTaskReviewerModel(Base):
    """Reviewers of a task with several of them (the first is also `LegalHubTaskModel.reviewer_user_id`)."""

    __tablename__ = "legal_hub_task_reviewers"

    task_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class LegalHubTaskAssigneeModel(Base):
    """Responsible people besides the main one (`LegalHubTaskModel.assignee_user_id`)."""

    __tablename__ = "legal_hub_task_assignees"

    task_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    code: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class LegalHubDriveFolderModel(Base):
    __tablename__ = "legal_hub_drive_folders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    is_hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class LegalHubDriveFileModel(Base):
    __tablename__ = "legal_hub_drive_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    folder_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False, default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # Legacy files keep bytes here; new ones store b"" and point to the on-disk blob (infrastructure/blobs.py).
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    blob_sha: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    is_hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class LegalHubDriveZipTicketModel(Base):
    """A ZIP download prepared for the browser: the selection and who asked, valid for a few minutes."""

    __tablename__ = "legal_hub_drive_zip_tickets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user: Mapped[dict] = mapped_column(JSON, nullable=False)
    folder_ids: Mapped[list] = mapped_column(JSON, nullable=False)
    file_ids: Mapped[list] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, index=True)


class LegalHubDriveAclModel(Base):
    """Folder ACL for File Manager → Disk (backend storage, not UNC). Root uses folder_id='__root__'."""

    __tablename__ = "legal_hub_drive_acl"

    folder_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    level: Mapped[str] = mapped_column(String(20), nullable=False, default="read")
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    granted_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    granted_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class DmsMatterModel(Base):
    """Matter workspace (Clients → Matters come from time tracking)."""

    __tablename__ = "legal_hub_dms_matters"

    matter_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(80), nullable=False, default="", index=True)
    provisioned_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provisioned_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)


class DmsFolderModel(Base):
    __tablename__ = "legal_hub_dms_folders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    matter_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    client_id: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    created_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True, index=True)
    deleted_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    trash_root_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)


class DmsDocumentModel(Base):
    __tablename__ = "legal_hub_dms_documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    doc_number: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    matter_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    client_id: Mapped[str] = mapped_column(String(80), nullable=False, default="", index=True)
    folder_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    doc_type: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False, default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    checked_out_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    checked_out_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    checked_out_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True, index=True)
    deleted_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    trash_root_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)


class DmsVersionModel(Base):
    __tablename__ = "legal_hub_dms_versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    document_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False, default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    comment: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    created_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class DmsAclModel(Base):
    """Explicit matter permission; overrides access inherited from time tracking."""

    __tablename__ = "legal_hub_dms_acl"

    matter_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    granted_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    granted_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class DmsAccessRequestModel(Base):
    __tablename__ = "legal_hub_dms_access_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    matter_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    matter_name: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    client_name: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="read")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    decided_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    decided_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class DmsAuditModel(Base):
    __tablename__ = "legal_hub_dms_audit"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    matter_id: Mapped[str] = mapped_column(String(80), nullable=False, default="", index=True)
    matter_name: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    target_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    target_id: Mapped[str] = mapped_column(String(80), nullable=False, default="", index=True)
    target_name: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    detail: Mapped[str] = mapped_column(String(500), nullable=False, default="")


class DmsFavoriteModel(Base):
    __tablename__ = "legal_hub_dms_favorites"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    target_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    matter_id: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class DmsSettingModel(Base):
    __tablename__ = "legal_hub_dms_settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[dict | list] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubTaskCommentModel(Base):
    __tablename__ = "legal_hub_task_comments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    author_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    author_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubTaskFileModel(Base):
    __tablename__ = "legal_hub_task_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False, default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    check_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    comment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class LegalHubTaskCheckModel(Base):
    __tablename__ = "legal_hub_task_checks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(500), nullable=False)
    done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubTaskCheckNoteModel(Base):
    __tablename__ = "legal_hub_task_check_notes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    check_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubTaskEventModel(Base):
    __tablename__ = "legal_hub_task_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    actor_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    text: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubBoardColumnsModel(Base):
    __tablename__ = "legal_hub_board_columns"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    custom_columns: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    column_order: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    collapsed: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubProjectFoldersModel(Base):
    __tablename__ = "legal_hub_project_folders"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    hide_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    folders: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    sidebar_order: Mapped[list | None] = mapped_column(JSON, nullable=True)
    archived_clients: Mapped[list | None] = mapped_column(JSON, nullable=True)
    archived_projects: Mapped[list | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubBoardFilterModel(Base):
    __tablename__ = "legal_hub_board_filters"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(String(80), primary_key=True)
    only_late: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    only_urgent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    project: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    stream: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    owner: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    priority: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubTeamRosterModel(Base):
    """Last known roster of a time-tracking team (lets temporary members see the team they were invited to)."""

    __tablename__ = "legal_hub_team_rosters"

    team_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    partner_user_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    member_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    members: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubTempAccessModel(Base):
    """Temporary membership of a user in a team until `expires_on` (inclusive)."""

    __tablename__ = "legal_hub_temp_access"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    team_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    user_email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    expires_on: Mapped[date] = mapped_column(Date, nullable=False)
    granted_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    granted_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LegalHubDriveUploadModel(Base):
    """A large Disk upload arriving in chunks (resumable); removed when completed, cancelled or abandoned."""

    __tablename__ = "legal_hub_drive_uploads"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    rel_path: Mapped[str] = mapped_column(Text, nullable=False, default="")
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False, default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    received_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, index=True)


class LegalHubDeletedFileModel(Base):
    """Every deleted Disk file / task attachment ends up here — content included. Nothing is erased."""

    __tablename__ = "legal_hub_deleted_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    original_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False, default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    blob_sha: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    folder_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    folder_path: Mapped[str] = mapped_column(Text, nullable=False, default="")
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    created_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    deleted_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deleted_by_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    deleted_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, index=True)


class LegalHubTaskMailModel(Base):
    """An Outlook message a task was created from or attached to (lookup by Message-ID / conversation)."""

    __tablename__ = "legal_hub_task_mails"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    message_id: Mapped[str] = mapped_column(String(400), nullable=False, index=True)
    conversation_id: Mapped[str] = mapped_column(String(400), nullable=False, default="", index=True)
    subject: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    from_email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    from_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    linked_by_user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
