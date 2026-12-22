"""Deterministic backtest metrics with seeded bootstrap confidence intervals.

Two rules shape this module and neither is negotiable:

* **raw accuracy is never reported** (Tech §7). A cohort where joiners are three percent of
  the population makes "97% accurate" true and useless; the contract refuses the name.
* **there is no precommitted numeric pass bar** anywhere in this file, in configuration, or
  in the report templates. The engine reports what it measured with an interval around it,
  and a human decides what that is worth.

Every point metric carries a bootstrap interval computed from a seeded, recorded RNG, so a
rerun of a completed run identity is bit-reproducible. The percentile rule is the
nearest-rank definition — the smallest resampled value at or above the quantile — chosen
because it can be checked by hand against a short list.
"""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar, overload

from mip_contracts.backtest import (
    BacktestLabelClass,
    BacktestMetrics,
    BacktestVariant,
    ConfidenceInterval,
    MetricValue,
)
from mip_contracts.outcomes import BehaviorClass
from mip_contracts.prediction import USEFUL_RESPONSE_CLASSES, OutcomeStatus

#: The two-sided interval this engine reports. Recorded here, not configurable, so two runs
#: cannot quietly report different widths under the same metric name.
INTERVAL_LOW_QUANTILE = 0.025
INTERVAL_HIGH_QUANTILE = 0.975

#: Every reported float is quantized to this many decimal places before it is persisted.
#: The store checksums the canonical JSON of these documents in PostgreSQL as well as in
#: Python, and the two renderings agree exactly for short decimals — quantizing here is what
#: keeps the double-checked checksum from turning into a float-formatting argument.
REPORTED_DECIMALS = 12


def quantize(value: float) -> float:
    return round(value, REPORTED_DECIMALS)


@dataclass(frozen=True)
class ScoredHousehold:
    household_ref: str
    fit: float
    tier: str
    label_class: BacktestLabelClass
    resolved_slots: int
    applicable_slots: int
    identity_hold: bool = False


def _percentile(values: Sequence[float], quantile: float) -> float:
    """Nearest-rank percentile: the smallest sample at or above ``quantile``."""
    ordered = sorted(values)
    index = int(math.ceil(quantile * len(ordered))) - 1
    return ordered[min(len(ordered) - 1, max(0, index))]


def separation(positive: Sequence[float], negative: Sequence[float]) -> float | None:
    """P(a random positive outranks a random negative), ties counted as one half.

    ``None`` when either side is empty — an unmeasurable comparison is reported as
    unsupportable, never as zero.
    """
    if not positive or not negative:
        return None
    wins = 0.0
    for high in positive:
        for low in negative:
            if high > low:
                wins += 1.0
            elif high == low:
                wins += 0.5
    return wins / (len(positive) * len(negative))


def lift_at_k(rows: Sequence[ScoredHousehold], k: int) -> float | None:
    """Top-k precision divided by the cohort's base rate. ``None`` if undefined."""
    if not rows or k <= 0:
        return None
    positives = sum(1 for row in rows if row.label_class is BacktestLabelClass.post_private_joiner)
    if positives == 0:
        return None
    bounded_k = min(k, len(rows))
    ordered = sorted(rows, key=lambda row: (-row.fit, row.household_ref))
    hits = sum(
        1
        for row in ordered[:bounded_k]
        if row.label_class is BacktestLabelClass.post_private_joiner
    )
    base_rate = positives / len(rows)
    return (hits / bounded_k) / base_rate


def decile_lift(rows: Sequence[ScoredHousehold]) -> float | None:
    if not rows:
        return None
    return lift_at_k(rows, max(1, len(rows) // 10))


def mean_percentile(rows: Sequence[ScoredHousehold]) -> float | None:
    """Mean percentile rank of joiners across the whole scored cohort."""
    joiners = [row for row in rows if row.label_class is BacktestLabelClass.post_private_joiner]
    if not joiners or len(rows) < 2:
        return None
    fits = sorted(row.fit for row in rows)
    total = 0.0
    for row in joiners:
        below = sum(1 for value in fits if value < row.fit)
        equal = sum(1 for value in fits if value == row.fit)
        total += (below + 0.5 * (equal - 1)) / (len(fits) - 1)
    return total / len(joiners)


def coverage(rows: Sequence[ScoredHousehold]) -> float | None:
    if not rows:
        return None
    return sum(1 for row in rows if row.resolved_slots > 0) / len(rows)


def abstention_rate(rows: Sequence[ScoredHousehold]) -> float | None:
    """The share of applicable slots that stayed UNKNOWN. High is honest, not broken."""
    applicable = sum(row.applicable_slots for row in rows)
    if applicable == 0:
        return None
    resolved = sum(row.resolved_slots for row in rows)
    return (applicable - resolved) / applicable


def _bootstrap(
    rows: Sequence[ScoredHousehold],
    statistic: Callable[[Sequence[ScoredHousehold]], float | None],
    *,
    seed: str,
    name: str,
    resamples: int,
) -> ConfidenceInterval | None:
    if not rows:
        return None
    rng = random.Random(f"{seed}:{name}")
    values: list[float] = []
    size = len(rows)
    for _ in range(resamples):
        sample = [rows[rng.randrange(size)] for _ in range(size)]
        value = statistic(sample)
        if value is not None:
            values.append(value)
    if not values:
        return None
    return ConfidenceInterval(
        low=quantize(_percentile(values, INTERVAL_LOW_QUANTILE)),
        high=quantize(_percentile(values, INTERVAL_HIGH_QUANTILE)),
        resamples=resamples,
        seed=f"{seed}:{name}",
    )


def _metric(
    name: str,
    rows: Sequence[ScoredHousehold],
    statistic: Callable[[Sequence[ScoredHousehold]], float | None],
    *,
    seed: str,
    resamples: int,
    unsupportable_note: str,
) -> MetricValue:
    value = statistic(rows)
    if value is None:
        return MetricValue(name=name, supportable=False, note=unsupportable_note)
    return MetricValue(
        name=name,
        value=quantize(value),
        interval=_bootstrap(rows, statistic, seed=seed, name=name, resamples=resamples),
    )


def calculate_metrics(
    rows: Sequence[ScoredHousehold],
    *,
    variant: BacktestVariant,
    seed: str,
    resamples: int,
    top_k: int,
    per_source_fill_rate: dict[str, float],
    measured_cost_usd: float = 0.0,
) -> BacktestMetrics:
    """Every reported number for one variant, each with its interval."""

    joiners = [r for r in rows if r.label_class is BacktestLabelClass.post_private_joiner]
    declined = [r for r in rows if r.label_class is BacktestLabelClass.pitched_and_declined]
    pool = [r for r in rows if r.label_class is BacktestLabelClass.general_pool]

    def joiner_vs_pool(sample: Sequence[ScoredHousehold]) -> float | None:
        return separation(
            [r.fit for r in sample if r.label_class is BacktestLabelClass.post_private_joiner],
            [r.fit for r in sample if r.label_class is BacktestLabelClass.general_pool],
        )

    def joiner_vs_declined(sample: Sequence[ScoredHousehold]) -> float | None:
        return separation(
            [r.fit for r in sample if r.label_class is BacktestLabelClass.post_private_joiner],
            [r.fit for r in sample if r.label_class is BacktestLabelClass.pitched_and_declined],
        )

    values = [
        _metric(
            "joiner_vs_pool_separation",
            rows,
            joiner_vs_pool,
            seed=seed,
            resamples=resamples,
            unsupportable_note="the cohort has no joiner or no general-pool household",
        ),
        _metric(
            "joiner_vs_declined_separation",
            rows,
            joiner_vs_declined,
            seed=seed,
            resamples=resamples,
            unsupportable_note=(
                "the cohort has no pitched-and-declined label; no separation from declined "
                "prospects is claimed and none was manufactured"
            ),
        ),
        _metric(
            "joiner_mean_percentile",
            rows,
            mean_percentile,
            seed=seed,
            resamples=resamples,
            unsupportable_note="the cohort has no joiner to rank",
        ),
        _metric(
            "lift_at_k",
            rows,
            lambda sample: lift_at_k(sample, top_k),
            seed=seed,
            resamples=resamples,
            unsupportable_note="the cohort has no joiner, so top-k lift has no base rate",
        ),
        _metric(
            "top_decile_lift",
            rows,
            decile_lift,
            seed=seed,
            resamples=resamples,
            unsupportable_note="the cohort has no joiner, so decile lift has no base rate",
        ),
        _metric(
            "coverage",
            rows,
            coverage,
            seed=seed,
            resamples=resamples,
            unsupportable_note="the cohort is empty",
        ),
        _metric(
            "abstention_rate",
            rows,
            abstention_rate,
            seed=seed,
            resamples=resamples,
            unsupportable_note="no applicable slot exists to abstain on",
        ),
    ]

    tiers = sorted({row.tier for row in rows})
    calibration = {
        tier: quantize(
            sum(
                1
                for row in rows
                if row.tier == tier and row.label_class is BacktestLabelClass.post_private_joiner
            )
            / sum(1 for row in rows if row.tier == tier)
        )
        for tier in tiers
    }

    return BacktestMetrics(
        variant=variant,
        cohort_size=len(rows),
        joiner_count=len(joiners),
        declined_count=len(declined),
        general_pool_count=len(pool),
        identity_hold_count=sum(1 for row in rows if row.identity_hold),
        values=tuple(values),
        per_source_fill_rate={
            source_id: quantize(rate) for source_id, rate in sorted(per_source_fill_rate.items())
        },
        tier_calibration=calibration,
        measured_cost_usd=quantize(measured_cost_usd),
    )


__all__ = [
    "INTERVAL_HIGH_QUANTILE",
    "INTERVAL_LOW_QUANTILE",
    "REPORTED_DECIMALS",
    "ScoredHousehold",
    "abstention_rate",
    "calculate_metrics",
    "coverage",
    "decile_lift",
    "lift_at_k",
    "mean_percentile",
    "quantize",
    "separation",
]


# -- Vendor-neutral prediction metrics (#493 S4) ---------------------------------------

_PredictionRow = TypeVar("_PredictionRow")


@dataclass(frozen=True)
class PredictionScoredHousehold:
    """One household score joined to its frozen prediction outcome."""

    household_ref: str
    fit: float
    outcome_status: OutcomeStatus
    behavior_class: BehaviorClass | None
    shortlisted_at_origin: bool


@dataclass(frozen=True)
class HouseholdResample(Sequence[_PredictionRow], Generic[_PredictionRow]):
    """A cluster draw with source rows retained for frozen-rank statistics.

    Iteration exposes the drawn whole-household clusters.  ``source_rows`` and
    ``weight_for`` let top-K statistics freeze ranking and slot membership before the
    draw, then apply draw multiplicity as a weight instead of reranking duplicates.
    """

    source_rows: tuple[_PredictionRow, ...]
    drawn_rows: tuple[_PredictionRow, ...]
    multiplicities: tuple[tuple[str, int], ...]

    def __len__(self) -> int:
        return len(self.drawn_rows)

    @overload
    def __getitem__(self, index: int) -> _PredictionRow: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[_PredictionRow, ...]: ...

    def __getitem__(self, index: int | slice) -> _PredictionRow | tuple[_PredictionRow, ...]:
        return self.drawn_rows[index]

    def weight_for(self, household_ref: str) -> int:
        return dict(self.multiplicities).get(household_ref, 0)


def _prediction_metric_rows(
    rows: Sequence[PredictionScoredHousehold],
) -> tuple[tuple[PredictionScoredHousehold, ...], Callable[[str], int]]:
    if isinstance(rows, HouseholdResample):
        source_rows = rows.source_rows
        weight_for = rows.weight_for
    else:
        source_rows = tuple(rows)

        def weight_for(household_ref: str) -> int:
            del household_ref
            return 1

    refs = [row.household_ref for row in source_rows]
    if len(refs) != len(set(refs)):
        raise ValueError("prediction metrics require one row per household")
    return source_rows, weight_for


def useful_top_k_yield(
    rows: Sequence[PredictionScoredHousehold],
    k: int,
    *,
    useful: frozenset[BehaviorClass] = USEFUL_RESPONSE_CLASSES,
) -> int | None:
    """Count useful, non-shortlisted households in the frozen top K."""
    if not rows or k <= 0:
        return None
    source_rows, weight_for = _prediction_metric_rows(rows)
    admitted = tuple(
        row
        for row in source_rows
        if row.outcome_status not in {OutcomeStatus.censored_before_horizon, OutcomeStatus.excluded}
    )
    if not admitted:
        return None
    ordered = sorted(admitted, key=lambda row: (-row.fit, row.household_ref))
    return sum(
        weight_for(row.household_ref)
        for row in ordered[: min(k, len(ordered))]
        if row.behavior_class in useful and not row.shortlisted_at_origin
    )


def readiness_separation(rows: Sequence[PredictionScoredHousehold]) -> float | None:
    """Weighted converted-versus-admitted-negative rank separation."""
    if not rows:
        return None
    source_rows, weight_for = _prediction_metric_rows(rows)
    positives = [row for row in source_rows if row.outcome_status is OutcomeStatus.converted]
    negatives = [
        row
        for row in source_rows
        if row.outcome_status in {OutcomeStatus.declined, OutcomeStatus.no_response}
    ]
    positive_weight = sum(weight_for(row.household_ref) for row in positives)
    negative_weight = sum(weight_for(row.household_ref) for row in negatives)
    if positive_weight == 0 or negative_weight == 0:
        return None
    wins = 0.0
    for positive in positives:
        for negative in negatives:
            pair_weight = weight_for(positive.household_ref) * weight_for(negative.household_ref)
            if positive.fit > negative.fit:
                wins += pair_weight
            elif positive.fit == negative.fit:
                wins += 0.5 * pair_weight
    return wins / (positive_weight * negative_weight)


def household_bootstrap(
    rows: Sequence[_PredictionRow],
    statistic: Callable[[Sequence[_PredictionRow]], float | int | None],
    *,
    seed: str,
    resamples: int,
) -> ConfidenceInterval | None:
    """Bootstrap whole household clusters with deterministic draw multiplicities."""
    if not rows:
        return None
    if resamples < 1:
        raise ValueError("resamples must be at least one")
    grouped: dict[str, list[_PredictionRow]] = {}
    for row in rows:
        household_ref = getattr(row, "household_ref", None)
        if not isinstance(household_ref, str) or not household_ref:
            raise ValueError("household bootstrap rows require a nonblank household_ref")
        grouped.setdefault(household_ref, []).append(row)
    refs = tuple(sorted(grouped))
    source_rows = tuple(rows)
    rng_seed = f"{seed}:household_bootstrap"
    rng = random.Random(rng_seed)
    values: list[float] = []
    for _ in range(resamples):
        drawn_refs = tuple(refs[rng.randrange(len(refs))] for _ in refs)
        drawn_rows = tuple(row for ref in drawn_refs for row in grouped[ref])
        multiplicities = tuple(sorted(Counter(drawn_refs).items()))
        sample = HouseholdResample(
            source_rows=source_rows,
            drawn_rows=drawn_rows,
            multiplicities=multiplicities,
        )
        value = statistic(sample)
        if value is not None:
            values.append(float(value))
    if not values:
        return None
    return ConfidenceInterval(
        low=quantize(_percentile(values, INTERVAL_LOW_QUANTILE)),
        high=quantize(_percentile(values, INTERVAL_HIGH_QUANTILE)),
        resamples=resamples,
        seed=rng_seed,
    )


__all__ += [
    "HouseholdResample",
    "PredictionScoredHousehold",
    "household_bootstrap",
    "readiness_separation",
    "useful_top_k_yield",
]
