"""Chat commands: plain-text answer flow entry, /cancel, /retry, /usage.

The plain-text handler is registered BEFORE the login catch-all but AFTER
all command routers; while a wizard is active it raises SkipHandler so the
login router receives the answer.

In groups the bot answers ONLY @mentions (PLAN §6.5): the mention is
stripped from the prompt, and the provider connection of the owner/admin
is used (groups hold no keys of their own).
"""

from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.types import Message

from astro_tg.agent.orchestrator import AgentLoop
from astro_tg.bot.access import owner_id as resolve_owner_id
from astro_tg.bot.cleanup import send_tracked
from astro_tg.bot.wizard import WizardManager
from astro_tg.config import Config
from astro_tg.storage.sessions import SessionStore

router = Router()


def strip_mention(
    text: str, entities: list[object] | None, username: str | None
) -> str | None:
    """In a group: the prompt with the @bot mention removed, or None.

    Mentioned = text starts with @username, or a mention entity for it.
    A message that is only the mention (empty prompt) is not forwarded.
    """
    if not username:
        return None
    handle = f"@{username}"
    lowered = handle.lower()
    mentioned = text.lower().startswith(lowered)
    if not mentioned:
        for entity in entities or []:
            if (
                getattr(entity, "type", None) == "mention"
                and str(entity.extract_from(text)).lower() == lowered
            ):
                mentioned = True
                break
    if not mentioned:
        return None
    start = text.lower().find(lowered)
    left = text[:start].rstrip()
    right = text[start + len(handle):].lstrip()
    stripped = (f"{left} {right}" if left and right else (left or right)).strip()
    return stripped or None


def bot_username(bot: Bot) -> str | None:
    return getattr(bot, "username", None)


@router.message(Command("cancel"))
async def cmd_cancel(
    message: Message,
    bot: Bot,
    store: SessionStore,
    wizards: WizardManager,
    agent: AgentLoop,
) -> None:
    """/cancel — abort the active generation; otherwise abort the wizard."""
    chat_id = message.chat.id
    if agent.is_running(chat_id):
        agent.cancel(chat_id)
        await send_tracked(bot, store, chat_id, "cancelled")
        return
    wizard = wizards.cancel(chat_id)
    await send_tracked(bot, store, chat_id, "wizard cancelled" if wizard else "nothing to cancel")


@router.message(Command("retry"))
async def cmd_retry(
    message: Message, bot: Bot, store: SessionStore, agent: AgentLoop, config: Config
) -> None:
    """/retry — resend the last user message through the loop."""
    user_id = message.from_user.id
    if message.chat.type != "private":
        owner = resolve_owner_id(config, store)
        if owner is not None:
            user_id = owner  # group: owner's provider connection
    await agent.retry(bot, message.chat.id, user_id)


@router.message(Command("usage"))
async def cmd_usage(message: Message, bot: Bot, store: SessionStore) -> None:
    """/usage — token usage and tool-call counts of the session and chat."""
    chat_id = message.chat.id
    session = store.get_active(chat_id)
    if session:
        inp, out, replies = store.session_usage(session.id)
        session_line = (
            f"✦ session <code>{session.short_id}</code>: "
            f"{inp} in / {out} out tokens ({replies} replies)"
        )
        session_tools = store.session_tool_calls(session.id)
    else:
        session_line = "✦ session: — no active session"
        session_tools = 0
    inp, out, replies = store.chat_usage(chat_id)
    chat_tools = store.chat_tool_calls(chat_id)
    await send_tracked(
        bot, store, chat_id,
        "\n".join(
            [
                "✦ usage",
                session_line,
                f"✦ tool calls: {session_tools} (session) / {chat_tools} (this chat)",
                f"✦ total (this chat): {inp} in / {out} out tokens ({replies} replies)",
            ]
        ),
    )


@router.message(F.text & ~F.text.startswith("/"))
async def chat_message(
    message: Message,
    bot: Bot,
    store: SessionStore,
    wizards: WizardManager,
    agent: AgentLoop,
    config: Config,
    bot_username: str | None = None,
) -> None:
    """Plain text → agent answer flow (spinner, stream, footer, history)."""
    if wizards.get(message.chat.id) is not None:
        raise SkipHandler  # an active wizard consumes this text, not the agent
    if message.chat.type != "private":
        # groups: only @mentions, prompt stripped, owner's provider connection
        # real aiogram Bot has no .username attribute: the dispatcher injects
        # the name from get_me() as workflow data; tests may set it on the bot
        prompt = strip_mention(
            message.text or "", message.entities,
            bot_username or getattr(bot, "username", None),
        )
        if prompt is None:
            return  # not addressed to the bot — stay silent
        owner = resolve_owner_id(config, store) or message.from_user.id
        await agent.answer(bot, message.chat.id, owner, prompt)
        return
    await agent.answer(bot, message.chat.id, message.from_user.id, message.text or "")
