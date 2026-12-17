"""
Turn time for memory writes and reads.

decode() and encode() take an optional ``timestamp`` (when the turn happened). It is
held in a ContextVar for the duration of the call, so the LLM ops can date what they
write ("[8 May 2023] Adopted a beagle called Rex") and tell the model what "today" is,
without threading a parameter through every function. When no timestamp is passed,
the current time is used, so memories written by live apps are dated too.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Iterator, List, Optional, Union

_turn_time: ContextVar[Optional[datetime]] = ContextVar("_hippomem_turn_time", default=None)

_STAMP = re.compile(r"^\s*\[[^\]]{4,40}\]\s")

TimestampLike = Union[datetime, str, None]


def coerce(ts: TimestampLike) -> Optional[datetime]:
    """Accept a datetime or an ISO 8601 string; naive values are treated as UTC."""
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


@contextmanager
def turn_time(ts: TimestampLike) -> Iterator[datetime]:
    """Set the turn time for the duration of a decode/encode call (defaults to now)."""
    value = coerce(ts) or datetime.now(timezone.utc)
    token = _turn_time.set(value)
    try:
        yield value
    finally:
        _turn_time.reset(token)


def current() -> Optional[datetime]:
    return _turn_time.get()


def label(ts: Optional[datetime] = None) -> str:
    """Human-readable date, e.g. '8 May 2023'. Empty if no turn time is set."""
    ts = ts or current()
    if ts is None:
        return ""
    return f"{ts.day} {ts.strftime('%B %Y')}"


def is_stamped(text: str) -> bool:
    return bool(_STAMP.match(text or ""))


def unstamped(text: str) -> str:
    """Text without its leading date prefix, for comparing facts recorded on different days."""
    return _STAMP.sub("", text or "", count=1).strip()


def stamp(text: Optional[str]) -> Optional[str]:
    """Prefix text with the turn date, '[8 May 2023] ...', unless it already has one."""
    if not text or not text.strip():
        return text
    day = label()
    if not day or is_stamped(text):
        return text
    return f"[{day}] {text.strip()}"


def stamp_all(items: Optional[List[str]]) -> List[str]:
    return [stamp(i) for i in (items or []) if i]


def prompt_note() -> str:
    """Line added to memory-writing prompts so relative times become absolute dates."""
    day = label()
    if not day:
        return ""
    return (
        f"\n\nThis turn took place on {day}. Each saved statement is automatically prefixed with "
        f"this date. If the turn mentions a relative time (\"yesterday\", \"last week\", \"next month\", "
        f"\"two years ago\"), write the absolute date or period it refers to, worked out from {day}."
    )
