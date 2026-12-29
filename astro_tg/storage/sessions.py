"""Session store: active sessions, archiving, resuming, message history."""

from __future__ import annotations

import json
import secrets as pysecrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class Session:
    id: int
    chat_id: int
    short_id: str
    title: str | None
    status: str
    provider: str | None
    model: str | None
    effort: str = "low"
    created_at: str = ""
    updated_at: str = ""


class SessionStore:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    # -- sessions ------------------------------------------------------------

    def get_active(self, chat_id: int) -> Session | None:
        row = self.db.execute(
            "SELECT * FROM sessions WHERE chat_id=? AND status='active' ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        return Session(**dict(row)) if row else None

    def create(self, chat_id: int, title: str | None = None) -> Session:
        """Create a new active session; any existing active session is archived."""
        short_id = pysecrets.token_hex(4)
        with self.db:
            self.db.execute(
                "UPDATE sessions SET status='archived', updated_at=?"
                " WHERE chat_id=? AND status='active'",
                (_now(), chat_id),
            )
            cur = self.db.execute(
                "INSERT INTO sessions (chat_id, short_id, title) VALUES (?,?,?)",
                (chat_id, short_id, title),
            )
        return self.get_by_rowid(cur.lastrowid)

    def get_by_rowid(self, rowid: int) -> Session:
        row = self.db.execute("SELECT * FROM sessions WHERE id=?", (rowid,)).fetchone()
        return Session(**dict(row))

    def archive(self, chat_id: int) -> Session | None:
        """Mark the active session archived; returns it (or None)."""
        active = self.get_active(chat_id)
        if active:
            with self.db:
                self.db.execute(
                    "UPDATE sessions SET status='archived', updated_at=? WHERE id=?",
                    (_now(), active.id),
                )
        return active

    def delete(self, chat_id: int) -> Session | None:
        """Hard-delete the active session and its messages (for /clear)."""
        active = self.get_active(chat_id)
        if active:
            with self.db:
                self.db.execute("DELETE FROM messages WHERE session_id=?", (active.id,))
                self.db.execute("DELETE FROM sessions WHERE id=?", (active.id,))
        return active

    def list_archived(self, chat_id: int, limit: int = 20) -> list[Session]:
        rows = self.db.execute(
            "SELECT * FROM sessions WHERE chat_id=? AND status='archived'"
            " ORDER BY updated_at DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
        return [Session(**dict(r)) for r in rows]

    def find_archived(self, chat_id: int, key: str) -> Session | None:
        """Find an archived session by short_id or title."""
        for row in self.db.execute(
            "SELECT * FROM sessions WHERE chat_id=? AND status='archived' ORDER BY updated_at DESC",
            (chat_id,),
        ).fetchall():
            s = Session(**dict(row))
            if s.short_id == key or (s.title and s.title.lower() == key.lower()):
                return s
        return None

    def resume(self, chat_id: int, session_id: int) -> Session:
        """Make *session_id* the single active session of the chat."""
        with self.db:
            self.db.execute(
                "UPDATE sessions SET status='archived', updated_at=? WHERE chat_id=? AND status='active'",
                (_now(), chat_id),
            )
            self.db.execute(
                "UPDATE sessions SET status='active', updated_at=? WHERE id=?",
                (_now(), session_id),
            )
        return self.get_by_rowid(session_id)

    def rename(self, session_id: int, title: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE sessions SET title=?, updated_at=? WHERE id=?",
                (title, _now(), session_id),
            )

    def set_model(self, session_id: int, provider: str | None, model: str | None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE sessions SET provider=?, model=?, updated_at=? WHERE id=?",
                (provider, model, _now(), session_id),
            )

    def set_effort(self, session_id: int, effort: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE sessions SET effort=?, updated_at=? WHERE id=?",
                (effort, _now(), session_id),
            )

    def delete_archived(self, chat_id: int, key: str) -> Session | None:
        s = self.find_archived(chat_id, key)
        if s:
            with self.db:
                self.db.execute("DELETE FROM messages WHERE session_id=?", (s.id,))
                self.db.execute("DELETE FROM sessions WHERE id=?", (s.id,))
        return s

    # -- messages ------------------------------------------------------------

    def add_message(
        self,
        session_id: int,
        role: str,
        content: str,
        usage: dict[str, Any] | None = None,
        context_active: bool = True,
    ) -> int:
        """Append a message; assistant messages carry their token usage as JSON."""
        with self.db:
            cur = self.db.execute(
                "INSERT INTO messages (session_id, role, content, usage_json, context_active)"
                " VALUES (?,?,?,?,?)",
                (
                    session_id,
                    role,
                    content,
                    json.dumps(usage) if usage else None,
                    1 if context_active else 0,
                ),
            )
        return cur.lastrowid

    def history(self, session_id: int, active_only: bool = False) -> list[tuple[str, str]]:
        """Message history; active_only filters to context_active=1 (post-/compact)."""
        query = "SELECT role, content FROM messages WHERE session_id=?"
        if active_only:
            query += " AND context_active=1"
        rows = self.db.execute(query + " ORDER BY id", (session_id,)).fetchall()
        return [(r["role"], r["content"]) for r in rows]

    def last_user_message(self, session_id: int) -> tuple[int, str] | None:
        """Newest context-active user message (for /retry), or None."""
        row = self.db.execute(
            "SELECT id, content FROM messages WHERE session_id=? AND role='user'"
            " AND context_active=1 ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return (row["id"], row["content"]) if row else None

    def deactivate_messages(self, session_id: int) -> int:
        """Mark all messages of the session inactive for context (/compact).

        The raw history stays in SQLite; only the LLM context excludes it.
        """
        with self.db:
            cur = self.db.execute(
                "UPDATE messages SET context_active=0 WHERE session_id=? AND context_active=1",
                (session_id,),
            )
        return cur.rowcount

    def session_usage(self, session_id: int) -> tuple[int, int, int]:
        """(input_tokens, output_tokens, replies) summed from stored usage_json."""
        return self._sum_usage("SELECT usage_json FROM messages WHERE session_id=?", (session_id,))

    def chat_usage(self, chat_id: int) -> tuple[int, int, int]:
        """(input_tokens, output_tokens, replies) across all sessions of a chat."""
        return self._sum_usage(
            "SELECT m.usage_json FROM messages m JOIN sessions s ON m.session_id=s.id"
            " WHERE s.chat_id=?",
            (chat_id,),
        )

    def _sum_usage(self, query: str, params: tuple[int, ...]) -> tuple[int, int, int]:
        inp = out = replies = 0
        for row in self.db.execute(query, params).fetchall():
            data = json.loads(row["usage_json"]) if row["usage_json"] else None
            if not data:
                continue
            replies += 1
            inp += int(data.get("input_tokens") or 0)
            out += int(data.get("output_tokens") or 0)
        return inp, out, replies

    # -- tool usage (Phase 6: /usage shows tool-call counts) ------------------

    def session_tool_calls(self, session_id: int) -> int:
        """Executed tool calls in a session (stored role 'tool' results)."""
        return self._count_tool_calls(
            "SELECT COUNT(*) FROM messages"
            " WHERE session_id=? AND role='tool' AND content LIKE ?",
            (session_id, '%"kind": "result"%'),
        )

    def chat_tool_calls(self, chat_id: int) -> int:
        """Executed tool calls across all sessions of a chat."""
        return self._count_tool_calls(
            "SELECT COUNT(*) FROM messages m JOIN sessions s ON m.session_id=s.id"
            " WHERE s.chat_id=? AND m.role='tool' AND m.content LIKE ?",
            (chat_id, '%"kind": "result"%'),
        )

    def _count_tool_calls(self, query: str, params: tuple[Any, ...]) -> int:
        row = self.db.execute(query, params).fetchone()
        return int(row[0]) if row else 0

    # -- bot message tracker (for chat cleanup) -------------------------------

    def track_bot_message(self, chat_id: int, message_id: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO bot_messages (message_id, chat_id) VALUES (?,?)",
                (message_id, chat_id),
            )

    def tracked_messages(self, chat_id: int) -> list[int]:
        rows = self.db.execute(
            "SELECT message_id FROM bot_messages WHERE chat_id=? ORDER BY message_id",
            (chat_id,),
        ).fetchall()
        return [r["message_id"] for r in rows]

    def forget_chat(self, chat_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM bot_messages WHERE chat_id=?", (chat_id,))
            self.db.execute("DELETE FROM user_messages WHERE chat_id=?", (chat_id,))

    def track_user_message(self, chat_id: int, message_id: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO user_messages (message_id, chat_id) VALUES (?,?)",
                (message_id, chat_id),
            )

    def tracked_user_messages(self, chat_id: int) -> list[int]:
        rows = self.db.execute(
            "SELECT message_id FROM user_messages WHERE chat_id=? ORDER BY message_id",
            (chat_id,),
        ).fetchall()
        return [r["message_id"] for r in rows]

    def forget_message(self, chat_id: int, message_id: int) -> None:
        """Stop tracking a single bot message (e.g. a deleted placeholder)."""
        with self.db:
            self.db.execute(
                "DELETE FROM bot_messages WHERE chat_id=? AND message_id=?",
                (chat_id, message_id),
            )

    def forget_messages(self, chat_id: int, message_ids: list[int]) -> None:
        """Untrack specific bot messages (e.g. after ephemeral deletion)."""
        with self.db:
            self.db.executemany(
                "DELETE FROM bot_messages WHERE chat_id=? AND message_id=?",
                [(chat_id, mid) for mid in message_ids],
            )
