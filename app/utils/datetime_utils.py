"""Date and time helpers that give an LLM a sense of "now" and of how old a message is.

Self-contained on purpose: no app imports, no settings, no I/O. Import the three public helpers anywhere a prompt
needs a timestamp. Everything is normalised to UTC, because that is the only timezone the request carries.
"""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> datetime:
    """Current moment, always timezone-aware and in UTC."""
    return datetime.now(timezone.utc)


def parse_timestamp(value: str | datetime | None) -> datetime | None:
    """ISO-8601 text (a trailing 'Z' is accepted) as an aware UTC datetime; None when it cannot be read.

    A naive datetime or timestamp is assumed to be UTC, which is what the Unique API returns.
    """
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def relative_age(moment: datetime, *, now: datetime | None = None) -> str:
    """How long ago `moment` was, in words: "just now", "3 hours ago", "12 days ago"."""
    seconds = int(((now or utc_now()) - moment).total_seconds())
    for unit, length in (("day", 86400), ("hour", 3600), ("minute", 60)):
        count = seconds // length
        if count >= 1:
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    return "just now"


def format_timestamp(value: str | datetime | None, *, now: datetime | None = None) -> str:
    """A timestamp as "2026-11-14 09:12 UTC, 2 days ago"; empty string when `value` cannot be read.

    An empty result lets callers drop the timestamp instead of printing a wrong or misleading one.
    """
    moment = parse_timestamp(value)
    if moment is None:
        return ""
    return f"{moment:%Y-%m-%d %H:%M} UTC, {relative_age(moment, now=now)}"


def current_datetime_line(now: datetime | None = None) -> str:
    """"Now" for a prompt: "Monday, 16 November 2026, 14:32 UTC (ISO date 2026-11-16)"."""
    moment = (now or utc_now()).astimezone(timezone.utc)
    return f"{moment:%A, %d %B %Y, %H:%M} UTC (ISO date {moment:%Y-%m-%d})"
