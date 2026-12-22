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
    AcceptanceCriterion,
    AcceptanceEvidence,
    AcceptanceOutcome,
    AdoptionCandidate,
    AdoptionMetric,
    CandidateQualification,
    CandidateSubjectKind,
    DataOrigin,
    EvaluationRecord,
    IntegrityCaseResult,
    IntegrityFloorResult,
    MetricParameter,
    PairedInterval,
    PreRegistration,
    PreRegistrationTampered,
    PrimaryMetricObservation,
    ReleaseClass,
    ReplayCorrectionObservation,
    RequiredCheck,
    RequiredCheckReceipt,
    RequiredCheckStatus,
    SplitObservation,
    UnavailableInputInventory,
    adoption_checksum,
    build_acceptance_evidence,
    build_adoption_candidate,
    build_comparison_record,
    build_evaluation_record,
    build_integrity_floor_result,
    build_preregistration,
)
from mip_contracts.backtest import MetricValue
from mip_contracts.testing.integrity_cases import INTEGRITY_FLOOR_SUITE

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
FROZEN = NOW + timedelta(minutes=1)
MEASURED = NOW + timedelta(minutes=3)
EVIDENCED = NOW + timedelta(minutes=4)


def _ref(letter: str) -> str:
    return letter * 64


def _subject(release_class: ReleaseClass) -> CandidateSubjectKind:
    return {
        ReleaseClass.functional_measurement: CandidateSubjectKind.engine_version,
        ReleaseClass.learned_predictive: CandidateSubjectKind.scoring_model,
        ReleaseClass.research_review_route: CandidateSubjectKind.review_policy,
    }[release_class]


def _candidate(release_class: ReleaseClass) -> AdoptionCandidate:
    return build_adoption_candidate(
        subject_kind=_subject(release_class),
        subject_key=f"subject/{release_class.value}",
        release_class=release_class,
        qualification=CandidateQualification.qualified,
        payload_ref=_ref("a"),
        submitted_by="#622",
        supersedes=_ref("b"),
        created_at=NOW,
    )


def _preregistration(candidate: AdoptionCandidate) -> PreRegistration:
    release_class = candidate.release_class
    primary = {
        ReleaseClass.functional_measurement: AdoptionMetric.replay_correction,
        ReleaseClass.learned_predictive: AdoptionMetric.useful_top_k_yield,
        ReleaseClass.research_review_route: (AdoptionMetric.correctly_accepted_unique_useful_facts),
    }[release_class]
    secondary = {
        ReleaseClass.functional_measurement: (AdoptionMetric.unavailable_input_exposure,),
        ReleaseClass.learned_predictive: (AdoptionMetric.material_fact_precision,),
        ReleaseClass.research_review_route: (
            AdoptionMetric.material_fact_precision,
            AdoptionMetric.measured_cost_per_unit,
            AdoptionMetric.latency_p95,
        ),
    }[release_class]
    return build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=release_class,
        incumbent_ref=_ref("b"),
        baseline_ref=(None if release_class is ReleaseClass.functional_measurement else _ref("c")),
        target_spec_ref=(_ref("d") if release_class is ReleaseClass.learned_predictive else None),
        cohort_ref=_ref("e"),
        primary_metric=primary,
        secondary_metrics=secondary,
        metric_parameters=(
            (MetricParameter(metric=primary, name="k", value=9),)
            if release_class is ReleaseClass.learned_predictive
            else ()
        ),
        top_k=9,
        materiality=0.10,
        non_inferiority_bound=PRECISION_NON_INFERIORITY_BOUND,
        min_relative_improvement=MIN_RELATIVE_IMPROVEMENT,
        resampling_unit="household",
        resamples=DEFAULT_RESAMPLES,
        seed="acceptance-replay-seed",
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=FROZEN,
    )


def _interval(*, point: float = 0.08, low: float = 0.02, high: float = 0.14) -> PairedInterval:
    return PairedInterval(
        point=point,
        low=low,
        high=high,
        resamples=DEFAULT_RESAMPLES,
        seed="acceptance-replay-seed",
        unit="household",
    )


def _comparison(
    preregistration: PreRegistration,
    *,
    arm: str,
    relative: float = 0.08,
    primary: PairedInterval | None = None,
    precision: PairedInterval | None = None,
    supporting: tuple[MetricValue, ...] = (),
):
    return build_comparison_record(
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=preregistration.candidate_ref,
        arm=arm,
        primary=primary or _interval(),
        relative_point_estimate=relative,
        precision_delta=precision or _interval(point=-0.004, low=-0.004, high=0.002),
        supporting=supporting,
    )


def _integrity(candidate: AdoptionCandidate, *, failing: str | None = None) -> IntegrityFloorResult:
    rows = tuple(
        IntegrityCaseResult(
            case_id=case.case_id,
            kind=case.kind,
            candidate_ref=candidate.content_checksum,
            passed=case.case_id != failing,
            observed=(
                "candidate refused the seeded negative"
                if case.case_id != failing
                else "candidate accepted the seeded negative"
            ),
            detail="candidate accepted forbidden evidence" if case.case_id == failing else "",
        )
        for case in INTEGRITY_FLOOR_SUITE.cases
        if candidate.subject_kind in case.subject_kinds
    )
    return build_integrity_floor_result(
        suite=INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
        case_results=rows,
        ran_at=NOW + timedelta(minutes=2),
    )


def _evaluation(
    preregistration: PreRegistration,
    integrity: IntegrityFloorResult,
    *,
    comparisons=None,
    data_origin: DataOrigin = DataOrigin.real_first_party,
    holdout_touch_count: int = 1,
    unavailable_inputs: tuple[str, ...] = (),
    sample_size: int = 60,
    household_count: int = 60,
) -> EvaluationRecord:
    release_class = preregistration.release_class
    if comparisons is None:
        if release_class is ReleaseClass.learned_predictive:
            comparisons = (
                _comparison(preregistration, arm="vs_incumbent"),
                _comparison(preregistration, arm="vs_baseline", relative=0.09),
            )
        elif release_class is ReleaseClass.research_review_route:
            comparisons = (_comparison(preregistration, arm="vs_incumbent"),)
        else:
            comparisons = ()
    return build_evaluation_record(
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=preregistration.candidate_ref,
        release_class=release_class,
        data_origin=data_origin,
        comparisons=comparisons,
        integrity_result_ref=integrity.content_checksum,
        replay_before_ref=(
            _ref("f") if release_class is ReleaseClass.functional_measurement else None
        ),
        replay_after_ref=(
            _ref("1") if release_class is ReleaseClass.functional_measurement else None
        ),
        unavailable_inputs=unavailable_inputs,
        sample_size=sample_size,
        household_count=household_count,
        excluded_row_counts={},
        holdout_touch_count=holdout_touch_count,
        computed_at=MEASURED,
    )


def _checks(candidate: AdoptionCandidate) -> tuple[RequiredCheckReceipt, ...]:
    measurement_checks = REQUIRED_CHECKS_BY_RELEASE_CLASS[candidate.release_class] - {
        check
        for check in REQUIRED_CHECKS_BY_RELEASE_CLASS[candidate.release_class]
        if check.value in {"candidate_artifact_validation", "runtime_compatibility"}
    }
    rows = []
    for index, check in enumerate(
        sorted(REQUIRED_CHECKS_BY_RELEASE_CLASS[candidate.release_class], key=lambda row: row.value)
    ):
        started_at = FROZEN if check in measurement_checks else NOW
        rows.append(
            RequiredCheckReceipt(
                check=check,
                check_version=REQUIRED_CHECK_VERSION_BY_KIND[check],
                candidate_ref=candidate.content_checksum,
                candidate_artifact_ref=candidate.payload_ref,
                run_ref=f"{index + 2:x}" * 64,
                result_ref=_check_result_ref(check),
                status=RequiredCheckStatus.passed,
                started_at=started_at,
                completed_at=NOW + timedelta(minutes=2),
            )
        )
    return tuple(rows)


def _check_result_ref(check: RequiredCheck) -> str:
    ordered = sorted(REQUIRED_CHECK_VERSION_BY_KIND, key=lambda row: row.value)
    return f"{ordered.index(check) + 8:x}" * 64


def _evidence(
    candidate: AdoptionCandidate,
    preregistration: PreRegistration,
    evaluation: EvaluationRecord,
    integrity: IntegrityFloorResult,
    *,
    checks: tuple[RequiredCheckReceipt, ...] | None = None,
    replay: ReplayCorrectionObservation | None | object = ...,
    inventory: UnavailableInputInventory | None | object = ...,
    split: SplitObservation | None | object = ...,
    metric: PrimaryMetricObservation | None | object = ...,
) -> AcceptanceEvidence:
    release_class = candidate.release_class
    if replay is ...:
        replay = (
            ReplayCorrectionObservation(
                before_ref=evaluation.replay_before_ref,
                after_ref=evaluation.replay_after_ref,
                result_ref=_check_result_ref(RequiredCheck.functional_replay),
                correction_observed=True,
                observed_at=NOW + timedelta(minutes=2),
            )
            if release_class is ReleaseClass.functional_measurement
            else None
        )
    if inventory is ...:
        inventory = (
            UnavailableInputInventory(
                inventory_ref=_ref("3"),
                result_ref=_check_result_ref(RequiredCheck.functional_replay),
                unavailable_inputs=evaluation.unavailable_inputs,
                observed_at=NOW + timedelta(minutes=2),
            )
            if release_class is ReleaseClass.functional_measurement
            else None
        )
    if split is ...:
        split = (
            SplitObservation(
                household_split_ref=_ref("4"),
                time_split_ref=_ref("5"),
                result_ref=_check_result_ref(RequiredCheck.prediction_leakage_rails),
                household_separated=True,
                time_separated=True,
                observed_at=NOW + timedelta(minutes=2),
            )
            if release_class is ReleaseClass.learned_predictive
            else None
        )
    if metric is ...:
        metric = (
            None
            if release_class is ReleaseClass.functional_measurement
            else PrimaryMetricObservation(
                result_ref=_check_result_ref(
                    RequiredCheck.predictive_backtest_replay
                    if release_class is ReleaseClass.learned_predictive
                    else RequiredCheck.comparison_replay
                ),
                supportable=True,
                evaluated_top_k=(
                    preregistration.top_k
                    if release_class is ReleaseClass.learned_predictive
                    else None
                ),
                observed_at=NOW + timedelta(minutes=2),
            )
        )
    return build_acceptance_evidence(
        preregistration_ref=preregistration.content_checksum,
        evaluation_ref=evaluation.content_checksum,
        integrity_result_ref=integrity.content_checksum,
        candidate=candidate,
        required_checks=_checks(candidate) if checks is None else checks,
        replay_correction=replay,
        unavailable_input_inventory=inventory,
        split_observation=split,
        primary_metric_observation=metric,
        observed_at=EVIDENCED,
    )


def _case(release_class: ReleaseClass):
    candidate = _candidate(release_class)
    preregistration = _preregistration(candidate)
    integrity = _integrity(candidate)
    evaluation = _evaluation(preregistration, integrity)
    evidence = _evidence(candidate, preregistration, evaluation, integrity)
    return candidate, preregistration, integrity, evaluation, evidence


def _criterion(decision, criterion: AcceptanceCriterion):
    return next(row for row in decision.criteria if row.criterion is criterion)


def test_sufficient_predictive_evidence_promotes_and_emits_all_sixteen_criteria() -> None:
    _candidate_row, preregistration, integrity, evaluation, evidence = _case(
        ReleaseClass.learned_predictive
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.promote
    assert len(decision.criteria) == 16
    assert all(row.satisfied for row in decision.criteria if row.applicable)
    assert evaluate(preregistration, evaluation, integrity, evidence) == decision


def test_acceptance_evidence_round_trips_without_widening_evaluation_records() -> None:
    _candidate_row, _preregistration, _integrity, evaluation, evidence = _case(
        ReleaseClass.learned_predictive
    )

    assert AcceptanceEvidence.model_validate(evidence.model_dump(mode="json")) == evidence
    assert "acceptance_evidence" not in EvaluationRecord.model_fields
    assert evaluation.model_dump(mode="json").keys() == EvaluationRecord.model_fields.keys()


def test_required_check_inventory_and_versions_are_fixed_by_release_class() -> None:
    assert REQUIRED_CHECKS_BY_RELEASE_CLASS[ReleaseClass.functional_measurement] == {
        RequiredCheck.candidate_artifact_validation,
        RequiredCheck.runtime_compatibility,
        RequiredCheck.functional_replay,
    }
    assert REQUIRED_CHECKS_BY_RELEASE_CLASS[ReleaseClass.learned_predictive] == {
        RequiredCheck.candidate_artifact_validation,
        RequiredCheck.runtime_compatibility,
        RequiredCheck.predictive_backtest_replay,
        RequiredCheck.prediction_leakage_rails,
    }
    assert REQUIRED_CHECKS_BY_RELEASE_CLASS[ReleaseClass.research_review_route] == {
        RequiredCheck.candidate_artifact_validation,
        RequiredCheck.runtime_compatibility,
        RequiredCheck.comparison_replay,
    }
    assert all(
        version.startswith(f"{ADOPTION_POLICY_VERSION}/")
        for version in REQUIRED_CHECK_VERSION_BY_KIND.values()
    )


def test_thin_wide_interval_is_insufficient_and_schedules_new_labels() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    comparisons = (
        _comparison(
            preregistration,
            arm="vs_incumbent",
            primary=_interval(low=0.01, high=0.25),
        ),
        _comparison(
            preregistration,
            arm="vs_baseline",
            primary=_interval(low=0.02, high=0.24),
        ),
    )
    evaluation = _evaluation(
        preregistration,
        integrity,
        comparisons=comparisons,
        sample_size=12,
        household_count=12,
    )
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert AcceptanceCriterion.sample_adequacy in decision.unmet
    assert decision.reevaluate_when is not None
    assert decision.reevaluate_when.kind.value == "new_labels"


def test_positive_interval_but_three_percent_relative_gain_keeps_incumbent() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    comparisons = tuple(
        _comparison(preregistration, arm=arm, relative=0.03)
        for arm in ("vs_incumbent", "vs_baseline")
    )
    evaluation = _evaluation(preregistration, integrity, comparisons=comparisons)
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.keep_incumbent
    assert decision.unmet == (AcceptanceCriterion.primary_relative_point_estimate,)


def test_precision_lower_bound_below_non_inferiority_keeps_incumbent() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    comparisons = (
        _comparison(
            preregistration,
            arm="vs_incumbent",
            relative=0.12,
            precision=_interval(point=-0.01, low=-0.03, high=0.01),
        ),
        _comparison(preregistration, arm="vs_baseline", relative=0.12),
    )
    evaluation = _evaluation(preregistration, integrity, comparisons=comparisons)
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.keep_incumbent
    assert decision.unmet == (AcceptanceCriterion.precision_non_inferiority,)


def test_repeated_holdout_touches_are_insufficient_evidence() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    evaluation = _evaluation(preregistration, integrity, holdout_touch_count=4)
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert AcceptanceCriterion.holdout_not_retuned in decision.unmet


def test_unsupportable_primary_metric_is_insufficient_without_fabricated_zero() -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    evidence = _evidence(
        candidate,
        preregistration,
        evaluation,
        integrity,
        metric=PrimaryMetricObservation(
            result_ref=_check_result_ref(RequiredCheck.predictive_backtest_replay),
            supportable=False,
            evaluated_top_k=9,
            observed_at=NOW + timedelta(minutes=2),
        ),
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert _criterion(decision, AcceptanceCriterion.primary_lower_bound_positive).observed == (
        "unsupported"
    )
    assert (
        "0" not in _criterion(decision, AcceptanceCriterion.primary_lower_bound_positive).observed
    )


def test_synthetic_predictive_origin_cannot_claim_improvement() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    evaluation = _evaluation(preregistration, integrity, data_origin=DataOrigin.synthetic)
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert decision.unmet == (AcceptanceCriterion.data_origin_supports_claim,)


def test_synthetic_functional_replay_can_ship_without_a_lift_criterion() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.functional_measurement
    )
    evaluation = _evaluation(
        preregistration,
        integrity,
        data_origin=DataOrigin.synthetic,
        unavailable_inputs=("member_visits",),
    )
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.promote
    for criterion in (
        AcceptanceCriterion.primary_lower_bound_positive,
        AcceptanceCriterion.primary_relative_point_estimate,
        AcceptanceCriterion.precision_non_inferiority,
    ):
        row = _criterion(decision, criterion)
        assert not row.applicable
        assert not row.satisfied


def test_functional_release_cannot_smuggle_a_relative_improvement_comparison() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.functional_measurement
    )
    comparison = _comparison(preregistration, arm="vs_incumbent", relative=0.50)
    evaluation = _evaluation(preregistration, integrity, comparisons=(comparison,))
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert (
        "functional release comparison claim"
        in _criterion(decision, AcceptanceCriterion.integrity_floor).observed
    )


def test_missing_predictive_baseline_arm_is_insufficient_evidence() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    evaluation = _evaluation(
        preregistration,
        integrity,
        comparisons=(_comparison(preregistration, arm="vs_incumbent"),),
    )
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert AcceptanceCriterion.baseline_present in decision.unmet


def test_a_tampered_preregistration_top_k_raises_the_only_evaluator_exception() -> None:
    _candidate_row, preregistration, integrity, evaluation, evidence = _case(
        ReleaseClass.learned_predictive
    )
    tampered = preregistration.model_copy(update={"top_k": 10})

    with pytest.raises(PreRegistrationTampered, match="verification"):
        evaluate(tampered, evaluation, integrity, evidence)


def _route_with_changes(
    *,
    facts: float | None,
    cost: float | None,
    precision_low: float = -0.005,
    declare_cost: bool = True,
):
    candidate = _candidate(ReleaseClass.research_review_route)
    preregistration = _preregistration(candidate)
    if not declare_cost:
        values = preregistration.model_dump(mode="python")
        values.pop("preregistration_id")
        values.pop("content_checksum")
        values["secondary_metrics"] = (AdoptionMetric.material_fact_precision,)
        preregistration = build_preregistration(**values)
    integrity = _integrity(candidate)
    supporting = tuple(
        MetricValue(name=name, value=value)
        for name, value in ((AdoptionMetric.measured_cost_per_unit.value, cost),)
        if value is not None
    )
    comparison = _comparison(
        preregistration,
        arm="vs_incumbent",
        relative=0.0 if facts is None else facts,
        precision=_interval(point=-0.001, low=precision_low, high=0.002),
        supporting=supporting,
    )
    evaluation = _evaluation(preregistration, integrity, comparisons=(comparison,))
    evidence = _evidence(
        candidate,
        preregistration,
        evaluation,
        integrity,
        metric=PrimaryMetricObservation(
            result_ref=_check_result_ref(RequiredCheck.comparison_replay),
            supportable=facts is not None,
            evaluated_top_k=None,
            observed_at=NOW + timedelta(minutes=2),
        ),
    )
    return preregistration, integrity, evaluation, evidence


def test_route_facts_limb_promotes_and_records_selected_limb() -> None:
    preregistration, integrity, evaluation, evidence = _route_with_changes(facts=0.06, cost=0.02)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.promote
    assert (
        "selected_limb=useful_facts"
        in _criterion(decision, AcceptanceCriterion.useful_fact_yield_or_cost_latency).observed
    )


def test_route_cost_limb_promotes_while_precision_remains_non_inferior() -> None:
    preregistration, integrity, evaluation, evidence = _route_with_changes(facts=0.01, cost=-0.14)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.promote
    assert (
        "selected_limb=cost_latency"
        in _criterion(decision, AcceptanceCriterion.useful_fact_yield_or_cost_latency).observed
    )


def test_route_with_neither_gain_limb_keeps_incumbent() -> None:
    preregistration, integrity, evaluation, evidence = _route_with_changes(facts=0.02, cost=-0.04)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.keep_incumbent
    assert decision.unmet == (AcceptanceCriterion.useful_fact_yield_or_cost_latency,)


def test_route_with_no_supportable_gain_measure_is_insufficient_evidence() -> None:
    preregistration, integrity, evaluation, evidence = _route_with_changes(facts=None, cost=None)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert decision.reevaluate_when is not None
    assert decision.reevaluate_when.kind.value == "new_cohort_rows"


def test_an_undeclared_cost_result_cannot_rescue_a_failed_frozen_metric() -> None:
    preregistration, integrity, evaluation, evidence = _route_with_changes(
        facts=0.01, cost=-0.50, declare_cost=False
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.keep_incumbent
    criterion = _criterion(decision, AcceptanceCriterion.useful_fact_yield_or_cost_latency)
    assert "selected_limb=none" in criterion.observed
    assert "cost=None" in criterion.observed


def test_a_declared_cost_result_can_satisfy_the_frozen_cost_limb() -> None:
    preregistration, integrity, evaluation, evidence = _route_with_changes(
        facts=0.01, cost=-0.50, declare_cost=True
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.promote
    assert (
        "selected_limb=cost_latency"
        in _criterion(decision, AcceptanceCriterion.useful_fact_yield_or_cost_latency).observed
    )


def test_synthetic_route_fixture_cannot_be_presented_as_measured_gain() -> None:
    candidate = _candidate(ReleaseClass.research_review_route)
    preregistration = _preregistration(candidate)
    integrity = _integrity(candidate)
    comparison = _comparison(preregistration, arm="vs_incumbent", relative=0.06)
    evaluation = _evaluation(
        preregistration,
        integrity,
        comparisons=(comparison,),
        data_origin=DataOrigin.reference_fixture,
    )
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert AcceptanceCriterion.data_origin_supports_claim in decision.unmet


def test_same_model_review_policy_is_judged_only_by_recorded_evidence() -> None:
    preregistration, integrity, evaluation, evidence = _route_with_changes(facts=0.06, cost=0.0)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.promote
    assert all("model" not in row.criterion.value for row in decision.criteria)


def test_any_integrity_failure_rejects_and_still_emits_observed_criteria() -> None:
    candidate, preregistration, _integrity_row, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    failing = next(
        case.case_id for case in INTEGRITY_FLOOR_SUITE.cases if case.kind.value == "wrong_person"
    )
    integrity = _integrity(candidate, failing=failing)
    evaluation = _evaluation(preregistration, integrity)
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert len(decision.criteria) == 16
    assert _criterion(decision, AcceptanceCriterion.baseline_present).observed.startswith("arms=")


def test_empty_required_check_inventory_is_insufficient_not_a_vacuous_pass() -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    evidence = _evidence(candidate, preregistration, evaluation, integrity, checks=())

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert AcceptanceCriterion.required_checks_pass in decision.unmet


def test_check_receipt_for_an_unrelated_candidate_artifact_is_rejected_integrity() -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    checks = list(_checks(candidate))
    checks[0] = checks[0].model_copy(update={"candidate_artifact_ref": _ref("9")})
    evidence = _evidence(
        candidate,
        preregistration,
        evaluation,
        integrity,
        checks=tuple(checks),
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert "artifact" in _criterion(decision, AcceptanceCriterion.integrity_floor).observed


def test_check_receipt_version_must_match_the_frozen_policy_version() -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    checks = list(_checks(candidate))
    checks[0] = checks[0].model_copy(update={"check_version": "future-version"})
    evidence = _evidence(
        candidate,
        preregistration,
        evaluation,
        integrity,
        checks=tuple(checks),
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.keep_incumbent
    assert (
        "wrong_version=" in _criterion(decision, AcceptanceCriterion.required_checks_pass).observed
    )


def test_metric_observation_must_name_the_actual_check_result_receipt() -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    checks = list(_checks(candidate))
    index = next(
        index
        for index, row in enumerate(checks)
        if row.check is RequiredCheck.predictive_backtest_replay
    )
    checks[index] = checks[index].model_copy(update={"result_ref": _ref("0")})
    evidence = _evidence(
        candidate,
        preregistration,
        evaluation,
        integrity,
        checks=tuple(checks),
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert (
        "predictive_backtest_replay result"
        in _criterion(decision, AcceptanceCriterion.integrity_floor).observed
    )


@pytest.mark.parametrize(
    ("observed", "outcome"),
    [
        (False, AcceptanceOutcome.keep_incumbent),
        (None, AcceptanceOutcome.insufficient_evidence),
    ],
)
def test_false_and_unknown_replay_correction_are_distinct(
    observed: bool | None, outcome: AcceptanceOutcome
) -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.functional_measurement
    )
    replay = ReplayCorrectionObservation(
        before_ref=evaluation.replay_before_ref,
        after_ref=evaluation.replay_after_ref,
        result_ref=_check_result_ref(RequiredCheck.functional_replay),
        correction_observed=observed,
        observed_at=NOW + timedelta(minutes=2),
    )
    evidence = _evidence(candidate, preregistration, evaluation, integrity, replay=replay)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is outcome


def test_missing_unavailable_input_inventory_is_insufficient_evidence() -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.functional_measurement
    )
    evidence = _evidence(candidate, preregistration, evaluation, integrity, inventory=None)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert AcceptanceCriterion.unavailable_inputs_exposed in decision.unmet


def test_observed_household_split_failure_is_insufficient_evidence() -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    split = SplitObservation(
        household_split_ref=_ref("4"),
        time_split_ref=_ref("5"),
        result_ref=_check_result_ref(RequiredCheck.prediction_leakage_rails),
        household_separated=False,
        time_separated=True,
        observed_at=NOW + timedelta(minutes=2),
    )
    metric = PrimaryMetricObservation(
        result_ref=_check_result_ref(RequiredCheck.predictive_backtest_replay),
        supportable=True,
        evaluated_top_k=9,
        observed_at=NOW + timedelta(minutes=2),
    )
    evidence = _evidence(
        candidate,
        preregistration,
        evaluation,
        integrity,
        split=split,
        metric=metric,
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert AcceptanceCriterion.household_separation in decision.unmet


def test_evaluated_k_mismatch_is_an_explained_integrity_rejection() -> None:
    candidate, preregistration, integrity, evaluation, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    metric = PrimaryMetricObservation(
        result_ref=_check_result_ref(RequiredCheck.predictive_backtest_replay),
        supportable=True,
        evaluated_top_k=10,
        observed_at=NOW + timedelta(minutes=2),
    )
    evidence = _evidence(
        candidate,
        preregistration,
        evaluation,
        integrity,
        metric=metric,
    )

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert AcceptanceCriterion.top_k_frozen in decision.unmet
    assert "evaluated top_k" in _criterion(decision, AcceptanceCriterion.integrity_floor).observed


def test_seed_or_resample_mismatch_is_an_explained_integrity_rejection() -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    wrong = PairedInterval(
        point=0.08,
        low=0.02,
        high=0.14,
        resamples=100,
        seed="different-seed",
        unit="household",
    )
    comparisons = (
        _comparison(preregistration, arm="vs_incumbent", primary=wrong, precision=wrong),
        _comparison(preregistration, arm="vs_baseline"),
    )
    evaluation = _evaluation(preregistration, integrity, comparisons=comparisons)
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert "resampling" in _criterion(decision, AcceptanceCriterion.integrity_floor).observed


def test_cross_candidate_lineage_returns_a_recorded_rejection_instead_of_raising() -> None:
    candidate, preregistration, _integrity_row, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    other = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.scoring_model,
        subject_key="other/model",
        release_class=ReleaseClass.learned_predictive,
        qualification=CandidateQualification.qualified,
        payload_ref=_ref("7"),
        submitted_by="#622",
        supersedes=_ref("b"),
        created_at=NOW,
    )
    integrity = _integrity(other)
    evaluation = _evaluation(preregistration, integrity)
    evidence = _evidence(candidate, preregistration, evaluation, integrity)

    decision = evaluate(preregistration, evaluation, integrity, evidence)

    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert (
        "integrity candidate" in _criterion(decision, AcceptanceCriterion.integrity_floor).observed
    )


def _rechecksum_integrity(payload: dict[str, object]) -> IntegrityFloorResult:
    payload.pop("result_id", None)
    payload.pop("content_checksum", None)
    checksum = adoption_checksum(payload)
    payload["content_checksum"] = checksum
    payload["result_id"] = f"integrity-result-{checksum}"
    return IntegrityFloorResult.model_validate(payload)


@pytest.mark.parametrize("mutation", ["renamed_case", "permuted_kinds"])
def test_integrity_result_must_match_the_exact_frozen_suite_inventory(mutation: str) -> None:
    candidate, preregistration, integrity, _evaluation_row, _evidence_row = _case(
        ReleaseClass.learned_predictive
    )
    payload = integrity.model_dump(mode="python")
    case_results = list(payload["case_results"])
    required_ids = list(payload["required_case_ids"])
    if mutation == "renamed_case":
        required_ids[0] = f"{required_ids[0]}-renamed"
        case_results[0]["case_id"] = required_ids[0]
    else:
        case_results[0]["kind"], case_results[1]["kind"] = (
            case_results[1]["kind"],
            case_results[0]["kind"],
        )
    payload["required_case_ids"] = tuple(required_ids)
    payload["case_results"] = tuple(case_results)
    mutated = _rechecksum_integrity(payload)
    evaluation = _evaluation(preregistration, mutated)
    evidence = _evidence(candidate, preregistration, evaluation, mutated)

    decision = evaluate(preregistration, evaluation, mutated, evidence)

    assert decision.outcome is AcceptanceOutcome.rejected_integrity
    assert (
        "integrity suite case inventory"
        in _criterion(decision, AcceptanceCriterion.integrity_floor).observed
    )


def test_all_consumed_record_checksums_are_revalidated_read_only() -> None:
    candidate, preregistration, integrity, evaluation, evidence = _case(
        ReleaseClass.learned_predictive
    )
    tampered_evaluation = evaluation.model_copy(update={"holdout_touch_count": 2})
    tampered_evidence = evidence.model_copy(update={"observed_at": EVIDENCED + timedelta(days=1)})
    tampered_integrity = integrity.model_copy(update={"failures": ("invented",)})

    assert (
        evaluate(preregistration, tampered_evaluation, integrity, evidence).outcome
        is AcceptanceOutcome.rejected_integrity
    )
    assert (
        evaluate(preregistration, evaluation, integrity, tampered_evidence).outcome
        is AcceptanceOutcome.rejected_integrity
    )
    assert (
        evaluate(preregistration, evaluation, tampered_integrity, evidence).outcome
        is AcceptanceOutcome.rejected_integrity
    )
    assert candidate == evidence.candidate
