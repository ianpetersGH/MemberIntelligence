from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

from mip_contracts.feed_parsing import (
    FeedItemCountExceeded,
    FeedLimits,
    FeedPayloadTooLarge,
    FeedTextTooLong,
    FeedXMLRejected,
)
from mip_contracts.testing import InMemoryStore
from mip_fastlane import FastlaneService
from mip_fastlane.feeds import RecordedIncidentTransport, RSSAtomIncidentPoller

URL = "https://example.test/incidents.xml"
NOW = datetime(2026, 8, 4, 12, tzinfo=UTC)


def _poll(payload: bytes, *, limits: FeedLimits | None = None) -> RSSAtomIncidentPoller:
    return RSSAtomIncidentPoller(
        feed_id="fixture",
        url=URL,
        transport=RecordedIncidentTransport({URL: payload}),
        clock=lambda: NOW,
        limits=limits or FeedLimits(),
    )


def test_entity_expansion_bomb_is_rejected() -> None:
    payload = b"""<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;"><!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">]><rss><channel><item><title>&lol2;</title></item></channel></rss>"""
    with pytest.raises(FeedXMLRejected):
        _poll(payload).poll()


def test_external_entity_is_rejected() -> None:
    payload = b"""<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel><item><title>&xxe;</title></item></channel></rss>"""
    with pytest.raises(FeedXMLRejected):
        _poll(payload).poll()


def test_oversized_payload_item_count_and_text_are_each_rejected_with_distinct_errors() -> None:
    with pytest.raises(FeedPayloadTooLarge):
        _poll(b"<rss>" + b"x" * 20, limits=FeedLimits(max_payload_bytes=10)).poll()
    many = b"<rss><channel>" + b"<item><title>x</title></item>" * 3 + b"</channel></rss>"
    with pytest.raises(FeedItemCountExceeded):
        _poll(many, limits=FeedLimits(max_items=2)).poll()
    text = b"<rss><channel><item><title>12345</title></item></channel></rss>"
    with pytest.raises(FeedTextTooLong):
        _poll(text, limits=FeedLimits(max_text_length=4)).poll()


@dataclass
class _Poller:
    payload: bytes
    feed_id: str

    def poll(self):
        return _poll(self.payload).poll()


def test_a_rejected_feed_degrades_and_the_daemon_continues() -> None:
    bad = b"<rss><channel><item><title>" + b"x" * 10001 + b"</title></item></channel></rss>"
    good = b"<rss><channel><item><title>Valid</title><link>https://news.test/1</link></item></channel></rss>"
    store = InMemoryStore()
    service = FastlaneService(
        store=store,
        pollers=[_Poller(bad, "bad"), _Poller(good, "good")],
        delivery_factory=lambda: None,
        recipient="operator@example.test",
        alert_gate=lambda _doc: [],
        clock=lambda: NOW,
    )
    report = service.run_once()
    assert report.polled == 1
    assert store.health_events[-1]["event_type"] == "feed_degraded"
    assert store.health_events[-1]["source"] == "bad"
    assert len(store.raw_hits) == 1
