"""Spinner verbs for the placeholder message (PLAN §15 Phase 4).

Space/cosmos themed gerunds shown while the model is thinking; the
placeholder animates a star prefix (·, ✧, ✦, ✧) and picks a fresh verb
after each full star cycle. No emoji — only these characters.
"""

from __future__ import annotations

import random

SPINNER_VERBS: list[str] = [
    "Orbiting",
    "Slingshotting",
    "Triangulating",
    "Calibrating",
    "Vectoring",
    "Gravitating",
    "Ionizing",
    "Quantumizing",
    "Warping",
    "Resonating",
    "Nebulizing",
    "Constellating",
    "Eclipsing",
    "Stargazing",
    "Pulsing",
    "Polarizing",
    "Docking",
    "Deorbiting",
    "Cruising",
    "Drifting",
    "Dodging asteroids",
    "Checking oxygen",
    "Ignoring gravity",
    "Scanning dark matter",
    "Rebooting thrusters",
    "Consulting star charts",
]

# Star animation frames cycled in front of the verb, in this exact order.
STAR_FRAMES: list[str] = ["·", "✧", "✦", "✧"]


def random_spinner() -> str:
    """A random spinner verb with the ellipsis character, e.g. "Orbiting…"."""
    return f"{random.choice(SPINNER_VERBS)}…"


def star_frames() -> list[str]:
    """The star prefix frames: ·, ✧, ✦, ✧ (then back to ·)."""
    return list(STAR_FRAMES)
