"""Live Telegram bot-token validation.

The token is NEVER included in error messages or logs — the wizard prints
only the bot's @username after a successful check.
"""

from __future__ import annotations

import httpx

API_TIMEOUT = 15.0


class TokenError(Exception):
    """Token rejected or unreachable; the message must not contain the token."""


async def validate_token(token: str, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Call getMe; return {"id", "username", "first_name"} on success."""
    if not token or ":" not in token:
        raise TokenError("malformed token (expected '<id>:<hash>' from @BotFather)")
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT, transport=transport) as client:
            resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise TokenError(f"could not reach api.telegram.org ({type(exc).__name__})") from None
    if resp.status_code in (401, 404):
        raise TokenError("telegram rejected this token")
    if resp.status_code != 200:
        raise TokenError(f"telegram answered HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise TokenError("unexpected non-JSON answer from telegram") from None
    if not data.get("ok"):
        raise TokenError("telegram rejected this token")
    result = data.get("result", {})
    if not result.get("username"):
        raise TokenError("telegram answer did not include a bot username")
    return {
        "id": result.get("id"),
        "username": result["username"],
        "first_name": result.get("first_name", ""),
    }
