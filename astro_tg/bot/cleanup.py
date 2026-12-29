"""Chat cleanup helpers: tracked sends and full-chat wipe.

Every outgoing bot message is recorded in bot_messages; every incoming
user message is recorded in user_messages (private chats allow bots to
delete them within 48h). wipe_chat() deletes both. Also holds the
session-card registry so the start card can be edited in place when
model/effort change.
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from astro_tg.bot.mascot import session_start_message
from astro_tg.storage.sessions import Session, SessionStore

log = logging.getLogger(__name__)

# Telegram hard limit per message.
MAX_MESSAGE_LEN = 4096

# chat_id -> message_id of the live session start card
_card_ids: dict[int, int] = {}


def remember_card(chat_id: int, message_id: int) -> None:
    _card_ids[chat_id] = message_id


def clear_card(chat_id: int) -> None:
    _card_ids.pop(chat_id, None)


async def send_card_tracked(
    bot: Bot, store: SessionStore, chat_id: int, session: Session
) -> None:
    """Send the session start card and remember it for later in-place edits."""
    msg = await bot.send_message(
        chat_id, session_start_message(session.short_id, session.model, session.effort)
    )
    store.track_bot_message(chat_id, msg.message_id)
    remember_card(chat_id, msg.message_id)


async def refresh_card(bot: Bot, store: SessionStore, chat_id: int) -> None:
    """Re-render the session card with current model/effort info.

    Edits the live card message when we still know it; otherwise sends a
    fresh one (e.g. after a bot restart).
    """
    session = store.get_active(chat_id)
    if session is None:
        return
    text = session_start_message(session.short_id, session.model, session.effort)
    card_id = _card_ids.get(chat_id)
    if card_id is not None:
        try:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=card_id)
            return
        except TelegramAPIError:
            clear_card(chat_id)  # card gone/uneditable — fall through to resend
    await send_card_tracked(bot, store, chat_id, session)


async def send_tracked(bot: Bot, store: SessionStore, chat_id: int, text: str) -> None:
    """Send *text* (split if needed) and track every sent message id."""
    for chunk in _split(text):
        msg = await bot.send_message(chat_id, chunk)
        store.track_bot_message(chat_id, msg.message_id)


def _split(text: str) -> list[str]:
    if len(text) <= MAX_MESSAGE_LEN:
        return [text]
    chunks, start = [], 0
    while start < len(text):
        end = min(start + MAX_MESSAGE_LEN, len(text))
        if end < len(text):
            nl = text.rfind("\n", start, end)
            if nl > start + 2000:
                end = nl
            end = _back_off_entity(text, start, end)
        chunks.append(text[start:end])
        start = end
    return chunks


def split_with_footer(body: str, footer: str, cap: int = MAX_MESSAGE_LEN) -> list[str]:
    """Split *body* so that appending *footer* to the LAST chunk still fits.

    The footer (e.g. the <blockquote> signature) must never be cut in half,
    so the final chunk's budget is reduced by the footer length; earlier
    chunks may use the full cap. Assumes len(footer) < cap.
    """
    if len(body) + len(footer) <= cap:
        return [body + footer]
    last_cap = cap - len(footer)
    chunks: list[str] = []
    rest = body
    while len(rest) > last_cap:
        # never consume the whole rest here: the tail must stay for +footer
        end = min(cap, len(rest) - 1)
        nl = rest.rfind("\n", 0, end)
        if nl > 2000:
            end = nl
        end = _back_off_entity(rest, 0, end)
        chunks.append(rest[:end])
        rest = rest[end:]
    chunks.append(rest + footer)
    return chunks


def _back_off_entity(text: str, start: int, end: int) -> int:
    """Never cut an HTML entity in half: back *end* up past a straddling `&`."""
    amp = text.rfind("&", max(start, end - 10), end)
    if amp == -1:
        return end
    semi = text.rfind(";", max(start, end - 10), end)
    if amp > semi:
        # an `&` without a closing `;` before the cut: move the cut before it
        return max(start, amp)
    return end


async def wipe_chat(bot: Bot, store: SessionStore, chat_id: int) -> int:
    """Delete every tracked bot AND user message in *chat_id*."""
    ids = store.tracked_messages(chat_id) + store.tracked_user_messages(chat_id)
    deleted = 0
    for message_id in ids:
        try:
            await bot.delete_message(chat_id, message_id)
            deleted += 1
        except TelegramAPIError:
            pass  # already gone, too old (>48h), or group without rights — not fatal
        await asyncio.sleep(0.02)  # stay well under Telegram rate limits
    store.forget_chat(chat_id)
    clear_card(chat_id)
    return deleted


def card_message_id(chat_id: int) -> int | None:
    """Message id of the live session card (for exclusion from cleanups)."""
    return _card_ids.get(chat_id)


async def delete_later(
    bot: Bot, chat_id: int, message_ids: list[int], delay: float = 3.0
) -> None:
    """Delete *message_ids* after *delay* seconds (best effort)."""
    await asyncio.sleep(delay)
    for mid in message_ids:
        try:
            await bot.delete_message(chat_id, mid)
        except TelegramAPIError:
            pass
        await asyncio.sleep(0.02)


async def tidy_wizard_chat(
    bot: Bot, store: SessionStore, chat_id: int, extra_user_ids: list[int] | None = None
) -> None:
    """After a /models-style wizard completes: drop the command message, the
    list pages and confirmations — keep only the session card. Runs on a
    short delay so the user still sees the confirmation briefly."""
    cmd_ids = list(extra_user_ids or [])
    bot_ids = [i for i in store.tracked_messages(chat_id) if i != card_message_id(chat_id)]
    store.forget_messages(chat_id, bot_ids)

    async def _job() -> None:
        await asyncio.sleep(3)
        for mid in [*bot_ids, *cmd_ids]:
            try:
                await bot.delete_message(chat_id, mid)
            except TelegramAPIError:
                pass
            await asyncio.sleep(0.02)

    asyncio.create_task(_job())
