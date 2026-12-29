"""/start — first-run admin claim (pairing) and primary greeting (PLAN §9)."""

from __future__ import annotations

from aiogram import Bot, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from astro_tg import __version__
from astro_tg.bot.cleanup import send_tracked
from astro_tg.bot.mascot import banner_html
from astro_tg.config import Config
from astro_tg.storage.secrets import SecretStore
from astro_tg.storage.sessions import SessionStore

router = Router()

INTRO = """{banner}
✦ <b>ASTRO TG</b> v{v} — LLM agent in an isolated VM

✦ setup:    /login, /logout, /providers, /models
✦ sessions: /new, /clear, /sessions, /resume &lt;id&gt;, /compact
✦ agent:    /status, /usage, /effort, /help"""

CLAIMED = """{banner}
✦ <b>admin claimed</b> — you are now the owner of this ASTRO TG instance.

✦ next: /login to connect a provider, then /models to pick a model."""

SETUP_HINT = (
    "setup not finished — run the installer or send /start &lt;code&gt; "
    "(the 6-digit code printed by the installer)"
)


def _has_admin(store: SessionStore) -> bool:
    row = store.db.execute("SELECT 1 FROM users WHERE is_admin=1 LIMIT 1").fetchone()
    return row is not None


def _claim_admin(store: SessionStore, user_id: int) -> None:
    with store.db:
        store.db.execute(
            "INSERT INTO users (telegram_id, is_admin) VALUES (?, 1) "
            "ON CONFLICT(telegram_id) DO UPDATE SET is_admin=1",
            (user_id,),
        )


async def _setup_flow(
    message: Message, bot: Bot, store: SessionStore, secrets: SecretStore,
    arg: str,
) -> None:
    code = secrets.get("setup_code")
    if arg and code and arg == code:
        _claim_admin(store, message.from_user.id)
        secrets.delete("setup_code")  # one-time code: consumed
        await send_tracked(
            bot, store, message.chat.id, CLAIMED.format(banner=banner_html(), v=__version__)
        )
    elif arg:
        await send_tracked(bot, store, message.chat.id, "invalid setup code — try again")
    else:
        await send_tracked(bot, store, message.chat.id, SETUP_HINT)


@router.message(Command("start"))
async def cmd_start(
    message: Message,
    bot: Bot,
    store: SessionStore,
    config: Config,
    secrets: SecretStore,
    command: CommandObject,
) -> None:
    # first-run pairing: only while no admin is configured anywhere
    if not config.security.admin_ids and not _has_admin(store):
        await _setup_flow(message, bot, store, secrets, (command.args or "").strip())
        return

    # ensure an active session exists for this chat
    if store.get_active(message.chat.id) is None:
        store.create(message.chat.id)
    await send_tracked(
        bot, store, message.chat.id, INTRO.format(banner=banner_html(), v=__version__)
    )
