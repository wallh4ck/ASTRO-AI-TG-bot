"""/sandbox — VM state, stop, restart, reset (PLAN §7).

`reset` destroys the workspace entirely, so it asks for a text "yes"
confirmation through the WizardManager (no keyboards).
"""

from __future__ import annotations

import logging
from html import escape as html_escape

from aiogram import Bot, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from astro_tg.bot.cleanup import send_tracked
from astro_tg.bot.commands.sessions import GROUP_ADMIN_ONLY, _group_admin_ok
from astro_tg.bot.wizard import Wizard, WizardManager
from astro_tg.config import Config
from astro_tg.sandbox.base import SandboxError
from astro_tg.sandbox.manager import SandboxManager
from astro_tg.storage.sessions import SessionStore

log = logging.getLogger(__name__)

router = Router()

NATIVE_NOTE = "native sandbox: nothing to stop — commands run directly on the host"


@router.message(Command("sandbox"))
async def cmd_sandbox(
    message: Message,
    command: CommandObject,
    bot: Bot,
    store: SessionStore,
    config: Config,
    sandbox: SandboxManager,
    wizards: WizardManager,
) -> None:
    """/sandbox — VM state, stop, restart, reset (admin-only in groups)."""
    if not _group_admin_ok(message, config, store):
        await send_tracked(bot, store, message.chat.id, GROUP_ADMIN_ONLY)
        return
    arg = (command.args or "").strip().lower()
    chat_id = message.chat.id
    if arg in ("", "status"):
        await send_tracked(
            bot, store, chat_id, f"✦ sandbox: {await sandbox.status_line(chat_id)}"
        )
    elif arg == "stop":
        if sandbox.config.sandbox.backend == "native":
            await send_tracked(bot, store, chat_id, NATIVE_NOTE)
            return
        try:
            await sandbox.stop(chat_id)
            await send_tracked(bot, store, chat_id, "sandbox stopped — disk kept (/sandbox restart)")
        except SandboxError as exc:
            await send_tracked(bot, store, chat_id, f"cannot stop: {html_escape(str(exc))}")
    elif arg == "restart":
        try:
            await sandbox.stop(chat_id)
            await sandbox.ensure(chat_id)
            await send_tracked(
                bot, store, chat_id, f"✦ sandbox: {await sandbox.status_line(chat_id)}"
            )
        except SandboxError as exc:
            await send_tracked(bot, store, chat_id, f"restart failed: {html_escape(str(exc))}")
    elif arg == "reset":
        wizards.start(chat_id, "sandbox_reset", "confirm")
        await send_tracked(
            bot, store, chat_id,
            "this deletes the whole workspace permanently.\n"
            'reply "yes" to confirm, anything else to abort (/cancel works too)',
        )
    else:
        await send_tracked(
            bot, store, chat_id,
            "usage: /sandbox [status|stop|restart|reset]",
        )


async def handle_sandbox_reset_step(
    message: Message,
    bot: Bot,
    store: SessionStore,
    sandbox: SandboxManager,
    wizards: WizardManager,
    wizard: Wizard,
    text: str,
) -> None:
    """Confirmation step: only a literal "yes" destroys the environment."""
    chat_id = message.chat.id
    wizards.finish(chat_id)
    if text.strip().lower() != "yes":
        await send_tracked(bot, store, chat_id, "reset aborted — nothing was deleted")
        return
    try:
        await sandbox.reset(chat_id)
        await send_tracked(bot, store, chat_id, "workspace reset — a fresh one is created on the next tool call")
    except SandboxError as exc:
        await send_tracked(bot, store, chat_id, f"reset failed: {html_escape(str(exc))}")
    log.info("sandbox reset confirmed: chat=%s", chat_id)
