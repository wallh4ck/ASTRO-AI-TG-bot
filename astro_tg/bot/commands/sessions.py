"""Session commands: /new, /clear, /sessions, /resume, /rename, /delete, /compact.

In groups /new, /clear, /compact, /sessions and /resume touch or switch
the SHARED session, so they are admin-only there (PLAN §6.5).
"""

from __future__ import annotations

import logging
from html import escape as html_escape

from aiogram import Bot, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from astro_tg.agent.orchestrator import AgentLoop
from astro_tg.bot.cleanup import send_tracked, wipe_chat
from astro_tg.bot.mascot import session_start_message
from astro_tg.config import Config
from astro_tg.storage.sessions import SessionStore

log = logging.getLogger(__name__)

router = Router()

GROUP_ADMIN_ONLY = "in groups only admins can do that — the session is shared"


def _group_admin_ok(message: Message, config: Config) -> bool:
    """True in private chats; in groups only for admins."""
    if message.chat.type == "private":
        return True
    return config.security.is_admin(message.from_user.id)


async def _fresh_session_card(
    bot: Bot, store: SessionStore, chat_id: int, extra: str | None = None
) -> None:
    """Wipe the chat, then show mascot + new session info (+ optional extra note)."""
    await wipe_chat(bot, store, chat_id)
    session = store.get_active(chat_id) or store.create(chat_id)
    await send_tracked(
        bot, store, chat_id,
        session_start_message(session.short_id, session.model, session.effort),
    )
    if extra:
        await send_tracked(bot, store, chat_id, extra)


@router.message(Command("new"))
async def cmd_new(message: Message, bot: Bot, store: SessionStore, config: Config) -> None:
    """/new — archive context for /resume, wipe chat, show mascot card."""
    if not _group_admin_ok(message, config):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    old = store.archive(message.chat.id)
    store.create(message.chat.id, title=None)
    note = (
        f"previous session saved as <code>{old.short_id}</code> — /resume {old.short_id}"
        if old
        else None
    )
    await _fresh_session_card(bot, store, message.chat.id, extra=note)


@router.message(Command("clear"))
async def cmd_clear(message: Message, bot: Bot, store: SessionStore, config: Config) -> None:
    """/clear — discard context entirely, wipe chat, show mascot card."""
    if not _group_admin_ok(message, config):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    old = store.delete(message.chat.id)
    store.create(message.chat.id)
    note = None
    if old and old.status == "active":
        # /clear only drops the active session; archived ones stay resumable
        note = "context discarded — archived sessions are untouched (/sessions)"
    await _fresh_session_card(bot, store, message.chat.id, extra=note)


@router.message(Command("sessions"))
async def cmd_sessions(message: Message, bot: Bot, store: SessionStore, config: Config) -> None:
    """/sessions — archived sessions of the chat (admin-only in groups)."""
    if not _group_admin_ok(message, config):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    archived = store.list_archived(message.chat.id)
    if not archived:
        await message.reply("no saved sessions — they appear here after /new")
        return
    lines = ["saved sessions (resumable):"]
    for s in archived:
        title = f" — {html_escape(s.title)}" if s.title else ""
        lines.append(f"  {s.short_id}{title}  ({s.updated_at})")
    lines.append("\nuse: /resume <short_id>")
    await message.reply("\n".join(lines), parse_mode=None)


@router.message(Command("resume"))
async def cmd_resume(
    message: Message, command: CommandObject, bot: Bot, store: SessionStore,
    config: Config,
) -> None:
    """/resume — switch to an archived session (admin-only in groups)."""
    if not _group_admin_ok(message, config):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    key = (command.args or "").strip()
    if not key:
        await message.reply("usage: /resume <short_id or title> — see /sessions")
        return
    session = store.find_archived(message.chat.id, key)
    if session is None:
        await message.reply(f"no saved session matching “{key}” — see /sessions")
        return
    store.resume(message.chat.id, session.id)
    title = f" — {html_escape(session.title)}" if session.title else ""
    await message.reply(
        f"resumed session `{session.short_id}`{title} "
        f"({len(store.history(session.id))} messages restored)"
    )


@router.message(Command("rename"))
async def cmd_rename(message: Message, command: CommandObject, store: SessionStore) -> None:
    title = (command.args or "").strip()
    if not title:
        await message.reply("usage: /rename <title>")
        return
    active = store.get_active(message.chat.id)
    if active is None:
        active = store.create(message.chat.id)
    store.rename(active.id, title[:100])
    await message.reply(f"session renamed to “{html_escape(title[:100])}”")


EFFORT_LEVELS = ("low", "medium", "high")


@router.message(Command("effort"))
async def cmd_effort(message: Message, command: CommandObject, store: SessionStore) -> None:
    """/effort — reasoning depth: low | medium | high."""
    value = (command.args or "").strip().lower()
    if value not in EFFORT_LEVELS:
        await message.reply(
            "usage: /effort <low|medium|high>\n"
            + "  low    — fast, cheap, shallow reasoning\n"
            + "  medium — balanced\n"
            + "  high   — deep reasoning, slower"
        )
        return
    active = store.get_active(message.chat.id)
    if active is None:
        active = store.create(message.chat.id)
    store.set_effort(active.id, value)
    model = f" {active.model} /" if active.model else ""
    await message.reply(f"reasoning effort set:{model} {value}")


@router.message(Command("delete"))
async def cmd_delete(message: Message, command: CommandObject, store: SessionStore) -> None:
    key = (command.args or "").strip()
    if not key:
        await message.reply("usage: /delete <short_id or title> — see /sessions")
        return
    session = store.delete_archived(message.chat.id, key)
    if session is None:
        await message.reply(f"no saved session matching “{key}”")
        return
    await message.reply(f"session `{session.short_id}` deleted")


@router.message(Command("init"))
async def cmd_init(
    message: Message,
    bot: Bot,
    store: SessionStore,
    agent: AgentLoop,
    config: Config,
) -> None:
    """/init — have the model explore the workspace and write ASTRO.md."""
    user_id = message.from_user.id
    if message.chat.type != "private" and config.security.admin_ids:
        user_id = config.security.admin_ids[0]
    await agent.init(bot, message.chat.id, user_id)


@router.message(Command("compact"))
async def cmd_compact(
    message: Message,
    bot: Bot,
    store: SessionStore,
    agent: AgentLoop,
    config: Config,
) -> None:
    """/compact — summarize context, wipe chat, mascot card, "session compacted"."""
    if not _group_admin_ok(message, config):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    user_id = message.from_user.id
    if message.chat.type != "private" and config.security.admin_ids:
        user_id = config.security.admin_ids[0]  # group: owner's provider connection
    await agent.compact(bot, message.chat.id, user_id)
