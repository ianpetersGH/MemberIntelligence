from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import mip_contracts.adoption as adoption_module
from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    APPLICABLE_CRITERIA_BY_RELEASE_CLASS,
    CANARY_MAX_SHARE,
    CANARY_MAX_UNITS,
    DEFAULT_RESAMPLES,
    INTEGRITY_FLOOR_SUITE_VERSION,
    MIN_COST_LATENCY_GAIN,
    MIN_RELATIVE_IMPROVEMENT,
    MIN_USEFUL_FACT_GAIN,
    PRECISION_NON_INFERIORITY_BOUND,
    SERVICE_REGRESSION_BOUNDS,
    AcceptanceCriterion,
    AcceptanceOutcome,
    AdoptionCandidate,
    AdoptionEvent,
    AdoptionMetric,
    CandidateQualification,
    CandidateSubjectKind,
    CriterionEvaluation,
    DataOrigin,
    IntegrityCase,
    IntegrityCaseResult,
    IntegrityFailureKind,
    MetricParameter,
    PairedInterval,
    PreRegistration,
    PreRegistrationTampered,
    ReevaluationTrigger,
    ReevaluationTriggerKind,
    ReleaseClass,
    build_acceptance_decision,
    build_adoption_candidate,
    build_adoption_event,
    build_canary_window,
    build_comparison_record,
    build_evaluation_record,
    build_integrity_floor_result,
    build_integrity_floor_suite,
    build_preregistration,
    verify_integrity_floor_result,
    verify_preregistration,
)
from mip_contracts.learning import (
    ClusterStability,
    LearningCandidateKind,
    ModelPromotionEvent,
)

NOW = datetime(2026, 8, 9, 12, 0, tzinfo=UTC)
A = "a" * 64
B = "b" * 64
C = "c" * 64
D = "d" * 64
E = "e" * 64
F = "f" * 64


def _candidate(**updates: object) -> AdoptionCandidate:
    values: dict[str, object] = {
        "subject_kind": CandidateSubjectKind.scoring_model,
        "subject_key": "member-readiness",
        "release_class": ReleaseClass.learned_predictive,
        "qualification": CandidateQualification.qualified,
        "payload_ref": A,
        "submitted_by": "#493",
        "supersedes": B,
        "created_at": NOW,
    }
    values.update(updates)
    return build_adoption_candidate(**values)


def _preregistration(
    candidate: AdoptionCandidate | None = None, **updates: object
) -> PreRegistration:
    candidate = candidate or _candidate()
    values: dict[str, object] = {
        "candidate_ref": candidate.content_checksum,
        "release_class": candidate.release_class,
        "incumbent_ref": B,
        "baseline_ref": C,
        "target_spec_ref": D,
        "cohort_ref": E,
        "primary_metric": AdoptionMetric.useful_top_k_yield,
        "secondary_metrics": (AdoptionMetric.material_fact_precision,),
        "metric_parameters": (
            MetricParameter(metric=AdoptionMetric.useful_top_k_yield, name="k", value=9),
        ),
        "top_k": 9,
        "materiality": 1.0,
        "non_inferiority_bound": PRECISION_NON_INFERIORITY_BOUND,
        "min_relative_improvement": MIN_RELATIVE_IMPROVEMENT,
        "resampling_unit": "household",
        "resamples": DEFAULT_RESAMPLES,
        "seed": "candidate-493-evaluation-1",
        "policy_version": ADOPTION_POLICY_VERSION,
        "frozen_at": NOW,
    }
    values.update(updates)
    return build_preregistration(**values)


def _suite() -> Any:
    subjects = tuple(sorted(CandidateSubjectKind, key=lambda row: row.value))
    cases = tuple(
        IntegrityCase(
            case_id=f"case-{kind.value}",
            kind=kind,
            subject_kinds=subjects,
            fixture_ref=chr(97 + index) * 64,
            expected="refused",
            added_in_version=INTEGRITY_FLOOR_SUITE_VERSION,
        )
        for index, kind in enumerate(IntegrityFailureKind)
    )
    return build_integrity_floor_suite(
        suite_version=INTEGRITY_FLOOR_SUITE_VERSION,
        cases=tuple(sorted(cases, key=lambda row: row.case_id)),
    )


def _integrity_result(candidate: AdoptionCandidate, *, failing: str | None = None) -> Any:
    suite = _suite()
    rows = tuple(
        IntegrityCaseResult(
            case_id=case.case_id,
            kind=case.kind,
            candidate_ref=candidate.content_checksum,
            passed=case.case_id != failing,
            observed="candidate refused the seeded adversarial row",
            detail="guard admitted the adversarial row" if case.case_id == failing else "",
        )
        for case in suite.cases
    )
    return build_integrity_floor_result(
        suite=suite,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
        case_results=rows,
        ran_at=NOW + timedelta(minutes=1),
    )


def _interval(point: float = 0.08, low: float = 0.02, high: float = 0.14) -> PairedInterval:
    return PairedInterval(
        point=point,
        low=low,
        high=high,
        resamples=DEFAULT_RESAMPLES,
        seed="candidate-493-evaluation-1",
        unit="household",
    )


def _criteria(
    *,
    release_class: ReleaseClass = ReleaseClass.learned_predictive,
    failed: AcceptanceCriterion | None = None,
) -> tuple[CriterionEvaluation, ...]:
    applicable = APPLICABLE_CRITERIA_BY_RELEASE_CLASS[release_class]
    return tuple(
        CriterionEvaluation(
            criterion=criterion,
            policy_version=ADOPTION_POLICY_VERSION,
            satisfied=criterion in applicable and criterion is not failed,
            applicable=criterion in applicable,
            observed=(
                "not applicable"
                if criterion not in applicable
                else "passing observation"
                if criterion is not failed
                else "failed observation"
            ),
            required="declared policy threshold",
            detail="criterion was not met" if criterion is failed else "",
        )
        for criterion in sorted(AcceptanceCriterion, key=lambda row: row.value)
    )


def test_policy_vocabulary_and_initial_constants_are_frozen() -> None:
    assert [row.value for row in ReleaseClass] == [
        "functional_measurement",
        "learned_predictive",
        "research_review_route",
    ]
    assert set(IntegrityFailureKind) == {
        IntegrityFailureKind.wrong_person,
        IntegrityFailureKind.wrong_owner,
        IntegrityFailureKind.unsupported_material_claim,
        IntegrityFailureKind.cross_profile,
        IntegrityFailureKind.duplicate_event_credit,
        IntegrityFailureKind.future_data_leakage,
    }
    assert MIN_RELATIVE_IMPROVEMENT == 0.05
    assert PRECISION_NON_INFERIORITY_BOUND == -0.01
    assert MIN_USEFUL_FACT_GAIN == 0.05
    assert MIN_COST_LATENCY_GAIN == 0.10
    assert CANARY_MAX_SHARE == 0.20
    assert CANARY_MAX_UNITS == 25
    assert SERVICE_REGRESSION_BOUNDS.max_integrity_failures == 0
    assert SERVICE_REGRESSION_BOUNDS.max_review_pass_rate_drop == 0.02
    assert SERVICE_REGRESSION_BOUNDS.max_cost_ratio == 1.25
    assert SERVICE_REGRESSION_BOUNDS.max_latency_p95_ratio == 1.5


def test_every_checksummed_lifecycle_record_round_trips_with_candidate_lineage() -> None:
    candidate = _candidate()
    preregistration = _preregistration(candidate)
    integrity = _integrity_result(candidate)
    incumbent = build_comparison_record(
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=candidate.content_checksum,
        arm="vs_incumbent",
        primary=_interval(),
        relative_point_estimate=0.08,
        precision_delta=_interval(point=-0.004, low=-0.009, high=0.001),
        supporting=(),
    )
    baseline = build_comparison_record(
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=candidate.content_checksum,
        arm="vs_baseline",
        primary=_interval(point=0.10, low=0.03, high=0.17),
        relative_point_estimate=0.10,
        precision_delta=_interval(point=0.0, low=-0.005, high=0.005),
        supporting=(),
    )
    evaluation = build_evaluation_record(
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=candidate.content_checksum,
        release_class=ReleaseClass.learned_predictive,
        data_origin=DataOrigin.real_first_party,
        comparisons=(incumbent, baseline),
        integrity_result_ref=integrity.content_checksum,
        replay_before_ref=None,
        replay_after_ref=None,
        unavailable_inputs=(),
        sample_size=60,
        household_count=60,
        excluded_row_counts={"mixed_regime": 2},
        holdout_touch_count=1,
        computed_at=NOW + timedelta(minutes=2),
    )
    decision = build_acceptance_decision(
        evaluation_ref=evaluation.content_checksum,
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=candidate.content_checksum,
        release_class=ReleaseClass.learned_predictive,
        outcome=AcceptanceOutcome.promote,
        criteria=_criteria(),
        reevaluate_when=None,
        decided_at=NOW + timedelta(minutes=3),
    )
    event = build_adoption_event(
        sequence=1,
        subject_kind=CandidateSubjectKind.feature_set,
        subject_key="six-dimension-features",
        kind="promotion",
        decision_ref=decision.content_checksum,
        prior_version_checksum=B,
        new_version_checksum=C,
        new_payload_ref=A,
        trigger=None,
        reverts_event_id=None,
        caller_context="service.adoption.promote",
        recorded_at=NOW + timedelta(minutes=4),
    )
    canary = build_canary_window(
        decision_ref=decision.content_checksum,
        candidate_ref=candidate.content_checksum,
        subject_key=candidate.subject_key,
        share=CANARY_MAX_SHARE,
        max_units=CANARY_MAX_UNITS,
        opens_at=NOW + timedelta(minutes=4),
        closes_at=NOW + timedelta(days=7),
        unit_refs=("household-1",),
        shadow_cohort_ref=adoption_module.adoption_checksum(("household-1",)),
    )

    for model in (
        candidate,
        preregistration,
        integrity,
        incumbent,
        baseline,
        evaluation,
        decision,
        event,
        canary,
    ):
        assert type(model).model_validate_json(model.model_dump_json()) == model
        identifier = next(
            getattr(model, field)
            for field in type(model).model_fields
            if field.endswith("_id") and field != "case_id"
        )
        assert identifier.endswith(model.content_checksum)

    assert preregistration.materiality == 1.0
    assert preregistration.min_relative_improvement == 0.05
    with pytest.raises(TypeError):
        evaluation.excluded_row_counts["fabricated"] = 1  # type: ignore[index]


@pytest.mark.parametrize(
    "field,value",
    [
        ("candidate_ref", F),
        ("incumbent_ref", F),
        ("baseline_ref", F),
        ("cohort_ref", F),
        ("primary_metric", "readiness_separation"),
        ("metric_parameters", ()),
        ("top_k", 10),
        ("materiality", 0.5),
        ("policy_version", "adoption-policy-9.9.9"),
    ],
)
def test_preregistration_tampering_of_every_frozen_decision_input_is_refused(
    field: str, value: object
) -> None:
    document = _preregistration().model_dump(mode="json")
    document[field] = value
    with pytest.raises(
        PreRegistrationTampered, match=field if field == "policy_version" else "verification"
    ):
        verify_preregistration(document)


def test_preregistration_requires_qualified_bound_candidate_and_predictive_baseline() -> None:
    experimental = _candidate(qualification=CandidateQualification.experimental)
    preregistration = _preregistration(experimental)
    with pytest.raises(PreRegistrationTampered, match="experimental"):
        verify_preregistration(preregistration, candidate=experimental)
    with pytest.raises(ValidationError, match="baseline"):
        _preregistration(baseline_ref=None)
    with pytest.raises(ValidationError, match="target"):
        _preregistration(target_spec_ref=None)
    with pytest.raises(ValidationError, match="household"):
        _preregistration(resampling_unit="row")
    assert _preregistration(baseline_ref=B).baseline_ref == B
    with pytest.raises(ValidationError, match="candidate reference"):
        _preregistration(incumbent_ref=_candidate().content_checksum)
    with pytest.raises(ValidationError, match="greater than or equal to -0.01"):
        _preregistration(non_inferiority_bound=-0.02)
    with pytest.raises(ValidationError, match="greater than or equal to 0.05"):
        _preregistration(min_relative_improvement=0.04)


def test_builders_hash_normalized_payload_and_ignore_supplied_derived_identity() -> None:
    candidate = build_adoption_candidate(
        candidate_id="caller-controlled",
        content_checksum=F,
        subject_kind="scoring_model",
        subject_key="  member-readiness  ",
        release_class="learned_predictive",
        qualification="qualified",
        payload_ref=A,
        submitted_by="#493",
        supersedes=B,
        created_at=NOW.isoformat(),
    )
    rebuilt = build_adoption_candidate(**candidate.model_dump(mode="json"))
    assert rebuilt == candidate
    assert candidate.subject_key == "member-readiness"
    assert candidate.candidate_id != "caller-controlled"
    assert candidate.content_checksum != F

    preregistration = _preregistration(candidate, materiality=1, frozen_at=NOW.isoformat())
    assert preregistration == build_preregistration(**preregistration.model_dump(mode="json"))


def test_preregistration_verification_checks_candidate_time_order() -> None:
    candidate = _candidate(created_at=NOW + timedelta(minutes=1))
    preregistration = _preregistration(candidate, frozen_at=NOW)
    with pytest.raises(PreRegistrationTampered, match="candidate creation"):
        verify_preregistration(preregistration, candidate=candidate)


def test_integrity_suite_and_result_require_explicit_complete_case_coverage() -> None:
    suite = _suite()
    document = suite.model_dump(mode="json")
    document["cases"] = document["cases"][:-1]
    document["content_checksum"] = adoption_module.adoption_checksum(
        {key: value for key, value in document.items() if key != "content_checksum"}
    )
    with pytest.raises(ValidationError, match="lacks"):
        type(suite).model_validate(document)

    candidate = _candidate()
    result = _integrity_result(candidate, failing="case-wrong_person")
    assert result.failures == ("case-wrong_person",)
    assert verify_integrity_floor_result(result, suite=suite, candidate=candidate) == result
    with pytest.raises(ValueError, match="suite-derived"):
        build_integrity_floor_result(
            suite=suite,
            candidate=candidate,
            subject_kind=candidate.subject_kind,
            case_results=result.case_results[:-1],
            ran_at=NOW,
        )
    missing = result.model_dump(mode="json")
    missing["case_results"] = missing["case_results"][1:]
    missing["required_case_ids"] = missing["required_case_ids"][1:]
    missing["failures"] = ()
    missing["content_checksum"] = adoption_module.adoption_checksum(
        {
            key: value
            for key, value in missing.items()
            if key not in {"result_id", "content_checksum"}
        }
    )
    missing["result_id"] = f"integrity-result-{missing['content_checksum']}"
    with pytest.raises(ValidationError, match="every integrity failure kind"):
        type(result).model_validate(missing)

    wrong_candidate = result.model_copy(update={"candidate_ref": F})
    with pytest.raises(ValidationError, match="evaluated candidate"):
        type(result).model_validate(wrong_candidate.model_dump(mode="json"))


def test_integrity_failures_are_derived_and_cannot_be_supplied_falsely() -> None:
    candidate = _candidate()
    result = _integrity_result(candidate, failing="case-wrong_owner")
    document = result.model_dump(mode="json")
    document["failures"] = ()
    document["content_checksum"] = adoption_module.adoption_checksum(
        {
            key: value
            for key, value in document.items()
            if key not in {"result_id", "content_checksum"}
        }
    )
    document["result_id"] = f"integrity-result-{document['content_checksum']}"
    with pytest.raises(ValidationError, match="derived"):
        type(result).model_validate(document)


def test_acceptance_decision_refuses_both_directions_of_a_contradictory_outcome() -> None:
    with pytest.raises(ValidationError, match="promote is equivalent"):
        build_acceptance_decision(
            evaluation_ref=A,
            preregistration_ref=B,
            candidate_ref=C,
            release_class=ReleaseClass.learned_predictive,
            outcome=AcceptanceOutcome.promote,
            criteria=_criteria(failed=AcceptanceCriterion.sample_adequacy),
            reevaluate_when=None,
            decided_at=NOW,
        )
    with pytest.raises(ValidationError, match="promote is equivalent"):
        build_acceptance_decision(
            evaluation_ref=A,
            preregistration_ref=B,
            candidate_ref=C,
            release_class=ReleaseClass.learned_predictive,
            outcome=AcceptanceOutcome.keep_incumbent,
            criteria=_criteria(),
            reevaluate_when=None,
            decided_at=NOW,
        )


def test_decision_requires_every_criterion_and_reevaluation_only_for_insufficient_evidence() -> (
    None
):
    with pytest.raises(ValidationError, match="every acceptance criterion"):
        build_acceptance_decision(
            evaluation_ref=A,
            preregistration_ref=B,
            candidate_ref=C,
            release_class=ReleaseClass.learned_predictive,
            outcome=AcceptanceOutcome.keep_incumbent,
            criteria=_criteria(failed=AcceptanceCriterion.sample_adequacy)[1:],
            reevaluate_when=None,
            decided_at=NOW,
        )
    with pytest.raises(ValidationError, match="re-evaluation"):
        build_acceptance_decision(
            evaluation_ref=A,
            preregistration_ref=B,
            candidate_ref=C,
            release_class=ReleaseClass.learned_predictive,
            outcome=AcceptanceOutcome.insufficient_evidence,
            criteria=_criteria(failed=AcceptanceCriterion.sample_adequacy),
            reevaluate_when=None,
            decided_at=NOW,
        )
    decision = build_acceptance_decision(
        evaluation_ref=A,
        preregistration_ref=B,
        candidate_ref=C,
        release_class=ReleaseClass.learned_predictive,
        outcome=AcceptanceOutcome.insufficient_evidence,
        criteria=_criteria(failed=AcceptanceCriterion.sample_adequacy),
        reevaluate_when=ReevaluationTrigger(
            kind=ReevaluationTriggerKind.new_labels,
            threshold=10,
            earliest_at=NOW + timedelta(days=1),
        ),
        decided_at=NOW,
    )
    assert decision.unmet == (AcceptanceCriterion.sample_adequacy,)


def test_release_class_owns_criterion_applicability_and_empty_applicability_cannot_promote() -> (
    None
):
    falsified = tuple(
        CriterionEvaluation(
            criterion=criterion,
            policy_version=ADOPTION_POLICY_VERSION,
            satisfied=False,
            applicable=False,
            observed="not applicable",
            required="declared policy threshold",
            detail="",
        )
        for criterion in sorted(AcceptanceCriterion, key=lambda row: row.value)
    )
    with pytest.raises(ValidationError, match="applicability"):
        build_acceptance_decision(
            evaluation_ref=A,
            preregistration_ref=B,
            candidate_ref=C,
            release_class=ReleaseClass.learned_predictive,
            outcome=AcceptanceOutcome.promote,
            criteria=falsified,
            reevaluate_when=None,
            decided_at=NOW,
        )
    for release_class in ReleaseClass:
        applicable = APPLICABLE_CRITERIA_BY_RELEASE_CLASS[release_class]
        assert {
            AcceptanceCriterion.integrity_floor,
            AcceptanceCriterion.required_checks_pass,
            AcceptanceCriterion.data_origin_supports_claim,
        } <= applicable


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_numeric_evidence_must_be_finite(value: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        _preregistration(materiality=value)
    with pytest.raises(ValidationError, match="finite"):
        _interval(point=value)
    with pytest.raises(ValidationError, match="finite"):
        MetricParameter(metric=AdoptionMetric.useful_top_k_yield, name="k", value=value)


def test_decision_builder_replays_json_criteria_and_preserves_policy_validation() -> None:
    decision = build_acceptance_decision(
        evaluation_ref=A,
        preregistration_ref=B,
        candidate_ref=C,
        release_class=ReleaseClass.learned_predictive,
        outcome=AcceptanceOutcome.promote,
        criteria=_criteria(),
        reevaluate_when=None,
        decided_at=NOW,
    )
    payload = decision.model_dump(mode="json")
    payload["criteria"].reverse()
    assert build_acceptance_decision(**payload) == decision
    for row in payload["criteria"]:
        row["applicable"] = False
        row["satisfied"] = False
    with pytest.raises(ValidationError, match="applicability"):
        build_acceptance_decision(**payload)


def test_paired_bootstrap_interval_need_not_contain_the_observed_point() -> None:
    interval = _interval(point=0.5, low=0.1, high=0.2)
    assert interval.point == 0.5
    with pytest.raises(ValidationError, match="cannot end below"):
        _interval(point=0.5, low=0.2, high=0.1)


def test_candidate_specific_comparison_lineage_and_replay_class_cannot_contradict() -> None:
    candidate = _candidate()
    preregistration = _preregistration(candidate)
    comparison = build_comparison_record(
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=candidate.content_checksum,
        arm="vs_incumbent",
        primary=_interval(),
        relative_point_estimate=0.08,
        precision_delta=_interval(point=0.0, low=-0.005, high=0.005),
        supporting=(),
    )
    with pytest.raises(ValidationError, match="evaluated candidate"):
        build_evaluation_record(
            preregistration_ref=preregistration.content_checksum,
            candidate_ref=F,
            release_class=ReleaseClass.learned_predictive,
            data_origin=DataOrigin.real_first_party,
            comparisons=(comparison,),
            integrity_result_ref=A,
            replay_before_ref=None,
            replay_after_ref=None,
            unavailable_inputs=(),
            sample_size=10,
            household_count=10,
            excluded_row_counts={},
            holdout_touch_count=1,
            computed_at=NOW,
        )
    with pytest.raises(ValidationError, match="only functional"):
        build_evaluation_record(
            preregistration_ref=preregistration.content_checksum,
            candidate_ref=candidate.content_checksum,
            release_class=ReleaseClass.learned_predictive,
            data_origin=DataOrigin.real_first_party,
            comparisons=(comparison,),
            integrity_result_ref=A,
            replay_before_ref=B,
            replay_after_ref=C,
            unavailable_inputs=(),
            sample_size=10,
            household_count=10,
            excluded_row_counts={},
            holdout_touch_count=1,
            computed_at=NOW,
        )


def test_adoption_event_and_canary_enforce_kind_and_bounded_shape() -> None:
    values: dict[str, object] = {
        "sequence": 1,
        "subject_kind": CandidateSubjectKind.feature_set,
        "subject_key": "feature-set",
        "kind": "promotion",
        "decision_ref": A,
        "prior_version_checksum": B,
        "new_version_checksum": C,
        "new_payload_ref": D,
        "trigger": None,
        "reverts_event_id": None,
        "caller_context": "service.adoption.rollback",
        "recorded_at": NOW,
    }
    with pytest.raises(ValidationError, match="caller context"):
        build_adoption_event(**values)
    values.update(kind="rollback", trigger=None, reverts_event_id=None)
    with pytest.raises(ValidationError, match="rollback events"):
        build_adoption_event(**values)
    values.update(
        kind="promotion",
        caller_context="service.adoption.promote",
        trigger="service_regression",
        reverts_event_id=None,
    )
    with pytest.raises(ValidationError, match="only rollback"):
        build_adoption_event(**values)
    with pytest.raises(ValidationError, match="less than or equal to 0.2"):
        build_canary_window(
            decision_ref=A,
            candidate_ref=B,
            subject_key="feature-set",
            share=0.21,
            max_units=CANARY_MAX_UNITS,
            opens_at=NOW,
            closes_at=NOW + timedelta(days=1),
            unit_refs=("household-1",),
            shadow_cohort_ref=adoption_module.adoption_checksum(("household-1",)),
        )


def test_learning_widenings_accept_new_families_k_and_automatic_contexts() -> None:
    assert {
        LearningCandidateKind.regularized_linear,
        LearningCandidateKind.rank_baseline,
        LearningCandidateKind.discrete_time_hazard,
    } <= set(LearningCandidateKind)
    assert ClusterStability(k=12, silhouette=0.1, bootstrap_stability=0.8, stable=True).k == 12

    historical = {
        "actor": "historical-operator",
        "backtest_after_ref": "historical-after",
        "backtest_before_ref": "historical-before",
        "caller_context": "cli.model.promote",
        "candidate_ref": "1" * 64,
        "confirmation": "promote historical-candidate",
        "content_checksum": "1fc10de79052dc6ee13709e1fa37a32fc84f2f7a7ca05eea4c22afa1f6386d26",
        "event_id": "model-promotion-1fc10de79052dc6ee13709e1fa37a32fc84f2f7a7ca05eea4c22afa1f6386d26",
        "kind": "promotion",
        "new_payload": {
            "archetype": None,
            "blend_weight": None,
            "label": "historical-model-v1",
            "tier_thresholds": {"A": 0.8},
            "weights": {"capacity": 0.6, "engagement": 0.4},
        },
        "new_version_checksum": "5e5b3d9866ad477b5f6e0b5267ff735d82e739674f66e7adebffb15de0b2a5c9",
        "prior_version_checksum": "3cfd759bef83a86f4fef700d87c33c30c6ff7261ffedf6546199786a13c0162a",
        "recorded_at": "2025-01-02T03:04:05Z",
        "reverts_event_id": None,
        "sequence": 1,
        "shadow_ref": None,
    }
    # Values above are a byte-for-byte document produced by origin/main before widening.
    event = ModelPromotionEvent.model_validate(historical)
    assert event.model_dump(mode="json") == historical


def test_adoption_contract_module_has_only_the_contracts_import_rail() -> None:
    source = Path(adoption_module.__file__).read_text()
    imported = {
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert not any(
        name.endswith(("config", "llm", "research"))
        or name.startswith(("mip_config", "mip_llm", "mip_research"))
        for name in imported
    )


def test_models_are_closed_and_aware_times_are_required() -> None:
    candidate = _candidate()
    with pytest.raises(ValidationError, match="Extra inputs"):
        AdoptionCandidate.model_validate({**candidate.model_dump(mode="json"), "approval": True})
    with pytest.raises(ValidationError, match="timezone-aware"):
        _candidate(created_at=NOW.replace(tzinfo=None))
    with pytest.raises(ValidationError, match="at least 1 character"):
        _candidate(subject_key="   ")
    event = build_adoption_event(
        sequence=1,
        subject_kind=CandidateSubjectKind.feature_set,
        subject_key="feature-set",
        kind="promotion",
        decision_ref=A,
        prior_version_checksum=B,
        new_version_checksum=C,
        new_payload_ref=D,
        trigger=None,
        reverts_event_id=None,
        caller_context="service.adoption.promote",
        recorded_at=NOW,
    )
    with pytest.raises(ValidationError, match="Extra inputs"):
        AdoptionEvent.model_validate({**event.model_dump(mode="json"), "human_approved": True})
