import pytest

from mip_contracts.config import AppConfig, WatchConfig, WatchFeedConfig
from mip_contracts.feed_parsing import (
    FeedItemCountExceeded,
    FeedLimits,
    FeedPayloadTooLarge,
    FeedTextTooLong,
    FeedXMLRejected,
)
from mip_contracts.testing import InMemoryStore
from mip_watch.feeds import RecordedFeedTransport, RSSAtomPoller, poll_configured_feeds

URL = "https://example.test/feed.xml"
BAD_URL = "https://example.test/bad-feed.xml"


def _poll(payload: bytes, *, limits: FeedLimits | None = None) -> RSSAtomPoller:
    return RSSAtomPoller(
        feed_id="fixture",
        url=URL,
        transport=RecordedFeedTransport({URL: payload}),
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


def test_a_rejected_feed_degrades_and_the_daemon_continues() -> None:
    bad = b"<rss><channel><item><title>" + b"x" * 10001 + b"</title></item></channel></rss>"
    good = b"<rss><channel><item><title>Valid</title><link>https://news.test/1</link></item></channel></rss>"
    config = AppConfig(
        watch=WatchConfig(
            feeds=[
                WatchFeedConfig(feed_id="bad", url=BAD_URL),
                WatchFeedConfig(feed_id="good", url=URL),
            ]
        )
    )
    store = InMemoryStore()
    transport = RecordedFeedTransport({BAD_URL: bad, URL: good})
    assert poll_configured_feeds(config=config, store=store, transport=transport) == 1
    assert len(store.raw_hits) == 1
    assert store.health_events[-1]["event_type"] == "feed_degraded"
