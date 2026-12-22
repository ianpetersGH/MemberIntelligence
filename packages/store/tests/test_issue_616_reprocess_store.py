"""Postgres proof for #616 S8 held raw-hit recovery idempotency."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import AnchorKind, PersonKind
from mip_contracts.ids import HitId, HouseholdId, PersonId
from mip_contracts.watch import AnchorIndexRow, RawHit
from mip_orchestrator.reprocess import HandoffScan, HeldEvidenceReprocessor
from mip_watch.service import classify_and_route, match_hit

NOW = datetime(2026, 9, 8, 20, 0, tzinfo=UTC)


@pytest.mark.postgres
def test_postgres_raw_recovery_apply_twice_keeps_one_match_event_and_timestamp(pg_store) -> None:
    household = HouseholdId("hh-616-pg-reprocess")
    person_id = PersonId("person-616-pg-reprocess")
    pg_store.create_household(household, "PG recovery")
    pg_store.add_person(
        Person(
            person_id=person_id,
            household_id=household,
            full_name="Recovery Person",
            kind=PersonKind.candidate,
        )
    )
    pg_store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=person_id,
                household_id=household,
                anchor_kind=AnchorKind.name_variant,
                value_normalized="recovery person",
                confirmed_at=date(2026, 9, 1),
            ),
            AnchorIndexRow(
                person_id=person_id,
                household_id=household,
                anchor_kind=AnchorKind.employer,
                value_normalized="recovery holdings",
                confirmed_at=date(2026, 9, 1),
            ),
        ]
    )
    hit = RawHit(
        hit_id=HitId("hit-616-pg-reprocess"),
        feed_id="held-feed",
        url="https://example.org/pg-recovery",
        title="Recovery Person appointed",
        body_snippet="Recovery Holdings announced an award",
        published_at=NOW,
        fetched_at=NOW,
        dnt_class=True,
        dedupe_hash="e" * 64,
    )
    pg_store.record_raw_hit(hit)
    missing = HandoffScan(None, False, "not configured")
    runner = HeldEvidenceReprocessor(
        store=pg_store,
        research_pass_factory=lambda _run: SimpleNamespace(),
        match_hit=match_hit,
        classify_and_route=classify_and_route,
        note_scan=missing,
        retrieval_scan=missing,
        clock=lambda: NOW,
    )

    first = runner.run(household=household)
    match_before = pg_store.matches_for_hit(hit.hit_id)
    audit_before = tuple(pg_store.audit)
    second = runner.run(household=household)

    assert first.json() == second.json()
    assert first.recovered == 1
    assert len(match_before) == 1
    assert match_before[0].household_id == household
    assert pg_store.matches_for_hit(hit.hit_id) == match_before
    assert len(pg_store.events_for_digest()) == 1
    assert tuple(pg_store.audit) == audit_before
