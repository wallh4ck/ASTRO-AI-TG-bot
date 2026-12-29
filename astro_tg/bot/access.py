"""Shared admin/owner resolution: config admin_ids OR DB-claimed (pairing) admin.

Pairing (PLAN §9) can claim the first admin directly in the users table when
security.admin_ids is empty; those DB admins must count as admins everywhere
(groups, /model, chat) — not only in the login flow.
"""

from __future__ import annotations

from astro_tg.config import Config
from astro_tg.storage.sessions import SessionStore


def is_admin(config: Config, store: SessionStore, user_id: int) -> bool:
    """True for configured admins and for admins claimed in the users table."""
    if config.security.is_admin(user_id):
        return True
    try:
        row = store.db.execute(
            "SELECT is_admin FROM users WHERE telegram_id=?", (user_id,)
        ).fetchone()
    except Exception:  # noqa: BLE001 - missing table etc. must not break checks
        return False
    return bool(row and row["is_admin"])


def owner_id(config: Config, store: SessionStore) -> int | None:
    """First configured admin, else the first DB-claimed admin."""
    if config.security.admin_ids:
        return config.security.admin_ids[0]
    try:
        row = store.db.execute(
            "SELECT telegram_id FROM users WHERE is_admin=1"
            " ORDER BY created_at, telegram_id LIMIT 1"
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    return int(row["telegram_id"]) if row else None
