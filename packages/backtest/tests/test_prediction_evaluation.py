"""Executable semantics for the #493 prediction evaluation harness."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from mip_backtest.leakage import (
    LeakageDetected,
    assert_availability_established,
    assert_household_time_separation,
    assert_no_post_decision_artifacts,
)
from mip_backtest.metrics import (
    PredictionScoredHousehold,
    household_bootstrap,
    readiness_separation,
    useful_top_k_yield,
)
from mip_backtest.prediction import (
    behavioral_recency_frequency_rank,
    current_source_rule_rank,
    eligible_examples,
    household_time_split,
    offered_baselines,
    preregistration_inputs,
)
from mip_contracts.domain import EntryContext, Fact, FactHalf, HouseholdSnapshot, ScoreRow, Slot
from mip_contracts.enums import (
    DateStatus,
    EntryKind,
    Quadrant,
    SignalFamily,
    SlotState,
    SourceKind,
    Tier,
)
from mip_contracts.first_party import CanonicalEventKind, OriginClass
from mip_contracts.ids import FactId, HouseholdId
from mip_contracts.outcomes import BehaviorClass
from mip_contracts.prediction import (
    PRIMARY_POSITIVE,
    ApproachState,
    BaselineKind,
    EligibleCohort,
    OutcomeStatus,
    RegimeTag,
    build_eligible_cohort,
    build_prediction_target_spec,
)
from mip_contracts.testing.prediction_fixtures import (
    EXPECTED_BEHAVIORAL_BASELINE_ORDER,
    EXPECTED_CONVERTED_TOP_K_YIELD,
    EXPECTED_EXCLUSION_COUNTS,
    EXPECTED_READINESS_SEPARATION,
    EXPECTED_USEFUL_TOP_K_YIELD,
    REFERENCE_REGIME_BOUNDARY_AT,
    REFERENCE_SPLIT_AT,
    REFERENCE_SPLIT_GAP_DAYS,
    adversarial_mutations,
    reference_discovery_cohort,
    reference_inquiry_cohort,
    reference_rankings,
    reference_time_split,
)


def _target(
    *,
    boundary: bool = False,
    all_baselines: bool = True,
    censoring: str = "right_censored_at_horizon",
):
    baselines = tuple(BaselineKind) if all_baselines else (BaselineKind.current_source_rule,)
    if censoring == "complete_only":
        baselines = tuple(
            kind for kind in baselines if kind is not BaselineKind.discrete_time_hazard
        )
    return build_prediction_target_spec(
        spec_version="prediction-target-v1",
        population="discovery",
        objective="useful_top_k_yield",
        primary_metric="useful_top_k_yield",
        secondary_metrics=("converted_top_k_yield",),
        horizon_days=365,
        censoring=censoring,
        top_k=9,
        k_basis="configured_not_observed",
        k_inputs={"ranked_capacity": 10, "exploration_share": 0.1},
        regime_boundary_at=REFERENCE_REGIME_BOUNDARY_AT if boundary else None,
        admitted_regimes=tuple(RegimeTag),
        baselines=baselines,
        materiality=1.0,
        origin_class=OriginClass.synthetic,
    )


def _origins(cohort: EligibleCohort):
    return {
        example.household_record.household_ref: example.outcome.origin_at
        for example in cohort.examples
    }


def _scored(cohort: EligibleCohort, scores: dict[str, float]):
    return tuple(
        PredictionScoredHousehold(
            household_ref=example.household_record.household_ref,
            fit=scores[example.household_record.household_ref],
            outcome_status=example.outcome.status,
            behavior_class=example.outcome.behavior_class,
            shortlisted_at_origin=example.outcome.shortlisted_at_origin,
        )
        for example in cohort.examples
    )


def _cohort_with_useful_shortlist_mutation_target() -> EligibleCohort:
    """Give the shortlist-only mutator a useful target without changing the mutator."""
    source = reference_discovery_cohort()
    probed = adversarial_mutations()["shortlisted_in_discovery"][0](source)
    assert isinstance(probed, EligibleCohort)
    target_ref = next(
        after.household_record.household_ref
        for before, after in zip(source.examples, probed.examples, strict=True)
        if not before.outcome.shortlisted_at_origin and after.outcome.shortlisted_at_origin
    )
    examples = list(source.examples)
    index = next(
        index
        for index, example in enumerate(examples)
        if example.household_record.household_ref == target_ref
    )
    example = examples[index]
    outcome = example.outcome.model_copy(
        update={
            "status": OutcomeStatus.useful_response,
            "behavior_class": BehaviorClass.tour_scheduled,
            "approach_state": ApproachState.approached_open,
            "effective_at": example.outcome.origin_at + timedelta(days=30),
            "recorded_at": example.outcome.origin_at + timedelta(days=31),
        }
    )
    examples[index] = example.model_copy(update={"outcome": outcome})
    return build_eligible_cohort(
        spec_ref=source.spec_ref,
        assembled_at=source.assembled_at,
        examples=tuple(examples),
        excluded_counts=source.excluded_counts,
        origin_class=source.origin_class,
    )


def test_reference_metrics_equal_every_hand_computed_expectation() -> None:
    rankings = reference_rankings()
    discovery = reference_discovery_cohort()
    inquiry = reference_inquiry_cohort()
    for name, scores in rankings["discovery"].items():
        rows = _scored(discovery, scores)
        assert useful_top_k_yield(rows, 9) == EXPECTED_USEFUL_TOP_K_YIELD[name]
        assert (
            useful_top_k_yield(rows, 9, useful=PRIMARY_POSITIVE)
            == EXPECTED_CONVERTED_TOP_K_YIELD[name]
        )
    for name, scores in rankings["known_inquiry"].items():
        assert readiness_separation(_scored(inquiry, scores)) == pytest.approx(
            EXPECTED_READINESS_SEPARATION[name]
        )
    assert (
        EXPECTED_READINESS_SEPARATION["candidate_better"]
        > EXPECTED_READINESS_SEPARATION["incumbent"]
        > EXPECTED_READINESS_SEPARATION["candidate_worse"]
    )


def test_eligibility_counts_and_behavioral_order_match_the_reference_corpus() -> None:
    source = reference_discovery_cohort()
    cohort = eligible_examples(source.examples, _target(), origins=_origins(source))
    assert cohort.excluded_counts == EXPECTED_EXCLUSION_COUNTS
    events = tuple(event for example in cohort.examples for event in example.events)
    ranking = behavioral_recency_frequency_rank(cohort, events, as_of=cohort.assembled_at)
    assert ranking.availability.supportable
    assert tuple(row.household_ref for row in ranking.rows) == EXPECTED_BEHAVIORAL_BASELINE_ORDER


def test_discovery_absence_requires_lead_pipeline_and_roster_source_coverage() -> None:
    source = reference_discovery_cohort()
    example = source.examples[0]
    declaration = example.completeness[0].model_copy(
        update={
            "event_kinds": (
                CanonicalEventKind.crm_lead,
                CanonicalEventKind.crm_pipeline,
            )
        }
    )
    incomplete_example = example.model_copy(update={"completeness": (declaration,)})
    cohort = eligible_examples(
        (incomplete_example,),
        _target(),
        origins={example.household_record.household_ref: example.outcome.origin_at},
    )
    assert cohort.excluded_counts == {"no_completeness_declaration": 1}
    assert cohort.examples[0].outcome.status is OutcomeStatus.excluded


def test_same_household_origin_deduplicates_exact_rows_and_refuses_conflicts() -> None:
    source = reference_discovery_cohort()
    example = source.examples[0]
    origins = {example.household_record.household_ref: example.outcome.origin_at}
    exact = eligible_examples((example, example), _target(), origins=origins)
    assert len(exact.examples) == 1
    assert "repeated_household_origin" not in exact.excluded_counts

    changed_observation = example.observations[0].model_copy(update={"value": 99})
    conflicting = example.model_copy(update={"observations": (changed_observation,)})
    for records in ((example, conflicting), (conflicting, example)):
        with pytest.raises(ValueError, match="discovery-001.*conflicting examples"):
            eligible_examples(records, _target(), origins=origins)


def test_complete_only_requires_a_terminal_label_and_complete_horizon() -> None:
    source = reference_discovery_cohort()
    useful = source.examples[0]
    converted = source.examples[5]
    incomplete_declaration = converted.completeness[0].model_copy(update={"is_complete": False})
    incomplete_terminal = converted.model_copy(update={"completeness": (incomplete_declaration,)})
    records = (useful, incomplete_terminal)
    cohort = eligible_examples(
        records,
        _target(censoring="complete_only"),
        origins={row.household_record.household_ref: row.outcome.origin_at for row in records},
    )
    assert cohort.excluded_counts == {"censored_before_horizon": 2}
    assert all(
        row.outcome.status is OutcomeStatus.censored_before_horizon for row in cohort.examples
    )


def test_behavioral_baseline_uses_elapsed_age_at_each_household_origin() -> None:
    source = reference_discovery_cohort()
    cohort = eligible_examples(source.examples, _target(), origins=_origins(source))
    events = tuple(event for example in cohort.examples for event in example.events)
    ranking = behavioral_recency_frequency_rank(cohort, reversed(events), as_of=cohort.assembled_at)
    assert tuple(row.household_ref for row in ranking.rows[:3]) == (
        "discovery-006",
        "discovery-009",
        "discovery-007",
    )


def test_missing_behavioral_arm_is_explicitly_unsupportable() -> None:
    source = reference_discovery_cohort()
    ranking = behavioral_recency_frequency_rank(source, (), as_of=source.assembled_at)
    assert ranking.rows == ()
    assert not ranking.availability.supportable
    assert ranking.availability.value is None


def test_household_time_split_requires_labels_and_completeness_known_by_split() -> None:
    cohort = reference_discovery_cohort()
    split = household_time_split(
        cohort,
        split_at=REFERENCE_SPLIT_AT,
        gap_days=REFERENCE_SPLIT_GAP_DAYS,
        seed="prediction-ref-v1",
    )
    assert split == reference_time_split()
    mutated = adversarial_mutations()["train_outcome_after_holdout_origin"][0](cohort)
    assert isinstance(mutated, EligibleCohort)
    with pytest.raises(LeakageDetected, match="discovery-002.*recorded after split_at"):
        assert_household_time_separation(reference_time_split(), mutated)
    rebuilt = household_time_split(
        mutated,
        split_at=REFERENCE_SPLIT_AT,
        gap_days=REFERENCE_SPLIT_GAP_DAYS,
        seed="prediction-ref-v1",
    )
    assert "discovery-002" not in rebuilt.train_household_refs


def test_split_requires_discovery_eligibility_coverage_recorded_by_split() -> None:
    source = reference_discovery_cohort()
    examples = list(source.examples)
    example = examples[0]
    late_declaration = example.completeness[0].model_copy(
        update={"recorded_at": REFERENCE_SPLIT_AT + timedelta(days=1)}
    )
    examples[0] = example.model_copy(update={"completeness": (late_declaration,)})
    mutated = build_eligible_cohort(
        spec_ref=source.spec_ref,
        assembled_at=source.assembled_at,
        examples=tuple(examples),
        excluded_counts=source.excluded_counts,
        origin_class=source.origin_class,
    )
    with pytest.raises(
        LeakageDetected,
        match="discovery-001.*eligibility completeness recorded after split_at",
    ):
        assert_household_time_separation(reference_time_split(), mutated)
    rebuilt = household_time_split(
        mutated,
        split_at=REFERENCE_SPLIT_AT,
        gap_days=REFERENCE_SPLIT_GAP_DAYS,
        seed="prediction-ref-v1",
    )
    assert "discovery-001" not in rebuilt.train_household_refs


@pytest.mark.parametrize("name", tuple(adversarial_mutations()))
def test_each_adversarial_mutation_reaches_its_named_boundary(name: str) -> None:
    cohort = (
        _cohort_with_useful_shortlist_mutation_target()
        if name == "shortlisted_in_discovery"
        else reference_discovery_cohort()
    )
    mutation = adversarial_mutations()[name][0](cohort)
    raw_names = {
        "future_fact",
        "late_recorded_fact",
        "post_decision_artifact",
        "censored_as_negative",
        "household_in_both_folds",
        "cross_household_event",
    }
    if name in raw_names:
        assert isinstance(mutation, dict)
        with pytest.raises(ValidationError):
            build_eligible_cohort(**mutation)
        return
    assert isinstance(mutation, EligibleCohort)
    if name == "outcome_proxy_as_feature":
        example = mutation.examples[0]
        with pytest.raises(LeakageDetected, match="discovery-001.*outcome proxy"):
            assert_no_post_decision_artifacts(example.observations, (example.outcome,))
    elif name == "acquired_now_research":
        with pytest.raises(LeakageDetected, match="discovery-001.*acquired_after_cutoff"):
            assert_availability_established(
                mutation.examples[0].observations,
                mutation.examples[0].outcome.origin_at,
            )
    elif name == "never_approached_as_declined":
        rebuilt = eligible_examples(mutation.examples, _target(), origins=_origins(mutation))
        assert rebuilt.excluded_counts["unknown_label"] == 1
    elif name == "train_outcome_after_holdout_origin":
        with pytest.raises(LeakageDetected, match="discovery-002"):
            assert_household_time_separation(reference_time_split(), mutation)
    elif name == "duplicate_event_credit":
        scores = reference_rankings()["discovery"]["incumbent"]
        assert useful_top_k_yield(_scored(mutation, scores), 9) == useful_top_k_yield(
            _scored(cohort, scores), 9
        )
    elif name == "mixed_regime_positive":
        rebuilt = eligible_examples(
            mutation.examples,
            _target(boundary=True),
            origins=_origins(mutation),
        )
        assert rebuilt.excluded_counts["mixed_regime"] == 1
    elif name == "shortlisted_in_discovery":
        target_ref = next(
            after.household_record.household_ref
            for before, after in zip(cohort.examples, mutation.examples, strict=True)
            if not before.outcome.shortlisted_at_origin and after.outcome.shortlisted_at_origin
        )
        scores = {
            ref: score for ref, score in reference_rankings()["discovery"]["incumbent"].items()
        }
        scores[target_ref] = max(scores.values()) + 1
        assert useful_top_k_yield(_scored(mutation, scores), 1) == 0
        rebuilt = eligible_examples(mutation.examples, _target(), origins=_origins(mutation))
        assert rebuilt.excluded_counts["shortlisted"] == 1


@settings(derandomize=True, max_examples=30)
@given(st.lists(st.booleans(), min_size=1, max_size=30))
def test_useful_top_k_yield_is_monotone_and_bounded(flags: list[bool]) -> None:
    rows = tuple(
        PredictionScoredHousehold(
            household_ref=f"h-{index:03d}",
            fit=float(len(flags) - index),
            outcome_status=(OutcomeStatus.useful_response if useful else OutcomeStatus.no_response),
            behavior_class=(BehaviorClass.tour_scheduled if useful else None),
            shortlisted_at_origin=False,
        )
        for index, useful in enumerate(flags)
    )
    yields = [useful_top_k_yield(rows, k) for k in range(1, len(rows) + 1)]
    assert all(value is not None for value in yields)
    values = cast(list[int], yields)
    assert values == sorted(values)
    assert all(value <= k for k, value in enumerate(values, start=1))
    assert values[-1] <= sum(flags)


def test_ties_are_stable_and_shortlisted_rows_never_raise_yield() -> None:
    useful = PredictionScoredHousehold(
        "a", 1.0, OutcomeStatus.useful_response, BehaviorClass.tour_scheduled, False
    )
    negative = PredictionScoredHousehold("b", 1.0, OutcomeStatus.no_response, None, False)
    assert useful_top_k_yield((useful, negative), 1) == useful_top_k_yield((negative, useful), 1)
    shortlisted = PredictionScoredHousehold(
        "0", 2.0, OutcomeStatus.converted, BehaviorClass.converted, True
    )
    assert useful_top_k_yield((shortlisted, useful, negative), 2) == 1


def test_readiness_separation_ignores_censored_rows_and_never_invents_zero() -> None:
    positive = PredictionScoredHousehold(
        "p", 2.0, OutcomeStatus.converted, BehaviorClass.converted, True
    )
    negative = PredictionScoredHousehold("n", 1.0, OutcomeStatus.no_response, None, True)
    censored = PredictionScoredHousehold(
        "c", 100.0, OutcomeStatus.censored_before_horizon, None, True
    )
    assert readiness_separation((positive, negative)) == 1.0
    assert readiness_separation((positive, negative, censored)) == 1.0
    assert readiness_separation((negative, censored)) is None


def test_nonadmitted_rows_never_occupy_fixed_top_k_slots() -> None:
    censored = PredictionScoredHousehold(
        "c", 100.0, OutcomeStatus.censored_before_horizon, BehaviorClass.converted, False
    )
    excluded = PredictionScoredHousehold(
        "e", 90.0, OutcomeStatus.excluded, BehaviorClass.tour_completed, False
    )
    useful = PredictionScoredHousehold(
        "u", 1.0, OutcomeStatus.useful_response, BehaviorClass.tour_scheduled, False
    )
    assert useful_top_k_yield((censored, excluded), 2) is None
    assert useful_top_k_yield((censored, excluded, useful), 1) == 1


def test_household_bootstrap_freezes_top_k_before_weighted_resampling() -> None:
    rows = (
        PredictionScoredHousehold(
            "a", 2.0, OutcomeStatus.converted, BehaviorClass.converted, False
        ),
        PredictionScoredHousehold("b", 1.0, OutcomeStatus.no_response, None, False),
    )
    interval = household_bootstrap(
        rows,
        lambda sample: useful_top_k_yield(sample, 1),
        seed="freeze-top-k",
        resamples=200,
    )
    assert interval is not None
    assert interval.low == 0.0
    assert interval.high == 2.0
    assert (
        household_bootstrap(
            rows,
            lambda sample: useful_top_k_yield(sample, 1),
            seed="freeze-top-k",
            resamples=200,
        )
        == interval
    )


@dataclass(frozen=True)
class _ClusterRow:
    household_ref: str
    item: int


def test_household_bootstrap_resamples_whole_households() -> None:
    rows = (_ClusterRow("a", 1), _ClusterRow("a", 2), _ClusterRow("b", 3))

    def whole(sample: Sequence[_ClusterRow]) -> float:
        counts = {ref: sum(row.household_ref == ref for row in sample) for ref in {"a", "b"}}
        assert counts["a"] % 2 == 0
        return float(counts["a"] + counts["b"])

    assert household_bootstrap(rows, whole, seed="clusters", resamples=20) is not None


def test_offered_baselines_and_preregistration_are_typed_and_frozen() -> None:
    cohort = reference_discovery_cohort()
    target = _target()
    unresolved = offered_baselines(target, cohort, interval_width_at_n=None)
    assert unresolved.offered == (
        BaselineKind.current_source_rule,
        BaselineKind.behavioral_recency_frequency,
    )
    assert {row.name for row in unresolved.unavailable} == {
        BaselineKind.regularized_linear.value,
        BaselineKind.discrete_time_hazard.value,
    }
    resolved = offered_baselines(target, cohort, interval_width_at_n=2.0)
    assert resolved.offered == tuple(BaselineKind)
    preregistration = preregistration_inputs(target, cohort)
    assert preregistration.target_spec_ref == target.target_spec_id
    assert preregistration.cohort_ref == cohort.content_checksum
    assert preregistration.resampling_unit == "household"


class _InjectedScorer:
    def __init__(self) -> None:
        self.calls = 0

    def score_batch(
        self, snapshots: list[HouseholdSnapshot], *, include_research: bool = True
    ) -> list[ScoreRow]:
        self.calls += 1
        return [
            ScoreRow(
                household_id=snapshot.household_id,
                fit=float(index),
                evidence_strength=1.0,
                completeness=1.0,
                quadrant=Quadrant.unknown,
                tier=Tier.watch,
                model_version="injected-v1",
                include_research=include_research,
            )
            for index, snapshot in enumerate(snapshots)
        ]


def test_current_source_rule_scores_only_when_explicitly_called() -> None:
    source = reference_discovery_cohort()
    examples = source.examples[:2]
    cohort = build_eligible_cohort(
        spec_ref=source.spec_ref,
        assembled_at=source.assembled_at,
        examples=examples,
        origin_class=source.origin_class,
    )
    snapshots = [
        HouseholdSnapshot(
            household_id=HouseholdId(example.household_record.household_ref),
            label=example.household_record.household_ref,
            as_of=example.outcome.origin_at,
        )
        for example in examples
    ]
    scorer = _InjectedScorer()
    assert scorer.calls == 0
    ranking = current_source_rule_rank(cohort, scorer, snapshots)  # type: ignore[arg-type]
    assert scorer.calls == 1
    assert tuple(row.household_ref for row in ranking.rows) == (
        "discovery-002",
        "discovery-001",
    )


@pytest.mark.parametrize(
    "case",
    (
        "missing_cutoff",
        "future_cutoff",
        "slot",
        "undated_slot",
        "fact",
        "foreign_slot",
        "foreign_fact",
        "entry",
        "discovery_lead",
    ),
)
def test_current_source_rule_refuses_snapshot_leakage_before_calling_scorer(case: str) -> None:
    source = reference_discovery_cohort()
    example = source.examples[0]
    cohort = build_eligible_cohort(
        spec_ref=source.spec_ref,
        assembled_at=source.assembled_at,
        examples=(example,),
        origin_class=source.origin_class,
    )
    origin = example.outcome.origin_at
    household_id = HouseholdId(example.household_record.household_ref)
    snapshot = HouseholdSnapshot(household_id=household_id, label="leakage", as_of=origin)
    if case == "missing_cutoff":
        snapshot = snapshot.model_copy(update={"as_of": None})
    elif case == "future_cutoff":
        snapshot = snapshot.model_copy(update={"as_of": origin + timedelta(days=1)})
    elif case in {"slot", "foreign_slot"}:
        snapshot = snapshot.model_copy(
            update={
                "slots": [
                    Slot(
                        household_id=(
                            HouseholdId("household-other")
                            if case == "foreign_slot"
                            else household_id
                        ),
                        slot_name="future_activity",
                        family=SignalFamily.engagement,
                        state=SlotState.CONFIRMED,
                        as_of=origin if case == "foreign_slot" else origin + timedelta(days=1),
                    )
                ]
            }
        )
    elif case == "undated_slot":
        snapshot = snapshot.model_copy(
            update={
                "slots": [
                    Slot(
                        household_id=household_id,
                        slot_name="undated_activity",
                        family=SignalFamily.engagement,
                        state=SlotState.CONFIRMED,
                        as_of=None,
                    )
                ]
            }
        )
    elif case in {"entry", "discovery_lead"}:
        snapshot = snapshot.model_copy(
            update={
                "entry": EntryContext(
                    kind=EntryKind.inbound_lead,
                    strength=1.0,
                    surfaced_by="future lead",
                    fired_at=origin if case == "discovery_lead" else origin + timedelta(days=1),
                )
            }
        )
    else:
        after = origin if case == "foreign_fact" else origin + timedelta(days=1)
        snapshot = snapshot.model_copy(
            update={
                "facts": [
                    Fact(
                        fact_id=FactId("fact-after-origin"),
                        household_id=(
                            HouseholdId("household-other")
                            if case == "foreign_fact"
                            else household_id
                        ),
                        half=FactHalf.inside,
                        category="behavior.activity",
                        body={"value": "future"},
                        source_kind=SourceKind.operator_seed,
                        source_date=after.date(),
                        date_status=DateStatus.dated,
                        created_by="test",
                        valid_from=after,
                        retrieved_at=after,
                    )
                ]
            }
        )
    scorer = _InjectedScorer()
    with pytest.raises(LeakageDetected, match=example.household_record.household_ref):
        current_source_rule_rank(cohort, scorer, (snapshot,))  # type: ignore[arg-type]
    assert scorer.calls == 0


def test_current_source_rule_reports_an_all_nonadmitted_cohort_as_unsupportable() -> None:
    source = reference_discovery_cohort()
    examples = (source.examples[54], source.examples[58])
    cohort = build_eligible_cohort(
        spec_ref=source.spec_ref,
        assembled_at=source.assembled_at,
        examples=examples,
        excluded_counts={"censored_before_horizon": 1, "excluded": 1},
        origin_class=source.origin_class,
    )
    scorer = _InjectedScorer()
    ranking = current_source_rule_rank(cohort, scorer, ())  # type: ignore[arg-type]
    assert ranking.rows == ()
    assert not ranking.availability.supportable
    assert ranking.availability.value is None
    assert scorer.calls == 0


def test_prediction_component_imports_only_contracts_and_its_own_package() -> None:
    path = Path(__file__).parents[1] / "src" / "mip_backtest" / "prediction.py"
    tree = ast.parse(path.read_text())
    imported = {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0
    }
    assert imported <= {
        "__future__",
        "collections",
        "dataclasses",
        "datetime",
        "math",
        "mip_contracts",
    }


def test_prediction_evaluation_callers_stay_inside_backtest() -> None:
    names = {
        "eligible_examples",
        "household_time_split",
        "assert_no_post_decision_artifacts",
        "assert_availability_established",
        "assert_household_time_separation",
    }
    repository = Path(__file__).parents[3]
    offenders: list[str] = []
    for path in repository.glob("packages/*/src/**/*.py"):
        tree = ast.parse(path.read_text())
        if (
            any(
                isinstance(node, ast.Call)
                and (
                    (isinstance(node.func, ast.Name) and node.func.id in names)
                    or (isinstance(node.func, ast.Attribute) and node.func.attr in names)
                )
                for node in ast.walk(tree)
            )
            and "mip_backtest" not in path.parts
        ):
            offenders.append(str(path.relative_to(repository)))
    assert offenders == []
