"""Behavioural and property tests for paired household statistics."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from mip_learning.paired import (
    HouseholdResample,
    PairedValue,
    TopKYieldRow,
    interval_resolves,
    lower_bound_positive,
    non_inferior,
    paired_bootstrap,
    relative_improvement,
    top_k_yield,
)
from mip_learning.paired import (
    _percentile as paired_percentile,
)

from mip_backtest.metrics import (
    PredictionScoredHousehold,
    useful_top_k_yield,
)
from mip_backtest.metrics import (
    _percentile as backtest_percentile,
)
from mip_contracts.adoption import PairedInterval
from mip_contracts.outcomes import BehaviorClass
from mip_contracts.prediction import OutcomeStatus
from mip_contracts.testing.prediction_fixtures import (
    EXPECTED_USEFUL_TOP_K_YIELD,
    reference_discovery_cohort,
    reference_rankings,
)


def _mean_delta(rows: Sequence[PairedValue]) -> float | None:
    if not rows:
        return None
    return sum(row.candidate - row.comparator for row in rows) / len(rows)


def _interval(point: float, low: float, high: float) -> PairedInterval:
    return PairedInterval(
        point=point,
        low=low,
        high=high,
        resamples=100,
        seed="property-seed",
        unit="household",
    )


def _iid_delta_interval(
    rows: Sequence[PairedValue], *, seed: str, resamples: int
) -> tuple[float, float]:
    rng = random.Random(seed)
    values = []
    for _ in range(resamples):
        sample = [rows[rng.randrange(len(rows))] for _ in rows]
        value = _mean_delta(sample)
        assert value is not None
        values.append(value)
    return backtest_percentile(values, 0.025), backtest_percentile(values, 0.975)


def test_recorded_seed_is_deterministic_and_all_household_rows_move_together() -> None:
    rows = (
        PairedValue("multi", 4.0, 3.0),
        PairedValue("multi", 8.0, 7.0),
        PairedValue("single", 2.0, 4.0),
    )
    seen = 0

    def assert_whole_households(sample: Sequence[PairedValue]) -> float:
        nonlocal seen
        if isinstance(sample, HouseholdResample):
            seen += 1
            counts = {
                ref: sum(row.household_ref == ref for row in sample) for ref in {"multi", "single"}
            }
            assert counts["multi"] % 2 == 0
            assert counts["single"] in {0, 1, 2}
        value = _mean_delta(sample)
        assert value is not None
        return value

    first = paired_bootstrap(rows, assert_whole_households, seed="recorded-42", resamples=200)
    second = paired_bootstrap(rows, assert_whole_households, seed="recorded-42", resamples=200)
    assert first == second
    assert first is not None
    assert first.seed == "recorded-42"
    assert paired_bootstrap(rows, _mean_delta, seed=first.seed, resamples=200) == first
    assert seen == 400


@settings(derandomize=True, max_examples=30)
@given(
    st.lists(
        st.floats(min_value=-100, max_value=100, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=20,
    )
)
def test_paired_bootstrap_point_is_the_observed_paired_statistic(deltas: list[float]) -> None:
    rows = tuple(
        PairedValue(f"h-{index:03d}", candidate=delta, comparator=0.0)
        for index, delta in enumerate(deltas)
    )
    interval = paired_bootstrap(rows, _mean_delta, seed="point-property", resamples=40)
    assert interval is not None
    assert interval.point == pytest.approx(sum(deltas) / len(deltas), abs=1e-12)
    assert min(deltas) - 1e-12 <= interval.low <= interval.high <= max(deltas) + 1e-12


def test_correlated_paired_interval_is_narrower_than_unpaired_arms() -> None:
    rows = tuple(
        PairedValue(
            household_ref=f"h-{index:02d}",
            candidate=float(index * 10) + 1.0 + (index % 2) * 0.1,
            comparator=float(index * 10),
        )
        for index in range(30)
    )
    paired = paired_bootstrap(rows, _mean_delta, seed="correlated", resamples=2_000)
    assert paired is not None

    rng = random.Random("correlated-unpaired")
    candidates = [row.candidate for row in rows]
    comparators = [row.comparator for row in rows]
    independent_deltas = []
    for _ in range(2_000):
        candidate_mean = sum(rng.choice(candidates) for _ in candidates) / len(candidates)
        comparator_mean = sum(rng.choice(comparators) for _ in comparators) / len(comparators)
        independent_deltas.append(candidate_mean - comparator_mean)
    unpaired_width = backtest_percentile(independent_deltas, 0.975) - backtest_percentile(
        independent_deltas, 0.025
    )
    assert paired.high - paired.low < unpaired_width


def test_iid_rows_claim_positive_but_household_units_do_not() -> None:
    rows = tuple(PairedValue("many", 1.0, 0.0) for _ in range(100)) + (
        PairedValue("one", -30.0, 0.0),
    )
    iid_low, _ = _iid_delta_interval(rows, seed="false-certainty", resamples=2_000)
    household = paired_bootstrap(rows, _mean_delta, seed="false-certainty", resamples=2_000)
    assert household is not None
    assert iid_low > 0
    assert not lower_bound_positive(household)


@settings(derandomize=True, max_examples=60)
@given(
    st.lists(
        st.floats(min_value=-1_000, max_value=1_000, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=80,
    ),
    st.floats(min_value=0, max_value=1, allow_nan=False, allow_infinity=False),
)
def test_quantile_convention_matches_backtest(values: list[float], quantile: float) -> None:
    ordered = sorted(values)
    index = int(math.ceil(quantile * len(ordered))) - 1
    expected = ordered[min(len(ordered) - 1, max(0, index))]
    assert backtest_percentile(values, quantile) == expected
    assert paired_percentile(values, quantile) == expected


@settings(derandomize=True, max_examples=60)
@given(
    candidate=st.floats(min_value=-1_000, max_value=1_000, allow_nan=False, allow_infinity=False),
    incumbent=st.floats(
        min_value=-1_000,
        max_value=1_000,
        allow_nan=False,
        allow_infinity=False,
        exclude_min=True,
    ).filter(lambda value: value != 0),
)
def test_relative_improvement_preserves_the_relative_difference(
    candidate: float, incumbent: float
) -> None:
    improvement = relative_improvement(candidate, incumbent)
    assert improvement is not None
    assert incumbent * (1 + improvement) == pytest.approx(candidate)


def test_zero_incumbent_is_unknown_instead_of_fabricated_zero() -> None:
    assert relative_improvement(0.0, 0.0) is None
    assert relative_improvement(10.0, 0.0) is None
    assert paired_bootstrap((), _mean_delta, seed="empty", resamples=100) is None


def test_zero_denominator_draws_cannot_be_dropped_to_claim_positive_lift() -> None:
    rows = (PairedValue("observed", 2.0, 1.0), PairedValue("zero", 0.0, 0.0))
    undefined_draws = 0

    def relative_lift(sample: Sequence[PairedValue]) -> float | None:
        nonlocal undefined_draws
        value = relative_improvement(
            sum(row.candidate for row in sample), sum(row.comparator for row in sample)
        )
        if value is None:
            undefined_draws += 1
        return value

    assert relative_lift(rows) == 1.0
    interval = paired_bootstrap(rows, relative_lift, seed="zero-baseline", resamples=200)
    assert undefined_draws > 0
    assert interval is None


@settings(derandomize=True, max_examples=60)
@given(
    low=st.floats(min_value=-100, max_value=100, allow_nan=False, allow_infinity=False),
    width=st.floats(min_value=0, max_value=100, allow_nan=False, allow_infinity=False),
    bound=st.floats(min_value=-100, max_value=100, allow_nan=False, allow_infinity=False),
    materiality=st.floats(min_value=0.001, max_value=100, allow_nan=False, allow_infinity=False),
)
def test_interval_predicates_apply_their_exact_boundaries(
    low: float, width: float, bound: float, materiality: float
) -> None:
    interval = _interval(low, low, low + width)
    assert lower_bound_positive(interval) is (low > 0)
    assert non_inferior(interval, bound) is (low >= bound)
    assert interval_resolves(interval, materiality) is (width <= 2 * materiality)


def _learning_rows(scores: dict[str, float]) -> tuple[TopKYieldRow, ...]:
    return tuple(
        TopKYieldRow(
            household_ref=example.household_record.household_ref,
            fit=scores[example.household_record.household_ref],
            outcome_status=example.outcome.status,
            behavior_class=example.outcome.behavior_class,
            shortlisted_at_origin=example.outcome.shortlisted_at_origin,
        )
        for example in reference_discovery_cohort().examples
    )


def _backtest_rows(scores: dict[str, float]) -> tuple[PredictionScoredHousehold, ...]:
    return tuple(
        PredictionScoredHousehold(
            household_ref=row.household_ref,
            fit=row.fit,
            outcome_status=row.outcome_status,
            behavior_class=row.behavior_class,
            shortlisted_at_origin=row.shortlisted_at_origin,
        )
        for row in _learning_rows(scores)
    )


def test_top_k_yield_matches_every_frozen_prediction_ranking() -> None:
    for name, scores in reference_rankings()["discovery"].items():
        expected = EXPECTED_USEFUL_TOP_K_YIELD[name]
        assert top_k_yield(_learning_rows(scores), 9) == expected
        for k in range(1, len(scores) + 1):
            assert top_k_yield(_learning_rows(scores), k) == useful_top_k_yield(
                _backtest_rows(scores), k
            )


@settings(derandomize=True, max_examples=40)
@given(st.lists(st.booleans(), min_size=1, max_size=30))
def test_top_k_yield_is_monotone_bounded_and_one_credit_per_household(
    useful_flags: list[bool],
) -> None:
    rows = tuple(
        TopKYieldRow(
            household_ref=f"h-{index:03d}",
            fit=float(len(useful_flags) - index),
            outcome_status=OutcomeStatus.useful_response if useful else OutcomeStatus.no_response,
            behavior_class=BehaviorClass.tour_scheduled if useful else None,
            shortlisted_at_origin=False,
        )
        for index, useful in enumerate(useful_flags)
    )
    values = [top_k_yield(rows, k) for k in range(1, len(rows) + 1)]
    assert all(value is not None for value in values)
    measured = [int(value) for value in values if value is not None]
    assert measured == sorted(measured)
    assert all(value <= k for k, value in enumerate(measured, start=1))
    assert measured[-1] <= sum(useful_flags)


def test_top_k_is_frozen_before_bootstrap_multiplicity_is_applied() -> None:
    rows = (
        TopKYieldRow(
            "useful",
            2.0,
            OutcomeStatus.converted,
            BehaviorClass.converted,
            False,
        ),
        TopKYieldRow("negative", 1.0, OutcomeStatus.no_response, None, False),
    )
    interval = paired_bootstrap(
        rows,
        lambda sample: top_k_yield(sample, 1),
        seed="fixed-top-k",
        resamples=400,
    )
    assert interval is not None
    assert interval.point == 1.0
    assert interval.low == 0.0
    assert interval.high == 2.0


def test_duplicate_household_rows_are_refused_without_input_order_selection() -> None:
    useful = TopKYieldRow("same", 2.0, OutcomeStatus.converted, BehaviorClass.converted, False)
    negative = TopKYieldRow("same", 1.0, OutcomeStatus.no_response, None, False)
    with pytest.raises(ValueError, match="one row per household"):
        top_k_yield((useful, negative), 1)
    with pytest.raises(ValueError, match="one row per household"):
        top_k_yield((negative, useful), 1)


def test_nonadmitted_and_comparator_shortlist_rows_do_not_create_yield() -> None:
    censored = TopKYieldRow(
        "censored", 100.0, OutcomeStatus.censored_before_horizon, BehaviorClass.converted, False
    )
    excluded = TopKYieldRow(
        "excluded", 90.0, OutcomeStatus.excluded, BehaviorClass.tour_completed, False
    )
    shortlisted = TopKYieldRow(
        "shortlisted", 80.0, OutcomeStatus.converted, BehaviorClass.converted, True
    )
    useful = TopKYieldRow(
        "useful", 1.0, OutcomeStatus.useful_response, BehaviorClass.tour_scheduled, False
    )
    assert top_k_yield((censored, excluded), 2) is None
    assert top_k_yield((censored, excluded, shortlisted, useful), 1) == 0
    assert top_k_yield((censored, excluded, shortlisted, useful), 2) == 1
