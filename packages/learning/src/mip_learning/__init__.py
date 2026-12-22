"""``learning`` — counted outcome batches, offline candidates, shadow, promotion.

**Depth: REAL** for everything this repository controls, and explicitly *not* evidence
about model quality. Synthetic and fixture batches prove the guards, the stability search,
the shadow isolation and the adoption ledger. They do not prove that a learned model beats
the scorecard: learned predictive adoption still requires real outcomes at volume and the
tested acceptance criteria.

Nothing here changes a production score directly. The production scoring model is changed
only after :class:`mip_orchestrator.adoption_service.AdoptionService` verifies a persisted
candidate, evidence chain, acceptance decision, and expected incumbent. ``mip model
promote`` is a convenience wrapper for that service; cadence uses the same service and
never fabricates a decision. Functional and learned payloads currently execute through
offline, replay, shadow, or canary paths and are installed in the adoption ledger; the
canonical scoring engine and subject-specific processors remain owned by #596 and #618.

Route- and model-cost experiments (#170) are a separate track by construction: this package
imports nothing from the routing or pricing surfaces, reads no cost result, and no cost
experiment can reach the promotion ledger.
"""

from __future__ import annotations

from mip_contracts.adoption import BatchAssemblyReport, RowExclusion, RowExclusionReason

from .acceptance import evaluate as evaluate_acceptance
from .batches import LabelCandidate, assemble, evaluate_guards
from .promotion import FORBIDDEN_CALLER_CONTEXTS, promote, rollback
from .shadow import ProductionRow, compare, tier_for
from .training import (
    example_score,
    fit_rank_baseline,
    fit_regularized_linear,
    fit_weights,
    research_contributed_features,
    search_archetypes,
    train_candidates,
)

__all__ = [
    "FORBIDDEN_CALLER_CONTEXTS",
    "BatchAssemblyReport",
    "LabelCandidate",
    "ProductionRow",
    "RowExclusion",
    "RowExclusionReason",
    "assemble",
    "compare",
    "evaluate_guards",
    "evaluate_acceptance",
    "example_score",
    "fit_rank_baseline",
    "fit_regularized_linear",
    "fit_weights",
    "promote",
    "research_contributed_features",
    "rollback",
    "search_archetypes",
    "tier_for",
    "train_candidates",
]
