from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from typing import Optional

from presentation.routes.users import (
    ADMIN_ROLE,
    MAIN_ADMIN_ROLE,
    _get_current_user_optional,
)
from fastapi import Header
from backend_common.org_access import user_role_allowed

router = APIRouter(prefix="/ops", tags=["ops"])


async def require_ops_databases_admin(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """Main Admin / Administrator only — Partner cannot see DB topology."""
    user = await _get_current_user_optional(request, authorization)
    if not user_role_allowed(user, {MAIN_ADMIN_ROLE, ADMIN_ROLE}):
        raise HTTPException(
            status_code=403,
            detail="Only Main Administrator or Administrator can view database ops",
        )
    return user


@router.get("/queues", summary="Фоновые очереди задач всех сервисов (только администраторы, только чтение)")
async def queues_overview(_: dict = Depends(require_ops_databases_admin)):
    from backend_common.redis_conn import get_redis, mark_down

    redis = get_redis()
    if redis is None:
        return {"redis": False, "queues": []}
    queues: list[dict] = []
    try:
        names = sorted({key.decode().split(":")[1] async for key in redis.scan_iter(match="jobs:*:*", count=200)})
        for name in names:
            live = 0
            for instance in await redis.smembers(f"jobs:{name}:instances"):
                owner = instance.decode() if isinstance(instance, bytes) else str(instance)
                live += int(bool(await redis.exists(f"jobs:{name}:hb:{owner}")))
            queues.append({
                "queue": name,
                "ready": await redis.llen(f"jobs:{name}:ready"),
                "delayed": await redis.zcard(f"jobs:{name}:delayed"),
                "deadParked": await redis.llen(f"jobs:{name}:dead"),
                "workers": live,
            })
    except Exception as exc:  # noqa: BLE001
        mark_down(exc)
        return {"redis": False, "queues": queues}
    return {"redis": True, "timestamp": datetime.now(timezone.utc).isoformat(), "queues": queues}
