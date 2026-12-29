"""Shared fixtures for the dispatcher-driving unit tests.

Module-level aiogram Routers can attach to only ONE Dispatcher per process,
so a single session-scoped dispatcher is shared by all phase modules;
per-test state (stores, wizards, agent) is injected via feed_update kwargs.
"""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

import pytest

from astro_tg.providers.service import ProviderService
from astro_tg.storage.database import MIGRATIONS
from astro_tg.storage.providers import ProviderStore
from astro_tg.storage.secrets import SecretStore
from astro_tg.storage.sessions import SessionStore


@pytest.fixture(scope="session")
def dp():
    from astro_tg.bot.dispatcher import build_dispatcher
    from astro_tg.bot.wizard import WizardManager
    from astro_tg.config import Config, LimitsConfig, SecurityConfig

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for script in MIGRATIONS:
        conn.executescript(script)
    store = SessionStore(conn)
    providers = ProviderService(
        SecretStore(Path(tempfile.mkdtemp()) / "secrets.json"), ProviderStore(conn)
    )
    return build_dispatcher(
        Config(
            # groups enabled (Phase 5): admin 1, extra allowed user 2
            security=SecurityConfig(
                admin_ids=[1], allowed_user_ids=[2], private_chats_only=False
            ),
            limits=LimitsConfig(rate_limit_per_minute=100_000),
        ),
        store,
        SecretStore(Path(tempfile.mkdtemp()) / "s.json"),
        providers,
        WizardManager(),
    )
