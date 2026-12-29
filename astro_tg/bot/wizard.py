"""Per-chat text wizard state machine with a 10-minute timeout (PLAN §6.4).

Wizards are numbered TEXT lists — no inline or reply keyboards.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

WIZARD_TIMEOUT = 600.0  # seconds


@dataclass
class Wizard:
    kind: str  # "login" | "logout" | "models"
    state: str  # step name within the kind
    data: dict[str, Any] = field(default_factory=dict)
    deadline: float = 0.0


class WizardManager:
    """One active wizard per chat; expired wizards are dropped on access."""

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._active: dict[int, Wizard] = {}

    def start(self, chat_id: int, kind: str, state: str, **data: Any) -> Wizard:
        wizard = Wizard(kind=kind, state=state, data=dict(data))
        self._active[chat_id] = wizard
        self.touch(wizard)
        return wizard

    def get(self, chat_id: int, kind: str | None = None) -> Wizard | None:
        """Active wizard of *kind* (any kind if None); None if absent or expired."""
        wizard = self._active.get(chat_id)
        if wizard is None:
            return None
        if wizard.deadline <= self._now():
            del self._active[chat_id]
            return None
        if kind is not None and wizard.kind != kind:
            return None
        return wizard

    def touch(self, wizard: Wizard) -> None:
        """Reset the wizard's timeout clock (called on each step)."""
        wizard.deadline = self._now() + WIZARD_TIMEOUT

    def finish(self, chat_id: int) -> None:
        self._active.pop(chat_id, None)

    def cancel(self, chat_id: int) -> Wizard | None:
        """Abort the active wizard; returns it (or None if there was none)."""
        return self._active.pop(chat_id, None)


def parse_choice(text: str) -> int | None:
    """Parse a wizard menu answer: a plain 1-based number, or None."""
    stripped = text.strip()
    return int(stripped) if stripped.isdigit() else None
