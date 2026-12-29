"""/help — command reference."""

from __future__ import annotations

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message

from astro_tg.bot.cleanup import send_tracked
from astro_tg.storage.sessions import SessionStore

router = Router()

HELP = """Commands:
  setup:    /login, /logout, /providers, /models, /models refresh, /model &lt;id&gt;
  sessions: /new, /clear, /sessions, /resume &lt;id&gt;, /rename, /delete, /init, /compact
  agent:    /cancel, /retry, /usage, /status, /help
  sandbox:  /sandbox, /sandbox stop, /sandbox restart, /sandbox reset

API keys are never passed as command arguments; the bot asks for them
in a follow-up message and deletes it afterwards.
"""


@router.message(Command("help"))
async def cmd_help(message: Message, bot: Bot, store: SessionStore) -> None:
    await send_tracked(bot, store, message.chat.id, HELP)
