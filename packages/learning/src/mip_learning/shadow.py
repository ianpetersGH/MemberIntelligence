"""Shadow comparison: a candidate scoring a copy of the cohort (Phase 8.7 §4.3).

The rail is structural rather than procedural. This module takes rows in and returns
:class:`ShadowComparisonRow` values; it has no store write API of its own, no access to a
``ScoreRow``, and no way to name a ``score`` row. The only store surface that accepts what
it returns is ``record_shadow_comparison``, which writes to ``shadow_comparison`` and
nothing else.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from mip_contracts.learning import (
    LearningCandidateVersion,
    ShadowComparisonRow,
)


@dataclass(frozen=True)
class ProductionRow:
    """One household as production currently scores it — read-only input."""

    household_ref: str
    score: float
    tier: str
    model_version: str


def _ranked(rows: Sequence[tuple[str, float]]) -> dict[str, int]:
    ordered = sorted(rows, key=lambda row: (-row[1], row[0]))
    return {household: index + 1 for index, (household, _score) in enumerate(ordered)}


def compare(
    *,
    candidate: LearningCandidateVersion,
    cohort_ref: str,
    production: Sequence[ProductionRow],
    candidate_scores: dict[str, float],
    candidate_tiers: dict[str, str],
    now: datetime,
) -> tuple[ShadowComparisonRow, ...]:
    """Per-household deltas, rank churn, and tier migration for one candidate."""
    production_ranks = _ranked([(row.household_ref, row.score) for row in production])
    candidate_ranks = _ranked(
        [(row.household_ref, candidate_scores.get(row.household_ref, 0.0)) for row in production]
    )
    rows: list[ShadowComparisonRow] = []
    for row in production:
        shadow_score = candidate_scores.get(row.household_ref, 0.0)
        shadow_tier = candidate_tiers.get(row.household_ref, row.tier)
        rows.append(
            ShadowComparisonRow(
                candidate_ref=candidate.content_checksum,
                cohort_ref=cohort_ref,
                household_ref=row.household_ref,
                production_version=row.model_version,
                candidate_version=candidate.candidate_version_id,
                production_score=row.score,
                candidate_score=shadow_score,
                delta=round(shadow_score - row.score, 9),
                production_rank=production_ranks[row.household_ref],
                candidate_rank=candidate_ranks[row.household_ref],
                rank_churn=abs(
                    candidate_ranks[row.household_ref] - production_ranks[row.household_ref]
                ),
                production_tier=row.tier,
                candidate_tier=shadow_tier,
                tier_migrated=shadow_tier != row.tier,
                computed_at=now,
            )
        )
    return tuple(sorted(rows, key=lambda row: row.household_ref))


def tier_for(score: float, thresholds: dict[str, float]) -> str:
    """The tier a score falls into under a payload's thresholds, or ``D`` below them all."""
    for tier, bound in sorted(thresholds.items(), key=lambda row: -row[1]):
        if score >= bound:
            return tier
    return "D"


__all__ = ["ProductionRow", "compare", "tier_for"]
