"""Recorded incident-feed adapters. Live source approval is intentionally separate."""

from __future__ import annotations

import hashlib
import importlib
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, cast

from defusedxml import ElementTree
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
from mip_contracts.watch import IncidentLocation, RawHit


class UnrecordedIncidentFeedRequest(RuntimeError):
    """Raised rather than making an unapproved network request."""


class RecordedIncidentTransport:
    def __init__(self, responses: dict[str, bytes | str]) -> None:
        self.responses = responses
        self.requests: list[str] = []

    def get(self, url: str) -> bytes:
        self.requests.append(url)
        if url not in self.responses:
            raise UnrecordedIncidentFeedRequest(f"unrecorded incident-feed request: {url}")
        body = self.responses[url]
        return body.encode() if isinstance(body, str) else body


class IncidentPoller(Protocol):
    feed_id: str

    def poll(self) -> list[RawHit]: ...


class IncidentPollerFactory(Protocol):
    def __call__(
        self, *, feed_id: str, url: str, transport: RecordedIncidentTransport
    ) -> IncidentPoller: ...


class RSSAtomIncidentPoller:
    def __init__(
        self,
        *,
        feed_id: str,
        url: str,
        transport: RecordedIncidentTransport,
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
        digest = hashlib.sha256(
            f"{self.feed_id}\0{upstream_event_id}\0{upstream_revision_id}".encode()
        ).hexdigest()
        return RawHit(
            hit_id=HitId(f"incident-{digest[:16]}"),
            feed_id=self.feed_id,
            url=url,
            title=title,
            body_snippet=snippet,
            published_at=published,
            fetched_at=self.clock(),
            incident_location=_incident_location(item, parsed=parsed),
            dedupe_hash=digest,
            upstream_event_id=upstream_event_id,
            upstream_revision_id=upstream_revision_id,
        )


def build_configured_pollers(
    *,
    config: object,
    transport: RecordedIncidentTransport,
) -> list[IncidentPoller]:
    """Build config-named adapters with a recorded transport injected.

    No production feed URL is shipped.  A later approved transport can be selected at the
    composition boundary without teaching this package how to make an unrecorded request.
    """
    feeds = getattr(config, "feeds", ())
    pollers: list[IncidentPoller] = []
    for feed in feeds:
        poller_cls = _load_entrypoint(feed.poller_entrypoint)
        pollers.append(poller_cls(feed_id=feed.feed_id, url=feed.url, transport=transport))
    return pollers


def _text(item: object, name: str, *, parsed: ParsedFeed) -> str:
    return text_for(item, name, parsed=parsed)


def _date(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        value = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _incident_location(item: ElementTree.Element, *, parsed: ParsedFeed) -> IncidentLocation | None:
    """Read standard GeoRSS coordinates when an approved feed supplies them.

    A location-free item stays a valid raw hit but cannot meet the auto-push policy. This
    keeps the RSS adapter from inventing a location from a municipality name (F6.4).
    """
    raw_point = _text(item, "point", parsed=parsed)
    if raw_point:
        values = raw_point.replace(",", " ").split()
        if len(values) >= 2:
            try:
                return IncidentLocation(latitude=float(values[0]), longitude=float(values[1]))
            except ValueError:
                return None
    latitude = _text(item, "lat", parsed=parsed)
    longitude = _text(item, "long", parsed=parsed)
    if not latitude or not longitude:
        return None
    try:
        return IncidentLocation(latitude=float(latitude), longitude=float(longitude))
    except ValueError:
        return None


def _load_entrypoint(reference: str) -> IncidentPollerFactory:
    module_name, separator, attribute = reference.partition(":")
    if not separator or not module_name or not attribute:
        raise ValueError(f"entry point must be module:attribute, got {reference!r}")
    return cast(IncidentPollerFactory, getattr(importlib.import_module(module_name), attribute))


__all__ = [
    "IncidentPoller",
    "build_configured_pollers",
    "RSSAtomIncidentPoller",
    "RecordedIncidentTransport",
    "UnrecordedIncidentFeedRequest",
    "FeedInputError",
    "FeedLimits",
]
