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
from astro_tg.bot.access import is_admin, owner_id
from astro_tg.bot.cleanup import send_tracked, wipe_chat
from astro_tg.bot.mascot import session_start_message
from astro_tg.config import Config
from astro_tg.storage.sessions import SessionStore

log = logging.getLogger(__name__)

router = Router()

GROUP_ADMIN_ONLY = "in groups only admins can do that — the session is shared"


def _group_admin_ok(message: Message, config: Config, store: SessionStore) -> bool:
    """True in private chats; in groups only for admins (config OR DB-claimed)."""
    if message.chat.type == "private":
        return True
    return is_admin(config, store, message.from_user.id)


async def _stop_generation(agent: AgentLoop, chat_id: int) -> None:
    """Cancel and await any running generation before mutating the session."""
    await agent.cancel_and_wait(chat_id)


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
async def cmd_new(
    message: Message, bot: Bot, store: SessionStore, config: Config, agent: AgentLoop
) -> None:
    """/new — archive context for /resume, wipe chat, show mascot card."""
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    await _stop_generation(agent, message.chat.id)
    old = store.archive(message.chat.id)
    store.create(message.chat.id, title=None)
    note = (
        f"previous session saved as <code>{old.short_id}</code> — /resume {old.short_id}"
        if old
        else None
    )
    await _fresh_session_card(bot, store, message.chat.id, extra=note)


@router.message(Command("clear"))
async def cmd_clear(
    message: Message, bot: Bot, store: SessionStore, config: Config, agent: AgentLoop
) -> None:
    """/clear — discard context entirely, wipe chat, show mascot card."""
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    await _stop_generation(agent, message.chat.id)
    old = store.delete(message.chat.id)
    store.create(message.chat.id)
    note = None
    if old and old.status == "active":
        # /clear only drops the active session; archived ones stay resumable
        note = "context discarded — archived sessions are untouched (/sessions)"
    await _fresh_session_card(bot, store, message.chat.id, extra=note)


@router.message(Command("sessions"))
async def cmd_sessions(
    message: Message, bot: Bot, store: SessionStore, config: Config
) -> None:
    """/sessions — archived sessions of the chat (admin-only in groups)."""
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    archived = store.list_archived(message.chat.id)
    if not archived:
        await send_tracked(bot, store, message.chat.id,
                           "no saved sessions — they appear here after /new")
        return
    lines = ["saved sessions (resumable):"]
    for s in archived:
        title = f" — {html_escape(s.title)}" if s.title else ""
        lines.append(f"  {s.short_id}{title}  ({s.updated_at})")
    lines.append("\nuse: /resume &lt;short_id&gt;")
    await send_tracked(bot, store, message.chat.id, "\n".join(lines))


@router.message(Command("resume"))
async def cmd_resume(
    message: Message, command: CommandObject, bot: Bot, store: SessionStore,
    config: Config, agent: AgentLoop,
) -> None:
    """/resume — switch to an archived session (admin-only in groups)."""
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    key = (command.args or "").strip()
    if not key:
        await send_tracked(
            bot, store, message.chat.id,
            "usage: /resume &lt;short_id or title&gt; — see /sessions")
        return
    session = store.find_archived(message.chat.id, key)
    if session is None:
        await send_tracked(
            bot, store, message.chat.id,
            f"no saved session matching “{html_escape(key)}” — see /sessions")
        return
    await _stop_generation(agent, message.chat.id)
    store.resume(message.chat.id, session.id)
    title = f" — {html_escape(session.title)}" if session.title else ""
    await send_tracked(
        bot, store, message.chat.id,
        f"resumed session <code>{session.short_id}</code>{title} "
        f"({len(store.history(session.id))} messages restored)")


@router.message(Command("rename"))
async def cmd_rename(
    message: Message, command: CommandObject, bot: Bot, store: SessionStore,
    config: Config,
) -> None:
    """/rename — set the shared session title (admin-only in groups)."""
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    title = (command.args or "").strip()
    if not title:
        await send_tracked(bot, store, message.chat.id, "usage: /rename &lt;title&gt;")
        return
    active = store.get_active(message.chat.id)
    if active is None:
        active = store.create(message.chat.id)
    store.rename(active.id, title[:100])
    await send_tracked(
        bot, store, message.chat.id,
        f"session renamed to “{html_escape(title[:100])}”")


EFFORT_LEVELS = ("low", "medium", "high")


@router.message(Command("effort"))
async def cmd_effort(
    message: Message, command: CommandObject, bot: Bot, store: SessionStore,
    config: Config,
) -> None:
    """/effort — reasoning depth: low | medium | high (admin-only in groups)."""
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    value = (command.args or "").strip().lower()
    if value not in EFFORT_LEVELS:
        await send_tracked(
            bot, store, message.chat.id,
            "usage: /effort &lt;low|medium|high&gt;\n"
            + "  low    — fast, cheap, shallow reasoning\n"
            + "  medium — balanced\n"
            + "  high   — deep reasoning, slower")
        return
    active = store.get_active(message.chat.id)
    if active is None:
        active = store.create(message.chat.id)
    store.set_effort(active.id, value)
    model = f" {html_escape(active.model)} /" if active.model else ""
    await send_tracked(bot, store, message.chat.id, f"reasoning effort set:{model} {value}")


@router.message(Command("delete"))
async def cmd_delete(
    message: Message, command: CommandObject, bot: Bot, store: SessionStore,
    config: Config, agent: AgentLoop,
) -> None:
    """/delete — remove an archived session (admin-only in groups)."""
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    key = (command.args or "").strip()
    if not key:
        await send_tracked(
            bot, store, message.chat.id,
            "usage: /delete &lt;short_id or title&gt; — see /sessions")
        return
    session = store.delete_archived(message.chat.id, key)
    if session is None:
        await send_tracked(
            bot, store, message.chat.id,
            f"no saved session matching “{html_escape(key)}”")
        return
    await _stop_generation(agent, message.chat.id)
    await send_tracked(
        bot, store, message.chat.id,
        f"session <code>{session.short_id}</code> deleted")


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
    if message.chat.type != "private":
        owner = owner_id(config, store)
        if owner is not None:
            user_id = owner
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
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    user_id = message.from_user.id
    if message.chat.type != "private":
        owner = owner_id(config, store)  # group: owner's provider connection
        if owner is not None:
            user_id = owner
    await _stop_generation(agent, message.chat.id)
    await agent.compact_now(bot, message.chat.id, user_id)
