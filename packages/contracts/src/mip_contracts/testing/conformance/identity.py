# ruff: noqa: F401, F403, F405, F811
"""Identity conformance checks for the split store surface."""

from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from ._shared import _fact_by_id, _seeded


def check_identity_source_records_and_decisions_round_trip(factory: StoreFactory) -> None:
    """Phase 7.4: source linkage is immutable and attach evidence survives both stores."""
    store, household = _seeded(factory)
    person = Person(
        person_id=PersonId("person-identity-conformance"),
        household_id=household,
        full_name="Identity Example",
        kind="candidate",  # type: ignore[arg-type] -- Pydantic validates frozen enum strings
    )
    store.add_person(person)
    ref = SourceRecordRef(
        source_kind="manual_seed",  # type: ignore[arg-type] -- frozen enum accepts its wire value
        upstream_id="conformance-source",
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint="a" * 64,
    )
    store.record_source_ref(person.person_id, ref)
    store.record_source_ref(
        person.person_id,
        ref.model_copy(update={"observed_at": datetime(2026, 8, 5, tzinfo=UTC)}),
    )
    assert store.person_for_source(ref.source_kind, ref.upstream_id) == person.person_id
    assert store.source_refs_for(person.person_id) == [ref]
    changed = ref.model_copy(update={"payload_fingerprint": "b" * 64})
    with raises(SourceRecordImmutable, "the source link cannot be silently overwritten"):
        store.record_source_ref(person.person_id, changed)
    assert store.source_refs_for(person.person_id) == [ref]
    decision = MergeDecision(
        person_id=person.person_id,
        attached_source=changed,
        method="exact_source_id",  # type: ignore[arg-type]
        compared_fields={"age_band": ("40s", "50s")},
        decided_at=datetime(2026, 8, 5, tzinfo=UTC),
        decided_by="system",
    )
    store.record_merge_decision(decision)
    later = decision.model_copy(
        update={
            "attached_source": changed.model_copy(update={"payload_fingerprint": "c" * 64}),
        }
    )
    store.record_merge_decision(later)
    assert store.merge_decisions_for(person.person_id) == [decision, later]


def check_identity_holds_round_trip(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    existing = Person(
        person_id=PersonId("person-identity-existing"),
        household_id=household,
        full_name="Casey A. Example",
        kind="candidate",  # type: ignore[arg-type]
    )
    incoming = Person(
        person_id=PersonId("person-identity-incoming"),
        household_id=household,
        full_name="Casey B. Example",
        kind="candidate",  # type: ignore[arg-type]
    )
    store.add_person(existing)
    store.add_person(incoming)
    hold = IdentityHold(
        hold_id="hold-conformance",
        existing_person_id=existing.person_id,
        incoming_person_id=incoming.person_id,
        conflicting_fields={"middle_name_or_initial": ("a", "b")},
        created_at=datetime(2026, 8, 4, tzinfo=UTC),
    )
    store.record_identity_hold(hold)
    assert store.open_identity_holds() == [hold]


__all__ = [
    "check_identity_source_records_and_decisions_round_trip",
    "check_identity_holds_round_trip",
]
