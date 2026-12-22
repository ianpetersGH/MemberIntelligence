"""Frozen Issue #283 contract, projection, and in-memory store proofs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mip_contracts.domain import FactHalf, NewFact, Person, ScoreRow, Slot
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    DateStatus,
    EntryKind,
    PersonKind,
    Quadrant,
    ResolvedBy,
    SignalFamily,
    SlotState,
    SourceKind,
    Tier,
)
from mip_contracts.identity import IdentityRepairResult
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    RUNTIME_PROFILE_INSTANTIATION_BASES,
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileProjectionInput,
    SlotRef,
)
from mip_contracts.profile_projection import project_household
from mip_contracts.testing.conformance.profiles import (
    EXPECTED_FAILURE_BY_CHECK,
    EXPECTED_TO_FAIL_UNTIL,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research.profiles import (
    FirstPartyCoParty,
    OperatorProfileDisposition,
    decide_profile_instantiation,
)

NOW = datetime(2026, 8, 14, tzinfo=UTC)
HH = HouseholdId("hh-issue-283")


def test_issue_332_identity_repair_result_reports_restoration_separately() -> None:
    result = IdentityRepairResult(
        action="merge",
        applied=True,
        primary_person_id=PersonId("person-332-primary"),
        restored_slots=("capacity_band",),
        restoration_conflicts=("exec_or_founder_role",),
    )

    assert result.restored_slots == ("capacity_band",)
    assert result.restoration_conflicts == ("exec_or_founder_role",)
    assert (
        IdentityRepairResult(
            action="split",
            applied=False,
            primary_person_id=PersonId("person-332-source"),
        ).model_dump()["restored_slots"]
        == ()
    )


def test_issue_332_has_no_remaining_staged_conformance_checks() -> None:
    assert set() == EXPECTED_TO_FAIL_UNTIL
    assert not EXPECTED_FAILURE_BY_CHECK


def _profile(person: str, *, origin: bool = False) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person}"),
        household_id=HH,
        person_id=PersonId(person),
        display_name=person.title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"first-party:{person}",
        instantiated_at=NOW,
        is_origin_profile=origin,
    )


def _input(
    person: str,
    *,
    resolved: bool,
    fit: float,
    tier: Tier,
    evidence_strength: float | None = None,
    completeness: float | None = None,
    slot_name: str = "capacity_signal",
) -> ProfileProjectionInput:
    profile = _profile(person, origin=person == "alice")
    return ProfileProjectionInput(
        profile=profile,
        slots=(
            Slot(
                household_id=HH,
                person_id=profile.person_id,
                slot_name=slot_name,
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED if resolved else SlotState.UNKNOWN,
                value_weight=1.0,
            ),
        ),
        score=ScoreRow(
            household_id=HH,
            fit=fit,
            evidence_strength=fit if evidence_strength is None else evidence_strength,
            completeness=(1.0 if resolved else 0.0) if completeness is None else completeness,
            quadrant=Quadrant.strong,
            tier=tier,
            model_version="test",
        ),
    )


ProfileProjectionCase = tuple[float, float, float, Tier, SlotState, str]


def _input_from_projection_case(person: str, case: ProfileProjectionCase) -> ProfileProjectionInput:
    """Build one independently scored profile from generated household state."""

    fit, evidence_strength, completeness, tier, state, slot_name = case
    return _input(
        person,
        resolved=state is SlotState.CONFIRMED,
        fit=fit,
        evidence_strength=evidence_strength,
        completeness=completeness,
        tier=tier,
        slot_name=slot_name,
    ).model_copy(
        update={
            "slots": (
                Slot(
                    household_id=HH,
                    person_id=PersonId(person),
                    slot_name=slot_name,
                    family=SignalFamily.capacity,
                    state=state,
                    value_weight=1.0,
                ),
            )
        }
    )


_PROFILE_PROJECTION_CASE = st.tuples(
    st.floats(min_value=0, max_value=100, allow_nan=False, allow_infinity=False),
    st.floats(min_value=0, max_value=100, allow_nan=False, allow_infinity=False),
    st.floats(min_value=0, max_value=1, allow_nan=False, allow_infinity=False),
    st.sampled_from(tuple(Tier)),
    st.sampled_from(tuple(SlotState)),
    st.sampled_from(("capacity_signal", "affinity_signal", "readiness_signal")),
)


@st.composite
def _existing_household_and_candidate(
    draw: st.DrawFn,
) -> tuple[list[ProfileProjectionCase], ProfileProjectionCase]:
    """Generate a true profile set plus a distinct adult to add to it.

    The frozen monotonicity proof must not degenerate into a one-profile example.  The
    pre-existing household therefore has one through four independently varied adults;
    each may drive a different scalar, completeness value, tier, and canonical slot.
    """

    existing = draw(st.lists(_PROFILE_PROJECTION_CASE, min_size=1, max_size=4))
    candidate = draw(_PROFILE_PROJECTION_CASE)
    return existing, candidate


def test_web_research_alone_never_instantiates_a_profile() -> None:
    """The pure gate's closed input union has no web-research construction path."""

    assert {item.value for item in ProfileInstantiationBasis} == {
        "first_party_declaration",
        "first_party_co_party",
        "operator",
        "legacy_single_subject",
    }
    assert (
        ProfileInstantiationBasis.legacy_single_subject not in RUNTIME_PROFILE_INSTANTIATION_BASES
    )


def test_legacy_single_subject_is_a_marked_migration_origin_not_an_operator_substitute() -> None:
    with pytest.raises(ValueError, match="0061 migration marker"):
        PersonProfile(
            profile_id=ProfileId("legacy-without-marker"),
            household_id=HH,
            person_id=PersonId("legacy-person"),
            display_name="Legacy Person",
            instantiation_basis=ProfileInstantiationBasis.legacy_single_subject,
            instantiated_at=NOW,
            is_origin_profile=True,
        )


def test_runtime_memory_store_refuses_the_migration_only_legacy_basis() -> None:
    from mip_contracts.domain import Person
    from mip_contracts.enums import PersonKind
    from mip_contracts.errors import ProfileImmutable

    store = InMemoryStore()
    person = PersonId("legacy-runtime-person")
    store.create_household(
        HH,
        "Legacy runtime refusal",
        people=[
            Person(
                person_id=person,
                household_id=HH,
                full_name="Legacy Runtime Person",
                kind=PersonKind.candidate,
            )
        ],
    )
    legacy = PersonProfile(
        profile_id=ProfileId("legacy-runtime-profile"),
        household_id=HH,
        person_id=person,
        display_name="Legacy Runtime Person",
        instantiation_basis=ProfileInstantiationBasis.legacy_single_subject,
        instantiation_source_ref="migration:0061_person_profiles",
        instantiated_at=NOW,
        is_origin_profile=True,
    )

    with pytest.raises(ProfileImmutable, match="migration backfill"):
        store.instantiate_profile(legacy)


def test_a_co_party_edge_asserts_purchasing_together_and_never_marriage() -> None:
    decision = decide_profile_instantiation(
        FirstPartyCoParty(
            household_id=HH,
            person_id=PersonId("bob"),
            display_name="Bob",
            source_ref="retail:cart-1",
            age_eligibility="adult",
            observed_at=NOW,
        )
    )

    assert decision.profile is not None
    assert decision.relationship is not None
    assert decision.relationship.relationship_class == "co_party"


def test_an_unknown_age_party_member_instantiates_a_profile() -> None:
    """ADR-0027: unknown means admit. Age state is lineage, never a gate."""

    decision = decide_profile_instantiation(
        FirstPartyCoParty(
            household_id=HH,
            person_id=PersonId("unknown"),
            display_name="Unknown",
            source_ref="retail:cart-unknown",
            age_eligibility="unknown",
            observed_at=NOW,
        )
    )

    assert decision.profile is not None
    assert decision.relationship is not None
    assert decision.relationship.relationship_class == "co_party"


def test_a_minor_is_profiled_like_any_other_person() -> None:
    """ADR-0026 §3.5 deleted the minors rule; ADR-0027 dropped the concept."""

    decision = decide_profile_instantiation(
        OperatorProfileDisposition(
            household_id=HH,
            person_id=PersonId("minor"),
            display_name="Minor",
            disposition_id="disposition:minor",
            operator="Test Operator",
            rationale="Source age band is minor",
            age_eligibility="minor",
            observed_at=NOW,
        )
    )

    assert decision.profile is not None
    assert decision.profile.instantiated_by_human == "Test Operator"


def test_operator_instantiation_requires_a_named_human_and_a_recorded_rationale() -> None:
    with pytest.raises(ValueError, match="named human"):
        PersonProfile(
            profile_id=ProfileId("operator-missing-human"),
            household_id=HH,
            person_id=PersonId("operator"),
            display_name="Operator",
            instantiation_basis=ProfileInstantiationBasis.operator,
            instantiation_source_ref="disposition:1",
            instantiated_at=NOW,
        )
    decision = decide_profile_instantiation(
        OperatorProfileDisposition(
            household_id=HH,
            person_id=PersonId("operator"),
            display_name="Operator",
            disposition_id="disposition:1",
            operator="Test Operator",
            rationale="Reviewed first-party correction",
            age_eligibility="adult",
            observed_at=NOW,
        )
    )
    assert decision.profile is not None
    assert decision.profile.instantiated_by_human == "Test Operator"


@given(existing_and_candidate=_existing_household_and_candidate())
@settings(max_examples=80)
def test_adding_a_profiled_adult_never_lowers_any_household_score_completeness_or_tier(
    existing_and_candidate: tuple[list[ProfileProjectionCase], ProfileProjectionCase],
) -> None:
    existing_cases, candidate_case = existing_and_candidate
    before_inputs = tuple(
        _input_from_projection_case(f"adult-{index}", case)
        for index, case in enumerate(existing_cases)
    )
    before = project_household(
        HH,
        before_inputs,
    )
    after = project_household(
        HH,
        (*before_inputs, _input_from_projection_case("candidate", candidate_case)),
    )

    assert (after.fit or 0.0) >= (before.fit or 0.0)
    assert (after.evidence_strength or 0.0) >= (before.evidence_strength or 0.0)
    assert after.completeness >= before.completeness
    assert (after.tier_rank or 0) >= (before.tier_rank or 0)


def test_the_household_projection_uses_max_or_aggregation_and_never_an_average() -> None:
    projection = project_household(
        HH,
        (
            _input("alice", resolved=True, fit=80.0, tier=Tier.A),
            _input("bob", resolved=False, fit=20.0, tier=Tier.watch),
        ),
    )

    assert projection.fit == 80.0
    assert projection.completeness == 1.0
    assert projection.profiles[1].completeness == 0.0


def test_joint_evidence_deduplicates_by_underlying_event_key_across_every_profile() -> None:
    alice = _input("alice", resolved=True, fit=60.0, tier=Tier.B).model_copy(
        update={"underlying_event_keys": ("joint-deed-1", "alice-role")}
    )
    bob = _input("bob", resolved=True, fit=55.0, tier=Tier.B).model_copy(
        update={"underlying_event_keys": ("joint-deed-1", "bob-role")}
    )

    projection = project_household(HH, (alice, bob))
    assert projection.deduplicated_event_keys == ("alice-role", "bob-role", "joint-deed-1")


def test_the_both_strong_bonus_is_structurally_present_and_inert_until_259_admits_it() -> None:
    projection = project_household(
        HH,
        (
            _input("alice", resolved=True, fit=90.0, tier=Tier.A),
            _input("bob", resolved=True, fit=88.0, tier=Tier.A),
        ),
    )
    assert projection.both_strong_bonus_applied is False


def test_an_unknown_heavy_profile_costs_the_household_nothing_at_any_level() -> None:
    strong = _input("alice", resolved=True, fit=84.0, tier=Tier.A)
    quiet = _input("bob", resolved=False, fit=0.0, tier=Tier.watch)

    one_profile = project_household(HH, (strong,))
    two_profiles = project_household(HH, (strong, quiet))

    assert two_profiles.fit == one_profile.fit
    assert two_profiles.evidence_strength == one_profile.evidence_strength
    assert two_profiles.completeness == one_profile.completeness
    assert two_profiles.tier_rank == one_profile.tier_rank
    assert two_profiles.profiles[1].driving_slots == ()


def test_one_profiles_evidence_never_resolves_another_profiles_slots_in_any_ordering() -> None:
    store = InMemoryStore()
    alice, bob = PersonId("alice"), PersonId("bob")
    store.create_household(
        HH,
        "Household",
        people=[
            Person(person_id=alice, household_id=HH, full_name="Alice", kind=PersonKind.candidate),
            Person(
                person_id=bob, household_id=HH, full_name="Bob", kind=PersonKind.household_member
            ),
        ],
    )
    store.instantiate_profile(_profile("alice", origin=True))
    store.instantiate_profile(_profile("bob"))
    fact_id = store.append(
        NewFact(
            household_id=HH,
            person_id=alice,
            half=FactHalf.inside,
            category="exec_or_founder_role",
            body={"claim": "Alice founded Example"},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/alice",
            date_status=DateStatus.undated,
            created_by="test",
        )
    )

    with pytest.raises(ValueError, match="another profile"):
        store.resolve_profile_slot(
            SlotRef(household_id=HH, person_id=bob, slot_name="exec_or_founder_role"),
            SlotState.CONFIRMED,
            fact_id,
            ResolvedBy.deterministic,
        )
    store.resolve_profile_slot(
        SlotRef(household_id=HH, person_id=alice, slot_name="exec_or_founder_role"),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )


def test_a_joint_instrument_grounds_each_named_holders_slot_and_counts_once_for_the_household() -> (
    None
):
    store = InMemoryStore()
    alice, bob = PersonId("alice"), PersonId("bob")
    store.create_household(
        HH,
        "Household",
        people=[
            Person(person_id=alice, household_id=HH, full_name="Alice", kind=PersonKind.candidate),
            Person(
                person_id=bob, household_id=HH, full_name="Bob", kind=PersonKind.household_member
            ),
        ],
    )
    store.instantiate_profile(_profile("alice", origin=True))
    store.instantiate_profile(_profile("bob"))
    fact_id = store.append(
        NewFact(
            household_id=HH,
            half=FactHalf.inside,
            category="exec_or_founder_role",
            body={"joint_instrument_person_ids": ["alice", "bob"]},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/deed",
            date_status=DateStatus.undated,
            created_by="test",
        )
    )
    for person in (alice, bob):
        store.resolve_profile_slot(
            SlotRef(household_id=HH, person_id=person, slot_name="exec_or_founder_role"),
            SlotState.CONFIRMED,
            fact_id,
            ResolvedBy.deterministic,
        )
    projection = project_household(
        HH,
        (
            ProfileProjectionInput(
                profile=_profile("alice", origin=True),
                slots=tuple(store.slots_for_profile(HH, alice)),
                underlying_event_keys=("joint-deed",),
            ),
            ProfileProjectionInput(
                profile=_profile("bob"),
                slots=tuple(store.slots_for_profile(HH, bob)),
                underlying_event_keys=("joint-deed",),
            ),
        ),
    )
    assert projection.deduplicated_event_keys == ("joint-deed",)


def test_the_adult_child_dual_surface_never_feeds_either_surfaces_slots_from_the_other() -> None:
    decision = decide_profile_instantiation(
        FirstPartyCoParty(
            household_id=HH,
            person_id=PersonId("adult-child"),
            display_name="Adult Child",
            source_ref="retail:party-adult-child",
            age_eligibility="adult",
            observed_at=NOW,
            is_adult_child=True,
        )
    )
    assert decision.profile is not None and decision.candidate_stub is not None
    child_profile = decision.profile.model_copy(
        update={"household_id": decision.candidate_stub.candidate_household_id}
    )

    with pytest.raises(ValueError, match="projected household"):
        project_household(
            HH,
            (
                _input("alice", resolved=True, fit=70.0, tier=Tier.B),
                ProfileProjectionInput(profile=child_profile, slots=()),
            ),
        )


def test_entry_reason_attaches_to_the_triggering_profile_and_second_first_party_adult_reenters() -> (
    None
):
    """The cooldown belongs to the household, while the reason remains person/profile-owned."""

    store = InMemoryStore()
    alice, bob = PersonId("alice"), PersonId("bob")
    store.create_household(
        HH,
        "Household",
        people=[
            Person(person_id=alice, household_id=HH, full_name="Alice", kind=PersonKind.candidate),
            Person(
                person_id=bob, household_id=HH, full_name="Bob", kind=PersonKind.household_member
            ),
        ],
    )
    alice_profile = store.instantiate_profile(_profile("alice", origin=True))
    bob_profile = store.instantiate_profile(_profile("bob"))
    cooldown = NOW + timedelta(days=14)
    for person, surfaced_by in ((alice, "Alice first-party intake"), (bob, "Bob first-party cart")):
        store.fire(
            CandidateEvent(
                household=HH,
                person=person,
                kind=EntryKind.inbound_lead,
                strength=0.7,
                fired_at=NOW,
                cooldown_until=cooldown,
                first_party_trigger=True,
                surfaced_by=surfaced_by,
            )
        )

    assert [row.triggering_profile_id for row in store.queue] == [
        alice_profile.profile_id,
        bob_profile.profile_id,
    ]
    assert store.snapshot(HH).entry is not None
    assert store.snapshot(HH).entry.triggering_profile_id == bob_profile.profile_id


def test_a_one_profile_household_projects_byte_identically_to_the_pre_profile_reading() -> None:
    store = InMemoryStore()
    alice = PersonId("alice")
    store.create_household(
        HH,
        "One Profile Household",
        people=[
            Person(person_id=alice, household_id=HH, full_name="Alice", kind=PersonKind.candidate)
        ],
    )
    store.resolve(
        HH,
        "exec_or_founder_role",
        SlotState.CONFIRMED,
        None,
        ResolvedBy.deterministic,
    )
    before = store.snapshot(HH)
    profile = store.instantiate_profile(_profile("alice", origin=True))
    after = store.snapshot(HH)

    assert profile.is_origin_profile is True
    assert [slot.model_dump(mode="json", exclude={"person_id"}) for slot in after.slots] == [
        slot.model_dump(mode="json", exclude={"person_id"}) for slot in before.slots
    ]
    assert all(slot.person_id == alice for slot in after.slots)


def test_identity_repairs_refuse_to_transfer_profile_owned_slot_evidence() -> None:
    """Profile immutability keeps identity repair from becoming a cross-profile bypass."""

    store = InMemoryStore()
    primary_household, secondary_household = (
        HouseholdId("hh-283-repair-a"),
        HouseholdId("hh-283-repair-b"),
    )
    primary, secondary = PersonId("person-283-repair-a"), PersonId("person-283-repair-b")
    for household, person, name in (
        (primary_household, primary, "Primary"),
        (secondary_household, secondary, "Secondary"),
    ):
        store.create_household(
            household,
            name,
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name=name,
                    kind=PersonKind.candidate,
                )
            ],
        )
        store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household,
                person_id=person,
                display_name=name,
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=NOW,
            )
        )

    with pytest.raises(ValueError, match="before PersonProfile instantiation"):
        store.repair_merge(primary, secondary, reason="duplicate", operator="reviewer", apply=True)
