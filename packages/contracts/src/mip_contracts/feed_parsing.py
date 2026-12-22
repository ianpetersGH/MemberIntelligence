"""Shared bounded, defused XML parsing for recorded and approved feed adapters."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from .errors import MipError


class FeedInputError(MipError):
    """A feed was rejected before it could become a domain hit."""


class FeedUnavailable(FeedInputError):
    """A named feed could not be used for this poll without exposing control-plane types."""

    def __init__(self, feed_id: str, reason: str) -> None:
        if not feed_id.strip():
            raise ValueError("feed-unavailable errors require an exact non-empty feed_id")
        self.feed_id = feed_id
        self.reason = reason
        super().__init__(f"feed {feed_id!r} unavailable: {reason}")


class FeedXMLRejected(FeedInputError):
    """The XML is malformed or uses a forbidden XML feature."""


class FeedPayloadTooLarge(FeedInputError):
    """The raw feed exceeded its byte ceiling."""


class FeedItemCountExceeded(FeedInputError):
    """The feed contained more items than the configured ceiling."""


class FeedTextTooLong(FeedInputError):
    """One XML text field exceeded its configured character ceiling."""


class FeedProcessingTimeout(FeedInputError):
    """Parsing and item processing exceeded the wall-clock ceiling."""


@dataclass(frozen=True)
class FeedLimits:
    max_payload_bytes: int = 5 * 1024 * 1024
    max_items: int = 500
    max_text_length: int = 10_000
    max_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.max_payload_bytes <= 0 or self.max_items <= 0 or self.max_text_length <= 0:
            raise ValueError("feed ceilings must be positive")
        if self.max_seconds <= 0:
            raise ValueError("feed max_seconds must be positive")


@dataclass(frozen=True)
class ParsedFeed:
    root: Any
    items: tuple[Any, ...]
    deadline: float
    limits: FeedLimits


DEFAULT_FEED_LIMITS = FeedLimits()


def parse_feed(payload: bytes, *, limits: FeedLimits = DEFAULT_FEED_LIMITS) -> ParsedFeed:
    """Parse a bounded RSS/Atom payload and return its bounded item view."""
    started = time.monotonic()
    if len(payload) > limits.max_payload_bytes:
        raise FeedPayloadTooLarge(
            f"feed payload is {len(payload)} bytes; limit is {limits.max_payload_bytes}"
        )
    try:
        root = ElementTree.fromstring(payload)
    except (DefusedXmlException, ElementTree.ParseError, TypeError, ValueError) as exc:
        raise FeedXMLRejected("feed XML was rejected") from exc

    items = tuple(root.findall(".//item") or root.findall("{*}entry"))
    if len(items) > limits.max_items:
        raise FeedItemCountExceeded(
            f"feed contains {len(items)} items; limit is {limits.max_items}"
        )
    for element in root.iter():
        if element.text is not None:
            enforce_text_length(element.text, field=element.tag, limits=limits)
        if element.tail is not None:
            enforce_text_length(element.tail, field=f"{element.tag}:tail", limits=limits)
        for name, value in element.attrib.items():
            enforce_text_length(value, field=f"{element.tag}@{name}", limits=limits)

    parsed = ParsedFeed(
        root=root,
        items=items,
        deadline=started + limits.max_seconds,
        limits=limits,
    )
    check_feed_deadline(parsed)
    return parsed


def enforce_text_length(value: str, *, field: str, limits: FeedLimits) -> str:
    if len(value) > limits.max_text_length:
        raise FeedTextTooLong(
            f"feed field {field!r} is {len(value)} characters; limit is {limits.max_text_length}"
        )
    return value


def text_for(element: Any, name: str, *, parsed: ParsedFeed) -> str:
    """Read one RSS/Atom field and apply the shared text and time ceilings."""
    check_feed_deadline(parsed)
    node = element.find(name)
    if node is None:
        node = element.find(f"{{*}}{name}")
    if node is None or node.text is None:
        return ""
    return enforce_text_length(node.text, field=name, limits=parsed.limits).strip()


def check_feed_deadline(parsed: ParsedFeed) -> None:
    if time.monotonic() > parsed.deadline:
        raise FeedProcessingTimeout(
            f"feed parsing and processing exceeded {parsed.limits.max_seconds:g} seconds"
        )


__all__ = [
    "DEFAULT_FEED_LIMITS",
    "FeedInputError",
    "FeedUnavailable",
    "FeedItemCountExceeded",
    "FeedLimits",
    "FeedPayloadTooLarge",
    "FeedProcessingTimeout",
    "FeedTextTooLong",
    "FeedXMLRejected",
    "ParsedFeed",
    "check_feed_deadline",
    "enforce_text_length",
    "parse_feed",
    "text_for",
]
