"""Logging setup with secret redaction."""

from __future__ import annotations

import logging
import re

# Patterns whose matching values must never reach the logs.
_REDACT_PATTERNS = [
    re.compile(r"(bot\d{6,}:[A-Za-z0-9_-]{30,})"),  # Telegram bot token
    re.compile(r"(sk-[A-Za-z0-9_-]{20,})"),  # OpenAI-style keys
    re.compile(r"(oc_sk_[A-Za-z0-9_-]{20,})"),  # OpenCode keys
    re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{20,}", re.IGNORECASE),
]

# Name of the Ssh private key material just in case it leaks into a message
_REDACT_PATTERNS.append(re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----)"))


def redact(text: str) -> str:
    """Replace anything that looks like a credential with a placeholder."""
    for pattern in _REDACT_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            try:
                record.msg = redact(str(record.msg))
                record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
            except Exception:  # noqa: BLE001 - redaction must never break logging
                record.msg = "[unredactable message]"
        else:
            record.msg = redact(str(record.msg))
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    handler.addFilter(RedactingFilter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level, logging.INFO))
    # aiogram is chatty at INFO
    logging.getLogger("aiogram").setLevel(logging.WARNING)
