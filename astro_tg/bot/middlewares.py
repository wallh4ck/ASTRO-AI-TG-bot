"""Dispatcher middlewares: allowlist, private-chat-only, rate limiting."""

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import Message, TelegramObject

from astro_tg.config import Config

log = logging.getLogger(__name__)


class AccessControlMiddleware(BaseMiddleware):
    """Allowlist + chat-type gate (PLAN §6.5, §12).

    Private chats: allowlist only. Groups: additionally require
    chats.groups_enabled (private_chats_only stays the master switch);
    non-allowlisted users are dropped silently everywhere. Whether the bot
    actually responds to a group message is decided by the @mention check
    in the chat handler.
    """

    def __init__(self, config: Config) -> None:
        self.config = config

    @staticmethod
    def _db_admin_ids(data: dict[str, Any]) -> set[int]:
        """Admins claimed via first-run pairing live in the DB users table."""
        store = data.get("store")
        if store is None:
            return set()
        try:
            rows = store.db.execute(
                "SELECT telegram_id FROM users WHERE is_admin=1"
            ).fetchall()
        except Exception:  # noqa: BLE001 - no users table yet: treat as none
            return set()
        return {int(r[0]) for r in rows}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message):
            user = event.from_user
            if user is None:
                return None
            # per-update config override wins (tests reconfigure the shared
            # dispatcher; in production it is the same object)
            config: Config = data.get("config", self.config)
            db_admins = self._db_admin_ids(data)
            # setup mode: no admin in config and none claimed yet — only the
            # /start <code> pairing handler may answer (PLAN §9)
            setup_mode = not config.security.admin_ids and not db_admins
            allowed = config.security.is_allowed(user.id) or user.id in db_admins
            if not allowed:
                if setup_mode and event.chat.type == "private":
                    return await self._setup_gate(handler, event, data)
                log.debug("dropping update from unauthorized user %s", user.id)
                return None  # silent: no information leak to strangers
            if event.chat.type != "private" and (
                config.security.private_chats_only
                or not config.chats.groups_enabled
            ):
                return None
        return await handler(event, data)

    @staticmethod
    async def _setup_gate(
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        """In setup mode every message except /start gets a fixed notice."""
        if (event.text or "").startswith("/start"):
            return await handler(event, data)
        bot = data.get("bot")
        if bot is not None:
            await bot.send_message(
                event.chat.id,
                "setup not finished — run the installer or send /start &lt;code&gt;",
            )
        return None


class RateLimitMiddleware(BaseMiddleware):
    """Simple per-user sliding-window rate limit.

    Aiogram resolves dp-level middlewares once per matching sub-router, so
    one update can pass through this middleware several times (e.g. plain
    text matches both the chat router and the login catch-all). Each
    message is therefore counted only once, keyed by (chat_id, message_id).
    """

    def __init__(self, config: Config) -> None:
        self.limit = config.limits.rate_limit_per_minute
        self._hits: dict[int, deque[float]] = defaultdict(lambda: deque(maxlen=self.limit))
        self._counted: dict[int, tuple[int, int]] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.from_user is not None:
            user_id = event.from_user.id
            key = (event.chat.id, event.message_id)
            if self._counted.get(user_id) == key:
                return await handler(event, data)  # already counted this message
            now = time.monotonic()
            hits = self._hits[user_id]
            if len(hits) == self.limit and (now - hits[0]) < 60:
                log.info("rate limit hit for user %s", user_id)
                return None
            hits.append(now)
            self._counted[user_id] = key
        return await handler(event, data)


class UserTrackingMiddleware(BaseMiddleware):
    """Record every incoming message id so wipe_chat() can delete user
    messages too (private chats allow bots to delete them within 48h)."""

    def __init__(self, store) -> None:
        self.store = store

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.from_user is not None:
            self.store.track_user_message(event.chat.id, event.message_id)
        return await handler(event, data)


# Commands whose replies must STAY (session card, wizards, greeting).
PERSISTENT_COMMANDS = {"start", "new", "clear", "compact", "login", "logout", "models"}


class EphemeralMiddleware(BaseMiddleware):
    """Ephemeral command feedback: 3s after a normal command ran, delete the
    user's command message and the bot's replies it produced (the session
    card and wizard flows are excluded via PERSISTENT_COMMANDS)."""

    def __init__(self, store) -> None:
        self.store = store

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        import asyncio

        from astro_tg.bot.cleanup import card_message_id, delete_later

        if not (isinstance(event, Message) and event.text and event.text.startswith("/")):
            return await handler(event, data)
        cmd = event.text.split()[0].lstrip("/").split("@")[0].lower()
        if cmd in PERSISTENT_COMMANDS:
            return await handler(event, data)

        chat_id, user_msg_id = event.chat.id, event.message_id
        before = set(self.store.tracked_messages(chat_id))
        result = await handler(event, data)
        bot = data.get("bot")
        if bot is not None:
            new_ids = [
                i
                for i in self.store.tracked_messages(chat_id)
                if i not in before and i != card_message_id(chat_id)
            ]
            self.store.forget_messages(chat_id, new_ids)
            asyncio.create_task(delete_later(bot, chat_id, [user_msg_id, *new_ids]))
        return result
