"""Phase 2 unit tests: database migrations, session store, message splitting."""

import pytest

from astro_tg.bot.cleanup import _split
from astro_tg.storage.database import MIGRATIONS, Database
from astro_tg.storage.sessions import SessionStore


@pytest.fixture()
def store() -> SessionStore:
    db = Database.__new__(Database)  # skip __init__ path handling
    import sqlite3

    db.conn = sqlite3.connect(":memory:")
    db.conn.row_factory = sqlite3.Row
    for script in MIGRATIONS:
        db.conn.executescript(script)
    return SessionStore(db.conn)


CHAT = 1


class TestSessions:
    def test_create_and_get_active(self, store: SessionStore) -> None:
        s = store.create(CHAT, title="first")
        active = store.get_active(CHAT)
        assert active is not None and active.id == s.id and active.title == "first"

    def test_new_archives_old(self, store: SessionStore) -> None:
        old = store.create(CHAT)
        store.add_message(old.id, "user", "hi")
        new = store.create(CHAT)
        assert store.get_active(CHAT).id == new.id
        assert old.status == "archived" or store.find_archived(CHAT, old.short_id) is not None
        assert len(store.list_archived(CHAT)) == 1

    def test_resume(self, store: SessionStore) -> None:
        a = store.create(CHAT)
        store.add_message(a.id, "user", "one")
        store.archive(CHAT)
        b = store.create(CHAT)
        resumed = store.resume(CHAT, a.id)
        assert resumed.id == a.id
        assert store.get_active(CHAT).id == a.id
        assert store.find_archived(CHAT, b.short_id) is not None
        assert len(store.history(a.id)) == 1

    def test_find_by_title(self, store: SessionStore) -> None:
        store.create(CHAT, title="My Project")
        store.archive(CHAT)
        assert store.find_archived(CHAT, "my project") is not None
        assert store.find_archived(CHAT, "nope") is None

    def test_delete_active_clears_messages(self, store: SessionStore) -> None:
        s = store.create(CHAT)
        store.add_message(s.id, "user", "x")
        assert store.delete(CHAT) is not None
        assert store.get_active(CHAT) is None
        assert store.history(s.id) == []

    def test_delete_archived(self, store: SessionStore) -> None:
        store.create(CHAT, title="tmp")
        store.archive(CHAT)
        assert store.delete_archived(CHAT, "tmp") is not None
        assert store.list_archived(CHAT) == []


class TestMessageTracker:
    def test_track_and_forget(self, store: SessionStore) -> None:
        store.track_bot_message(CHAT, 10)
        store.track_bot_message(CHAT, 20)
        store.track_bot_message(CHAT, 10)  # duplicate ignored
        assert store.tracked_messages(CHAT) == [10, 20]
        store.forget_chat(CHAT)
        assert store.tracked_messages(CHAT) == []


class TestSplit:
    def test_short_untouched(self) -> None:
        assert _split("hello") == ["hello"]

    def test_long_split_at_newline(self) -> None:
        line = "x" * 100 + "\n"
        text = line * 100  # > 4096
        chunks = _split(text)
        assert all(len(c) <= 4096 for c in chunks)
        assert "".join(chunks) == text
        assert len(chunks) > 1

    def test_no_newline_hard_split(self) -> None:
        chunks = _split("y" * 10000)
        assert "".join(chunks) == "y" * 10000
        assert all(len(c) <= 4096 for c in chunks)


class TestMigrations:
    def test_fresh_db_at_latest_version(self, tmp_path) -> None:
        db = Database(tmp_path / "test.db")
        version = db.conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == len(MIGRATIONS)
        db.close()
        assert oct((tmp_path / "test.db").stat().st_mode & 0o777) == "0o600"


class TestEffort:
    def test_default_and_set(self, store: SessionStore) -> None:
        s = store.create(CHAT)
        assert store.get_active(CHAT).effort == "low"
        store.set_effort(s.id, "high")
        assert store.get_active(CHAT).effort == "high"
