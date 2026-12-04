"""Tell every service that cached ``/users/me`` answers are stale (see backend_common.http_pool).

Any committed change to users, roles, permissions, login sessions or Outlook tokens bumps ``auth:epoch`` in Redis.
Only the "last seen" stamp on a session is ignored: it changes on normal use and does not affect access.
"""

from __future__ import annotations

import logging

from sqlalchemy import event, inspect
from sqlalchemy.orm import ORMExecuteState, Session

from backend_common.http_pool import EPOCH_KEY
from backend_common.redis_conn import get_sync_redis, mark_down

_log = logging.getLogger(__name__)

TRACKED = frozenset({"users", "roles", "role_permissions", "user_auth_sessions", "outlook_refresh_tokens", "outlook_pairings"})
_FLAG = "auth_cache_dirty"
_installed = False


def _touch_only(obj) -> bool:
    if getattr(obj, "__tablename__", "") != "user_auth_sessions":
        return False
    state = inspect(obj)
    changed = {attr.key for attr in state.attrs if attr.history.has_changes()}
    return changed <= {"last_seen_at"}


def _after_flush(session: Session, _ctx) -> None:
    for obj in (*session.new, *session.deleted):
        if getattr(obj, "__tablename__", "") in TRACKED:
            session.info[_FLAG] = True
            return
    for obj in session.dirty:
        if getattr(obj, "__tablename__", "") in TRACKED and session.is_modified(obj) and not _touch_only(obj):
            session.info[_FLAG] = True
            return


def _on_execute(state: ORMExecuteState) -> None:
    if not (state.is_insert or state.is_update or state.is_delete):
        return
    table = getattr(getattr(state.statement, "table", None), "name", "")
    if table not in TRACKED:
        return
    if state.is_update and table == "user_auth_sessions":
        values = getattr(state.statement, "_values", None) or {}
        names = {getattr(key, "key", getattr(key, "name", str(key))) for key in values}
        if names and names <= {"last_seen_at"}:
            return
    state.session.info[_FLAG] = True


def bump_epoch() -> None:
    client = get_sync_redis()
    if client is None:
        return
    try:
        client.incr(EPOCH_KEY)
    except Exception as exc:  # noqa: BLE001 — cached answers still expire on their own TTL
        mark_down(exc)


def _after_commit(session: Session) -> None:
    if session.info.pop(_FLAG, False):
        bump_epoch()


def _after_rollback(session: Session, _previous_transaction=None) -> None:
    session.info.pop(_FLAG, None)


def install() -> None:
    global _installed
    if _installed:
        return
    event.listen(Session, "after_flush", _after_flush)
    event.listen(Session, "do_orm_execute", _on_execute)
    event.listen(Session, "after_commit", _after_commit)
    event.listen(Session, "after_soft_rollback", _after_rollback)
    _installed = True
