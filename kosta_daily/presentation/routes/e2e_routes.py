from __future__ import annotations

import os
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from application.server_keys import open_user_secret, seal_user_secret, secret_matches, server_keys_enabled
from infrastructure.config import get_settings
from infrastructure.database import get_session
from infrastructure.e2e_repository import ENCRYPTABLE_ROOM_TYPES, E2eRepository
from infrastructure.models import ChatE2eDeviceRequestModel
from infrastructure.realtime_push import push_chat_event
from infrastructure.repositories import ChatRepository
from presentation.dependencies import CurrentEmployee, get_current_employee

router = APIRouter(prefix="/e2e", tags=["chat-e2e"])

Session = Annotated[AsyncSession, Depends(get_session)]
Employee = Annotated[CurrentEmployee, Depends(get_current_employee)]

# The company key opens every encrypted chat, so plain administrators are not enough.
_MANAGER_ROLES = frozenset({"главный администратор", "super_admin", "superadmin"})
_MANAGER_LOGINS = frozenset(
    x.strip().lower() for x in os.getenv("CHAT_E2E_MANAGER_LOGINS", "zumerov").split(",") if x.strip()
)

_B64 = r"^[A-Za-z0-9+/]+={0,2}$"
PublicKey = Annotated[str, Field(min_length=88, max_length=88, pattern=_B64)]
Digest = Annotated[str, Field(min_length=44, max_length=44, pattern=_B64)]
Sealed = Annotated[str, Field(min_length=40, max_length=2000, pattern=_B64)]


class CompanyKeyIn(BaseModel):
    publicKey: PublicKey


class UserKeyIn(BaseModel):
    publicKey: PublicKey
    escrow: Sealed | None = None
    backup: Sealed | None = None


class BackupIn(BaseModel):
    backup: Sealed


class ServerKeyIn(BaseModel):
    # Base64 PKCS#8 of a P-256 private key.
    secret: Annotated[str, Field(min_length=40, max_length=400, pattern=_B64)]


class DeviceRequestIn(BaseModel):
    commitment: Digest
    label: str = Field(default="", max_length=60)


class DeviceAcceptIn(BaseModel):
    nonce: Digest


class DeviceRevealIn(BaseModel):
    requestKey: PublicKey
    nonce: Digest


class DeviceApproveIn(BaseModel):
    sealed: Sealed


class RoomKeyIn(BaseModel):
    userId: int = Field(gt=0)
    wrapped: Sealed


class EpochIn(BaseModel):
    epoch: int = Field(ge=1, le=999_999_999)
    keys: list[RoomKeyIn] = Field(min_length=1, max_length=2000)


class ShareIn(RoomKeyIn):
    roomId: int = Field(gt=0)
    epoch: int = Field(ge=1)


class SharesIn(BaseModel):
    items: list[ShareIn] = Field(min_length=1, max_length=500)


def _can_manage(employee: CurrentEmployee) -> bool:
    login = employee.email.split("@", 1)[0]
    return employee.role.strip().lower() in _MANAGER_ROLES or login in _MANAGER_LOGINS


def _require_manager(employee: CurrentEmployee) -> None:
    if not _can_manage(employee):
        raise HTTPException(status_code=403, detail="Ключом компании управляет только главный администратор")


def _server_secret() -> str | None:
    secret = get_settings().chat_e2e_server_secret
    return secret if server_keys_enabled(secret) else None


async def _encryption_on(repo: E2eRepository) -> bool:
    return _server_secret() is not None or await repo.company_key() is not None


async def _opened_server_key(repo: E2eRepository, user_id: int) -> str | None:
    server_secret = _server_secret()
    sealed = (await repo.server_keys(user_id)).get(user_id) if server_secret else None
    return open_user_secret(server_secret, user_id, sealed) if server_secret and sealed else None


async def _keep_server_key(session: AsyncSession, user_id: int, secret: str, actor_id: int) -> dict:
    repo = E2eRepository(session)
    server_secret = _server_secret()
    if server_secret is None:
        raise HTTPException(status_code=409, detail="Сервер не хранит ключи чатов")
    row = await repo.user_key(user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Ключ ещё не создан")
    if not secret_matches(secret, row.public_key):
        raise HTTPException(status_code=400, detail="Это не ключ сотрудника")
    if await _opened_server_key(repo, user_id) is None:
        repo.add_server_key(user_id, seal_user_secret(server_secret, user_id, secret), actor_id=actor_id)
        await session.commit()
        # The employee's other devices may be waiting for it.
        await _notify([user_id])
    return {"ok": True}


async def _commit_or_conflict(session: AsyncSession, detail: str) -> None:
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail=detail) from None


async def _notify(user_ids: list[int], room_id: int = 0) -> None:
    await push_chat_event(
        recipient_user_ids=sorted(set(user_ids)), room_id=room_id, event="e2e_updated", payload={"room_id": room_id}
    )


@router.get("/status")
async def status(session: Session, employee: Employee) -> dict:
    repo = E2eRepository(session)
    company = await repo.company_key()
    mine = await repo.user_key(employee.id)
    return {
        "userId": employee.id,
        "canManage": _can_manage(employee),
        "companyKey": company.public_key if company else None,
        "publicKey": mine.public_key if mine else None,
        "backup": await repo.latest_backup(employee.id) if mine else None,
        "autoKeys": _server_secret() is not None,
        "serverKey": await _opened_server_key(repo, employee.id) is not None if mine else False,
    }


@router.post("/company-key", status_code=201)
async def create_company_key(body: CompanyKeyIn, session: Session, employee: Employee) -> dict:
    _require_manager(employee)
    repo = E2eRepository(session)
    detail = "Ключ компании уже создан"
    if await repo.company_key():
        raise HTTPException(status_code=409, detail=detail)
    repo.add_company_key(body.publicKey, employee.id)
    await _commit_or_conflict(session, detail)
    # Everyone online creates a personal key right away instead of after the next page load.
    chat = ChatRepository(session)
    company_room = await chat.ensure_company_room()
    recipients = await chat.member_user_ids(company_room.id)
    await session.commit()
    await _notify(recipients)
    return {"ok": True}


@router.post("/me", status_code=201)
async def create_my_key(body: UserKeyIn, session: Session, employee: Employee) -> dict:
    repo = E2eRepository(session)
    if not await _encryption_on(repo):
        raise HTTPException(status_code=409, detail="Сначала администратор должен создать ключ компании")
    if body.escrow is None and await repo.company_key() is not None:
        raise HTTPException(status_code=400, detail="Нет копии ключа для компании. Обновите страницу")
    detail = "Ключ уже создан на другом устройстве. Введите код восстановления"
    if await repo.user_key(employee.id):
        raise HTTPException(status_code=409, detail=detail)
    repo.add_user_key(employee.id, public_key=body.publicKey, escrow=body.escrow or "", backup=body.backup)
    await _commit_or_conflict(session, detail)
    await _notify(await repo.colleague_ids(employee.id))
    return {"ok": True}


@router.post("/me/server-key", status_code=201)
async def keep_my_key(body: ServerKeyIn, session: Session, employee: Employee) -> dict:
    """A device that has the key hands it over, so the employee's next devices get it by signing in."""
    return await _keep_server_key(session, employee.id, body.secret, employee.id)


@router.post("/me/server-key/open")
async def open_my_key(session: Session, employee: Employee) -> dict:
    """The employee's own key. POST, so that no cache on the way keeps the answer."""
    secret = await _opened_server_key(E2eRepository(session), employee.id)
    if secret is None:
        raise HTTPException(status_code=404, detail="На сервере ещё нет вашего ключа")
    return {"secret": secret}


@router.post("/me/backup", status_code=201)
async def save_my_backup(body: BackupIn, session: Session, employee: Employee) -> dict:
    """A recovery code the employee chose to keep. Earlier backups stay in the table."""
    repo = E2eRepository(session)
    if await repo.user_key(employee.id) is None:
        raise HTTPException(status_code=404, detail="Ключ ещё не создан")
    repo.add_backup(employee.id, body.backup, actor_id=employee.id)
    await session.commit()
    return {"ok": True}


async def _own_request(repo: E2eRepository, user_id: int, request_id: int) -> ChatE2eDeviceRequestModel:
    row = await repo.device_request(user_id, request_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Запрос устарел. Начните заново")
    return row


async def _notify_devices(user_id: int) -> None:
    await push_chat_event(recipient_user_ids=[user_id], room_id=0, event="e2e_device", payload={})


async def _advance(session: AsyncSession, user_id: int, request_id: int, *, after: str | None, **values) -> dict:
    repo = E2eRepository(session)
    row = await _own_request(repo, user_id, request_id)
    if not await repo.advance_device_request(row, after=after, **values):
        await session.rollback()
        raise HTTPException(status_code=409, detail="На этот запрос уже ответили")
    if after is None:
        await repo.decline_older_device_requests(row)
    await session.commit()
    await _notify_devices(user_id)
    return {"ok": True}


@router.post("/devices", status_code=201)
async def request_device_key(body: DeviceRequestIn, session: Session, employee: Employee) -> dict:
    repo = E2eRepository(session)
    if await repo.user_key(employee.id) is None:
        raise HTTPException(status_code=404, detail="Ключ ещё не создан")
    row = await repo.add_device_request(employee.id, label=body.label.strip(), commitment=body.commitment)
    await session.commit()
    await _notify_devices(employee.id)
    return {"id": row.id}


@router.get("/devices/waiting")
async def waiting_device(session: Session, employee: Employee) -> dict:
    row = await E2eRepository(session).waiting_device_request(employee.id)
    return {"request": {"id": row.id, "label": row.label} if row else None}


@router.get("/devices/{request_id}")
async def device_request_state(request_id: int, session: Session, employee: Employee) -> dict:
    row = await _own_request(E2eRepository(session), employee.id, request_id)
    return {
        "id": row.id,
        "label": row.label,
        "commitment": row.commitment,
        "helperNonce": row.helper_nonce,
        "requestKey": row.request_key,
        "requestNonce": row.request_nonce,
        "sealed": row.sealed,
        "declined": row.declined,
    }


@router.post("/devices/{request_id}/accept")
async def accept_device(request_id: int, body: DeviceAcceptIn, session: Session, employee: Employee) -> dict:
    return await _advance(session, employee.id, request_id, after=None, helper_nonce=body.nonce)


@router.post("/devices/{request_id}/reveal")
async def reveal_device(request_id: int, body: DeviceRevealIn, session: Session, employee: Employee) -> dict:
    return await _advance(
        session, employee.id, request_id, after="helper_nonce", request_key=body.requestKey, request_nonce=body.nonce
    )


@router.post("/devices/{request_id}/approve")
async def approve_device(request_id: int, body: DeviceApproveIn, session: Session, employee: Employee) -> dict:
    return await _advance(session, employee.id, request_id, after="request_key", sealed=body.sealed)


@router.post("/devices/{request_id}/decline")
async def decline_device(request_id: int, session: Session, employee: Employee) -> dict:
    repo = E2eRepository(session)
    await repo.decline_device_request(await _own_request(repo, employee.id, request_id))
    await session.commit()
    await _notify_devices(employee.id)
    return {"ok": True}


@router.get("/sync")
async def sync(session: Session, employee: Employee) -> dict:
    """Room keys sealed to me, and keys I hold that fellow members are still waiting for."""
    repo = E2eRepository(session)
    return {
        "keys": [
            {
                "roomId": row.room_id,
                "epoch": row.epoch,
                "senderId": row.sender_user_id,
                "senderKey": sender_key,
                "wrapped": row.wrapped,
            }
            for row, sender_key in await repo.keys_for_user(employee.id)
        ],
        "missing": [
            {"roomId": room_id, "epoch": epoch, "userId": user_id, "publicKey": key}
            for room_id, epoch, user_id, key in await repo.missing_shares(employee.id)
        ],
    }


@router.post("/shares")
async def share_keys(body: SharesIn, session: Session, employee: Employee) -> dict:
    repo = E2eRepository(session)
    added = await repo.add_shares(
        employee.id, {(x.roomId, x.epoch, x.userId): x.wrapped for x in body.items}
    )
    try:
        await session.commit()
    except IntegrityError:
        # A colleague delivered the same key at the same moment; the next sync sends the rest.
        await session.rollback()
        return {"added": 0}
    if added:
        await _notify([user_id for _room, user_id in added])
    return {"added": len(added)}


@router.get("/rooms/{room_id}")
async def room_state(room_id: int, session: Session, employee: Employee) -> dict:
    chat = ChatRepository(session)
    room = await chat.get_room(room_id)
    if room is None or await chat.is_member(employee.id, room_id) is None:
        raise HTTPException(status_code=404, detail="Чат не найден")
    repo = E2eRepository(session)
    if room.room_type not in ENCRYPTABLE_ROOM_TYPES or not await _encryption_on(repo):
        return {"supported": False, "epoch": 0, "stale": False, "members": []}
    state = await repo.room_state(room_id)
    return {
        "supported": True,
        "epoch": state.epoch,
        "stale": state.stale,
        "members": [{"userId": uid, "publicKey": key} for uid, key in await repo.members_with_keys(room_id)],
    }


@router.post("/rooms/{room_id}/epochs", status_code=201)
async def create_epoch(room_id: int, body: EpochIn, session: Session, employee: Employee) -> dict:
    chat = ChatRepository(session)
    room = await chat.get_room(room_id)
    if room is None or await chat.is_member(employee.id, room_id) is None:
        raise HTTPException(status_code=404, detail="Чат не найден")
    repo = E2eRepository(session)
    if room.room_type not in ENCRYPTABLE_ROOM_TYPES or not await _encryption_on(repo):
        raise HTTPException(status_code=400, detail="Этот чат не шифруется")
    detail = "Состав или ключ чата изменился"
    state = await repo.room_state(room_id)
    keys = {x.userId: x.wrapped for x in body.keys}
    members = await repo.members_with_keys(room_id)
    ready = {uid for uid, key in members if key}
    if body.epoch != state.epoch + 1 or set(keys) != ready or employee.id not in ready:
        raise HTTPException(status_code=409, detail=detail)
    repo.add_epoch(room_id, body.epoch, employee.id, keys)
    await _commit_or_conflict(session, detail)
    await _notify([uid for uid, _key in members], room_id)
    return {"ok": True}


@router.get("/users")
async def users_with_keys(session: Session, employee: Employee) -> dict:
    _require_manager(employee)
    repo = E2eRepository(session)
    user_ids = await repo.user_ids_with_keys()
    server_secret = _server_secret()
    waiting: list[int] = []
    if server_secret:
        kept = await repo.server_keys()
        waiting = [
            uid for uid in user_ids if uid not in kept or open_user_secret(server_secret, uid, kept[uid]) is None
        ]
    return {"userIds": user_ids, "withoutServerKey": waiting}


@router.get("/users/{user_id}/escrow")
async def user_escrow(user_id: int, session: Session, employee: Employee) -> dict:
    """The employee key sealed to the company key; useless without the offline private half."""
    _require_manager(employee)
    row = await E2eRepository(session).user_key(user_id)
    if row is None or not row.escrow:
        raise HTTPException(status_code=404, detail="Копии ключа сотрудника для компании нет")
    return {"publicKey": row.public_key, "escrow": row.escrow}


@router.post("/users/{user_id}/server-key", status_code=201)
async def keep_user_key(user_id: int, body: ServerKeyIn, session: Session, employee: Employee) -> dict:
    """A manager opened the key with the company file, for employees who have no device left with it."""
    _require_manager(employee)
    return await _keep_server_key(session, user_id, body.secret, employee.id)


@router.post("/users/{user_id}/backup", status_code=201)
async def replace_backup(user_id: int, body: BackupIn, session: Session, employee: Employee) -> dict:
    """A new recovery code for an employee. Earlier backups stay in the table."""
    _require_manager(employee)
    repo = E2eRepository(session)
    if await repo.user_key(user_id) is None:
        raise HTTPException(status_code=404, detail="У сотрудника ещё нет ключа")
    repo.add_backup(user_id, body.backup, actor_id=employee.id)
    await session.commit()
    return {"ok": True}
