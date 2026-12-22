"""Small, shared UTC boundary helpers."""

from __future__ import annotations

from datetime import UTC, date, datetime


def require_aware(value: datetime) -> datetime:
    """Return ``value`` only when it carries a usable timezone offset."""
    if not isinstance(value, datetime):
        raise TypeError(f"expected datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value


def to_utc(value: datetime) -> datetime:
    """Convert an aware datetime to UTC without changing the represented instant."""
    return require_aware(value).astimezone(UTC)


def utc_today() -> date:
    """Return today's date according to UTC, never the host's local timezone."""
    return datetime.now(tz=UTC).date()


def parse_client_datetime(value: str) -> datetime:
    """Parse an ISO-8601 client timestamp and return it normalized to UTC."""
    if not isinstance(value, str):
        raise TypeError(f"expected ISO-8601 datetime text, got {type(value).__name__}")
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError("datetime must be valid ISO-8601 text") from exc
    return to_utc(parsed)


__all__ = ["parse_client_datetime", "require_aware", "to_utc", "utc_today"]
