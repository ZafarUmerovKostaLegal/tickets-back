from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from application.secret_santa import MIN_PARTICIPANTS, add_late_players, draw_pairs, is_santa_admin, is_santa_organizer
from infrastructure.database import get_session
from infrastructure.models import SecretSantaGameModel, SecretSantaParticipantModel
from presentation.dependencies import CurrentEmployee, get_current_employee

router = APIRouter(prefix="/secret-santa", tags=["secret-santa"])


Session = Annotated[AsyncSession, Depends(get_session)]
Employee = Annotated[CurrentEmployee, Depends(get_current_employee)]


class ParticipantIn(BaseModel):
    userId: int = Field(gt=0)
    name: str = Field(default="", max_length=200)


class GameIn(BaseModel):
    title: str = Field(default="Тайный Санта", max_length=200)
    budget: str = Field(default="", max_length=120)
    exchangeOn: str = Field(default="", max_length=10)
    participants: list[ParticipantIn] = Field(default_factory=list, max_length=500)

    @field_validator("exchangeOn")
    @classmethod
    def _date(cls, value: str) -> str:
        value = value.strip()
        if value:
            date.fromisoformat(value)
        return value


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _current_game(session: AsyncSession) -> SecretSantaGameModel | None:
    return await session.scalar(select(SecretSantaGameModel).order_by(SecretSantaGameModel.id.desc()).limit(1))


async def _participants(session: AsyncSession, game_id: int) -> list[SecretSantaParticipantModel]:
    rows = await session.scalars(select(SecretSantaParticipantModel).where(SecretSantaParticipantModel.game_id == game_id))
    return list(rows)


def _game_out(game: SecretSantaGameModel | None) -> dict | None:
    if game is None:
        return None
    return {"title": game.title, "budget": game.budget, "exchangeOn": game.exchange_on or None, "status": game.status}


def _can_manage(employee: CurrentEmployee) -> bool:
    return is_santa_admin(employee.role) or is_santa_organizer(employee.email)


def _require_admin(employee: CurrentEmployee) -> None:
    if not _can_manage(employee):
        raise HTTPException(status_code=403, detail="Управлять игрой может только администратор")


@router.get("")
async def my_santa(session: Session, employee: Employee) -> dict:
    game = await _current_game(session)
    out: dict = {"game": _game_out(game), "isAdmin": _can_manage(employee), "participant": False, "revealed": False, "receiver": None, "participantCount": 0}
    if game is None:
        return out
    people = await _participants(session, game.id)
    me = next((row for row in people if row.user_id == employee.id), None)
    if me is None:
        return out
    out["participant"] = True
    out["participantCount"] = len(people)
    if game.status == "drawn" and me.revealed_at is not None and me.receiver_user_id is not None:
        receiver = next((row for row in people if row.user_id == me.receiver_user_id), None)
        out["revealed"] = True
        out["receiver"] = receiver.display_name if receiver else ""
    return out


@router.post("/reveal")
async def reveal(session: Session, employee: Employee) -> dict:
    game = await _current_game(session)
    if game is None or game.status != "drawn":
        raise HTTPException(status_code=409, detail="Жеребьёвка ещё не проведена")
    people = await _participants(session, game.id)
    me = next((row for row in people if row.user_id == employee.id), None)
    if me is None or me.receiver_user_id is None:
        raise HTTPException(status_code=403, detail="Вы не участвуете в этой игре")
    receiver = next((row for row in people if row.user_id == me.receiver_user_id), None)
    if me.revealed_at is None:
        me.revealed_at = _now()
        await session.commit()
    return {"receiver": receiver.display_name if receiver else ""}


@router.get("/admin")
async def admin_view(session: Session, employee: Employee) -> dict:
    _require_admin(employee)
    game = await _current_game(session)
    if game is None:
        return {"game": None, "participants": [], "revealedCount": 0}
    people = await _participants(session, game.id)
    # Who got whom and who has already looked stay hidden even from the admin — only the total is shown.
    return {
        "game": _game_out(game),
        "participants": sorted(({"userId": row.user_id, "name": row.display_name} for row in people), key=lambda r: r["name"].lower()),
        "revealedCount": sum(1 for row in people if row.revealed_at is not None),
    }


@router.put("/admin")
async def save_game(body: GameIn, session: Session, employee: Employee) -> dict:
    _require_admin(employee)
    game = await _current_game(session)
    if game is None:
        game = SecretSantaGameModel(created_at=_now(), status="draft")
        session.add(game)
        await session.flush()
    game.title = body.title.strip() or "Тайный Санта"
    game.budget = body.budget.strip()
    game.exchange_on = body.exchangeOn
    if game.status == "draft":
        await session.execute(delete(SecretSantaParticipantModel).where(SecretSantaParticipantModel.game_id == game.id))
        seen: set[int] = set()
        for person in body.participants:
            if person.userId in seen:
                continue
            seen.add(person.userId)
            session.add(SecretSantaParticipantModel(game_id=game.id, user_id=person.userId, display_name=person.name.strip() or f"#{person.userId}"))
    else:
        people = await _participants(session, game.id)
        existing = {row.user_id for row in people}
        wanted = {p.userId for p in body.participants}
        if not existing <= wanted:
            raise HTTPException(status_code=409, detail="После жеребьёвки участников можно только добавлять — чтобы убрать, сбросьте игру")
        late = [p for p in dict((p.userId, p) for p in body.participants).values() if p.userId not in existing]
        if late:
            try:
                pairs = add_late_players(
                    {row.user_id: row.receiver_user_id for row in people if row.receiver_user_id is not None},
                    {row.user_id for row in people if row.revealed_at is not None},
                    [p.userId for p in late],
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            for row in people:
                row.receiver_user_id = pairs.get(row.user_id, row.receiver_user_id)
            for person in late:
                session.add(SecretSantaParticipantModel(
                    game_id=game.id, user_id=person.userId, display_name=person.name.strip() or f"#{person.userId}", receiver_user_id=pairs[person.userId]))
    await session.commit()
    return await admin_view(session, employee)


@router.post("/admin/draw")
async def run_draw(session: Session, employee: Employee) -> dict:
    _require_admin(employee)
    game = await _current_game(session)
    if game is None:
        raise HTTPException(status_code=409, detail="Сначала сохраните участников")
    if game.status == "drawn":
        raise HTTPException(status_code=409, detail="Жеребьёвка уже проведена")
    people = await _participants(session, game.id)
    if len(people) < MIN_PARTICIPANTS:
        raise HTTPException(status_code=400, detail=f"Нужно минимум {MIN_PARTICIPANTS} участника")
    pairs = draw_pairs([row.user_id for row in people])
    for row in people:
        row.receiver_user_id = pairs[row.user_id]
        row.revealed_at = None
    game.status = "drawn"
    game.drawn_at = _now()
    await session.commit()
    return await admin_view(session, employee)


@router.post("/admin/reset")
async def reset_draw(session: Session, employee: Employee) -> dict:
    _require_admin(employee)
    game = await _current_game(session)
    if game is None:
        return await admin_view(session, employee)
    for row in await _participants(session, game.id):
        row.receiver_user_id = None
        row.revealed_at = None
    game.status = "draft"
    game.drawn_at = None
    await session.commit()
    return await admin_view(session, employee)
