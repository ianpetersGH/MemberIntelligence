"""Frozen Phase 7.5 operator identity-repair adversarial coverage."""

from __future__ import annotations

import io
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from mip_contracts.domain import NewFact, Person
from mip_contracts.enums import DateStatus, PersonKind, ResolvedBy, SlotState, SourceKind
from mip_contracts.identity import IdentityHold, SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.testing import InMemoryStore
from mip_orchestrator import cli
from mip_orchestrator.cli import main


def _ref(upstream_id: str) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind="manual_seed",  # type: ignore[arg-type]
        upstream_id=upstream_id,
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint=(upstream_id.encode().hex() * 64)[:64],
    )


def _store() -> tuple[InMemoryStore, Person, Person]:
    store = InMemoryStore()
    first_household, second_household = HouseholdId("identity-a"), HouseholdId("identity-b")
    first = Person(
        person_id=PersonId("person-a"),
        household_id=first_household,
        full_name="Alex Example",
        kind=PersonKind.candidate,
    )
    second = Person(
        person_id=PersonId("person-b"),
        household_id=second_household,
        full_name="Alex Example",
        kind=PersonKind.candidate,
    )
    store.create_household(first_household, "Alex A", people=[first], municipality="Alderbrook, NY")
    store.create_household(
        second_household, "Alex B", people=[second], municipality="Alderbrook, NY"
    )
    return store, first, second


def _fact(store: InMemoryStore, person: Person, category: str) -> object:
    return store.append(
        NewFact(
            household_id=person.household_id,
            person_id=person.person_id,
            category=category,
            body={"value": category},
            source_kind=SourceKind.operator_seed,
            source_ref="identity-repair",
            confidence=0.9,
            source_date=date(2026, 8, 4),
            date_status=DateStatus.dated,
            created_by="test",
        )
    )


def test_merge_reattaches_sources_facts_and_slots_and_records_decision() -> None:
    store, first, second = _store()
    ref = _ref("secondary-source")
    store.record_source_ref(second.person_id, ref)
    fact_id = _fact(store, second, "capacity_band")
    store.link_fact_source_refs(fact_id, [ref])
    store.resolve(
        second.household_id, "capacity_band", SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic
    )

    report = store.repair_merge(
        first.person_id, second.person_id, reason="duplicate seed", operator="operator", apply=True
    )

    assert report.applied
    assert store.person_for_source(ref.source_kind, ref.upstream_id) == first.person_id
    assert [fact.fact_id for fact in store.facts_for_person(first.person_id)] == [fact_id]
    assert store.snapshot(first.household_id).slot("capacity_band").fact_ref == fact_id
    prior = store.snapshot(second.household_id).slot("capacity_band")
    assert prior.state is SlotState.UNKNOWN
    assert prior.fact_ref is None
    assert store.identity_tombstones[second.person_id] == first.person_id
    assert store.merge_decisions_for(first.person_id)[-1].reason == "duplicate seed"


def test_merge_refuses_two_confirmed_different_identities() -> None:
    store, first, second = _store()
    store.record_research_identity_subject(first.person_id, "subject:alex-a")
    store.record_research_identity_subject(second.person_id, "subject:alex-b")

    report = store.repair_merge(
        first.person_id, second.person_id, reason="unsafe", operator="operator", apply=True
    )

    assert report.refusal is not None
    assert second.person_id not in store.identity_tombstones


def test_merge_refuses_when_an_older_confirmed_subject_conflicts() -> None:
    store, first, second = _store()
    store.record_research_identity_subject(first.person_id, "subject:alex-a")
    store.record_research_identity_subject(first.person_id, "subject:alex-b")
    store.record_research_identity_subject(second.person_id, "subject:alex-a")

    report = store.repair_merge(
        first.person_id, second.person_id, reason="unsafe history", operator="operator", apply=True
    )

    assert report.refusal is not None
    assert second.person_id not in store.identity_tombstones


def test_merge_without_source_evidence_is_rejected_loudly() -> None:
    store, first, second = _store()

    with pytest.raises(ValueError, match="source record"):
        store.repair_merge(
            first.person_id, second.person_id, reason="unsupported", operator="operator"
        )


def test_repair_refuses_tombstone_chains_and_existing_split_destinations() -> None:
    store, first, second = _store()
    ref = _ref("repair-safety")
    store.record_source_ref(second.person_id, ref)
    store.repair_merge(
        first.person_id, second.person_id, reason="duplicate", operator="operator", apply=True
    )

    with pytest.raises(ValueError, match="tombstoned participant"):
        store.repair_merge(second.person_id, first.person_id, reason="chain", operator="operator")
    with pytest.raises(ValueError, match="tombstoned source"):
        store.repair_split(
            second.person_id,
            [ref],
            reason="unsafe source",
            operator="operator",
            new_person_id=PersonId("never-created"),
            new_household_id=HouseholdId("never-created-household"),
        )

    active_ref = _ref("existing-destination")
    store.record_source_ref(first.person_id, active_ref)
    with pytest.raises(ValueError, match="tombstoned destination"):
        store.repair_split(
            first.person_id,
            [active_ref],
            reason="unsafe tombstone destination",
            operator="operator",
            new_person_id=second.person_id,
            new_household_id=HouseholdId("other-household"),
        )
    active_destination = Person(
        person_id=PersonId("active-destination"),
        household_id=HouseholdId("active-destination-household"),
        full_name="Active Destination",
        kind=PersonKind.candidate,
    )
    store.create_household(
        active_destination.household_id,
        "Active Destination",
        people=[active_destination],
    )
    with pytest.raises(ValueError, match="destination person already exists"):
        store.repair_split(
            first.person_id,
            [active_ref],
            reason="unsafe destination",
            operator="operator",
            new_person_id=active_destination.person_id,
            new_household_id=active_destination.household_id,
        )


def test_split_rejects_an_incompatible_named_household_collision() -> None:
    store, first, second = _store()
    ref = _ref("household-collision")
    store.record_source_ref(first.person_id, ref)

    with pytest.raises(ValueError, match="destination household exists and is incompatible"):
        store.repair_split(
            first.person_id,
            [ref],
            reason="unsafe household",
            operator="operator",
            new_person_id=PersonId("new-person"),
            new_household_id=second.household_id,
            apply=True,
        )


def test_identity_holds_command_prints_evidence_deterministically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, first, second = _store()
    store.record_identity_hold(
        IdentityHold(
            hold_id="hold-cli-evidence",
            existing_person_id=first.person_id,
            incoming_person_id=second.person_id,
            conflicting_fields={
                "spouse": ("Jordan", "Casey"),
                "municipality": ("Alderbrook", "Harrowgate"),
            },
            created_at=datetime(2026, 8, 4, tzinfo=UTC),
        )
    )
    monkeypatch.setattr(cli, "build", lambda **_kwargs: SimpleNamespace(store=store))
    output = io.StringIO()

    assert main(["identity", "holds"], out=output) == 0
    assert output.getvalue().splitlines() == [
        "identity holds  1 open",
        "  hold-cli-evidence  person-a↔person-b  "
        "conflicts: municipality=Alderbrook→Harrowgate, spouse=Jordan→Casey",
    ]


def test_split_moves_traced_facts_and_reports_mixed_provenance() -> None:
    store, first, _second = _store()
    selected, retained = _ref("selected-source"), _ref("retained-source")
    store.record_source_ref(first.person_id, selected)
    store.record_source_ref(first.person_id, retained)
    moved = _fact(store, first, "moved")
    mixed = _fact(store, first, "mixed")
    store.link_fact_source_refs(moved, [selected])
    store.link_fact_source_refs(mixed, [selected, retained])
    store.resolve(
        first.household_id, "capacity_band", SlotState.CONFIRMED, moved, ResolvedBy.deterministic
    )
    target_person, target_household = PersonId("person-split"), HouseholdId("identity-split")

    report = store.repair_split(
        first.person_id,
        [selected],
        reason="two people in one source",
        operator="operator",
        new_person_id=target_person,
        new_household_id=target_household,
        apply=True,
    )

    assert report.moved_fact_ids == (str(moved),)
    assert report.mixed_provenance_fact_ids == (str(mixed),)
    assert [fact.fact_id for fact in store.facts_for_person(target_person)] == [moved]
    assert [fact.fact_id for fact in store.facts_for_person(first.person_id)] == [mixed]
    assert store.snapshot(target_household).slot("capacity_band").fact_ref == moved


def test_repair_commands_are_dry_run_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    store, first, second = _store()
    ref = _ref("dry-run-source")
    store.record_source_ref(second.person_id, ref)
    split_ref = _ref("dry-run-split-source")
    store.record_source_ref(first.person_id, split_ref)
    monkeypatch.setattr(cli, "build", lambda **_kwargs: SimpleNamespace(store=store))
    output = io.StringIO()

    code = main(
        [
            "identity",
            "merge",
            str(first.person_id),
            str(second.person_id),
            "--reason",
            "preview",
            "--operator",
            "operator",
        ],
        out=output,
    )

    assert code == 0
    assert "DRY RUN" in output.getvalue()
    assert "no changes" in output.getvalue()
    assert store.person_for_source(ref.source_kind, ref.upstream_id) == second.person_id
    assert second.person_id not in store.identity_tombstones

    output = io.StringIO()
    code = main(
        [
            "identity",
            "split",
            str(first.person_id),
            "--source",
            f"{split_ref.source_kind.value}:{split_ref.upstream_id}",
            "--reason",
            "separate source",
            "--operator",
            "operator",
        ],
        out=output,
    )

    assert code == 0
    assert "identity split  DRY RUN" in output.getvalue()
    assert store.person_for_source(split_ref.source_kind, split_ref.upstream_id) == first.person_id


def test_repair_is_idempotent() -> None:
    store, first, second = _store()
    ref = _ref("idempotent-source")
    store.record_source_ref(second.person_id, ref)
    store.repair_merge(
        first.person_id, second.person_id, reason="duplicate", operator="operator", apply=True
    )

    repeat = store.repair_merge(
        first.person_id, second.person_id, reason="duplicate", operator="operator", apply=True
    )

    assert repeat.idempotent and not repeat.applied
    assert len(store.merge_decisions_for(first.person_id)) == 1


def test_the_disposition_reference_is_the_whole_profile_aware_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`mip identity` gains one flag, and without it the command behaves exactly as before.

    ADR-0024 §6.3 rules the named `--operator` string sufficient authority for identity
    repair; `--disposition-ref` is the first-party evidence beside it, and it is what turns
    the pre-slice-3 refusal into a supersession (issue #295 slice 3).
    """

    from mip_contracts.ids import ProfileId
    from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis

    store, first, second = _store()
    ref = _ref("disposition-source")
    store.record_source_ref(second.person_id, ref)
    for person in (first, second):
        store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person.person_id}"),
                household_id=person.household_id,
                person_id=person.person_id,
                display_name=person.full_name,
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person.person_id}",
                instantiated_at=datetime(2026, 8, 4, tzinfo=UTC),
            )
        )
    monkeypatch.setattr(cli, "build", lambda **_kwargs: SimpleNamespace(store=store))

    argv = [
        "identity",
        "merge",
        str(first.person_id),
        str(second.person_id),
        "--reason",
        "filed as two people, is one",
        "--operator",
        "operator",
        "--apply",
    ]
    # Without the flag: the fail-closed refusal, surfaced as it always was.
    refused = io.StringIO()
    assert main(list(argv), out=refused) == 1
    assert "before PersonProfile instantiation" in refused.getvalue()

    # A web-only reference is refused too — web research never moves a profile.
    web = io.StringIO()
    assert main([*argv, "--disposition-ref", "https://example.test/found-them"], out=web) == 1
    assert "web research alone" in web.getvalue()

    output = io.StringIO()
    code = main([*argv, "--disposition-ref", "operator-disposition:295"], out=output)
    printed = output.getvalue()
    assert code == 0
    assert "identity merge  APPLIED" in printed
    assert f"superseded   profile-{second.person_id}" in printed
    assert f"successor    profile-{first.person_id}" in printed
    assert "reprojected" in printed
    assert store.supersession_for(ProfileId(f"profile-{second.person_id}")) is not None
