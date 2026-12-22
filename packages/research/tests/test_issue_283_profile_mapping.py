"""The profile mapper makes the preserved #280 contamination case unrepresentable."""

from __future__ import annotations

from datetime import UTC, date, datetime
from itertools import permutations

import pytest

import mip_research.mapper as mapper_module
from mip_contracts.domain import Person
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    ReviewState,
    RunOutcome,
    SlotState,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.role_projection import household_attached, records_for_profile
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research.mapper import (
    SUBJECT_IDENTITY_PROMPT_VERSIONS,
    apply_plan_to_claims,
    check_named_slot_semantics,
    plan_profile_mapping,
)
from mip_research.routing import mvp_research_config
from mip_research.service import ResearchPass

HH = HouseholdId("hh-source-9dc532a86c1e")
NOW = datetime(2026, 8, 14, 12, tzinfo=UTC)
CONFIG = mvp_research_config()


def _profile(person_id: str, display_name: str) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person_id}"),
        household_id=HH,
        person_id=PersonId(person_id),
        display_name=display_name,
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{person_id}",
        instantiated_at=NOW,
    )


def _claim(run_id: RunId, claim_id: str) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId(claim_id),
        run_id=run_id,
        category=ClaimCategory.career,
        state=ResearchClaimState.CONFIRMED,
        claim="Fernwood lists Victor Lindahl as Co-Head, Ports & Rail.",
        source_url="https://example.org/source-5e269bb1",
        source_date=date(2026, 1, 1),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot="exec_or_founder_role",
    )


def _run(profile: PersonProfile, claim_id: str) -> ResearchRunRecord:
    run_id = RunId(f"run-{profile.person_id}")
    return ResearchRunRecord(
        run_id=run_id,
        household_id=HH,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.R2,
        prompt_version="12-v2.2",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        claims=[_claim(run_id, claim_id)],
        claims_returned=1,
        cache_key=f"{profile.profile_id}|r2",
    )


def _store() -> tuple[InMemoryStore, PersonProfile, PersonProfile]:
    store = InMemoryStore()
    store.create_household(
        HH,
        "Marina Castellan / Victor Lindahl household",
        people=[
            Person(
                person_id=PersonId("marina"),
                household_id=HH,
                full_name="Marina Castellan",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("victor"),
                household_id=HH,
                full_name="Victor Lindahl",
                kind=PersonKind.household_member,
            ),
        ],
    )
    return (
        store,
        store.instantiate_profile(_profile("marina", "Marina Castellan")),
        store.instantiate_profile(_profile("victor", "Victor Lindahl")),
    )


def _map(store: InMemoryStore, profile: PersonProfile, run: ResearchRunRecord) -> ResearchRunRecord:
    plan = plan_profile_mapping(
        run,
        profile=profile,
        profile_slots=store.slots_for_profile(HH, profile.person_id),
        snapshot=store.snapshot(HH),
        facts=store.facts_for(HH),
        config=CONFIG,
    )
    plan.commit(store)
    return run.model_copy(update={"claims": apply_plan_to_claims(run, plan)})


def test_one_profiles_evidence_never_resolves_another_profiles_slots_in_any_ordering() -> None:
    """The profile subject set, not claim order, chooses the only writable slot surface."""

    for order in permutations(("marina", "victor")):
        store, marina, victor = _store()
        runs = {"marina": _run(marina, "marina-sees-victor"), "victor": _run(victor, "victor-role")}
        profiles = {"marina": marina, "victor": victor}
        stamped = {person: _map(store, profiles[person], runs[person]) for person in order}
        marina_slot = next(
            slot
            for slot in store.slots_for_profile(HH, marina.person_id)
            if slot.slot_name == "exec_or_founder_role"
        )
        victor_slot = next(
            slot
            for slot in store.slots_for_profile(HH, victor.person_id)
            if slot.slot_name == "exec_or_founder_role"
        )
        assert marina_slot.state is SlotState.UNKNOWN
        assert victor_slot.state is SlotState.CONFIRMED
        assert stamped["marina"].claims[0].mapped_slot is None
        assert stamped["marina"].claims[0].evidence_record_id is not None
        assert stamped["victor"].claims[0].mapped_slot == "exec_or_founder_role"


def test_the_280_contamination_case_is_unrepresentable_under_the_profile_model() -> None:
    """Victor Lindahl's Fernwood role lands only on Victor's own profile, never Marina's."""

    store, marina, victor = _store()
    marina_run = _map(store, marina, _run(marina, "marina-sees-victor"))
    victor_run = _map(store, victor, _run(victor, "victor-role"))

    assert marina_run.claims[0].mapped_slot is None
    assert marina_run.claims[0].evidence_record_id is not None
    assert victor_run.claims[0].mapped_slot == "exec_or_founder_role"
    role_fact = next(
        fact for fact in store.facts_for(HH) if fact.category == "exec_or_founder_role"
    )
    assert role_fact.person_id == victor.person_id


def test_remap_per_profile_prefers_the_incumbent_and_never_swaps_winners_silently() -> None:
    """The #280 replay fix applies to each profile's own slot surface."""

    store, _marina, victor = _store()
    first = _claim(RunId("run-victor"), "incumbent")
    second = _claim(RunId("run-victor"), "challenger").model_copy(
        update={"claim": "Fernwood also lists Victor Lindahl as Co-Head, Ports & Rail."}
    )
    run = _run(victor, "incumbent").model_copy(
        update={"claims": [first, second], "claims_returned": 2}
    )
    plan = plan_profile_mapping(
        run,
        profile=victor,
        profile_slots=store.slots_for_profile(HH, victor.person_id),
        snapshot=store.snapshot(HH),
        facts=store.facts_for(HH),
        config=CONFIG,
    )
    plan.commit(store)
    persisted = run.model_copy(
        update={
            "claims": apply_plan_to_claims(run, plan),
            "claims_mapped": plan.report().claims_mapped,
            "review_state": ReviewState.passed,
        }
    )
    store.persist(persisted)

    result = ResearchPass(
        household=HH,
        profile=victor,
        store=store,
        llm=None,
        gates=None,
        config=CONFIG,
    ).remap(persisted.run_id)

    assert result.changes == ()
    assert result.replacements == ()
    refreshed = store.get_run(persisted.run_id)
    assert refreshed is not None
    assert refreshed.claims[0].mapped_slot == "exec_or_founder_role"
    assert refreshed.claims[1].mapped_slot is None


def _second_role_claim(run_id: RunId) -> ResearchClaim:
    """A second, equally valid role for the same person — the #252 corpus's normal case."""
    return ResearchClaim(
        claim_id=ClaimId("victor-second-role"),
        run_id=run_id,
        category=ClaimCategory.career,
        state=ResearchClaimState.CONFIRMED,
        claim="Copperline lists Victor Lindahl as a former managing director.",
        source_url="https://example.org/copperline/victor-lindahl",
        source_date=date(2026, 1, 2),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot="exec_or_founder_role",
    )


def test_a_profile_pass_attaches_its_retained_evidence_to_that_profile() -> None:
    """Issue #252 §2.2: the second role becomes *his* record, not the household's.

    The first claim takes the singleton slot; the second passes every gate and finds it
    answered, so ADR-0021 retains it. Under #283 the run already established that both
    claims identify the profile's own holder, so the record attaches to his profile as
    ``primary_person`` — which is what stops it from reading as unattributed household
    evidence in the dossier, and what keeps it out of the other adult's section.
    """
    store, marina, victor = _store()
    run = _run(victor, "victor-role")
    run = run.model_copy(
        update={"claims": [*run.claims, _second_role_claim(run.run_id)], "claims_returned": 2}
    )
    stamped = _map(store, victor, run)

    assert stamped.claims[0].mapped_slot == "exec_or_founder_role"
    assert stamped.claims[1].mapped_slot is None
    assert stamped.claims[1].evidence_record_id is not None

    [retained] = store.evidence_records_for(HH)
    assert retained.person_id == victor.person_id
    assert retained.subject_attribution.value == "primary_person"
    assert retained.attachment_reason == "no_open_slot_for_category"
    assert retained.is_subject_attributed is True
    assert records_for_profile([retained], marina.person_id) == ()


def test_a_relatives_claim_stays_household_attached_even_inside_a_profile_pass() -> None:
    """ADR-0022 §4: a record about someone with no profile touches no profile at all."""
    store, marina, _victor = _store()
    stamped = _map(store, marina, _run(marina, "marina-sees-victor"))

    assert stamped.claims[0].evidence_record_id is not None
    [retained] = store.evidence_records_for(HH)
    assert retained.person_id is None
    assert retained.subject_attribution.value == "other"
    assert retained.attachment_reason == "claim_attributes_to_relative_not_subject"
    assert records_for_profile([retained], marina.person_id) == ()
    assert household_attached([retained]) == (retained,)


def _retrieval_run(profile: PersonProfile, claims: list[ResearchClaim]) -> ResearchRunRecord:
    run_id = RunId(f"run-retrieval-{profile.person_id}")
    return ResearchRunRecord(
        run_id=run_id,
        household_id=HH,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.RETRIEVAL,
        prompt_version="retrieval-request-v2",
        gateway="parallel",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.pending,
        claims=[claim.model_copy(update={"run_id": run_id}) for claim in claims],
        claims_returned=len(claims),
        cache_key=f"{profile.profile_id}|retrieval|retain-only",
    )


def test_retrieval_maps_subject_but_retains_relative_evidence() -> None:
    store, marina, victor = _store()
    relative = _claim(RunId("placeholder"), "retrieval-relative")
    subject = relative.model_copy(
        update={
            "claim_id": ClaimId("retrieval-subject"),
            "claim": "Marina Castellan founded Tamarack Capital.",
            "source_url": "https://example.org/marina",
        }
    )
    run = _retrieval_run(marina, [subject, relative])
    facts_before = store.facts_for(HH)
    slots_before = store.slots_for_profile(HH, marina.person_id)

    plan = plan_profile_mapping(
        run,
        profile=marina,
        profile_slots=slots_before,
        snapshot=store.snapshot(HH),
        facts=facts_before,
        config=CONFIG,
    )
    plan.commit(store)

    assert plan.report().claims_mapped == 1
    assert len(plan.report().evidence_attached) == 1
    assert len(store.facts_for(HH)) == len(facts_before) + 1
    assert plan.slots_resolved == ["exec_or_founder_role"]
    records = {record.claim_id: record for record in store.evidence_records_for(HH)}
    relative_record = records[ClaimId("retrieval-relative")]
    [subject_fact] = store.facts_for(HH)
    assert subject_fact.person_id == marina.person_id
    assert relative_record.attachment_reason == "claim_attributes_to_relative_not_subject"
    assert relative_record.person_id is None
    assert relative_record.subject_attribution.value == "other"
    assert records_for_profile([relative_record], victor.person_id) == ()


@pytest.mark.parametrize(
    "version", ["retrieval-request-v2", "retrieval-request-v2.1", "retrieval-request-v2.2"]
)
def test_retrieval_prompt_membership_is_what_quarantines_an_organisation_claim(
    monkeypatch: pytest.MonkeyPatch,
    version: str,
) -> None:
    store, _marina, victor = _store()
    organisation = _claim(RunId("placeholder"), "retrieval-organisation").model_copy(
        update={
            "claim": "Fernwood Freight Partners announced a new investment strategy.",
            "source_url": "https://example.org/fernwood",
        }
    )
    run = _retrieval_run(victor, [organisation]).model_copy(update={"prompt_version": version})
    inputs = {
        "profile": victor,
        "profile_slots": store.slots_for_profile(HH, victor.person_id),
        "snapshot": store.snapshot(HH),
        "facts": store.facts_for(HH),
        "config": CONFIG,
    }

    strict = plan_profile_mapping(run, **inputs)
    assert strict.report().evidence_attached == []
    assert strict.quarantined == [
        (ClaimId("retrieval-organisation"), "named_slot_semantic_mismatch")
    ]

    assert (
        check_named_slot_semantics(
            organisation,
            require_subject_identity=(run.prompt_version in SUBJECT_IDENTITY_PROMPT_VERSIONS),
        )
        == "named_slot_semantic_mismatch"
    )
    weakened_versions = SUBJECT_IDENTITY_PROMPT_VERSIONS - {version}
    monkeypatch.setattr(
        mapper_module,
        "SUBJECT_IDENTITY_PROMPT_VERSIONS",
        weakened_versions,
    )
    assert (
        check_named_slot_semantics(
            organisation,
            require_subject_identity=(run.prompt_version in weakened_versions),
        )
        is None
    )


def test_retrieval_exact_match_can_only_increment_existing_corroboration() -> None:
    store, _marina, victor = _store()
    original = _run(victor, "original-role")
    _map(store, victor, original)
    [fact_before] = store.facts_for(HH)
    slots_before = store.slots_for_profile(HH, victor.person_id)
    retrieval = _retrieval_run(
        victor,
        [original.claims[0].model_copy(update={"claim_id": ClaimId("retrieval-corroboration")})],
    )

    plan = plan_profile_mapping(
        retrieval,
        profile=victor,
        profile_slots=slots_before,
        snapshot=store.snapshot(HH),
        facts=store.facts_for(HH),
        config=CONFIG,
    )
    plan.commit(store)

    [fact_after] = store.facts_for(HH)
    assert fact_after.fact_id == fact_before.fact_id
    assert fact_after.corroborating_runs == fact_before.corroborating_runs + 1
    assert store.slots_for_profile(HH, victor.person_id) == slots_before
    assert store.evidence_records_for(HH) == ()
    assert plan.corroborated == [ClaimId("retrieval-corroboration")]
