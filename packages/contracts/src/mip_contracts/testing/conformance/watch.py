# ruff: noqa: F401, F403, F405, F811
"""Watch conformance checks for the split store surface."""

from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from ._shared import _fact_by_id, _seeded


def check_dial_writes_round_trip_with_reason(factory: StoreFactory) -> None:
    """Phase 4.6: both store implementations carry value, reason, and timestamp."""
    store, _ = _seeded(factory)
    store.set("surfacing_bar", 0.15, "thin output window")
    row = store.get("surfacing_bar")
    assert row is not None
    assert row.value == 0.15
    assert row.reason == "thin output window"
    assert row.set_at is not None
    with raises(ValueError):
        store.set("surfacing_bar", 0.10, "")


def check_anchor_index_replacement_round_trips(factory: StoreFactory) -> None:
    """Phase 4.5: both stores replace the index and preserve anchor dates."""
    store = factory()
    person = Person(
        person_id=PersonId("person-anchor-conformance"),
        household_id=HH,
        full_name="Synthetic Anchor",
        kind=PersonKind.member,
    )
    store.create_household(HH, "Conformance Household", people=[person])
    row = AnchorIndexRow(
        person_id=person.person_id,
        anchor_kind="employer",
        value_normalized="synthetic labs",
        as_of=date(2026, 1, 2),
        confirmed_at=date(2026, 1, 3),
    )
    stamp = store.replace_anchor_index([row])
    rows, read_stamp = store.read_anchor_index()
    assert rows == [row]
    assert read_stamp == stamp
    assert stamp.anchor_count == stamp.folio_count == 1


def check_retired_dnt_class_does_not_block_raw_hits_or_events(factory: StoreFactory) -> None:
    """D33/W01: retention metadata cannot veto otherwise valid store writes."""
    store = factory()
    person = Person(
        person_id=PersonId("person-retired-dnt-conformance"),
        household_id=HH,
        full_name="Retired DNT Conformance",
        kind=PersonKind.candidate,
    )
    store.create_household(HH, "Retired DNT household", people=[person])
    now = datetime(2026, 9, 8, 12, tzinfo=UTC)
    hit = RawHit(
        hit_id="hit-retired-dnt-conformance",
        feed_id="conformance",
        url="https://example.test/retired-dnt",
        title="Ordinary retained item",
        fetched_at=now,
        dnt_class=True,
        dedupe_hash="d" * 64,
    )
    assert store.record_raw_hit(hit) is True
    assert store.record_raw_hit(hit) is False

    event = WatchEvent(
        person_id=person.person_id,
        kind="awareness",
        sensitivity=Sensitivity.dnt,
        occurred_at=now,
        summary="Retired classification is ordinary evidence metadata",
    )
    event_id = store.record(event)
    assert any(row.event_id == event_id for row in store.events_for_digest())


__all__ = [
    "check_anchor_index_replacement_round_trips",
    "check_dial_writes_round_trip_with_reason",
    "check_retired_dnt_class_does_not_block_raw_hits_or_events",
]
