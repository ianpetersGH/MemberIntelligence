"""Frozen Phase 7.5 identity adversarial matrix.

The fixture names intentionally describe the operational failure mode, rather than an
implementation detail: these are the cases future resolver changes must continue to pass.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from pathlib import Path

import yaml

from mip_contracts.domain import NewFact
from mip_contracts.enums import (
    DateStatus,
    IdentitySourceKind,
    PersonKind,
    ResolvedBy,
    SlotState,
    SourceKind,
)
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.testing import InMemoryStore
from mip_ingest.identity import resolve_person

NOW = datetime(2026, 8, 4, tzinfo=UTC)
FIXTURES = Path(__file__).parent / "fixtures" / "identity"

FROZEN_CASES = (
    "same name same municipality two real people never blend",
    "sparse evidence attaches evidence",
    "renamed stable source stays one person",
    "moved stable source stays one person",
    "spouse across all connectors deed EDGAR DOS",
    "source id conflict fingerprint updated merge decision",
    "household split preserves provenance",
    "household merge preserves provenance",
    "overlapping deed manual source unifies via candidate",
)


def _ref(kind: IdentitySourceKind, upstream: str, payload: str) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind=kind,
        upstream_id=upstream,
        observed_at=NOW,
        payload_fingerprint=hashlib.sha256(payload.encode()).hexdigest(),
    )


def _fixture(name: str) -> dict:
    return yaml.safe_load((FIXTURES / name).read_text())


def _fixture_ref(source: str, *, payload: str) -> SourceRecordRef:
    source_kind, upstream = source.split(":", maxsplit=1)
    return _ref(IdentitySourceKind(source_kind), upstream, payload)


def _fact(store: InMemoryStore, person_id: PersonId, household_id: HouseholdId, category: str):
    return store.append(
        NewFact(
            household_id=household_id,
            person_id=person_id,
            category=category,
            body={"value": category},
            source_kind=SourceKind.operator_seed,
            source_ref="matrix",
            confidence=0.9,
            source_date=date(2026, 8, 4),
            date_status=DateStatus.dated,
            created_by="matrix",
        )
    )


def _resolve(
    store: InMemoryStore,
    ref: SourceRecordRef,
    name: str,
    *,
    spouse: str | None = None,
    municipality: str = "Alderbrook, NY",
    household: HouseholdId | None = None,
):
    return resolve_person(
        store,
        ref=ref,
        full_name=name,
        municipality=municipality,
        age_band="unknown",
        spouse_name=spouse,
        kind=PersonKind.candidate,
        label=f"{name} household",
        applicable={spec.slot_name for spec in store.inventory},
        new_household=household,
    )


def test_same_name_same_municipality_two_real_people_never_blend() -> None:
    store = InMemoryStore()
    people = _fixture("two_johns_alderbrook.yaml")["people"]
    one = _resolve(
        store,
        _fixture_ref(people[0]["source"], payload="mary"),
        people[0]["name"],
        spouse=people[0]["spouse"],
        municipality=people[0]["municipality"],
    )
    two = _resolve(
        store,
        _fixture_ref(people[1]["source"], payload="ellen"),
        people[1]["name"],
        spouse=people[1]["spouse"],
        municipality=people[1]["municipality"],
    )
    assert one.person_id != two.person_id
    assert store.open_identity_holds(), "the conflict is visible rather than silently blended"


def test_same_name_same_municipality_sparse_records_attach_with_recorded_evidence() -> None:
    store = InMemoryStore()
    junior, senior = _fixture("j_smith_jr_sr.yaml")["people"]
    first = _resolve(
        store,
        _fixture_ref(junior["source"], payload="initial sparse roster"),
        junior["name"],
        municipality=junior["municipality"],
    )
    second_ref = _ref(IdentitySourceKind.territorial_deed, "j-smith-jr-deed", "sparse deed")
    second = _resolve(
        store,
        second_ref,
        junior["name"],
        municipality=junior["municipality"],
    )
    assert second.attached and second.person_id == first.person_id
    assert store.merge_decisions_for(first.person_id)[-1].attached_source == second_ref
    senior_result = _resolve(
        store,
        _fixture_ref(senior["source"], payload="senior roster"),
        senior["name"],
        municipality=senior["municipality"],
    )
    assert senior_result.person_id != first.person_id


def test_renamed_person_with_stable_source_id_stays_one_person() -> None:
    store = InMemoryStore()
    first = _resolve(
        store, _ref(IdentitySourceKind.territorial_deed, "deed-renamed", "before"), "J. Smith"
    )
    renamed = _resolve(
        store, _ref(IdentitySourceKind.territorial_deed, "deed-renamed", "after"), "Jordan Smith"
    )
    assert renamed.person_id == first.person_id
    assert store.merge_decisions_for(first.person_id)[-1].method.value == "exact_source_id"


def test_moved_person_with_stable_source_id_stays_one_person() -> None:
    store = InMemoryStore()
    first = _resolve(
        store, _ref(IdentitySourceKind.manual_seed, "stable-file", "alderbrook"), "Morgan Move"
    )
    moved = _resolve(
        store,
        _ref(IdentitySourceKind.manual_seed, "stable-file", "harrowgate"),
        "Morgan Move",
        municipality="Harrowgate, NY",
    )
    assert moved.person_id == first.person_id


def test_spouse_records_resolve_to_the_spouse_person_across_all_connectors() -> None:
    """Connector labels vary; their durable references must all resolve to one spouse."""
    fixture = _fixture("spouse_connectors.yaml")
    spouse_fixture = fixture["spouse"]
    store = InMemoryStore()
    primary = _resolve(
        store,
        _ref(IdentitySourceKind.manual_seed, "primary", "p"),
        spouse_fixture["primary"],
        municipality=spouse_fixture["municipality"],
    )
    spouse = _resolve(
        store,
        _ref(IdentitySourceKind.manual_seed, "spouse-seed", "s"),
        spouse_fixture["spouse"],
        municipality=spouse_fixture["municipality"],
        household=primary.household_id,
    )
    assert spouse.person_id != primary.person_id
    for connector in fixture["connectors"]:
        attached = _resolve(
            store,
            _ref(
                IdentitySourceKind(connector["source_kind"]),
                connector["upstream_id"],
                connector["connector"],
            ),
            spouse_fixture["spouse"],
            municipality=spouse_fixture["municipality"],
            household=primary.household_id,
        )
        assert attached.person_id == spouse.person_id


def test_source_id_conflict_with_changed_fingerprint_updates_with_merge_decision() -> None:
    store = InMemoryStore()
    first = _resolve(store, _ref(IdentitySourceKind.crm, "crm-42", "v1"), "Taylor Conflict")
    _resolve(store, _ref(IdentitySourceKind.crm, "crm-42", "v2"), "Taylor Conflict", spouse="Robin")
    decisions = store.merge_decisions_for(first.person_id)
    assert decisions and decisions[-1].method.value == "exact_source_id"


def test_household_split_repair_preserves_provenance() -> None:
    store = InMemoryStore()
    original = _resolve(store, _ref(IdentitySourceKind.manual_seed, "split-a", "a"), "Robin Split")
    selected = _ref(IdentitySourceKind.territorial_deed, "split-b", "b")
    store.record_source_ref(original.person_id, selected)
    fact_id = _fact(store, original.person_id, original.household_id, "split-provenance")
    store.link_fact_source_refs(fact_id, [selected])
    store.resolve(
        original.household_id,
        "capacity_band",
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )
    result = store.repair_split(
        original.person_id,
        [selected],
        reason="separate deed",
        operator="operator",
        new_person_id=PersonId("split-person"),
        new_household_id=HouseholdId("split-household"),
        apply=True,
    )
    assert result.applied and store.person_for_source(
        selected.source_kind, selected.upstream_id
    ) == PersonId("split-person")
    assert [fact.fact_id for fact in store.facts_for_person(PersonId("split-person"))] == [fact_id]
    assert store.snapshot(HouseholdId("split-household")).slot("capacity_band").fact_ref == fact_id


def test_household_merge_repair_preserves_provenance() -> None:
    store = InMemoryStore()
    left = _resolve(
        store, _ref(IdentitySourceKind.manual_seed, "merge-a", "a"), "Robin Merge", spouse="Morgan"
    )
    right = _resolve(
        store,
        _ref(IdentitySourceKind.territorial_deed, "merge-b", "b"),
        "Robin Merge",
        spouse="Taylor",
    )
    ref = _ref(IdentitySourceKind.territorial_deed, "merge-b", "b")
    fact_id = _fact(store, right.person_id, right.household_id, "merge-provenance")
    store.link_fact_source_refs(fact_id, [ref])
    store.resolve(
        right.household_id, "capacity_band", SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic
    )
    result = store.repair_merge(
        left.person_id,
        right.person_id,
        reason="operator confirmed",
        operator="operator",
        apply=True,
    )
    assert (
        result.applied
        and store.person_for_source(ref.source_kind, ref.upstream_id) == left.person_id
    )
    assert [fact.fact_id for fact in store.facts_for_person(left.person_id)] == [fact_id]
    assert store.snapshot(left.household_id).slot("capacity_band").fact_ref == fact_id


def test_overlapping_deed_and_manual_records_for_same_person_unify_via_candidate_match() -> None:
    store = InMemoryStore()
    records = _fixture("seed_deed_overlap.yaml")["records"]
    seed = _resolve(
        store, _ref(IdentitySourceKind.manual_seed, "overlap-seed", "seed"), records[0]["name"]
    )
    deed = _resolve(
        store, _ref(IdentitySourceKind.territorial_deed, "overlap-deed", "deed"), records[1]["name"]
    )
    assert deed.attached and deed.person_id == seed.person_id
