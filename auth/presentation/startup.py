

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import text

from domain.roles import Role


_USER_COLUMN_PATCHES: Sequence[str] = (
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS picture VARCHAR(1024)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(64) DEFAULT 'Сотрудник'",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_blocked BOOLEAN DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_archived BOOLEAN DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS time_tracking_role VARCHAR(32)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS position VARCHAR(256)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS desktop_background VARCHAR(512)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS initials VARCHAR(8)",
    "ALTER TABLE users ALTER COLUMN initials TYPE VARCHAR(8)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS active_session_jti VARCHAR(64)",
    "ALTER TABLE user_auth_sessions ADD COLUMN IF NOT EXISTS user_agent VARCHAR(512)",
    "ALTER TABLE user_auth_sessions ADD COLUMN IF NOT EXISTS ip VARCHAR(64)",
    "ALTER TABLE user_auth_sessions ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMP",
    "ALTER TABLE outlook_pairings ADD COLUMN IF NOT EXISTS requester_ip VARCHAR(64) NOT NULL DEFAULT ''",
    "ALTER TABLE outlook_pairings ADD COLUMN IF NOT EXISTS number_hash VARCHAR(64)",
    "ALTER TABLE outlook_pairings ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0",
)

_LEGACY_SESSION_MIGRATION = """
INSERT INTO user_auth_sessions (user_id, jti, created_at)
SELECT u.id, u.active_session_jti, NOW()
FROM users u
WHERE u.active_session_jti IS NOT NULL
  AND TRIM(u.active_session_jti) <> ''
  AND NOT EXISTS (
      SELECT 1 FROM user_auth_sessions s WHERE s.jti = u.active_session_jti
  )
"""

_ADMIN_PANEL_CLEANUP: Sequence[str] = (
    "DROP TABLE IF EXISTS local_admin_credentials CASCADE",
    "UPDATE users SET active_session_jti = NULL WHERE active_session_jti IS NOT NULL",
    "DELETE FROM users WHERE azure_oid = 'local-admin'",
)


def seed_default_roles(sync_conn) -> None:

    result = sync_conn.execute(text("SELECT id FROM roles LIMIT 1"))
    if result.fetchone() is None:
        for role in Role:
            sync_conn.execute(
                text("INSERT INTO roles (name, created_at) VALUES (:name, NOW())"),
                {"name": role.value},
            )

    result = sync_conn.execute(text("SELECT id, name FROM roles"))
    role_ids = {name: role_id for (role_id, name) in result.fetchall()}
    if Role.MAIN_ADMIN.value not in role_ids:
        sync_conn.execute(
            text("INSERT INTO roles (name, created_at) VALUES (:name, NOW())"),
            {"name": Role.MAIN_ADMIN.value},
        )
        result = sync_conn.execute(
            text("SELECT id FROM roles WHERE name = :name"),
            {"name": Role.MAIN_ADMIN.value},
        )
        row = result.fetchone()
        if row:
            role_ids[Role.MAIN_ADMIN.value] = row[0]

    main_admin_id = role_ids.get(Role.MAIN_ADMIN.value)
    for role_name in (
        Role.MAIN_ADMIN.value,
        Role.ADMIN.value,
        Role.PARTNER.value,
        Role.OFFICE_MANAGER.value,
        Role.IT_DEPARTMENT.value,
    ):
        role_id = role_ids.get(role_name)
        if role_id is None:
            continue
        sync_conn.execute(
            text(
                "INSERT INTO role_permissions (role_id, permission_key, allowed) "
                "VALUES (:role_id, 'time_tracking', TRUE) "
                "ON CONFLICT (role_id, permission_key) DO NOTHING"
            ),
            {"role_id": role_id},
        )

    if main_admin_id is not None:
        sync_conn.execute(
            text(
                "INSERT INTO role_permissions (role_id, permission_key, allowed) "
                "VALUES (:role_id, 'time_tracking_admin', TRUE) "
                "ON CONFLICT (role_id, permission_key) DO NOTHING"
            ),
            {"role_id": main_admin_id},
        )


async def ensure_auth_schema(conn) -> None:

    for statement in _USER_COLUMN_PATCHES:
        await conn.execute(text(statement))
    try:
        await conn.execute(text(_LEGACY_SESSION_MIGRATION))
    except Exception:
        pass
    for statement in _ADMIN_PANEL_CLEANUP:
        try:
            await conn.execute(text(statement))
        except Exception:
            pass
