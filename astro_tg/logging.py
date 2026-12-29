"""Logging setup with secret redaction."""

from __future__ import annotations

import logging
import re

# Patterns whose matching values must never reach the logs.
_REDACT_PATTERNS = [
    re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{30,}"),  # Telegram bot token (bot-prefixed)
    # Raw Telegram token without the "bot" prefix: <id>:<hash>
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_\-]{30,}\b"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),  # OpenAI-style keys
    re.compile(r"oc_sk_[A-Za-z0-9_-]{20,}"),  # OpenCode keys
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),  # Google API keys
    re.compile(r"xai-[0-9A-Za-z_\-]{20,}"),  # xAI keys
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}", re.IGNORECASE),
    re.compile(r"x-goog-api-key:?\s*\S+", re.IGNORECASE),
    re.compile(r"x-api-key:?\s*\S+", re.IGNORECASE),
    # Private key material just in case it leaks into a message
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]


def redact(text: str) -> str:
    """Replace anything that looks like a credential with a placeholder."""
    for pattern in _REDACT_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def _redact_args(args: object) -> object:
    """Redact string args; dict args (named %-placeholders) are redacted by value."""
    if isinstance(args, dict):
        return {k: redact(v) if isinstance(v, str) else v for k, v in args.items()}
    if args:
        return tuple(redact(a) if isinstance(a, str) else a for a in args)  # type: ignore[union-attr]
    return args


class RedactingFormatter(logging.Formatter):
    """Redacts the FULL formatted record — message, args AND tracebacks.

    The record is also redacted IN PLACE (msg, args, exc_text): a second,
    plain handler on the same logger would otherwise format the cached
    exc_text and leak the secret that way.
    """

    def format(self, record: logging.LogRecord) -> str:
        try:
            record.args = _redact_args(record.args)
            if isinstance(record.msg, str):
                record.msg = redact(record.msg)
            out = redact(super().format(record))
            # super().format() caches the traceback text on the record;
            # redact it in place so later (plain) formatters stay safe
            if record.exc_text:
                record.exc_text = redact(record.exc_text)
            return out
        except Exception:  # noqa: BLE001 - redaction must never break logging
            return "[unredactable message]"


class RedactingFilter(logging.Filter):
    """Compat filter: redacts msg/args in place for handlers with plain formatters."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.args = _redact_args(record.args)
            if isinstance(record.msg, str):
                record.msg = redact(record.msg)
        except Exception:  # noqa: BLE001, S110 - redaction must never break logging
            pass
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        RedactingFormatter(
            "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
        )
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level, logging.INFO))
    # aiogram is chatty at INFO
    logging.getLogger("aiogram").setLevel(logging.WARNING)
