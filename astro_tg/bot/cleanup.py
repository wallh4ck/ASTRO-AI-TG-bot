"""Chat cleanup helpers: tracked sends and full-chat wipe.

Bots can only delete their own messages, so every outgoing message is
recorded in the bot_messages table and wipe_chat() deletes them all.
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from astro_tg.storage.sessions import SessionStore

log = logging.getLogger(__name__)

# Telegram hard limit per message.
MAX_MESSAGE_LEN = 4096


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
    """Delete every tracked bot message in *chat_id*. Returns count deleted."""
    ids = store.tracked_messages(chat_id)
    deleted = 0
    for message_id in ids:
        try:
            await bot.delete_message(chat_id, message_id)
            deleted += 1
        except TelegramAPIError:
            pass  # already gone or too old — not fatal
        await asyncio.sleep(0.02)  # stay well under Telegram rate limits
    store.forget_chat(chat_id)
    return deleted
