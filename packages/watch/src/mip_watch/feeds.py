"""Recorded RSS/Atom polling seam for the low-frequency watch loop."""

from __future__ import annotations

import hashlib
import importlib
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, cast

from mip_contracts.feed_parsing import (
    DEFAULT_FEED_LIMITS,
    FeedInputError,
    FeedLimits,
    ParsedFeed,
    check_feed_deadline,
    parse_feed,
    text_for,
)
from mip_contracts.ids import HitId
from mip_contracts.store import HealthEventWriter, WatchStore
from mip_contracts.watch import RawHit


class _WatchFeedStore(WatchStore, HealthEventWriter, Protocol):
    """The two store capabilities used by configured feed polling."""


class _WatchConfig(Protocol):
    watch: Any


class UnrecordedFeedRequest(RuntimeError):
    """A feed URL absent from the cassette; live fallback is deliberately impossible."""


class RecordedFeedTransport:
    def __init__(self, responses: dict[str, bytes | str]) -> None:
        self.responses = responses
        self.requests: list[str] = []

    def get(self, url: str) -> bytes:
        self.requests.append(url)
        if url not in self.responses:
            raise UnrecordedFeedRequest(f"unrecorded feed request: {url}")
        body = self.responses[url]
        return body.encode() if isinstance(body, str) else body


class RSSAtomPoller:
    """Generic RSS 2.0 / Atom reader; network ownership stays in the injected transport."""

    def __init__(
        self,
        *,
        feed_id: str,
        url: str,
        transport: RecordedFeedTransport,
        clock=lambda: datetime.now(tz=UTC),
        limits: FeedLimits = DEFAULT_FEED_LIMITS,
    ) -> None:
        self.feed_id = feed_id
        self.url = url
        self.transport = transport
        self.clock = clock
        self.limits = limits

    def poll(self) -> list[RawHit]:
        parsed = parse_feed(self.transport.get(self.url), limits=self.limits)
        hits = [self._hit(item, parsed) for item in parsed.items]
        check_feed_deadline(parsed)
        return hits

    def _hit(self, item: object, parsed: ParsedFeed) -> RawHit:
        title = _text(item, "title", parsed=parsed)
        url = _text(item, "link", parsed=parsed)
        if not url:
            link = cast(Any, item).find("{*}link")
            url = "" if link is None else str(link.attrib.get("href", ""))
        snippet = (
            _text(item, "description", parsed=parsed)
            or _text(item, "summary", parsed=parsed)
            or _text(item, "content", parsed=parsed)
        )
        published = _date(
            _text(item, "pubDate", parsed=parsed)
            or _text(item, "published", parsed=parsed)
            or _text(item, "updated", parsed=parsed)
        )
        upstream_event_id = (
            _text(item, "guid", parsed=parsed) or _text(item, "id", parsed=parsed) or url
        )
        if not upstream_event_id:
            upstream_event_id = hashlib.sha256(f"{title}\0{published}".encode()).hexdigest()
        revision_payload = f"{upstream_event_id}\0{title}\0{snippet}\0{published}\0{_text(item, 'updated', parsed=parsed)}"
        upstream_revision_id = hashlib.sha256(revision_payload.encode()).hexdigest()
        stable = f"{self.feed_id}\0{upstream_event_id}\0{upstream_revision_id}"
        digest = hashlib.sha256(stable.encode()).hexdigest()
        return RawHit(
            hit_id=HitId(f"hit-{digest[:16]}"),
            feed_id=self.feed_id,
            url=url,
            title=title,
            body_snippet=snippet,
            published_at=published,
            fetched_at=self.clock(),
            dedupe_hash=digest,
            upstream_event_id=upstream_event_id,
            upstream_revision_id=upstream_revision_id,
        )


def poll_configured_feeds(
    *, config: _WatchConfig, store: _WatchFeedStore, transport: RecordedFeedTransport
) -> int:
    """Instantiate pollers only by their config entry points and dedupe at store."""
    written = 0
    for feed in config.watch.feeds:
        module_name, attribute = feed.poller_entrypoint.split(":", 1)
        poller_cls = getattr(importlib.import_module(module_name), attribute)
        poller = poller_cls(feed_id=feed.feed_id, url=feed.url, transport=transport)
        try:
            hits = poller.poll()
        except FeedInputError as exc:
            store.record_health_event(
                component="watch",
                event_type="feed_degraded",
                source=feed.feed_id,
                error_type=type(exc).__name__,
                at=datetime.now(tz=UTC),
            )
            continue
        for hit in hits:
            written += bool(store.record_raw_hit(hit))
    return written


def _text(item: object, name: str, *, parsed: ParsedFeed) -> str:
    return text_for(item, name, parsed=parsed)


def _date(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


__all__ = [
    "RSSAtomPoller",
    "RecordedFeedTransport",
    "UnrecordedFeedRequest",
    "FeedInputError",
    "FeedLimits",
    "poll_configured_feeds",
]
