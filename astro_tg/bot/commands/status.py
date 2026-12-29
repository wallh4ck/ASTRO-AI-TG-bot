"""/status — provider, model, session, uptime."""

from __future__ import annotations

import time
from html import escape as html_escape

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message

from astro_tg.agent.orchestrator import AgentLoop
from astro_tg.bot.cleanup import send_tracked
from astro_tg.config import Config
from astro_tg.sandbox.manager import SandboxManager
from astro_tg.storage.sessions import SessionStore

router = Router()

_STARTED_AT = time.monotonic()


def _uptime() -> str:
    seconds = int(time.monotonic() - _STARTED_AT)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m {s}s" if h else (f"{m}m {s}s" if m else f"{s}s")


@router.message(Command("status"))
async def cmd_status(
    message: Message, bot: Bot, config: Config, store: SessionStore, agent: AgentLoop,
    sandbox: SandboxManager,
) -> None:
    session = store.get_active(message.chat.id)
    session_line = (
        f"<code>{session.short_id}</code>"
        + (f" — {html_escape(session.title)}" if session.title else "")
        + f", {len(store.history(session.id))} messages"
        if session
        else "—"
    )
    provider_line = (
        html_escape(session.provider) if session and session.provider else "— /login"
    )
    model_line = (
        f"<code>{html_escape(session.model)}</code> / {session.effort}"
        if session and session.model
        else "— /models"
    )
    lines = [
        "✦ ASTRO TG status",
        f"✦ uptime: {_uptime()}",
        f"✦ provider: {provider_line}",
        f"✦ model: {model_line}",
        f"✦ session: {session_line}",
        f"✦ generating: {'yes' if agent.is_running(message.chat.id) else 'no'}",
        f"✦ sandbox: {await sandbox.status_line(message.chat.id)}",
    ]
    await send_tracked(bot, store, message.chat.id, "\n".join(lines))
