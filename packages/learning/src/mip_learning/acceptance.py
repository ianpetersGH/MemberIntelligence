"""Pure autonomous acceptance evaluation over immutable observed evidence.

This module performs no I/O. Producers resolve and persist the candidate, check receipts,
replay observations, cohort inventory, and split evidence before calling :func:`evaluate`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import ValidationError

from mip_contracts.adoption import (
    INTEGRITY_EXECUTION_UNAVAILABLE_OBSERVED,
    INTEGRITY_SUITE_VERSION_BY_POLICY,
    MIN_COST_LATENCY_GAIN,
    MIN_USEFUL_FACT_GAIN,
    REQUIRED_CHECK_VERSION_BY_KIND,
    REQUIRED_CHECKS_BY_RELEASE_CLASS,
    AcceptanceCriterion,
    AcceptanceDecision,
    AcceptanceEvidence,
    AcceptanceOutcome,
    AdoptionMetric,
    CandidateQualification,
    ComparisonRecord,
    CriterionEvaluation,
    DataOrigin,
    EvaluationRecord,
    IntegrityFloorResult,
    PreRegistration,
    ReevaluationTrigger,
    ReevaluationTriggerKind,
    ReleaseClass,
    RequiredCheck,
    RequiredCheckStatus,
    build_acceptance_decision,
    verify_integrity_floor_result,
    verify_preregistration,
)
from mip_contracts.testing.integrity_cases import INTEGRITY_FLOOR_SUITE

from .paired import interval_resolves, lower_bound_positive, non_inferior


@dataclass
class _EvaluationState:
    rows: dict[AcceptanceCriterion, CriterionEvaluation] = field(default_factory=dict)
    insufficient: set[AcceptanceCriterion] = field(default_factory=set)

    def record(
        self,
        criterion: AcceptanceCriterion,
        *,
        satisfied: bool,
        observed: str,
        required: str,
        detail: str = "",
        insufficient: bool = False,
    ) -> None:
        self.rows[criterion] = CriterionEvaluation(
            criterion=criterion,
            policy_version="adoption-policy-1.0.0",
            satisfied=satisfied,
            applicable=True,
            observed=observed,
            required=required,
            detail=detail if not satisfied else "",
        )
        if not satisfied and insufficient:
            self.insufficient.add(criterion)

    def complete(self, release_class: ReleaseClass) -> tuple[CriterionEvaluation, ...]:
        from mip_contracts.adoption import APPLICABLE_CRITERIA_BY_RELEASE_CLASS

        applicable = APPLICABLE_CRITERIA_BY_RELEASE_CLASS[release_class]
        return tuple(
            self.rows.get(
                criterion,
                CriterionEvaluation(
                    criterion=criterion,
                    policy_version="adoption-policy-1.0.0",
                    satisfied=False,
                    applicable=False,
                    observed="not applicable",
                    required="not applicable for this release class",
                    detail="",
                ),
            )
            for criterion in sorted(AcceptanceCriterion, key=lambda row: row.value)
            if criterion in applicable or criterion not in self.rows
        )


def _lineage_issues(
    preregistration: PreRegistration,
    evaluation: EvaluationRecord,
    integrity_result: IntegrityFloorResult,
    evidence: AcceptanceEvidence,
) -> list[str]:
    issues: list[str] = []
    candidate = evidence.candidate
    for name, model, document in (
        ("evaluation", EvaluationRecord, evaluation),
        ("integrity result", IntegrityFloorResult, integrity_result),
        ("acceptance evidence", AcceptanceEvidence, evidence),
    ):
        try:
            model.model_validate(document.model_dump(mode="json"))
        except ValidationError:
            issues.append(f"{name} checksum or shape")
    try:
        verify_integrity_floor_result(
            integrity_result,
            suite=INTEGRITY_FLOOR_SUITE,
            candidate=candidate,
        )
    except ValueError:
        issues.append("integrity suite case inventory")
    expected_refs = {
        "evaluation preregistration": (
            evaluation.preregistration_ref,
            preregistration.content_checksum,
        ),
        "evaluation candidate": (evaluation.candidate_ref, preregistration.candidate_ref),
        "evaluation release class": (evaluation.release_class, preregistration.release_class),
        "integrity result": (evaluation.integrity_result_ref, integrity_result.content_checksum),
        "integrity candidate": (integrity_result.candidate_ref, preregistration.candidate_ref),
        "evidence preregistration": (
            evidence.preregistration_ref,
            preregistration.content_checksum,
        ),
        "evidence evaluation": (evidence.evaluation_ref, evaluation.content_checksum),
        "evidence integrity result": (
            evidence.integrity_result_ref,
            integrity_result.content_checksum,
        ),
        "embedded candidate": (candidate.content_checksum, preregistration.candidate_ref),
        "candidate release class": (candidate.release_class, preregistration.release_class),
    }
    issues.extend(name for name, (actual, expected) in expected_refs.items() if actual != expected)
    if candidate.qualification is not CandidateQualification.qualified:
        issues.append("candidate qualification")
    if integrity_result.subject_kind is not candidate.subject_kind:
        issues.append("integrity subject kind")
    if integrity_result.suite_ref != INTEGRITY_FLOOR_SUITE.content_checksum:
        issues.append("integrity suite")
    if (
        INTEGRITY_FLOOR_SUITE.suite_version
        != INTEGRITY_SUITE_VERSION_BY_POLICY[preregistration.policy_version]
    ):
        issues.append("integrity suite version")
    if candidate.created_at > preregistration.frozen_at:
        issues.append("candidate chronology")
    if preregistration.frozen_at >= evaluation.computed_at:
        issues.append("pre-registration chronology")
    if not preregistration.frozen_at < integrity_result.ran_at <= evaluation.computed_at:
        issues.append("integrity chronology")
    if evaluation.computed_at > evidence.observed_at:
        issues.append("evidence chronology")

    measurement_checks = REQUIRED_CHECKS_BY_RELEASE_CLASS[preregistration.release_class] - {
        RequiredCheck.candidate_artifact_validation,
        RequiredCheck.runtime_compatibility,
    }
    for receipt in evidence.required_checks:
        if receipt.started_at < candidate.created_at:
            issues.append(f"{receipt.check.value} candidate chronology")
        if receipt.candidate_ref != candidate.content_checksum:
            issues.append(f"{receipt.check.value} candidate")
        if receipt.candidate_artifact_ref != candidate.payload_ref:
            issues.append(f"{receipt.check.value} artifact")
        if receipt.completed_at > evaluation.computed_at:
            issues.append(f"{receipt.check.value} chronology")
        if receipt.check in measurement_checks and receipt.started_at < preregistration.frozen_at:
            issues.append(f"{receipt.check.value} freeze chronology")

    observations = (
        evidence.replay_correction,
        evidence.unavailable_input_inventory,
        evidence.split_observation,
        evidence.primary_metric_observation,
    )
    if any(
        row is not None
        and not preregistration.frozen_at <= row.observed_at <= evaluation.computed_at
        for row in observations
    ):
        issues.append("measurement chronology")
    replay = evidence.replay_correction
    if replay is not None and (
        replay.before_ref != evaluation.replay_before_ref
        or replay.after_ref != evaluation.replay_after_ref
    ):
        issues.append("replay artifacts")
    receipts = {row.check: row for row in evidence.required_checks}
    if (
        replay is not None
        and RequiredCheck.functional_replay in receipts
        and receipts[RequiredCheck.functional_replay].result_ref != replay.result_ref
    ):
        issues.append("functional replay result")
    inventory = evidence.unavailable_input_inventory
    if (
        inventory is not None
        and RequiredCheck.functional_replay in receipts
        and receipts[RequiredCheck.functional_replay].result_ref != inventory.result_ref
    ):
        issues.append("unavailable-input inventory result")
    split = evidence.split_observation
    if (
        split is not None
        and RequiredCheck.prediction_leakage_rails in receipts
        and receipts[RequiredCheck.prediction_leakage_rails].result_ref != split.result_ref
    ):
        issues.append("prediction leakage result")
    metric = evidence.primary_metric_observation
    metric_check = (
        RequiredCheck.predictive_backtest_replay
        if preregistration.release_class is ReleaseClass.learned_predictive
        else RequiredCheck.comparison_replay
    )
    if (
        metric is not None
        and metric_check in receipts
        and receipts[metric_check].result_ref != metric.result_ref
    ):
        issues.append(f"{metric_check.value} result")
    if metric is not None and (
        preregistration.release_class is ReleaseClass.learned_predictive
        and metric.evaluated_top_k is not None
        and metric.evaluated_top_k != preregistration.top_k
    ):
        issues.append("evaluated top_k")
    if (
        preregistration.release_class is ReleaseClass.functional_measurement
        and evaluation.comparisons
    ):
        issues.append("functional release comparison claim")

    for comparison in evaluation.comparisons:
        intervals = (comparison.primary, comparison.precision_delta)
        if any(
            row.seed != preregistration.seed
            or row.resamples != preregistration.resamples
            or row.unit != preregistration.resampling_unit
            for row in intervals
        ):
            issues.append(f"{comparison.arm} resampling declaration")
    return sorted(set(issues))


def _required_checks(
    state: _EvaluationState,
    preregistration: PreRegistration,
    evidence: AcceptanceEvidence,
) -> None:
    expected = REQUIRED_CHECKS_BY_RELEASE_CLASS[preregistration.release_class]
    supplied = {row.check for row in evidence.required_checks}
    missing = expected - supplied
    extra = supplied - expected
    wrong_versions = tuple(
        row.check.value
        for row in evidence.required_checks
        if row.check_version != REQUIRED_CHECK_VERSION_BY_KIND[row.check]
    )
    failed = tuple(
        row.check.value
        for row in evidence.required_checks
        if row.status is RequiredCheckStatus.failed
    )
    satisfied = not missing and not extra and not wrong_versions and not failed
    observed = (
        f"passed={','.join(sorted(row.check.value for row in evidence.required_checks if row.status is RequiredCheckStatus.passed)) or 'none'}; "
        f"failed={','.join(sorted(failed)) or 'none'}; "
        f"missing={','.join(sorted(row.value for row in missing)) or 'none'}; "
        f"extra={','.join(sorted(row.value for row in extra)) or 'none'}; "
        f"wrong_version={','.join(sorted(wrong_versions)) or 'none'}"
    )
    state.record(
        AcceptanceCriterion.required_checks_pass,
        satisfied=satisfied,
        observed=observed,
        required="exact release-class check inventory, fixed versions, all passed",
        detail="required executable checks did not all pass" if not satisfied else "",
        insufficient=bool(missing),
    )


def _data_origin(
    state: _EvaluationState,
    preregistration: PreRegistration,
    evaluation: EvaluationRecord,
) -> None:
    satisfied = (
        preregistration.release_class is ReleaseClass.functional_measurement
        or evaluation.data_origin is DataOrigin.real_first_party
    )
    state.record(
        AcceptanceCriterion.data_origin_supports_claim,
        satisfied=satisfied,
        observed=evaluation.data_origin.value,
        required=(
            "any truthful origin; functional releases make no comparative improvement claim"
            if preregistration.release_class is ReleaseClass.functional_measurement
            else DataOrigin.real_first_party.value
        ),
        detail="fixture or synthetic evidence cannot establish comparative improvement"
        if not satisfied
        else "",
        insufficient=not satisfied,
    )


def _functional_criteria(
    state: _EvaluationState,
    evaluation: EvaluationRecord,
    evidence: AcceptanceEvidence,
) -> None:
    replay = evidence.replay_correction
    correction = replay.correction_observed if replay is not None else None
    replay_satisfied = correction is True
    state.record(
        AcceptanceCriterion.replay_proves_correction,
        satisfied=replay_satisfied,
        observed=("missing" if replay is None else f"correction_observed={correction}"),
        required="an observed correction from the exact before/after replay artifacts",
        detail="replay did not establish the intended correction" if not replay_satisfied else "",
        insufficient=replay is None or correction is None,
    )

    inventory = evidence.unavailable_input_inventory
    unavailable_satisfied = (
        inventory is not None
        and tuple(evaluation.unavailable_inputs) == inventory.unavailable_inputs
    )
    state.record(
        AcceptanceCriterion.unavailable_inputs_exposed,
        satisfied=unavailable_satisfied,
        observed=(
            "inventory missing"
            if inventory is None
            else f"cohort={list(inventory.unavailable_inputs)}; exposed={list(evaluation.unavailable_inputs)}"
        ),
        required="the exposed unavailable inputs exactly match the cohort inventory",
        detail="unavailable-input exposure is absent or disagrees with the cohort inventory"
        if not unavailable_satisfied
        else "",
        insufficient=inventory is None,
    )


def _predictive_criteria(
    state: _EvaluationState,
    preregistration: PreRegistration,
    evaluation: EvaluationRecord,
    evidence: AcceptanceEvidence,
) -> None:
    split = evidence.split_observation
    for criterion, value, label in (
        (
            AcceptanceCriterion.household_separation,
            None if split is None else split.household_separated,
            "households occur in exactly one fold",
        ),
        (
            AcceptanceCriterion.time_separation,
            None if split is None else split.time_separated,
            "training outcomes precede holdout origins",
        ),
    ):
        state.record(
            criterion,
            satisfied=value is True,
            observed="unknown" if value is None else str(value).lower(),
            required=label,
            detail="split evidence is missing or contaminated" if value is not True else "",
            insufficient=value is not True,
        )

    by_arm = {row.arm: row for row in evaluation.comparisons}
    required_arms = {"vs_incumbent", "vs_baseline"}
    arms_present = required_arms <= set(by_arm)
    state.record(
        AcceptanceCriterion.baseline_present,
        satisfied=arms_present,
        observed=f"arms={','.join(sorted(by_arm)) or 'none'}",
        required="vs_incumbent and vs_baseline",
        detail="both frozen comparison arms are required" if not arms_present else "",
        insufficient=not arms_present,
    )

    metric = evidence.primary_metric_observation
    evaluated_k = None if metric is None else metric.evaluated_top_k
    k_frozen = evaluated_k == preregistration.top_k
    state.record(
        AcceptanceCriterion.top_k_frozen,
        satisfied=k_frozen,
        observed=f"evaluated={evaluated_k}; frozen={preregistration.top_k}",
        required="evaluated K equals the pre-registered surfacing capacity",
        detail="evaluated K is missing or differs from the pre-registration"
        if not k_frozen
        else "",
        insufficient=evaluated_k is None,
    )

    metric_support = None if metric is None else metric.supportable
    comparisons = tuple(by_arm[arm] for arm in sorted(required_arms) if arm in by_arm)
    complete_measurement = metric_support is True and arms_present

    primary_positive = complete_measurement and all(
        lower_bound_positive(row.primary) for row in comparisons
    )
    state.record(
        AcceptanceCriterion.primary_lower_bound_positive,
        satisfied=primary_positive,
        observed=(
            "unsupported"
            if metric_support is not True
            else ", ".join(f"{row.arm}={row.primary.low}" for row in comparisons) or "missing"
        ),
        required="paired 95% lower bound > 0 against both arms",
        detail="primary evidence is unavailable or a lower bound is not positive"
        if not primary_positive
        else "",
        insufficient=metric_support is not True or not arms_present,
    )

    relative_pass = complete_measurement and all(
        row.relative_point_estimate >= preregistration.min_relative_improvement
        for row in comparisons
    )
    state.record(
        AcceptanceCriterion.primary_relative_point_estimate,
        satisfied=relative_pass,
        observed=(
            "unsupported"
            if metric_support is not True
            else ", ".join(f"{row.arm}={row.relative_point_estimate}" for row in comparisons)
            or "missing"
        ),
        required=f">={preregistration.min_relative_improvement} against both arms",
        detail="primary evidence is unavailable or relative improvement is below threshold"
        if not relative_pass
        else "",
        insufficient=metric_support is not True or not arms_present,
    )

    incumbent = by_arm.get("vs_incumbent")
    precision_pass = incumbent is not None and non_inferior(
        incumbent.precision_delta, preregistration.non_inferiority_bound
    )
    state.record(
        AcceptanceCriterion.precision_non_inferiority,
        satisfied=precision_pass,
        observed="missing" if incumbent is None else f"lower_bound={incumbent.precision_delta.low}",
        required=f"candidate-minus-incumbent precision lower bound >= {preregistration.non_inferiority_bound}",
        detail="precision evidence is missing or below the non-inferiority floor"
        if not precision_pass
        else "",
        insufficient=incumbent is None,
    )

    resampling_pass = bool(comparisons) and all(
        interval.unit == "household"
        and interval.seed == preregistration.seed
        and interval.resamples == preregistration.resamples
        for row in comparisons
        for interval in (row.primary, row.precision_delta)
    )
    state.record(
        AcceptanceCriterion.resampling_unit_household,
        satisfied=resampling_pass,
        observed=(
            ", ".join(
                f"{row.arm}:{row.primary.unit}/{row.primary.resamples}/{row.primary.seed}"
                for row in comparisons
            )
            or "missing"
        ),
        required=f"household/{preregistration.resamples}/{preregistration.seed}",
        detail="comparison resampling does not match the frozen declaration"
        if not resampling_pass
        else "",
        insufficient=not comparisons,
    )

    adequate = complete_measurement and all(
        interval_resolves(row.primary, preregistration.materiality) for row in comparisons
    )
    state.record(
        AcceptanceCriterion.sample_adequacy,
        satisfied=adequate,
        observed=(
            "unsupported"
            if metric_support is not True
            else ", ".join(
                f"{row.arm}_width={row.primary.high - row.primary.low}" for row in comparisons
            )
            or "missing"
        ),
        required=f"each primary interval width <= {2 * preregistration.materiality}",
        detail="the primary interval does not resolve the pre-registered materiality"
        if not adequate
        else "",
        insufficient=not adequate,
    )

    holdout_pass = evaluation.holdout_touch_count <= 1
    state.record(
        AcceptanceCriterion.holdout_not_retuned,
        satisfied=holdout_pass,
        observed=str(evaluation.holdout_touch_count),
        required="holdout_touch_count <= 1",
        detail="the holdout was touched repeatedly" if not holdout_pass else "",
        insufficient=not holdout_pass,
    )


def _metric_change(
    comparison: ComparisonRecord,
    metric: AdoptionMetric,
    *,
    primary_metric: AdoptionMetric,
    primary_supportable: bool | None,
    declared_metrics: frozenset[AdoptionMetric],
) -> float | None:
    """Return a frozen signed relative change, ignoring undeclared results.

    Route/review producers encode ``(candidate - comparator) / comparator`` in the
    comparison's primary relative estimate or the same-named supporting MetricValue.
    Positive facts are gains; negative cost and latency are reductions.
    """
    if metric not in declared_metrics:
        return None
    if metric is primary_metric:
        return comparison.relative_point_estimate if primary_supportable is True else None
    matches = [row for row in comparison.supporting if row.name == metric.value]
    if len(matches) != 1:
        return None
    row = matches[0]
    return row.value if row.supportable and row.value is not None else None


def _route_criteria(
    state: _EvaluationState,
    preregistration: PreRegistration,
    evaluation: EvaluationRecord,
    evidence: AcceptanceEvidence,
) -> None:
    incumbent = next((row for row in evaluation.comparisons if row.arm == "vs_incumbent"), None)
    precision_pass = incumbent is not None and non_inferior(
        incumbent.precision_delta, preregistration.non_inferiority_bound
    )
    state.record(
        AcceptanceCriterion.precision_non_inferiority,
        satisfied=precision_pass,
        observed="missing" if incumbent is None else f"lower_bound={incumbent.precision_delta.low}",
        required=f"candidate-minus-incumbent precision lower bound >= {preregistration.non_inferiority_bound}",
        detail="precision evidence is missing or below the non-inferiority floor"
        if not precision_pass
        else "",
        insufficient=incumbent is None,
    )

    primary_supportable = (
        None
        if evidence.primary_metric_observation is None
        else evidence.primary_metric_observation.supportable
    )
    declared_metrics = frozenset(
        {preregistration.primary_metric, *preregistration.secondary_metrics}
    )
    facts = (
        None
        if incumbent is None
        else _metric_change(
            incumbent,
            AdoptionMetric.correctly_accepted_unique_useful_facts,
            primary_metric=preregistration.primary_metric,
            primary_supportable=primary_supportable,
            declared_metrics=declared_metrics,
        )
    )
    cost = (
        None
        if incumbent is None
        else _metric_change(
            incumbent,
            AdoptionMetric.measured_cost_per_unit,
            primary_metric=preregistration.primary_metric,
            primary_supportable=primary_supportable,
            declared_metrics=declared_metrics,
        )
    )
    latency = (
        None
        if incumbent is None
        else _metric_change(
            incumbent,
            AdoptionMetric.latency_p95,
            primary_metric=preregistration.primary_metric,
            primary_supportable=primary_supportable,
            declared_metrics=declared_metrics,
        )
    )
    selected_limb = (
        "useful_facts"
        if facts is not None and facts >= MIN_USEFUL_FACT_GAIN
        else "cost_latency"
        if (cost is not None and cost <= -MIN_COST_LATENCY_GAIN)
        or (latency is not None and latency <= -MIN_COST_LATENCY_GAIN)
        else "none"
    )
    any_supportable = any(value is not None for value in (facts, cost, latency))
    route_pass = selected_limb != "none"
    state.record(
        AcceptanceCriterion.useful_fact_yield_or_cost_latency,
        satisfied=route_pass,
        observed=(
            f"selected_limb={selected_limb}; useful_facts={facts}; cost={cost}; latency={latency}"
        ),
        required=(
            f"useful facts >= {MIN_USEFUL_FACT_GAIN} or cost/latency change <= "
            f"-{MIN_COST_LATENCY_GAIN}"
        ),
        detail="no supportable route gain met either frozen limb" if not route_pass else "",
        insufficient=not any_supportable,
    )


def _reevaluation_trigger(
    release_class: ReleaseClass, evidence: AcceptanceEvidence
) -> ReevaluationTrigger:
    return ReevaluationTrigger(
        kind=(
            ReevaluationTriggerKind.new_labels
            if release_class is ReleaseClass.learned_predictive
            else ReevaluationTriggerKind.new_cohort_rows
        ),
        threshold=1,
        earliest_at=evidence.observed_at,
    )


def evaluate(
    preregistration: PreRegistration,
    evaluation: EvaluationRecord,
    integrity_result: IntegrityFloorResult,
    evidence: AcceptanceEvidence,
) -> AcceptanceDecision:
    """Evaluate one well-formed immutable evidence set without reading or writing state.

    Only invalid pre-registration content raises ``PreRegistrationTampered``. Cross-input
    lineage mismatches are represented as an integrity rejection so the attempted decision
    remains durable and explainable.
    """
    preregistration = verify_preregistration(preregistration)
    state = _EvaluationState()
    lineage = _lineage_issues(preregistration, evaluation, integrity_result, evidence)
    integrity_satisfied = not lineage and not integrity_result.failures
    integrity_unavailable = (
        not lineage
        and bool(integrity_result.failures)
        and all(
            row.observed == INTEGRITY_EXECUTION_UNAVAILABLE_OBSERVED
            for row in integrity_result.case_results
            if not row.passed
        )
    )
    state.record(
        AcceptanceCriterion.integrity_floor,
        satisfied=integrity_satisfied,
        observed=(
            f"failures={','.join(integrity_result.failures) or 'none'}; "
            f"lineage={','.join(lineage) or 'verified'}; "
            f"availability={'unavailable' if integrity_unavailable else 'observed'}"
        ),
        required="current exact suite passes with candidate/evaluation lineage and chronology",
        detail="integrity failures or cross-record lineage mismatches were observed"
        if not integrity_satisfied
        else "",
        insufficient=integrity_unavailable,
    )
    _required_checks(state, preregistration, evidence)
    _data_origin(state, preregistration, evaluation)
    if preregistration.release_class is ReleaseClass.functional_measurement:
        _functional_criteria(state, evaluation, evidence)
    elif preregistration.release_class is ReleaseClass.learned_predictive:
        _predictive_criteria(state, preregistration, evaluation, evidence)
    else:
        _route_criteria(state, preregistration, evaluation, evidence)

    criteria = state.complete(preregistration.release_class)
    unmet = {row.criterion for row in criteria if row.applicable and not row.satisfied}
    if AcceptanceCriterion.integrity_floor in unmet and not integrity_unavailable:
        outcome = AcceptanceOutcome.rejected_integrity
    elif not unmet:
        outcome = AcceptanceOutcome.promote
    elif state.insufficient & unmet:
        outcome = AcceptanceOutcome.insufficient_evidence
    else:
        outcome = AcceptanceOutcome.keep_incumbent
    trigger = (
        _reevaluation_trigger(preregistration.release_class, evidence)
        if outcome is AcceptanceOutcome.insufficient_evidence
        else None
    )
    return build_acceptance_decision(
        evaluation_ref=evaluation.content_checksum,
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=preregistration.candidate_ref,
        release_class=preregistration.release_class,
        outcome=outcome,
        criteria=criteria,
        reevaluate_when=trigger,
        decided_at=evidence.observed_at,
    )


__all__ = ["evaluate"]
