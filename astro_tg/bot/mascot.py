"""ASCII banner mascot and session start message (Telegram HTML formatting)."""

from __future__ import annotations

from html import escape as html_escape

BANNER = """\
╭──────────────────────────╮
│· ✦ ▐█▜█▜█▌ ✦ ·  ASTRO AI │
│──  ▐█████▌  ──  /help    │
╰──────────────────────────╯"""


def banner_html() -> str:
    """Banner wrapped in a monospace block (alignment-safe)."""
    return f"<pre>{BANNER}</pre>"


def session_start_message(
    session_id: str,
    model: str | None = None,
    effort: str = "low",
) -> str:
    """Starter card shown after /new, /clear and chat cleanup.

    Model line is compact: "model: claude-haiku-5.6 / low" where the suffix
    is the reasoning effort (low | medium | high).
    """
    model_line = (
        f"<code>{html_escape(model)}</code> / {effort}"
        if model
        else "not selected — /login, /models"
    )
    lines = [
        banner_html(),
        f"✦ <b>ASTRO TG</b> — new session <code>{session_id}</code>",
        f"✦ model: {model_line}",
        "✦ workspace: kept (<i>/sandbox reset</i> to wipe)",
    ]
    return "\n".join(lines)
