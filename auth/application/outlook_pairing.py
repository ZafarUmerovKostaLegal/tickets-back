from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from infrastructure.models import OutlookPairingModel

PAIRING_TTL_SECONDS = 600
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
# After the Hub confirms, Outlook must type back this many digits within NUMBER_TTL_SECONDS.
NUMBER_LENGTH = 6
NUMBER_TTL_SECONDS = 180
MAX_NUMBER_ATTEMPTS = 3


@dataclass(frozen=True)
class PairingStart:
    pair_id: str
    code: str
    secret: str
    expires_in: int


@dataclass(frozen=True)
class PairingInfo:
    code: str
    device: str
    expires_in: int
    confirmed: bool
    requester_ip: str = ""
    age_seconds: int = 0


@dataclass(frozen=True)
class PairingConfirmed:
    number: str
    expires_in: int


class PairingNotFound(LookupError):
    pass


class WrongPairingNumber(ValueError):
    def __init__(self, attempts_left: int):
        super().__init__("Неверное число")
        self.attempts_left = attempts_left


def normalize_number(raw: str) -> str:
    return "".join(ch for ch in (raw or "") if ch.isdigit())[:NUMBER_LENGTH]


def _number_hash(row_secret_hash: str, number: str) -> str:
    return hmac.new(row_secret_hash.encode("utf-8"), number.encode("utf-8"), hashlib.sha256).hexdigest()


def normalize_code(raw: str) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())[:CODE_LENGTH]


def display_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}" if len(code) == CODE_LENGTH else code


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class OutlookPairingService:
    def __init__(self, session: AsyncSession, now=datetime.utcnow):
        self._session = session
        self._now = now

    async def _purge(self) -> None:
        await self._session.execute(delete(OutlookPairingModel).where(OutlookPairingModel.expires_at < self._now()))

    async def _by_code(self, code: str) -> OutlookPairingModel:
        key = normalize_code(code)
        row = None
        if len(key) == CODE_LENGTH:
            row = (await self._session.execute(
                select(OutlookPairingModel).where(OutlookPairingModel.code == key)
            )).scalars().one_or_none()
        if row is None or row.expires_at < self._now():
            raise PairingNotFound("Код не найден или устарел")
        return row

    async def start(self, device: str = "", requester_ip: str = "") -> PairingStart:
        await self._purge()
        secret = secrets.token_urlsafe(32)
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        row = OutlookPairingModel(
            id=uuid.uuid4().hex,
            code=code,
            secret_hash=_hash(secret),
            device=(device or "")[:300],
            requester_ip=(requester_ip or "")[:64],
            created_at=self._now(),
            expires_at=self._now() + timedelta(seconds=PAIRING_TTL_SECONDS),
        )
        self._session.add(row)
        await self._session.flush()
        return PairingStart(pair_id=row.id, code=display_code(code), secret=secret, expires_in=PAIRING_TTL_SECONDS)

    async def _by_pair(self, pair_id: str, secret: str) -> OutlookPairingModel:
        row = await self._session.get(OutlookPairingModel, (pair_id or "")[:32])
        if row is None or row.expires_at < self._now() or not hmac.compare_digest(row.secret_hash, _hash(secret or "")):
            raise PairingNotFound("Код не найден или устарел")
        return row

    async def info(self, code: str) -> PairingInfo:
        row = await self._by_code(code)
        left = max(0, int((row.expires_at - self._now()).total_seconds()))
        age = max(0, int((self._now() - row.created_at).total_seconds()))
        return PairingInfo(
            code=display_code(row.code),
            device=row.device,
            expires_in=left,
            confirmed=row.user_id is not None,
            requester_ip=row.requester_ip or "",
            age_seconds=age,
        )

    async def confirm(self, code: str, user_id: int) -> PairingConfirmed:
        """Approve in the Hub. Returns the number the user must now type into Outlook — no token yet."""
        row = await self._by_code(code)
        if row.user_id is not None and row.user_id != user_id:
            raise PairingNotFound("Код уже подтверждён другим пользователем")
        number = "".join(secrets.choice("0123456789") for _ in range(NUMBER_LENGTH))
        row.user_id = user_id
        row.confirmed_at = self._now()
        row.number_hash = _number_hash(row.secret_hash, number)
        row.expires_at = min(row.expires_at, self._now() + timedelta(seconds=NUMBER_TTL_SECONDS))
        await self._session.flush()
        left = max(0, int((row.expires_at - self._now()).total_seconds()))
        return PairingConfirmed(number=number, expires_in=left)

    async def deny(self, code: str, user_id: int) -> None:
        """"Это не я": burn the code so the requesting device can never finish."""
        row = await self._by_code(code)
        if row.user_id is not None and row.user_id != user_id:
            raise PairingNotFound("Код не найден или устарел")
        await self._session.delete(row)
        await self._session.flush()

    async def poll(self, pair_id: str, secret: str) -> str:
        """``pending`` until the Hub approves, then ``number_required``. Never releases a token."""
        row = await self._by_pair(pair_id, secret)
        return "pending" if row.user_id is None or not row.number_hash else "number_required"

    async def complete(self, pair_id: str, secret: str, number: str) -> int:
        """Outlook proves it saw the Hub's number. Returns the approving user once; the code is then spent."""
        row = await self._by_pair(pair_id, secret)
        if row.user_id is None or not row.number_hash:
            raise PairingNotFound("Код ещё не подтверждён в Kosta Hub")
        typed = normalize_number(number)
        if len(typed) == NUMBER_LENGTH and hmac.compare_digest(row.number_hash, _number_hash(row.secret_hash, typed)):
            user_id = row.user_id
            await self._session.delete(row)
            await self._session.flush()
            return user_id
        row.attempts = int(row.attempts or 0) + 1
        left = MAX_NUMBER_ATTEMPTS - row.attempts
        if left <= 0:
            await self._session.delete(row)
            await self._session.flush()
            raise PairingNotFound("Слишком много неверных попыток. Получите новый код.")
        await self._session.flush()
        raise WrongPairingNumber(left)
