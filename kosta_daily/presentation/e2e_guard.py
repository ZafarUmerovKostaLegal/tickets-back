"""Keeps plain text out of encrypted rooms and ciphertext out of plain ones."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from application.chat_cipher import cipher_epoch
from infrastructure.config import get_settings
from infrastructure.e2e_repository import E2eRepository


async def room_requires_cipher(session: AsyncSession, room_id: int, values: list[str | None]) -> bool:
    """True when the room is encrypted and every value is sealed with its current key.

    False when the room is plain and no value is ciphertext. Anything else is a 409,
    after which the client reloads the room state and tries again.
    """
    state = await E2eRepository(session).room_state(room_id)
    epochs = [cipher_epoch(value) for value in values]
    if state.epoch == 0:
        if any(epoch is not None for epoch in epochs):
            raise HTTPException(status_code=409, detail="Шифрование в этом чате не включено. Обновите страницу")
        return False
    if any(epoch is None for epoch in epochs):
        raise HTTPException(
            status_code=409,
            detail="Этот чат защищён сквозным шифрованием. Обновите приложение, чтобы писать в него",
        )
    if state.stale or any(epoch != state.epoch for epoch in epochs):
        raise HTTPException(status_code=409, detail="Ключ чата сменился. Отправьте сообщение ещё раз")
    return True


def check_plain_length(text: str, limit: int | None = None) -> None:
    if len(text) > (limit or get_settings().max_message_length):
        raise HTTPException(status_code=400, detail="Message too long")
