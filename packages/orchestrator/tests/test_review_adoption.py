from __future__ import annotations

from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    REQUIRED_CHECKS_BY_RELEASE_CLASS,
    AcceptanceOutcome,
    AdoptionMetric,
    CandidateQualification,
    CandidateSubjectKind,
    MetricParameter,
    ReleaseClass,
    build_preregistration,
)
from mip_contracts.config import ReviewPolicy
from mip_contracts.enums import TaskKind
from mip_contracts.testing import InMemoryStore
from mip_gates import ReviewGates
from mip_gates.acceptance import run_review_acceptance
from mip_orchestrator.adoption_service import EvidenceUnavailable
from mip_orchestrator.cli import main
from mip_orchestrator.composition import build_adoption_service
from mip_orchestrator.review_adoption import (
    as_adoption_candidate,
    run_production_research_hold,
    submit,
)


def _result():
    policy = ReviewPolicy(task=TaskKind.render_review, independence="separate_model")
    return run_review_acceptance(
        policy,
        ReviewGates(reviewer_model="fixture/reviewer"),
        None,
        research_hold_runner=run_production_research_hold,
    )


def test_candidate_round_trips_through_adoption_service() -> None:
    result = _result()
    store = InMemoryStore()
    service = build_adoption_service(
        store,
        artifact_readers={
            CandidateSubjectKind.review_policy: lambda ref: (
                result if ref == result.content_checksum else None
            )
        },
    )
    candidate = submit(result, service)

    assert candidate.subject_kind is CandidateSubjectKind.review_policy
    assert candidate.subject_key == "render_review:fixture/reviewer"
    assert candidate.qualification is CandidateQualification.qualified
    assert candidate.payload_ref == result.content_checksum
    assert candidate.submitted_by == "#619"
    assert store.adoption_candidate(candidate.candidate_id) == candidate


def test_unavailable_live_measurements_record_insufficient_evidence_normally() -> None:
    result = _result()
    store = InMemoryStore()
    evaluation_time = datetime.now(UTC) + timedelta(hours=1)

    def unavailable(**_values):
        raise EvidenceUnavailable("live review-policy measurement is unavailable")

    service = build_adoption_service(
        store,
        artifact_readers={CandidateSubjectKind.review_policy: lambda _ref: result},
        measurement_executors={
            check: unavailable
            for check in REQUIRED_CHECKS_BY_RELEASE_CLASS[ReleaseClass.research_review_route]
        },
        clock=lambda: evaluation_time,
    )
    candidate = submit(result, service)
    incumbent = "1" * 64
    preregistration = build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        incumbent_ref=incumbent,
        baseline_ref=incumbent,
        target_spec_ref=None,
        cohort_ref="2" * 64,
        primary_metric=AdoptionMetric.correctly_accepted_unique_useful_facts,
        secondary_metrics=(AdoptionMetric.material_fact_precision,),
        metric_parameters=(
            MetricParameter(
                metric=AdoptionMetric.correctly_accepted_unique_useful_facts,
                name="primary_metric_label",
                value="caught_factual_defects",
            ),
        ),
        top_k=1,
        materiality=1.0,
        non_inferiority_bound=0.0,
        min_relative_improvement=0.05,
        resampling_unit="household",
        resamples=100,
        seed="issue-619-review-policy-v1",
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=candidate.created_at + timedelta(microseconds=1),
    )
    service.preregister(preregistration)
    decision = service.evaluate(preregistration.preregistration_id)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert store.acceptance_decision(decision.decision_id) == decision
    assert store.acceptance_evidence_for_evaluation(decision.evaluation_ref) is not None


def test_candidate_builder_never_creates_a_decision() -> None:
    candidate = as_adoption_candidate(_result())
    assert set(type(candidate).model_fields) == {
        "candidate_id",
        "subject_kind",
        "subject_key",
        "release_class",
        "qualification",
        "payload_ref",
        "submitted_by",
        "supersedes",
        "created_at",
        "content_checksum",
    }


def test_dry_run_prints_six_classes_and_refuses_to_record(tmp_path: Path) -> None:
    out = StringIO()
    destination = tmp_path / "receipts"
    code = main(
        [
            "--config",
            "config.yaml",
            "review-acceptance",
            "--profile",
            "low",
            "--dry-run",
            "--record",
            str(destination),
        ],
        out=out,
    )
    assert code == 2
    assert "--record requires a live receipt" in out.getvalue()
    assert not destination.exists()

    out = StringIO()
    code = main(
        [
            "--config",
            "config.yaml",
            "review-acceptance",
            "--profile",
            "low",
            "--dry-run",
        ],
        out=out,
    )
    assert code == 0
    output = out.getvalue()
    for label in (
        "hallucination",
        "wrong-person",
        "contact-data",
        "unsupported-inference",
        "malformed-response",
        "local-only-failure",
    ):
        assert label in output
    assert output.count("NOT-MEASURED") == 1
