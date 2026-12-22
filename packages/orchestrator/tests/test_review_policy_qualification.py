"""Production reachability for durable same-model review qualification."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from mip_learning.acceptance import evaluate

from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    DEFAULT_RESAMPLES,
    MIN_RELATIVE_IMPROVEMENT,
    PRECISION_NON_INFERIORITY_BOUND,
    REQUIRED_CHECK_VERSION_BY_KIND,
    REQUIRED_CHECKS_BY_RELEASE_CLASS,
    AdoptionEventKind,
    AdoptionMetric,
    CandidateQualification,
    CandidateSubjectKind,
    DataOrigin,
    IntegrityCaseResult,
    PairedInterval,
    PrimaryMetricObservation,
    ReleaseClass,
    RequiredCheck,
    RequiredCheckReceipt,
    RequiredCheckStatus,
    RollbackTrigger,
    adoption_checksum,
    build_acceptance_evidence,
    build_adoption_candidate,
    build_adoption_event,
    build_comparison_record,
    build_evaluation_record,
    build_integrity_floor_result,
    build_preregistration,
)
from mip_contracts.config import (
    AppConfig,
    ReviewPolicy,
    ReviewPolicyConfig,
    RoutingEntry,
    RoutingTable,
)
from mip_contracts.domain import Slot
from mip_contracts.enums import (
    IdentityStatus,
    RenderKind,
    ResolvedBy,
    SignalFamily,
    SlotState,
    TaskKind,
)
from mip_contracts.ids import HouseholdId, ModelRef
from mip_contracts.render import RenderDoc, RenderLine, RenderSection
from mip_contracts.testing import FakeLLMService, InMemoryStore
from mip_contracts.testing.integrity_cases import INTEGRITY_FLOOR_SUITE
from mip_gates import RenderContext, ReviewGates
from mip_orchestrator.bridges import _build_gates, _ContextualGate
from mip_orchestrator.composition import build_adoption_service

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
MODEL = "codex/same"
HOUSEHOLD = HouseholdId("household-review-qualification")


def _checksum(label: str) -> str:
    return adoption_checksum({"review-qualification-fixture": label})


def _persisted_review_authority(
    store: InMemoryStore,
    *,
    subject_key: str,
    origin: DataOrigin = DataOrigin.real_first_party,
    promote: bool = True,
    rollback: bool = False,
):
    payload_ref = _checksum(f"payload:{subject_key}")
    incumbent_ref = _checksum(f"incumbent:{subject_key}")
    candidate = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.review_policy,
        subject_key=subject_key,
        release_class=ReleaseClass.research_review_route,
        qualification=CandidateQualification.qualified,
        payload_ref=payload_ref,
        submitted_by="#619",
        supersedes=incumbent_ref,
        created_at=NOW,
    )
    preregistration = build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        incumbent_ref=incumbent_ref,
        baseline_ref=_checksum("baseline"),
        target_spec_ref=None,
        cohort_ref=_checksum("cohort"),
        primary_metric=AdoptionMetric.correctly_accepted_unique_useful_facts,
        secondary_metrics=(
            AdoptionMetric.material_fact_precision,
            AdoptionMetric.measured_cost_per_unit,
            AdoptionMetric.latency_p95,
        ),
        metric_parameters=(),
        top_k=1,
        materiality=0.10,
        non_inferiority_bound=PRECISION_NON_INFERIORITY_BOUND,
        min_relative_improvement=MIN_RELATIVE_IMPROVEMENT,
        resampling_unit="household",
        resamples=DEFAULT_RESAMPLES,
        seed="review-qualification-fixture",
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=NOW + timedelta(minutes=1),
    )
    integrity = build_integrity_floor_result(
        suite=INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
        case_results=tuple(
            IntegrityCaseResult(
                case_id=case.case_id,
                kind=case.kind,
                candidate_ref=candidate.content_checksum,
                passed=True,
                observed="fixture candidate refused the seeded negative",
                detail="",
            )
            for case in INTEGRITY_FLOOR_SUITE.cases
            if candidate.subject_kind in case.subject_kinds
        ),
        ran_at=NOW + timedelta(minutes=2),
    )
    interval = PairedInterval(
        point=0.08,
        low=0.02,
        high=0.14,
        resamples=DEFAULT_RESAMPLES,
        seed="review-qualification-fixture",
        unit="household",
    )
    comparison = build_comparison_record(
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=candidate.content_checksum,
        arm="vs_incumbent",
        primary=interval,
        relative_point_estimate=0.08,
        precision_delta=PairedInterval(
            point=-0.004,
            low=-0.004,
            high=0.002,
            resamples=DEFAULT_RESAMPLES,
            seed="review-qualification-fixture",
            unit="household",
        ),
        supporting=(),
    )
    evaluation = build_evaluation_record(
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        data_origin=origin,
        comparisons=(comparison,),
        integrity_result_ref=integrity.content_checksum,
        replay_before_ref=None,
        replay_after_ref=None,
        unavailable_inputs=(),
        sample_size=60,
        household_count=60,
        excluded_row_counts={},
        holdout_touch_count=1,
        computed_at=NOW + timedelta(minutes=3),
    )
    checks = tuple(
        RequiredCheckReceipt(
            check=check,
            check_version=REQUIRED_CHECK_VERSION_BY_KIND[check],
            candidate_ref=candidate.content_checksum,
            candidate_artifact_ref=candidate.payload_ref,
            run_ref=_checksum(f"run:{check.value}"),
            result_ref=_checksum(f"result:{check.value}"),
            status=RequiredCheckStatus.passed,
            started_at=NOW + timedelta(minutes=1),
            completed_at=NOW + timedelta(minutes=2),
        )
        for check in sorted(
            REQUIRED_CHECKS_BY_RELEASE_CLASS[candidate.release_class],
            key=lambda item: item.value,
        )
    )
    evidence = build_acceptance_evidence(
        preregistration_ref=preregistration.content_checksum,
        evaluation_ref=evaluation.content_checksum,
        integrity_result_ref=integrity.content_checksum,
        candidate=candidate,
        required_checks=checks,
        replay_correction=None,
        unavailable_input_inventory=None,
        split_observation=None,
        primary_metric_observation=PrimaryMetricObservation(
            result_ref=next(
                row.result_ref for row in checks if row.check is RequiredCheck.comparison_replay
            ),
            supportable=True,
            evaluated_top_k=None,
            observed_at=NOW + timedelta(minutes=2),
        ),
        observed_at=NOW + timedelta(minutes=4),
    )
    decision = evaluate(preregistration, evaluation, integrity, evidence)
    store.put_adoption_candidate(candidate)
    store.put_preregistration(preregistration)
    store.put_integrity_floor_result(integrity)
    store.put_evaluation(evaluation)
    store.put_acceptance_evidence(evidence)
    store.put_acceptance_decision(decision)

    if promote:
        artifacts = {
            payload_ref: {"content_checksum": payload_ref},
            incumbent_ref: {"content_checksum": incumbent_ref},
        }
        service = build_adoption_service(
            store,
            artifact_readers={CandidateSubjectKind.review_policy: lambda ref: artifacts.get(ref)},
            clock=lambda: NOW + timedelta(minutes=5),
        )
        promotion = service.apply_decision(decision.decision_id)
        if rollback:
            rolled_back = build_adoption_event(
                sequence=promotion.sequence + 1,
                subject_kind=candidate.subject_kind,
                subject_key=candidate.subject_key,
                kind=AdoptionEventKind.rollback,
                decision_ref=decision.content_checksum,
                prior_version_checksum=candidate.payload_ref,
                new_version_checksum=incumbent_ref,
                new_payload_ref=incumbent_ref,
                trigger=RollbackTrigger.service_regression,
                reverts_event_id=promotion.event_id,
                caller_context="service.adoption.rollback",
                recorded_at=NOW + timedelta(minutes=6),
            )
            store.append_adoption_event(rolled_back, expected_current=candidate.payload_ref)
    return evidence, decision


def _config(*, evidence_ref: str, decision_ref: str) -> AppConfig:
    return AppConfig(
        dossier_prose_enabled=True,
        adversarial_render_review_enabled=True,
        routing=RoutingTable(
            entries=[
                RoutingEntry(task=TaskKind.dossier_prose, chain=[ModelRef(MODEL)]),
                RoutingEntry(task=TaskKind.render_review, chain=[ModelRef(MODEL)]),
            ]
        ),
        review=ReviewPolicyConfig(
            policies=(
                ReviewPolicy(task=TaskKind.research_review, independence="separate_model"),
                ReviewPolicy(
                    task=TaskKind.render_review,
                    independence="same_model_separate_context",
                    acceptance_evidence=evidence_ref,
                    adoption_decision=decision_ref,
                    fallback="hold",
                ),
            )
        ),
    )


def _review(store: InMemoryStore, config: AppConfig):
    llm = FakeLLMService(
        responses={
            TaskKind.render_review: {
                "passed": True,
                "grounding_ok": True,
                "identity_discipline_ok": True,
                "tone_ok": True,
                "unknowns_complete": True,
                "reasons": [],
                "notes": "qualification fixture",
            }
        }
    )
    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=HOUSEHOLD,
        sections=[
            RenderSection(
                name="Capacity",
                rows=[
                    RenderLine(
                        slot="capacity_band",
                        state_glyph="✓",
                        text="Documented capacity evidence.",
                        source_url="https://example.test/source",
                        source_date="2026-09-01",
                        provenance="research",
                    )
                ],
            )
        ],
    )
    slot = Slot(
        household_id=HOUSEHOLD,
        slot_name="capacity_band",
        family=SignalFamily.capacity,
        state=SlotState.CONFIRMED,
        resolved_by=ResolvedBy.research,
        research_contributed=True,
    )
    gate = _ContextualGate(
        _build_gates(ReviewGates, llm, config, adoption_store=store),
        RenderContext(slots=[slot], identity_status=IdentityStatus.CONFIRMED),
        store,
    )
    return gate.review_render(doc), llm


@pytest.mark.parametrize(
    "authority",
    ("missing", "fabricated", "insufficient", "rollback", "wrong-policy"),
)
def test_same_model_dispatch_refuses_non_authoritative_policy_strings(authority: str) -> None:
    store = InMemoryStore()
    if authority == "missing":
        evidence_ref, decision_ref = "nonexistent-evidence", "nonexistent-decision"
    else:
        evidence, decision = _persisted_review_authority(
            store,
            subject_key=(
                f"{TaskKind.render_review.value}:codex/other"
                if authority == "wrong-policy"
                else f"{TaskKind.render_review.value}:{MODEL}"
            ),
            origin=(
                DataOrigin.unavailable
                if authority == "insufficient"
                else DataOrigin.real_first_party
            ),
            promote=authority not in {"fabricated", "insufficient"},
            rollback=authority == "rollback",
        )
        evidence_ref, decision_ref = evidence.content_checksum, decision.content_checksum

    verdict, llm = _review(
        store,
        _config(evidence_ref=evidence_ref, decision_ref=decision_ref),
    )

    assert verdict.passed is False
    assert not [task for task, _payload in llm.calls if task is TaskKind.render_review]


def test_current_policy_bound_adoption_allows_same_model_dispatch() -> None:
    store = InMemoryStore()
    evidence, decision = _persisted_review_authority(
        store,
        subject_key=f"{TaskKind.render_review.value}:{MODEL}",
    )

    verdict, llm = _review(
        store,
        _config(
            evidence_ref=evidence.content_checksum,
            decision_ref=decision.content_checksum,
        ),
    )

    assert verdict.passed is True
    assert [task for task, _payload in llm.calls] == [TaskKind.render_review]
