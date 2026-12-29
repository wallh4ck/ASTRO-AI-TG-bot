"""/login wizard (PLAN §6.4): numbered text menus, key via next message.

The user's key message is deleted immediately and its text is never logged.
This router must be registered LAST: its catch-all handler picks up plain-text
wizard answers after every command handler had its chance (/cancel lives in
chat.py and covers both generations and wizards).
"""

from __future__ import annotations

from html import escape as html_escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import Message

from astro_tg.bot.cleanup import send_tracked
from astro_tg.bot.wizard import Wizard, WizardManager, parse_choice
from astro_tg.config import Config
from astro_tg.providers.base import ProviderError
from astro_tg.providers.registry import PRESETS, Preset, ordered_presets
from astro_tg.providers.service import ProviderService
from astro_tg.sandbox.manager import SandboxManager
from astro_tg.storage.sessions import SessionStore

router = Router()

_CANCEL_HINT = "send /cancel to abort (wizard times out in 10 minutes)"


def _presets_text() -> str:
    lines = ["connect a provider — reply with its number:"]
    for i, preset in enumerate(ordered_presets(), 1):
        lines.append(f"  {i}. {html_escape(preset.name)}")
    lines.append(f"\n{_CANCEL_HINT}")
    return "\n".join(lines)


def _key_prompt(preset: Preset) -> str:
    if preset.requires_api_key:
        return (
            f"send the API key for {html_escape(preset.name)} as your NEXT message"
            " (never as a command argument).\n"
            "the message will be deleted right after processing.\n"
            f"{_CANCEL_HINT}"
        )
    return (
        f"send the API key for {html_escape(preset.name)} as your next message,\n"
        "or '-' if this endpoint needs no key.\n"
        "the message will be deleted right after processing.\n"
        f"{_CANCEL_HINT}"
    )


@router.message(Command("login"))
async def cmd_login(
    message: Message,
    bot: Bot,
    store: SessionStore,
    wizards: WizardManager,
    config: Config,
) -> None:
    if message.chat.type != "private":
        # the key would be visible to everyone in the group (PLAN §6.5)
        await send_tracked(
            bot, store, message.chat.id, "connect providers in a private chat with me"
        )
        return
    wizards.start(message.chat.id, "login", "provider")
    await send_tracked(bot, store, message.chat.id, _presets_text())


# -- wizard steps ---------------------------------------------------------------


async def handle_login_step(
    message: Message,
    bot: Bot,
    store: SessionStore,
    providers: ProviderService,
    wizards: WizardManager,
    wizard: Wizard,
    text: str,
) -> None:
    chat_id = message.chat.id
    if wizard.state == "provider":
        presets = ordered_presets()
        n = parse_choice(text)
        if n is None or not 1 <= n <= len(presets):
            await send_tracked(bot, store, chat_id, "reply with a number from the list")
            return
        preset = presets[n - 1]
        wizard.data["preset_id"] = preset.id
        if preset.asks_base_url:
            wizard.state = "base_url"
            await send_tracked(
                bot, store, chat_id,
                "send the base URL of the endpoint (e.g. https://host/v1)\n" + _CANCEL_HINT,
            )
        else:
            wizard.state = "key"
            await send_tracked(bot, store, chat_id, _key_prompt(preset))
    elif wizard.state == "base_url":
        url = text.strip()
        if not url.startswith(("http://", "https://")) or " " in url:
            await send_tracked(
                bot, store, chat_id,
                "that does not look like a URL — send something like https://host/v1",
            )
            return
        wizard.data["base_url"] = url
        wizard.state = "key"
        preset = PRESETS[wizard.data["preset_id"]]
        await send_tracked(bot, store, chat_id, _key_prompt(preset))
    elif wizard.state == "key":
        await _receive_key(message, bot, store, providers, wizards, wizard)


async def _receive_key(
    message: Message,
    bot: Bot,
    store: SessionStore,
    providers: ProviderService,
    wizards: WizardManager,
    wizard: Wizard,
) -> None:
    """Delete the key message first, then validate and store — never log its text."""
    chat_id = message.chat.id
    deleted = True
    try:
        await bot.delete_message(chat_id, message.message_id)
    except TelegramAPIError:
        deleted = False

    text = (message.text or "").strip()
    preset = PRESETS[wizard.data["preset_id"]]
    api_key = None if text == "-" else text
    if api_key is None and preset.requires_api_key:
        await send_tracked(
            bot, store, chat_id, f"{html_escape(preset.name)} requires an API key — send it, or /cancel"
        )
        return

    base_url = wizard.data.get("base_url") or preset.base_url
    if base_url is None:
        await send_tracked(bot, store, chat_id, "missing base URL — restart with /login")
        wizards.finish(chat_id)
        return

    adapter = providers.build_from_preset(preset, base_url, api_key)
    try:
        await adapter.validate_credentials()
    except ProviderError as exc:
        await send_tracked(
            bot, store, chat_id,
            f"validation failed: {html_escape(str(exc))}\nsend the key again, or /cancel",
        )
        return  # nothing was stored; the wizard stays for a retry
    finally:
        await adapter.close()

    providers.save(message.from_user.id, preset, base_url, api_key)
    wizards.finish(chat_id)
    note = "" if deleted else "\nnote: could not delete your key message — remove it manually"
    await send_tracked(
        bot, store, chat_id,
        f"connected {html_escape(preset.name)}\npick a model with /models{note}",
    )


# -- catch-all for active wizards (registered last) ------------------------------


@router.message(F.text & ~F.text.startswith("/"))
async def wizard_step(
    message: Message,
    bot: Bot,
    store: SessionStore,
    providers: ProviderService,
    wizards: WizardManager,
    sandbox: SandboxManager,
) -> None:
    wizard = wizards.get(message.chat.id)
    if wizard is None:
        return  # no wizard active: nothing to do with plain text (yet)
    wizards.touch(wizard)
    text = message.text or ""
    if wizard.kind == "login":
        await handle_login_step(message, bot, store, providers, wizards, wizard, text)
    elif wizard.kind == "logout":
        from astro_tg.bot.commands.providers import handle_logout_step

        await handle_logout_step(message, bot, store, providers, wizards, wizard, text)
    elif wizard.kind == "models":
        from astro_tg.bot.commands.models import handle_models_step

        await handle_models_step(message, bot, store, providers, wizards, wizard, text)
    elif wizard.kind == "sandbox_reset":
        from astro_tg.bot.commands.sandbox import handle_sandbox_reset_step

        await handle_sandbox_reset_step(
            message, bot, store, sandbox, wizards, wizard, text
        )
