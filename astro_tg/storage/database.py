"""SQLite database: connection, migrations, schema.

WAL mode, 0600 file permissions. Migrations are versioned via user_version.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

MIGRATIONS: list[str] = [
    # v1: users, sessions, messages, bot message tracker
    """
    CREATE TABLE users (
        telegram_id INTEGER PRIMARY KEY,
        is_admin    INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE sessions (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id     INTEGER NOT NULL,
        short_id    TEXT NOT NULL,
        title       TEXT,
        status      TEXT NOT NULL DEFAULT 'active',   -- active | archived | deleted
        provider    TEXT,
        model       TEXT,
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (chat_id, short_id)
    );
    CREATE TABLE messages (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        role        TEXT NOT NULL,                    -- system | user | assistant | summary
        content     TEXT NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE bot_messages (
        message_id  INTEGER NOT NULL,
        chat_id     INTEGER NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (message_id, chat_id)
    );
    CREATE INDEX idx_sessions_chat ON sessions (chat_id, status);
    CREATE INDEX idx_messages_session ON messages (session_id);
    CREATE INDEX idx_bot_messages_chat ON bot_messages (chat_id);
    """,
    # v2: provider connections and model-list cache (API keys live ONLY in SecretStore)
    """
    CREATE TABLE providers (
        telegram_id   INTEGER NOT NULL,
        preset_id     TEXT NOT NULL,
        display_name  TEXT NOT NULL,
        base_url      TEXT NOT NULL,
        extra_headers TEXT NOT NULL DEFAULT '{}',   -- JSON; no secrets, session header UUIDs only
        secret_key    TEXT NOT NULL,                -- SecretStore key name, never the key itself
        supports_tools INTEGER NOT NULL DEFAULT 1,
        created_at    TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (telegram_id, preset_id)
    );
    CREATE TABLE provider_models (
        telegram_id  INTEGER NOT NULL,
        preset_id    TEXT NOT NULL,
        model_id     TEXT NOT NULL,
        display_name TEXT NOT NULL,
        cached_at    INTEGER NOT NULL,              -- unix ts; 10-minute freshness window
        PRIMARY KEY (telegram_id, preset_id, model_id)
    );
    """,
    # v3: reasoning effort per session (low | medium | high)
    """
    ALTER TABLE sessions ADD COLUMN effort TEXT NOT NULL DEFAULT 'low';
    """,
    # v4: per-message usage (JSON) and context visibility flag for /compact
    """
    ALTER TABLE messages ADD COLUMN usage_json TEXT;
    ALTER TABLE messages ADD COLUMN context_active INTEGER NOT NULL DEFAULT 1;
    CREATE INDEX idx_messages_session_active ON messages (session_id, context_active);
    """,
    # v5: incoming user messages (wiped together with bot messages on /new /clear)
    """
    CREATE TABLE user_messages (
        message_id  INTEGER NOT NULL,
        chat_id     INTEGER NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (message_id, chat_id)
    );
    CREATE INDEX idx_user_messages_chat ON user_messages (chat_id);
    """,
]


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        if path != Path(":memory:"):
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        if path != Path(":memory:"):
            try:
                path.chmod(0o600)
            except OSError:
                log.warning("could not chmod 0600 on %s", path)
        self.migrate()

    def migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version < len(MIGRATIONS):
            log.info("migrating database from v%d to v%d", version, len(MIGRATIONS))
            if self.path != Path(":memory:") and self.path.exists():
                backup = self.path.with_suffix(f".db.v{version}.bak")
                # sqlite3 online backup: consistent even under WAL, unlike copy2
                dst = sqlite3.connect(str(backup))
                try:
                    with dst:
                        self.conn.backup(dst)
                finally:
                    dst.close()
                try:
                    backup.chmod(0o600)
                except OSError:
                    log.warning("could not chmod 0600 on %s", backup)
                log.info("database backup at %s", backup)
        for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
            with self.conn:
                self.conn.executescript(script)
                self.conn.execute(f"PRAGMA user_version={i}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
