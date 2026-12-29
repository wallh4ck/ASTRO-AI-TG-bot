"""/models — numbered paginated model list; /model <id> [effort] — manual entry.

In groups the wizard is private-chat-only (PLAN §6.5): /model is the way
to pick a model there, admins only, using the owner's provider connection.
"""

from __future__ import annotations

from html import escape as html_escape

from aiogram import Bot, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from astro_tg.bot.access import is_admin
from astro_tg.bot.access import owner_id as resolve_owner_id
from astro_tg.bot.cleanup import refresh_card, send_tracked, tidy_wizard_chat
from astro_tg.bot.wizard import Wizard, WizardManager, parse_choice
from astro_tg.config import Config
from astro_tg.providers.base import ModelInfo, ProviderError
from astro_tg.providers.service import ProviderService
from astro_tg.storage.sessions import SessionStore

router = Router()

PAGE_SIZE = 10
_CANCEL_HINT = "send /cancel to abort (wizard times out in 10 minutes)"

GROUP_MODELS_NOTE = (
    "model lists are private-chat only — use /model &lt;id&gt; [low|medium|high]"
)
GROUP_ADMIN_ONLY = "in groups only admins can change the model"

EFFORT_ALIASES = {
    "low": "low", "medium": "medium", "high": "high",
    "0": "low", "1": "medium", "2": "high",
}


def parse_model_args(args: str) -> tuple[str, str | None, bool]:
    """'/model <id> [effort]' → (model_id, effort|None, valid)."""
    parts = args.split()
    if not parts:
        return "", None, True
    model_id = parts[0]
    effort = None
    valid = True
    if len(parts) > 1:
        effort = EFFORT_ALIASES.get(parts[1].lower())
        valid = effort is not None
    return model_id, effort, valid


# -- pagination helpers (unit-tested) --------------------------------------------


def total_pages(models: list[ModelInfo]) -> int:
    return max(1, -(-len(models) // PAGE_SIZE))


def paginate(models: list[ModelInfo], page: int) -> list[ModelInfo]:
    """Slice *models* to the 0-based *page*; out-of-range pages are empty."""
    return models[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]


def render_page(models: list[ModelInfo], page: int, provider_name: str) -> str:
    items = paginate(models, page)
    lines = [
        f"models for {html_escape(provider_name)} — page {page + 1}/{total_pages(models)}",
        "reply a number to select:",
    ]
    for i, m in enumerate(items, page * PAGE_SIZE + 1):
        lines.append(f"  {i}. {html_escape(m.display_name)}  ({html_escape(m.id)})")
    lines.append("\n/models next · /models prev · /models refresh · /model &lt;id&gt; · /cancel")
    return "\n".join(lines)


# -- commands ---------------------------------------------------------------------


@router.message(Command("models"))
async def cmd_models(
    message: Message,
    command: CommandObject,
    bot: Bot,
    store: SessionStore,
    providers: ProviderService,
    wizards: WizardManager,
    config: Config,
) -> None:
    if message.chat.type != "private":
        await send_tracked(bot, store, message.chat.id, GROUP_MODELS_NOTE)
        return
    chat_id = message.chat.id
    user_id = message.from_user.id
    arg = (command.args or "").strip().lower()
    conns = providers.list(user_id)
    if not conns:
        await send_tracked(bot, store, chat_id, "no provider connected yet — use /login first")
        return

    wizard = wizards.get(chat_id, "models")
    if wizard is None:
        if len(conns) == 1:
            await _show_models(message, bot, store, providers, wizards, conns[0].preset_id, 0)
            wizards.get(chat_id, "models").data["cmd_msg_id"] = message.message_id
        else:
            entries = [(c.preset_id, c.display_name) for c in conns]
            wizards.start(chat_id, "models", "provider", connections=entries)
            wizards.get(chat_id, "models").data["cmd_msg_id"] = message.message_id
            lines = ["models for which provider? reply with its number:"]
            for i, (_, name) in enumerate(entries, 1):
                lines.append(f"  {i}. {html_escape(name)}")
            lines.append(f"\n{_CANCEL_HINT}")
            await send_tracked(bot, store, chat_id, "\n".join(lines))
        return

    preset_id: str = wizard.data.get("preset_id", "")
    page: int = wizard.data.get("page", 0)
    # every /models invocation (incl. next/prev/refresh) is cleaned on completion
    wizard.data.setdefault("cmd_msg_ids", []).append(message.message_id)
    if arg == "next":
        await _show_models(message, bot, store, providers, wizards, preset_id, page + 1)
    elif arg == "prev" and page > 0:
        await _show_models(message, bot, store, providers, wizards, preset_id, page - 1)
    elif arg == "prev":
        await send_tracked(bot, store, chat_id, "already on the first page")
    elif arg == "refresh":
        await _show_models(
            message, bot, store, providers, wizards, preset_id, page, refresh=True
        )
    else:
        await send_tracked(
            bot, store, chat_id,
            "reply a number from the list, or use /models next, /models prev, /cancel",
        )


@router.message(Command("model"))
async def cmd_model(
    message: Message,
    command: CommandObject,
    bot: Bot,
    store: SessionStore,
    providers: ProviderService,
    wizards: WizardManager,
    config: Config,
) -> None:
    chat_id = message.chat.id
    group = message.chat.type != "private"
    if group and not is_admin(config, store, message.from_user.id):
        await send_tracked(bot, store, chat_id, GROUP_ADMIN_ONLY)
        return
    # groups use the owner's provider connection (no keys of their own)
    user_id = message.from_user.id
    if group:
        owner = resolve_owner_id(config, store)
        if owner is not None:
            user_id = owner
    model_id, effort, valid = parse_model_args((command.args or "").strip())
    if not model_id:
        session = store.get_active(chat_id)
        current = (
            f"current model: <code>{html_escape(session.model or '')}</code> / {session.effort}"
            if session and session.model
            else "no model selected yet"
        )
        await send_tracked(
            bot, store, chat_id,
            f"{current}\nusage: /model &lt;model_id&gt; [low|medium|high] — or /models in a private chat",
        )
        return
    if not valid:
        await send_tracked(
            bot, store, chat_id,
            "effort must be low, medium or high (0/1/2 also work)\n"
            "usage: /model &lt;model_id&gt; [low|medium|high]",
        )
        return
    conns = providers.list(user_id)
    if not conns:
        await send_tracked(bot, store, chat_id, "no provider connected yet — use /login first")
        return
    if len(conns) > 1:
        await send_tracked(
            bot, store, chat_id, "multiple providers connected — pick via /models first"
        )
        return
    conn = conns[0]
    _apply_model(message, store, wizards, conn.preset_id, model_id)
    if effort:
        session = store.get_active(chat_id)
        if session:
            store.set_effort(session.id, effort)
    await refresh_card(bot, store, chat_id)
    note = f" / {effort}" if effort else ""
    await send_tracked(
        bot, store, chat_id,
        f"model set: <code>{html_escape(model_id)}</code>{note} (manual entry)"
        f" via {html_escape(conn.display_name)}",
    )


# -- wizard steps -------------------------------------------------------------------


async def _show_models(
    message: Message,
    bot: Bot,
    store: SessionStore,
    providers: ProviderService,
    wizards: WizardManager,
    preset_id: str,
    page: int,
    refresh: bool = False,
) -> None:
    chat_id = message.chat.id
    user_id = message.from_user.id
    try:
        models = await providers.fetch_models(user_id, preset_id, refresh=refresh)
    except ProviderError as exc:
        wizards.finish(chat_id)
        await send_tracked(
            bot, store, chat_id,
            f"could not fetch the model list: {html_escape(str(exc))}\n"
            "try /models refresh, or pick manually with /model &lt;model_id&gt;",
        )
        return
    if not models:
        wizards.finish(chat_id)
        await send_tracked(
            bot, store, chat_id,
            "the endpoint returned no models — pick manually with /model &lt;model_id&gt;",
        )
        return
    page = min(page, total_pages(models) - 1)
    record = providers.store.get(user_id, preset_id)
    name = record.display_name if record else preset_id
    wizards.start(chat_id, "models", "pick", preset_id=preset_id, page=page)
    await send_tracked(bot, store, chat_id, render_page(models, page, name))


async def handle_models_step(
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
        entries: list[tuple[str, str]] = wizard.data["connections"]
        n = parse_choice(text)
        if n is None or not 1 <= n <= len(entries):
            await send_tracked(bot, store, chat_id, "reply with a number from the list, or /cancel")
            return
        await _show_models(message, bot, store, providers, wizards, entries[n - 1][0], 0)
        return

    # state == "pick": number selects a model from the whole list
    preset_id: str = wizard.data["preset_id"]
    n = parse_choice(text)
    if n is None:
        await send_tracked(
            bot, store, chat_id,
            "reply a number from the list, or use /models next, /models prev, /cancel",
        )
        return
    try:
        models = await providers.fetch_models(message.from_user.id, preset_id)
    except ProviderError as exc:
        wizards.finish(chat_id)
        await send_tracked(
            bot, store, chat_id, f"could not fetch the model list: {html_escape(str(exc))}")
        return
    if not 1 <= n <= len(models):
        await send_tracked(bot, store, chat_id, f"no model number {n} — pick from the list")
        return
    chosen = models[n - 1]
    record = providers.store.get(message.from_user.id, preset_id)
    name = record.display_name if record else preset_id
    _apply_model(message, store, wizards, preset_id, chosen.id)
    await refresh_card(bot, store, chat_id)
    await send_tracked(
        bot, store, chat_id,
        f"model set: <code>{html_escape(chosen.id)}</code>"
        f" ({html_escape(chosen.display_name)}) via {html_escape(name)}",
    )
    cmd_ids = [wizard.data.get("cmd_msg_id", 0), message.message_id] + wizard.data.get(
        "cmd_msg_ids", []
    )
    await tidy_wizard_chat(bot, store, chat_id, cmd_ids)


def _apply_model(
    message: Message,
    store: SessionStore,
    wizards: WizardManager,
    preset_id: str,
    model_id: str,
) -> None:
    chat_id = message.chat.id
    session = store.get_active(chat_id) or store.create(chat_id)
    store.set_model(session.id, preset_id, model_id)
    wizards.finish(chat_id)
