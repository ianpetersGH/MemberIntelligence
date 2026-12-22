"""Pure paired statistics for autonomous candidate evaluation.

The household is the resampling unit.  Ranking statistics receive a weighted view of
the original unique-household cohort so bootstrap multiplicity never turns a duplicate
draw into another operational top-K slot.
"""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import isfinite
from typing import Generic, Literal, Protocol, TypeVar, overload

from mip_contracts.adoption import (
    INTERVAL_HIGH_QUANTILE,
    INTERVAL_LOW_QUANTILE,
    PairedInterval,
)
from mip_contracts.outcomes import BehaviorClass
from mip_contracts.prediction import USEFUL_RESPONSE_CLASSES, OutcomeStatus

REPORTED_DECIMALS = 12


class HouseholdRow(Protocol):
    """Structural input required by :func:`paired_bootstrap`."""

    @property
    def household_ref(self) -> str: ...


_HouseholdRowT = TypeVar("_HouseholdRowT", bound=HouseholdRow)


@dataclass(frozen=True)
class PairedValue:
    """One candidate/comparator measurement attached to its household."""

    household_ref: str
    candidate: float
    comparator: float

    def __post_init__(self) -> None:
        if not self.household_ref.strip():
            raise ValueError("paired values require a nonblank household_ref")
        if not isfinite(self.candidate) or not isfinite(self.comparator):
            raise ValueError("paired values require finite measurements")


@dataclass(frozen=True)
class TopKYieldRow:
    """The #493 scored-household shape used by the discovery yield statistic."""

    household_ref: str
    fit: float
    outcome_status: OutcomeStatus
    behavior_class: BehaviorClass | None
    shortlisted_at_origin: bool

    def __post_init__(self) -> None:
        if not self.household_ref.strip():
            raise ValueError("top-K rows require a nonblank household_ref")
        if not isfinite(self.fit):
            raise ValueError("top-K rows require a finite fit")


@dataclass(frozen=True)
class HouseholdResample(Sequence[_HouseholdRowT], Generic[_HouseholdRowT]):
    """Whole-household cluster draw with multiplicities for frozen statistics."""

    source_rows: tuple[_HouseholdRowT, ...]
    drawn_rows: tuple[_HouseholdRowT, ...]
    multiplicities: tuple[tuple[str, int], ...]

    def __len__(self) -> int:
        return len(self.drawn_rows)

    @overload
    def __getitem__(self, index: int) -> _HouseholdRowT: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[_HouseholdRowT, ...]: ...

    def __getitem__(self, index: int | slice) -> _HouseholdRowT | tuple[_HouseholdRowT, ...]:
        return self.drawn_rows[index]

    def weight_for(self, household_ref: str) -> int:
        """Return how often a source household was drawn in this resample."""
        return dict(self.multiplicities).get(household_ref, 0)


def _quantize(value: float) -> float:
    return round(value, REPORTED_DECIMALS)


def _percentile(values: Sequence[float], quantile: float) -> float:
    """Use the same nearest-rank convention as the backtest read-out."""
    ordered = sorted(values)
    index = int(math.ceil(quantile * len(ordered))) - 1
    return ordered[min(len(ordered) - 1, max(0, index))]


def paired_bootstrap(
    pairs: Sequence[_HouseholdRowT],
    statistic: Callable[[Sequence[_HouseholdRowT]], float | int | None],
    *,
    seed: str,
    resamples: int,
    unit: Literal["household"] = "household",
) -> PairedInterval | None:
    """Return a deterministic percentile interval from whole-household draws.

    Every row belonging to a drawn household is carried together.  A statistic that
    needs frozen membership, such as :func:`top_k_yield`, can use the resample's source
    rows and household multiplicities rather than reranking duplicate draws.
    An undefined draw makes the interval unavailable; dropping it would condition the
    distribution on the statistic being measurable and could hide denominator uncertainty.
    The recorded seed is the caller's seed so the returned interval can be replayed.
    """
    if unit != "household":
        raise ValueError("paired bootstrap requires household resampling")
    if resamples < 1:
        raise ValueError("resamples must be at least one")
    if not seed.strip():
        raise ValueError("seed must be nonblank")
    if not pairs:
        return None

    grouped: dict[str, list[_HouseholdRowT]] = {}
    for pair in pairs:
        household_ref = pair.household_ref
        if not isinstance(household_ref, str) or not household_ref.strip():
            raise ValueError("paired bootstrap rows require a nonblank household_ref")
        grouped.setdefault(household_ref, []).append(pair)

    source_rows = tuple(pairs)
    point = statistic(source_rows)
    if point is None:
        return None
    point_value = float(point)
    if not isfinite(point_value):
        raise ValueError("statistic must return a finite value or None")

    refs = tuple(sorted(grouped))
    rng_seed = f"{seed}:paired_bootstrap"
    rng = random.Random(rng_seed)
    values: list[float] = []
    for _ in range(resamples):
        drawn_refs = tuple(refs[rng.randrange(len(refs))] for _ in refs)
        sample = HouseholdResample(
            source_rows=source_rows,
            drawn_rows=tuple(row for ref in drawn_refs for row in grouped[ref]),
            multiplicities=tuple(sorted(Counter(drawn_refs).items())),
        )
        value = statistic(sample)
        if value is None:
            return None
        numeric = float(value)
        if not isfinite(numeric):
            raise ValueError("statistic must return a finite value or None")
        values.append(numeric)
    if not values:
        return None

    return PairedInterval(
        point=_quantize(point_value),
        low=_quantize(_percentile(values, INTERVAL_LOW_QUANTILE)),
        high=_quantize(_percentile(values, INTERVAL_HIGH_QUANTILE)),
        resamples=resamples,
        seed=seed,
        unit=unit,
    )


def relative_improvement(candidate: float, incumbent: float) -> float | None:
    """Return candidate lift relative to the incumbent, or unknown at zero base."""
    if not isfinite(candidate) or not isfinite(incumbent):
        raise ValueError("relative improvement requires finite measurements")
    if incumbent == 0:
        return None
    return (candidate - incumbent) / incumbent


def lower_bound_positive(interval: PairedInterval) -> bool:
    """Whether the paired interval excludes zero in the positive direction."""
    return interval.low > 0


def non_inferior(interval: PairedInterval, bound: float) -> bool:
    """Whether the paired lower bound meets the pre-registered floor."""
    if not isfinite(bound):
        raise ValueError("non-inferiority bound must be finite")
    return interval.low >= bound


def interval_resolves(interval: PairedInterval, materiality: float) -> bool:
    """Apply D5: interval width may be at most twice the materiality."""
    if not isfinite(materiality) or materiality <= 0:
        raise ValueError("materiality must be finite and positive")
    return interval.high - interval.low <= 2 * materiality


def _top_k_rows(
    rows: Sequence[TopKYieldRow],
) -> tuple[tuple[TopKYieldRow, ...], Callable[[str], int]]:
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
        raise ValueError("top-K yield requires one row per household")
    return source_rows, weight_for


def top_k_yield(rows: Sequence[TopKYieldRow], k: int) -> int | None:
    """Count useful discovery households in the frozen operational top K.

    Censored and excluded rows leave the cohort before ranking.  Each selected household
    earns at most one credit, and a household already on the comparator shortlist earns
    none.  During bootstrap, ranking and top-K membership remain fixed while draw
    multiplicity weights those household contributions.
    """
    if not rows or k <= 0:
        return None
    source_rows, weight_for = _top_k_rows(rows)
    admitted = tuple(
        row
        for row in source_rows
        if row.outcome_status not in {OutcomeStatus.censored_before_horizon, OutcomeStatus.excluded}
    )
    if not admitted:
        return None
    ranked = sorted(admitted, key=lambda row: (-row.fit, row.household_ref))
    return sum(
        weight_for(row.household_ref)
        for row in ranked[: min(k, len(ranked))]
        if row.behavior_class in USEFUL_RESPONSE_CLASSES and not row.shortlisted_at_origin
    )


__all__ = [
    "HouseholdResample",
    "PairedValue",
    "TopKYieldRow",
    "interval_resolves",
    "lower_bound_positive",
    "non_inferior",
    "paired_bootstrap",
    "relative_improvement",
    "top_k_yield",
]
