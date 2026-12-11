from fastapi import APIRouter, Depends, Header, HTTPException, Query
from backend_common.ws_internal_auth import has_valid_internal_ws_key
from office.notifications.infrastructure.config import get_settings
from sqlalchemy.ext.asyncio import AsyncSession
from office.notifications.infrastructure.database import get_session
from office.notifications.infrastructure.repositories import NotificationRepository
from office.notifications.application.ports import NotificationFilters
from office.notifications.application.use_cases import (
    CreateNotificationUseCase,
    GetNotificationUseCase,
    ListNotificationsUseCase,
    UpdateNotificationUseCase,
    ArchiveNotificationUseCase,
    DeleteNotificationUseCase,
)
from office.notifications.presentation.deps import _ROLES_CAN_WRITE, require_bearer_user, require_partner_it_office_write
from office.notifications.presentation.schemas import (
    NotificationResponse,
    NotificationCreate,
    NotificationUpdate,
    NotificationArchive,
)

router = APIRouter(prefix="/notifications", tags=["notifications"])


def _to_response(n):
    return NotificationResponse(
        id=n.id,
        uuid=n.uuid,
        title=n.title,
        description=n.description,
        photo_path=n.photo_path,
        recipient_user_id=n.recipient_user_id,
        notification_type=n.notification_type,
        is_archived=n.is_archived,
        created_at=n.created_at,
        updated_at=n.updated_at,
    )


def _can_read(n, user: dict) -> bool:
    if n.recipient_user_id is None:
        return True
    try:
        if int(n.recipient_user_id) == int(user.get("id")):
            return True
    except (TypeError, ValueError):
        pass
    return (user.get("role") or "").strip() in _ROLES_CAN_WRITE


def get_repo(session: AsyncSession = Depends(get_session)) -> NotificationRepository:
    return NotificationRepository(session)


@router.get("", response_model=list[NotificationResponse])
async def list_notifications(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    include_archived: bool = False,
    user: dict = Depends(require_bearer_user),
    repo: NotificationRepository = Depends(get_repo),
    session: AsyncSession = Depends(get_session),
):
    uid = user.get("id")
    filters = NotificationFilters(
        skip=skip,
        limit=limit,
        include_archived=include_archived,
        recipient_user_id=int(uid) if uid is not None else None,
    )
    uc = ListNotificationsUseCase(repo)
    items = await uc.execute(filters)
    return [_to_response(n) for n in items]


@router.get("/{notification_uuid}", response_model=NotificationResponse)
async def get_notification(
    notification_uuid: str,
    user: dict = Depends(require_bearer_user),
    repo: NotificationRepository = Depends(get_repo),
):
    uc = GetNotificationUseCase(repo)
    n = await uc.execute(notification_uuid)
    if not n or not _can_read(n, user):
        raise HTTPException(status_code=404, detail="Notification not found")
    return _to_response(n)


@router.post("", response_model=NotificationResponse, status_code=201)
async def create_notification(
    body: NotificationCreate,
    _: dict = Depends(require_partner_it_office_write),
    repo: NotificationRepository = Depends(get_repo),
    session: AsyncSession = Depends(get_session),
):
    uc = CreateNotificationUseCase(repo)
    n = await uc.execute(
        title=body.title,
        description=body.description,
        photo_path=body.photo_path,
        recipient_user_id=body.recipient_user_id,
        notification_type=body.notification_type,
    )
    await session.commit()
    return _to_response(n)


@router.post("/system", response_model=NotificationResponse, status_code=201)
async def create_system_notification(
    body: NotificationCreate,
    x_internal_key: str | None = Header(None, alias="X-Internal-Key"),
    repo: NotificationRepository = Depends(get_repo),
    session: AsyncSession = Depends(get_session),
):
    if not has_valid_internal_ws_key(get_settings().ws_internal_secret, x_internal_key):
        raise HTTPException(status_code=403, detail="Invalid internal key")
    if body.recipient_user_id is None:
        raise HTTPException(status_code=400, detail="recipient_user_id is required")
    uc = CreateNotificationUseCase(repo)
    n = await uc.execute(
        title=body.title,
        description=body.description,
        photo_path=body.photo_path,
        recipient_user_id=body.recipient_user_id,
        notification_type=body.notification_type,
    )
    await session.commit()
    return _to_response(n)


@router.patch("/{notification_uuid}", response_model=NotificationResponse)
async def update_notification(
    notification_uuid: str,
    body: NotificationUpdate,
    _: dict = Depends(require_partner_it_office_write),
    repo: NotificationRepository = Depends(get_repo),
    session: AsyncSession = Depends(get_session),
):

    uc = UpdateNotificationUseCase(repo)
    n = await uc.execute(
        notification_uuid=notification_uuid,
        title=body.title,
        description=body.description,
        photo_path=body.photo_path,
    )
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")
    await session.commit()
    return _to_response(n)


@router.post("/{notification_uuid}/archive", response_model=NotificationResponse)
async def archive_notification(
    notification_uuid: str,
    body: NotificationArchive,
    _: dict = Depends(require_partner_it_office_write),
    repo: NotificationRepository = Depends(get_repo),
    session: AsyncSession = Depends(get_session),
):
    uc = ArchiveNotificationUseCase(repo)
    n = await uc.execute(
        notification_uuid=notification_uuid,
        is_archived=body.is_archived,
    )
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")
    await session.commit()
    return _to_response(n)


@router.delete("/{notification_uuid}", status_code=204)
async def delete_notification(
    notification_uuid: str,
    _: dict = Depends(require_partner_it_office_write),
    repo: NotificationRepository = Depends(get_repo),
    session: AsyncSession = Depends(get_session),
):
    uc = DeleteNotificationUseCase(repo)
    ok = await uc.execute(notification_uuid)
    if not ok:
        raise HTTPException(status_code=404, detail="Notification not found")
    await session.commit()
