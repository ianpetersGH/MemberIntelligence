"""Cohort-level interval ordering for admitted C17 capacity bands.

The C17 producer supplies exact monetary intervals, not normalized points.  Pairwise
"overlap means tie" is not transitive and therefore cannot be a list comparator.  This
module instead builds the strict interval-dominance DAG for each cohort tied on #596's
fixed referral/lane/opportunity/confidence/evidence axes and returns one deterministic
linear extension of that partial order.  C17 therefore refines the final household-id
fallback; it never outweighs the authorized six-dimension score.

For two complete household bands in the same currency, A precedes B only when A's lower
bound is strictly above B's upper bound.  Overlap, a missing endpoint, a missing currency,
and different currencies create no evidence edge.  Kahn's algorithm then chooses among
currently incomparable rows using the already-authorized digest order.  That fallback is
display determinism, not a claim that one band is greater or an evidence tie.

No midpoint, currency conversion, normalization, default weight, or band-width preference
exists here.  A household with more than one personal/joint row is represented by the
interval maximum: max(source lows), max(source highs).  This is the exact interval for the
household max/OR rule and neither sums adults nor relabels company/family assets.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from mip_contracts.digest import ScoredRecordView

CAPACITY_COHORT_ORDER_VERSION = "c17-cohort-interval-order-v1"

_T = TypeVar("_T", bound=ScoredRecordView)


@dataclass(frozen=True, slots=True)
class _HouseholdBand:
    low: int
    high: int
    currency: str


def _household_band(view: ScoredRecordView) -> _HouseholdBand | None:
    """Project exact C17 rows to the household max interval, or refuse the projection."""

    rows = view.capacity_bands
    if not rows:
        return None
    if any(
        row.band_low_minor_units is None
        or row.band_high_minor_units is None
        or row.currency is None
        for row in rows
    ):
        return None
    currencies = {row.currency for row in rows}
    if len(currencies) != 1:
        return None
    lows = [row.band_low_minor_units for row in rows]
    highs = [row.band_high_minor_units for row in rows]
    assert all(value is not None for value in lows)
    assert all(value is not None for value in highs)
    return _HouseholdBand(
        low=max(value for value in lows if value is not None),
        high=max(value for value in highs if value is not None),
        currency=next(iter(currencies)),
    )


def _order_tied_cohort(
    views: Sequence[_T],
    *,
    baseline_key: Callable[[_T], tuple[object, ...]],
) -> list[_T]:
    baseline = sorted(views, key=baseline_key, reverse=True)
    bands = [_household_band(view) for view in baseline]
    predecessors: list[set[int]] = [set() for _ in baseline]

    for left_index, left in enumerate(bands):
        if left is None:
            continue
        for right_index in range(left_index + 1, len(bands)):
            right = bands[right_index]
            if right is None or left.currency != right.currency:
                continue
            if left.low > right.high:
                predecessors[right_index].add(left_index)
            elif right.low > left.high:
                predecessors[left_index].add(right_index)

    remaining = set(range(len(baseline)))
    ordered: list[_T] = []
    while remaining:
        # Baseline position is already a stable total display order.  Choosing its first
        # currently maximal node makes this topological order deterministic without using
        # a measurement id, interval midpoint, or other invented evidence.
        chosen = next(
            index
            for index in range(len(baseline))
            if index in remaining and not predecessors[index]
        )
        remaining.remove(chosen)
        ordered.append(baseline[chosen])
        for pending in remaining:
            predecessors[pending].discard(chosen)

    return ordered


def order_capacity_cohort(
    views: Sequence[_T],
    *,
    baseline_key: Callable[[_T], tuple[object, ...]],
    score_cohort_key: Callable[[_T], tuple[object, ...]],
) -> list[_T]:
    """Refine score-tied cohorts by proven C17 dominance, deterministically.

    ``score_cohort_key`` contains #596 S15's rank-bearing axes except the final stable
    household id.  Rows with different keys retain their exact baseline order.  Within an
    equal-key cohort, C17 precedence replaces the id fallback where the raw intervals prove
    it; otherwise ``baseline_key`` supplies display determinism.  Input iteration order can
    therefore affect neither the score groups nor their internal linear extension.
    """

    baseline = sorted(views, key=baseline_key, reverse=True)
    ordered: list[_T] = []
    start = 0
    while start < len(baseline):
        cohort_key = score_cohort_key(baseline[start])
        end = start + 1
        while end < len(baseline) and score_cohort_key(baseline[end]) == cohort_key:
            end += 1
        ordered.extend(_order_tied_cohort(baseline[start:end], baseline_key=baseline_key))
        start = end
    return ordered


__all__ = ["CAPACITY_COHORT_ORDER_VERSION", "order_capacity_cohort"]
