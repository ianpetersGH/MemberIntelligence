from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from mip_contracts.adoption import AcceptanceOutcome, CandidateSubjectKind, DataOrigin
from mip_contracts.enums import IdentityStatus
from mip_contracts.ids import HouseholdId, ProfileId
from mip_contracts.route_comparison import (
    CohortMember,
    CohortStratum,
    PairedCell,
    PairedReplayCohort,
    RouteArm,
    RouteComparisonCohort,
    RoutePolicyPayload,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.route_candidate import (
    INCUMBENT_ARM,
    ROUTE_SUBJECT_KEY,
    build_route_adoption_service,
    build_route_preregistration,
    evaluate_route_candidate,
    persist_route_preregistration,
)
from mip_orchestrator.route_comparison import ReplayCall, ReplayClaim, ReplayCorpus, ReplayIdentity

NOW = datetime(2026, 9, 9, 12, tzinfo=UTC)
SELECTED = RouteArm.E_cascade_direct_then_pro


def _cohort(size: int = 20, *, origin: DataOrigin = DataOrigin.real_first_party):
    return RouteComparisonCohort.freeze(
        data_origin=origin,
        members=tuple(
            CohortMember(
                profile_id=ProfileId(f"fixture-profile-{index:02d}"),
                household_id=HouseholdId(f"fixture-household-{index:02d}"),
                stratum=(
                    CohortStratum.identity_hard_case if index == 0 else CohortStratum.confirmed
                ),
                baseline_posture="ambiguous" if index == 0 else "confirmed",
            )
            for index in range(size)
        ),
        sources=(),
    )


def _claim(profile: str, arm: RouteArm, key: str, *, supported: bool = True) -> ReplayClaim:
    return ReplayClaim(
        profile_id=profile,
        arm=arm,
        stratum="identity_hard_case" if profile.endswith("00") else "confirmed",
        claim_key=f"{profile}-{arm.value}-{key}",
        category="career",
        value=key,
        citation_url=f"https://example.test/{profile}/{key}",
        identity_confirmed=True,
        adjudication_verdict="supported" if supported else "unsupported",
        citation_tier3_passed=supported,
        useful=True,
    )


def _corpus(
    cohort: RouteComparisonCohort,
    *,
    extra_candidate_facts: int = 0,
    candidate_cost: float = 1.0,
    candidate_latency: int = 100,
    confirm_hard_case: bool = False,
) -> ReplayCorpus:
    cells = tuple(
        PairedCell(
            profile_id=str(member.profile_id),
            arm=arm,
            replayed=True,
            standard_version="v1",
        )
        for member in cohort.members
        for arm in (INCUMBENT_ARM, SELECTED)
    )
    claims: list[ReplayClaim] = []
    calls: list[ReplayCall] = []
    for index, member in enumerate(cohort.members):
        profile = str(member.profile_id)
        if member.stratum is not CohortStratum.identity_hard_case:
            claims.extend(
                (
                    _claim(profile, INCUMBENT_ARM, f"base-{index}"),
                    _claim(profile, SELECTED, f"base-{index}"),
                )
            )
        if member.stratum is not CohortStratum.identity_hard_case and index < extra_candidate_facts:
            claims.append(_claim(profile, SELECTED, f"extra-{index}"))
        calls.extend(
            (
                ReplayCall(
                    profile_id=profile,
                    arm=INCUMBENT_ARM,
                    stratum=member.stratum.value,
                    recorded_cost=0,
                    modeled_cost=1,
                    cost_basis="modeled",
                    duration_ms=100,
                ),
                ReplayCall(
                    profile_id=profile,
                    arm=SELECTED,
                    stratum=member.stratum.value,
                    recorded_cost=0,
                    modeled_cost=candidate_cost,
                    cost_basis="modeled",
                    duration_ms=candidate_latency,
                ),
            )
        )
    identities = (
        (
            ReplayIdentity(
                profile_id=str(cohort.members[0].profile_id),
                arm=SELECTED,
                stratum=CohortStratum.identity_hard_case.value,
                baseline_status=IdentityStatus.AMBIGUOUS,
                decision=IdentityStatus.CONFIRMED,
            ),
        )
        if confirm_hard_case
        else ()
    )
    return ReplayCorpus(
        cohort=PairedReplayCohort(
            cohort_ref=cohort.cohort_ref,
            cells=cells,
            strata_by_profile={str(row.profile_id): row.stratum.value for row in cohort.members},
        ),
        claims=tuple(claims),
        identities=identities,
        calls=tuple(calls),
    )


def _run(
    *,
    cohort: RouteComparisonCohort | None = None,
    extra_candidate_facts: int = 0,
    candidate_cost: float = 1.0,
    candidate_latency: int = 100,
    confirm_hard_case: bool = False,
    materiality: float = 0.5,
):
    cohort = cohort or _cohort()
    corpus = _corpus(
        cohort,
        extra_candidate_facts=extra_candidate_facts,
        candidate_cost=candidate_cost,
        candidate_latency=candidate_latency,
        confirm_hard_case=confirm_hard_case,
    )
    bundle = build_route_preregistration(
        cohort,
        selected_arm=SELECTED,
        standard_version="v1",
        materiality=materiality,
        resamples=200,
        frozen_at=NOW,
    )
    store = InMemoryStore()

    def clock() -> datetime:
        return NOW.replace(minute=1)

    service = build_route_adoption_service(
        store,
        bundle=bundle,
        cohort=cohort,
        corpus_loader=lambda: corpus,
        clock=clock,
    )
    persist_route_preregistration(service, bundle)
    decision, event = evaluate_route_candidate(service, bundle.preregistration.preregistration_id)
    return store, service, bundle, decision, event


def test_route_policy_payload_checksum_and_tier_are_structural() -> None:
    bundle = build_route_preregistration(
        _cohort(), selected_arm=SELECTED, standard_version="v1", frozen_at=NOW
    )
    assert bundle.candidate_payload.retrieval_tier == "pro"
    assert bundle.candidate.subject_key == ROUTE_SUBJECT_KEY
    with pytest.raises(ValidationError, match="content checksum"):
        RoutePolicyPayload.model_validate(
            {**bundle.candidate_payload.model_dump(mode="json"), "repeats": 3}
        )


def test_preregistration_precedes_any_metric_read() -> None:
    cohort = _cohort()
    corpus = _corpus(cohort)
    bundle = build_route_preregistration(
        cohort,
        selected_arm=SELECTED,
        standard_version="v1",
        materiality=0.5,
        resamples=50,
        frozen_at=NOW,
    )
    store = InMemoryStore()
    reads = 0

    def metric_reader(one: ReplayCorpus):
        nonlocal reads
        reads += 1
        assert store.preregistration(bundle.preregistration.preregistration_id) is not None
        from mip_orchestrator.route_comparison import compute_metrics

        return compute_metrics(one)

    service = build_route_adoption_service(
        store,
        bundle=bundle,
        cohort=cohort,
        corpus_loader=lambda: corpus,
        metric_reader=metric_reader,
        clock=lambda: NOW.replace(minute=1),
    )
    persist_route_preregistration(service, bundle)
    assert reads == 0
    evaluate_route_candidate(service, bundle.preregistration.preregistration_id)
    assert reads == len(cohort.members)


def test_preregistration_after_first_result_read_refuses() -> None:
    cohort = _cohort()
    corpus = _corpus(cohort)
    bundle = build_route_preregistration(
        cohort,
        selected_arm=SELECTED,
        standard_version="v1",
        materiality=0.5,
        resamples=50,
        frozen_at=NOW,
    )
    store = InMemoryStore()
    service = build_route_adoption_service(
        store,
        bundle=bundle,
        cohort=cohort,
        corpus_loader=lambda: corpus,
        clock=lambda: NOW,
    )
    persist_route_preregistration(service, bundle)
    with pytest.raises(ValueError, match="before the first comparison result read"):
        evaluate_route_candidate(service, bundle.preregistration.preregistration_id)


def test_route_facts_limb_promotes_and_hands_payload_to_ledger() -> None:
    store, _service, bundle, decision, event = _run(extra_candidate_facts=2)
    assert decision.outcome is AcceptanceOutcome.promote
    assert event is not None
    assert event.new_payload_ref == bundle.candidate_payload.content_checksum
    active = store.active_adopted_version(CandidateSubjectKind.research_route, ROUTE_SUBJECT_KEY)
    assert active.payload_ref == bundle.candidate_payload.content_checksum


def test_route_latency_limb_promotes() -> None:
    _store, _service, _bundle, decision, _event = _run(candidate_latency=80)
    assert decision.outcome is AcceptanceOutcome.promote
    limb = next(
        row
        for row in decision.criteria
        if row.criterion.value == "useful_fact_yield_or_cost_latency"
    )
    assert "selected_limb=cost_latency" in limb.observed


def test_neither_limb_keeps_incumbent() -> None:
    store, _service, _bundle, decision, event = _run()
    assert decision.outcome is AcceptanceOutcome.keep_incumbent
    assert event is None
    assert store.adoption_status(CandidateSubjectKind.research_route) == ()


def test_zero_recorded_incumbent_cost_makes_recorded_cost_limb_unsupportable() -> None:
    store, _service, bundle, decision, _event = _run()
    assert decision.outcome is AcceptanceOutcome.keep_incumbent
    cost_basis = next(
        row for row in bundle.preregistration.metric_parameters if row.name == "cost_basis"
    )
    assert cost_basis.value == "modeled_config_rates_plus_retrieval_computed_cost"
    evaluation = store.evaluation(f"evaluation-{decision.evaluation_ref}")
    assert evaluation is not None
    supporting = evaluation.comparisons[0].supporting
    assert "recorded_cost" not in {row.name for row in supporting}


def test_unavailable_inputs_name_provider_reported_cost() -> None:
    store, _service, _bundle, decision, _event = _run()
    evaluation = store.evaluation(f"evaluation-{decision.evaluation_ref}")
    assert evaluation is not None
    assert evaluation.unavailable_inputs == ("provider_reported_cost",)
    assert evaluation.excluded_row_counts == {"unadjudicated": 0}


def test_thin_cohort_is_insufficient_evidence_with_profile_trigger() -> None:
    cohort = _cohort(size=12, origin=DataOrigin.reference_fixture)
    _store, _service, _bundle, decision, event = _run(cohort=cohort)
    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert event is None
    assert decision.reevaluate_when is not None
    assert decision.reevaluate_when.kind.value == "new_cohort_rows"
    assert decision.reevaluate_when.threshold >= 1


def test_deliberately_ambiguous_household_confirmed_is_an_integrity_failure() -> None:
    _store, _service, _bundle, decision, event = _run(confirm_hard_case=True)
    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert event is None
    integrity = next(row for row in decision.criteria if row.criterion.value == "integrity_floor")
    assert "wrong_person" in integrity.observed


def test_confirmed_hard_case_claim_cannot_bypass_missing_identity_row() -> None:
    cohort = _cohort()
    corpus = _corpus(cohort)
    hard_profile = str(cohort.members[0].profile_id)
    corpus = corpus.model_copy(
        update={
            "claims": corpus.claims
            + (_claim(hard_profile, SELECTED, "confirmed-without-identity-row"),)
        }
    )
    assert not corpus.identities
    assert any(
        row.profile_id == hard_profile and row.arm is SELECTED and row.identity_confirmed
        for row in corpus.claims
    )
    bundle = build_route_preregistration(
        cohort,
        selected_arm=SELECTED,
        standard_version="v1",
        materiality=0.5,
        resamples=200,
        frozen_at=NOW,
    )
    store = InMemoryStore()
    service = build_route_adoption_service(
        store,
        bundle=bundle,
        cohort=cohort,
        corpus_loader=lambda: corpus,
        clock=lambda: NOW.replace(minute=1),
    )
    persist_route_preregistration(service, bundle)
    decision, event = evaluate_route_candidate(service, bundle.preregistration.preregistration_id)
    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert event is None
    integrity = next(row for row in decision.criteria if row.criterion.value == "integrity_floor")
    assert "wrong_person" in integrity.observed


def test_evaluate_twice_yields_one_adoption_event() -> None:
    store, service, bundle, first, _event = _run(extra_candidate_facts=2)
    second, replay = evaluate_route_candidate(service, bundle.preregistration.preregistration_id)
    assert second == first
    assert replay is not None
    assert len(store.adoption_events(ROUTE_SUBJECT_KEY)) == 1
