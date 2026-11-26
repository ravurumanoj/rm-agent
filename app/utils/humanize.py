"""Plain-language formatting of numbers and lists for text an end user reads.

Self-contained on purpose: stdlib only, no app imports, so it can be reused as is.
"""

from __future__ import annotations

from typing import Sequence

_SCALES = ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K"))


def compact_number(value: int | float) -> str:
    """A number at a glance: 840 -> "840", 1234 -> "1.2K", 45000 -> "45K", 2_400_000 -> "2.4M".

    One decimal below ten of a unit ("1.2K"), none above it ("45K"), so the scale reads instantly.
    """
    number = abs(float(value))
    sign = "-" if value < 0 else ""
    for divisor, suffix in _SCALES:
        if number >= divisor:
            scaled = number / divisor
            text = f"{scaled:.1f}".rstrip("0").rstrip(".") if scaled < 10 else f"{scaled:.0f}"
            return f"{sign}{text}{suffix}"
    return f"{sign}{number:.0f}"


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    """Count with its noun: "1 source", "3 sources". Pass plural_form for irregular words."""
    return f"{count} {singular if count == 1 else (plural_form or f'{singular}s')}"


def duration_phrase(seconds: float) -> str:
    """A time span in words: 300 -> "5 minutes", 60 -> "1 minute", 90 -> "90 seconds"."""
    whole = round(seconds)
    if whole >= 60 and whole % 60 == 0:
        return plural(whole // 60, "minute")
    return plural(whole, "second")


def join_items(items: Sequence[str], *, conjunction: str = "and") -> str:
    """["a"] -> "a"; ["a", "b"] -> "a and b"; ["a", "b", "c"] -> "a, b and c". Empty gives ""."""
    kept = [item for item in items if item]
    if len(kept) <= 1:
        return kept[0] if kept else ""
    return f"{', '.join(kept[:-1])} {conjunction} {kept[-1]}"
