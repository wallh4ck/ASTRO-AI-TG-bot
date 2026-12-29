"""/providers — connected providers; /logout — numbered disconnect wizard."""

from __future__ import annotations

from html import escape as html_escape

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message

from astro_tg.bot.cleanup import send_tracked
from astro_tg.bot.wizard import Wizard, WizardManager, parse_choice
from astro_tg.providers.service import ProviderService
from astro_tg.storage.sessions import SessionStore

router = Router()

_CANCEL_HINT = "send /cancel to abort (wizard times out in 10 minutes)"


@router.message(Command("providers"))
async def cmd_providers(
    message: Message, bot: Bot, store: SessionStore, providers: ProviderService
) -> None:
    conns = providers.list(message.from_user.id)
    if not conns:
        await send_tracked(bot, store, message.chat.id, "no providers connected — use /login")
        return
    lines = ["connected providers:"]
    for c in conns:
        lines.append(f"  {html_escape(c.display_name)}  ({html_escape(c.base_url)})")
    lines.append("\n/models to pick a model · /logout to disconnect")
    await send_tracked(bot, store, message.chat.id, "\n".join(lines))


@router.message(Command("logout"))
async def cmd_logout(
    message: Message,
    bot: Bot,
    store: SessionStore,
    providers: ProviderService,
    wizards: WizardManager,
) -> None:
    conns = providers.list(message.from_user.id)
    if not conns:
        await send_tracked(bot, store, message.chat.id, "nothing to disconnect")
        return
    entries = [(c.preset_id, c.display_name) for c in conns]
    wizards.start(message.chat.id, "logout", "pick", connections=entries)
    lines = ["disconnect which provider? reply with its number:"]
    for i, (_, name) in enumerate(entries, 1):
        lines.append(f"  {i}. {html_escape(name)}")
    lines.append(f"\nyou will confirm in the next step. {_CANCEL_HINT}")
    await send_tracked(bot, store, message.chat.id, "\n".join(lines))


async def handle_logout_step(
    message: Message,
    bot: Bot,
    store: SessionStore,
    providers: ProviderService,
    wizards: WizardManager,
    wizard: Wizard,
    text: str,
) -> None:
    chat_id = message.chat.id
    entries: list[tuple[str, str]] = wizard.data["connections"]
    n = parse_choice(text)
    if n is None or not 1 <= n <= len(entries):
        await send_tracked(bot, store, chat_id, "reply with a number from the list, or /cancel")
        return
    preset_id, name = entries[n - 1]
    if wizard.state == "confirm" and n == wizard.data.get("selected"):
        providers.delete(message.from_user.id, preset_id)
        wizards.finish(chat_id)
        await send_tracked(bot, store, chat_id, f"disconnected {html_escape(name)}")
        return
    wizard.state = "confirm"
    wizard.data["selected"] = n
    await send_tracked(
        bot, store, chat_id,
        f"disconnect {html_escape(name)}? reply {n} again to confirm"
        f" (or another number to switch)\n{_CANCEL_HINT}",
    )
