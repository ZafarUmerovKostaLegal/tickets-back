"""Storage of public and sealed keys for end-to-end encrypted chats.

Everything here is either public or sealed: on the client, or with the server secret (server_keys.py). Rows are only added.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from infrastructure.models import (
    ROOM_TYPE_DM,
    ROOM_TYPE_GROUP,
    ChatE2eBackupModel,
    ChatE2eCompanyKeyModel,
    ChatE2eDeviceRequestModel,
    ChatE2eEpochModel,
    ChatE2eRoomKeyModel,
    ChatE2eServerKeyModel,
    ChatE2eUserKeyModel,
    ChatRoomMemberModel,
    ChatRoomModel,
)

ENCRYPTABLE_ROOM_TYPES = (ROOM_TYPE_DM, ROOM_TYPE_GROUP)
MISSING_BATCH = 500
DEVICE_REQUEST_TTL = timedelta(minutes=10)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class RoomE2eState:
    epoch: int
    # Someone who holds the current key is no longer a member: the next message needs a new key.
    stale: bool


class E2eRepository:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def company_key(self) -> ChatE2eCompanyKeyModel | None:
        return await self._session.get(ChatE2eCompanyKeyModel, 1)

    def add_company_key(self, public_key: str, actor_id: int) -> None:
        self._session.add(
            ChatE2eCompanyKeyModel(id=1, public_key=public_key, created_by_user_id=actor_id, created_at=_now())
        )

    async def user_key(self, user_id: int) -> ChatE2eUserKeyModel | None:
        return await self._session.get(ChatE2eUserKeyModel, user_id)

    async def user_ids_with_keys(self) -> list[int]:
        rows = await self._session.scalars(select(ChatE2eUserKeyModel.user_id).order_by(ChatE2eUserKeyModel.user_id))
        return [int(x) for x in rows]

    def add_user_key(self, user_id: int, *, public_key: str, escrow: str, backup: str | None) -> None:
        self._session.add(
            ChatE2eUserKeyModel(user_id=user_id, public_key=public_key, escrow=escrow, created_at=_now())
        )
        if backup is not None:
            self.add_backup(user_id, backup, actor_id=user_id)

    def add_backup(self, user_id: int, backup: str, *, actor_id: int) -> None:
        self._session.add(
            ChatE2eBackupModel(user_id=user_id, backup=backup, created_by_user_id=actor_id, created_at=_now())
        )

    async def latest_backup(self, user_id: int) -> str | None:
        return await self._session.scalar(
            select(ChatE2eBackupModel.backup)
            .where(ChatE2eBackupModel.user_id == user_id)
            .order_by(ChatE2eBackupModel.id.desc())
            .limit(1)
        )

    def add_server_key(self, user_id: int, sealed: str, *, actor_id: int) -> None:
        self._session.add(
            ChatE2eServerKeyModel(user_id=user_id, sealed=sealed, created_by_user_id=actor_id, created_at=_now())
        )

    async def server_keys(self, user_id: int | None = None) -> dict[int, str]:
        """The newest sealed key of each employee, or of one of them."""
        model = ChatE2eServerKeyModel
        stmt = select(model.user_id, model.sealed).order_by(model.id)
        if user_id is not None:
            stmt = stmt.where(model.user_id == user_id)
        return {int(uid): sealed for uid, sealed in (await self._session.execute(stmt)).all()}

    async def add_device_request(self, user_id: int, *, label: str, commitment: str) -> ChatE2eDeviceRequestModel:
        row = ChatE2eDeviceRequestModel(
            user_id=user_id, label=label, commitment=commitment, declined=False, created_at=_now()
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def device_request(self, user_id: int, request_id: int) -> ChatE2eDeviceRequestModel | None:
        """Only the employee's own request, and only while it is fresh."""
        model = ChatE2eDeviceRequestModel
        return await self._session.scalar(
            select(model)
            .where(model.id == request_id, model.user_id == user_id, model.created_at > _now() - DEVICE_REQUEST_TTL)
            .execution_options(populate_existing=True)
        )

    async def waiting_device_request(self, user_id: int) -> ChatE2eDeviceRequestModel | None:
        model = ChatE2eDeviceRequestModel
        return await self._session.scalar(
            select(model)
            .where(
                model.user_id == user_id,
                model.created_at > _now() - DEVICE_REQUEST_TTL,
                model.helper_nonce.is_(None),
                model.declined.is_(False),
            )
            .order_by(model.id.desc())
            .limit(1)
        )

    async def decline_older_device_requests(self, row: ChatE2eDeviceRequestModel) -> None:
        """Requests left by a reloaded page must not be asked about after a newer one was accepted."""
        model = ChatE2eDeviceRequestModel
        await self._session.execute(
            update(model)
            .where(model.user_id == row.user_id, model.id < row.id, model.helper_nonce.is_(None))
            .values(declined=True)
        )

    async def advance_device_request(self, row: ChatE2eDeviceRequestModel, *, after: str | None, **values) -> bool:
        """Fill the next step once: `after` must be set already, the new fields must still be empty."""
        model = ChatE2eDeviceRequestModel
        conditions = [model.id == row.id, model.declined.is_(False)]
        if after is not None:
            conditions.append(getattr(model, after).is_not(None))
        conditions += [getattr(model, name).is_(None) for name in values]
        done = await self._session.execute(update(model).where(*conditions).values(**values))
        return done.rowcount == 1

    async def decline_device_request(self, row: ChatE2eDeviceRequestModel) -> None:
        model = ChatE2eDeviceRequestModel
        await self._session.execute(
            update(model).where(model.id == row.id, model.sealed.is_(None)).values(declined=True)
        )

    async def room_state(self, room_id: int) -> RoomE2eState:
        epoch = int(
            await self._session.scalar(
                select(func.max(ChatE2eEpochModel.epoch)).where(ChatE2eEpochModel.room_id == room_id)
            )
            or 0
        )
        if epoch == 0:
            return RoomE2eState(0, False)
        outsider = await self._session.scalar(
            select(ChatE2eRoomKeyModel.user_id)
            .outerjoin(
                ChatRoomMemberModel,
                and_(
                    ChatRoomMemberModel.room_id == ChatE2eRoomKeyModel.room_id,
                    ChatRoomMemberModel.user_id == ChatE2eRoomKeyModel.user_id,
                ),
            )
            .where(
                ChatE2eRoomKeyModel.room_id == room_id,
                ChatE2eRoomKeyModel.epoch == epoch,
                ChatRoomMemberModel.user_id.is_(None),
            )
            .limit(1)
        )
        return RoomE2eState(epoch, outsider is not None)

    async def members_with_keys(self, room_id: int) -> list[tuple[int, str | None]]:
        r = await self._session.execute(
            select(ChatRoomMemberModel.user_id, ChatE2eUserKeyModel.public_key)
            .outerjoin(ChatE2eUserKeyModel, ChatE2eUserKeyModel.user_id == ChatRoomMemberModel.user_id)
            .where(ChatRoomMemberModel.room_id == room_id)
            .order_by(ChatRoomMemberModel.user_id)
        )
        return [(int(uid), key) for uid, key in r.all()]

    def add_epoch(self, room_id: int, epoch: int, actor_id: int, keys: dict[int, str]) -> None:
        now = _now()
        self._session.add(
            ChatE2eEpochModel(room_id=room_id, epoch=epoch, created_by_user_id=actor_id, created_at=now)
        )
        for user_id, wrapped in keys.items():
            self._add_room_key(room_id, epoch, user_id, actor_id, wrapped, now)

    def _add_room_key(
        self, room_id: int, epoch: int, user_id: int, sender_id: int, wrapped: str, now: datetime
    ) -> None:
        self._session.add(
            ChatE2eRoomKeyModel(
                room_id=room_id,
                epoch=epoch,
                user_id=user_id,
                sender_user_id=sender_id,
                wrapped=wrapped,
                created_at=now,
            )
        )

    async def keys_for_user(self, user_id: int) -> list[tuple[ChatE2eRoomKeyModel, str]]:
        """Sealed room keys of rooms the user is in now, with the public key of whoever sealed each."""
        r = await self._session.execute(
            select(ChatE2eRoomKeyModel, ChatE2eUserKeyModel.public_key)
            .join(
                ChatRoomMemberModel,
                and_(
                    ChatRoomMemberModel.room_id == ChatE2eRoomKeyModel.room_id,
                    ChatRoomMemberModel.user_id == ChatE2eRoomKeyModel.user_id,
                ),
            )
            .join(ChatE2eUserKeyModel, ChatE2eUserKeyModel.user_id == ChatE2eRoomKeyModel.sender_user_id)
            .where(ChatE2eRoomKeyModel.user_id == user_id)
            .order_by(ChatE2eRoomKeyModel.room_id, ChatE2eRoomKeyModel.epoch)
        )
        return [(row, key) for row, key in r.all()]

    async def missing_shares(self, user_id: int) -> list[tuple[int, int, int, str]]:
        """(room, epoch, colleague, public key): keys this user holds and a fellow member does not yet."""
        mine = aliased(ChatE2eRoomKeyModel)
        theirs = aliased(ChatE2eRoomKeyModel)
        me = aliased(ChatRoomMemberModel)
        member = aliased(ChatRoomMemberModel)
        r = await self._session.execute(
            select(mine.room_id, mine.epoch, member.user_id, ChatE2eUserKeyModel.public_key)
            .join(me, and_(me.room_id == mine.room_id, me.user_id == mine.user_id))
            .join(member, member.room_id == mine.room_id)
            .join(ChatE2eUserKeyModel, ChatE2eUserKeyModel.user_id == member.user_id)
            .outerjoin(
                theirs,
                and_(
                    theirs.room_id == mine.room_id,
                    theirs.epoch == mine.epoch,
                    theirs.user_id == member.user_id,
                ),
            )
            .where(mine.user_id == user_id, theirs.user_id.is_(None))
            .order_by(mine.room_id, mine.epoch, member.user_id)
            .limit(MISSING_BATCH)
        )
        return [(int(a), int(b), int(c), d) for a, b, c, d in r.all()]

    async def add_shares(self, sender_id: int, items: dict[tuple[int, int, int], str]) -> list[tuple[int, int]]:
        """Store only keys that are really missing. Returns (room, user) pairs that got a key."""
        now = _now()
        added: list[tuple[int, int]] = []
        for room_id, epoch, user_id, _key in await self.missing_shares(sender_id):
            wrapped = items.get((room_id, epoch, user_id))
            if wrapped is None:
                continue
            self._add_room_key(room_id, epoch, user_id, sender_id, wrapped, now)
            added.append((room_id, user_id))
        return added

    async def colleague_ids(self, user_id: int) -> list[int]:
        """Everyone who shares an encryptable room with the user, the user included."""
        me = aliased(ChatRoomMemberModel)
        other = aliased(ChatRoomMemberModel)
        rows = await self._session.scalars(
            select(other.user_id)
            .join(me, me.room_id == other.room_id)
            .join(ChatRoomModel, ChatRoomModel.id == me.room_id)
            .where(me.user_id == user_id, ChatRoomModel.room_type.in_(ENCRYPTABLE_ROOM_TYPES))
            .distinct()
        )
        return [int(x) for x in rows]
