"""Deterministic tuning that writes an unpromoted candidate model version.

Two structural facts, not conventions:

* there is **no promotion API** in this package, no production read path consults a
  candidate version, and the heuristic scorecard remains the default. Phase 8.7 owns the
  only operator promotion surface.
* tuning never mutates ``score`` rows, detector policy, or configuration. It reads the
  run's own persisted results and writes one append-only candidate row.

Thresholds come from leave-one-out cross-validation over the labeled cohort; archetypes
from a seeded proportionate k-means search chosen by silhouette, with a bootstrap
stability figure recorded beside it so a flattering silhouette on eight points cannot be
read as a finding.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from mip_contracts.backtest import (
    BACKTEST_ENGINE_VERSION,
    BacktestLabelClass,
    BacktestVariant,
    CandidateArchetype,
    CandidateModelVersion,
    build_candidate_model_version,
)

from .metrics import ScoredHousehold, quantize

#: Candidate tier names, in the same worst-to-best order the production scorecard uses.
CANDIDATE_TIERS: tuple[str, ...] = ("C", "B", "A")
MAX_ARCHETYPE_K = 12


@dataclass(frozen=True)
class TuningInputs:
    rows: tuple[ScoredHousehold, ...]
    seed: str
    bootstrap_resamples: int


def _f_measure(rows: Sequence[ScoredHousehold], threshold: float) -> float:
    """Balanced separation quality at one threshold. Never reported as a headline number."""
    tp = sum(
        1
        for row in rows
        if row.fit >= threshold and row.label_class is BacktestLabelClass.post_private_joiner
    )
    fp = sum(
        1
        for row in rows
        if row.fit >= threshold and row.label_class is not BacktestLabelClass.post_private_joiner
    )
    fn = sum(
        1
        for row in rows
        if row.fit < threshold and row.label_class is BacktestLabelClass.post_private_joiner
    )
    if tp == 0:
        return 0.0
    precision = tp / (tp + fp)
    recall = tp / (tp + fn)
    return 2 * precision * recall / (precision + recall)


def _candidate_thresholds(rows: Sequence[ScoredHousehold]) -> list[float]:
    """Every midpoint between adjacent observed fits, plus the observed extremes."""
    fits = sorted({row.fit for row in rows})
    if not fits:
        return []
    midpoints = [(low + high) / 2 for low, high in zip(fits, fits[1:], strict=False)]
    return sorted({*fits, *midpoints})


def tune_threshold(rows: Sequence[ScoredHousehold]) -> tuple[float, int]:
    """Leave-one-out cross-validated threshold, and the fold count it rests on.

    Each fold picks the threshold that maximises the balanced measure on the other
    ``n - 1`` rows; the returned threshold is the median of the folds' picks, which is
    stable under a single outlier in a way the argmax over the whole cohort is not.
    """
    usable = [row for row in rows if row.label_class is not None]
    if len(usable) < 3:
        return (0.0, 0)
    picks: list[float] = []
    for index in range(len(usable)):
        fold = usable[:index] + usable[index + 1 :]
        candidates = _candidate_thresholds(fold)
        if not candidates:
            continue
        best = max(candidates, key=lambda value: (_f_measure(fold, value), -value))
        picks.append(best)
    if not picks:
        return (0.0, 0)
    picks.sort()
    middle = len(picks) // 2
    median = picks[middle] if len(picks) % 2 else (picks[middle - 1] + picks[middle]) / 2
    return (median, len(picks))


def _vector(row: ScoredHousehold) -> tuple[float, float]:
    applicable = row.applicable_slots or 1
    return (row.fit / 100.0, row.resolved_slots / applicable)


def _kmeans(
    points: Sequence[tuple[float, float]], k: int, *, seed: str, iterations: int = 25
) -> tuple[list[int], list[tuple[float, ...]]]:
    """Seeded Lloyd's algorithm. Deterministic init, deterministic tie-breaks."""
    rng = random.Random(f"{seed}:kmeans:{k}")
    unique = sorted(set(points))
    centroids = [tuple(value) for value in rng.sample(unique, k)]
    assignments = [0] * len(points)
    for _ in range(iterations):
        moved = False
        for index, point in enumerate(points):
            best = min(
                range(k),
                key=lambda cluster: (_distance(point, centroids[cluster]), cluster),
            )
            if best != assignments[index]:
                assignments[index] = best
                moved = True
        for cluster in range(k):
            members = [
                point for point, owner in zip(points, assignments, strict=True) if owner == cluster
            ]
            if members:
                centroids[cluster] = tuple(
                    sum(values) / len(members) for values in zip(*members, strict=True)
                )
        if not moved:
            break
    return assignments, centroids


def _distance(left: Sequence[float], right: Sequence[float]) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(left, right, strict=True)))


def silhouette(points: Sequence[tuple[float, float]], assignments: Sequence[int]) -> float:
    if len(set(assignments)) < 2:
        return -1.0
    total = 0.0
    for index, point in enumerate(points):
        own = [
            other
            for position, other in enumerate(points)
            if assignments[position] == assignments[index] and position != index
        ]
        cohesion = sum(_distance(point, other) for other in own) / len(own) if own else 0.0
        separations = []
        for cluster in sorted(set(assignments)):
            if cluster == assignments[index]:
                continue
            members = [
                other for position, other in enumerate(points) if assignments[position] == cluster
            ]
            if members:
                separations.append(sum(_distance(point, m) for m in members) / len(members))
        if not separations:
            continue
        nearest = min(separations)
        denominator = max(cohesion, nearest)
        if denominator > 0:
            total += (nearest - cohesion) / denominator
    return total / len(points)


def tune_archetypes(
    rows: Sequence[ScoredHousehold], *, seed: str, resamples: int
) -> CandidateArchetype | None:
    points = [_vector(row) for row in rows]
    if len(set(points)) < 2:
        return None
    best: CandidateArchetype | None = None
    k_max = min(MAX_ARCHETYPE_K, (len(points) - 1) // 3)
    for k in range(2, k_max + 1):
        if len(points) < 3 * k + 1 or len(set(points)) < k:
            continue
        assignments, centroids = _kmeans(points, k, seed=seed)
        score = silhouette(points, assignments)
        stability = _bootstrap_stability(points, k, seed=seed, resamples=min(resamples, 50))
        candidate = CandidateArchetype(
            k=k,
            silhouette=quantize(score),
            bootstrap_stability=quantize(stability),
            centroids=tuple(tuple(quantize(value) for value in row) for row in centroids),
        )
        if best is None or (candidate.silhouette, -candidate.k) > (best.silhouette, -best.k):
            best = candidate
    return best


def _bootstrap_stability(
    points: Sequence[tuple[float, float]], k: int, *, seed: str, resamples: int
) -> float:
    """Share of resamples whose cluster count survives. A blunt, honest stability figure."""
    if resamples <= 0:
        return 0.0
    rng = random.Random(f"{seed}:stability:{k}")
    survived = 0
    for _ in range(resamples):
        sample = [points[rng.randrange(len(points))] for _ in range(len(points))]
        if len(set(sample)) < k:
            continue
        assignments, _ = _kmeans(sample, k, seed=f"{seed}:resample")
        if len(set(assignments)) == k:
            survived += 1
    return survived / resamples


def tune_candidate(
    store: Any,
    *,
    run_id: str,
    cohort_id: str,
    cutoff_at: Any,
    rows: Sequence[ScoredHousehold],
    seed: str,
    resamples: int,
) -> CandidateModelVersion:
    """Write one unpromoted candidate version and return it.

    The only tier surface this touches is the candidate's own ``tier_thresholds`` map. No
    production score row, detector policy, or configuration key is read or written here.
    """
    threshold, folds = tune_threshold(rows)
    archetype = tune_archetypes(rows, seed=seed, resamples=resamples)
    # Thresholds are expressed relative to the cross-validated cut, so a candidate always
    # carries a complete, ordered tier map rather than a single magic number.
    thresholds = {
        "C": quantize(max(0.0, threshold * 0.5)),
        "B": quantize(max(0.0, threshold * 0.75)),
        "A": quantize(threshold),
    }
    candidate = build_candidate_model_version(
        run_id=run_id,
        cohort_id=cohort_id,
        cutoff_at=cutoff_at,
        variant=BacktestVariant.research_free,
        engine_version=BACKTEST_ENGINE_VERSION,
        tier_thresholds=thresholds,
        archetype=archetype,
        cross_validated_folds=folds,
    )
    return store.put_candidate_model_version(candidate)


__all__ = [
    "CANDIDATE_TIERS",
    "MAX_ARCHETYPE_K",
    "TuningInputs",
    "silhouette",
    "tune_archetypes",
    "tune_candidate",
    "tune_threshold",
]
