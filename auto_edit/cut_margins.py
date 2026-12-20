"""How much air the cut leaves around speech, and the shortest pause it removes.

A kept segment starts exactly where Whisper says the first word starts, and
Whisper is often a hair late on the onset (a soft "s", "f", "p"), so a cut
right there clips the head of the word. The margins hand back a little audio
on each side; the minimum pause keeps the short breaths between words, so the
edit doesn't sound chopped.

Each value comes from an environment variable (filled from the app's
Configurações → Cortes by `settings.env_from_settings`) and is clamped to its
range: a typo never turns into a 30s pad or a negative cut.
"""
from __future__ import annotations

import os

# name: (environment variable, default, minimum, maximum) — seconds.
LIMITS: dict[str, tuple[str, float, float, float]] = {
    "pad_before": ("AUTO_EDIT_START_PADDING", 0.1, 0.0, 1.0),
    "pad_after": ("AUTO_EDIT_END_PADDING", 0.2, 0.0, 1.0),
    "min_silence": ("AUTO_EDIT_MIN_SILENCE", 0.0, 0.0, 3.0),
}


def clamp(name: str, value) -> float:
    """`value` as seconds inside the range of `name` (the default if unreadable)."""
    _, default, low, high = LIMITS[name]
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    if seconds != seconds:  # NaN
        return default
    return round(min(high, max(low, seconds)), 3)


def get(name: str) -> float:
    var, default, _, _ = LIMITS[name]
    raw = os.environ.get(var)
    return default if raw in (None, "") else clamp(name, raw)


def pad_before() -> float:
    return get("pad_before")


def pad_after() -> float:
    return get("pad_after")


def min_silence() -> float:
    return get("min_silence")
