"""The ``score`` rung of the ladder (Architecture C.3, config ``MVP_LADDER``).

``config.MVP_LADDER`` names ``mip_scoring.stages:score`` as an entry point, so the stage
function lives here, with its component, rather than in the orchestrator — that is what
makes the ladder configuration rather than code (Architecture E.4).

The stage is as pure as the engine: it scores the snapshot the runner handed it and
returns the row in the audit ``detail`` payload. Persisting the row is ``store``'s
``record_score``, invoked by the runner — this function performs no I/O.
"""

from __future__ import annotations

from mip_contracts.config import AppConfig
from mip_contracts.enums import StageStatus
from mip_contracts.stages import StageContext, StageResult

from .engine import ScoringEngine


def score(ctx: StageContext, *, config: AppConfig | None = None) -> StageResult:
    """Score the record. ``semantics=route`` in the MVP ladder: scoring never cuts."""
    engine_resolver = ctx.config.settings.get("assessment_engine_resolver")
    engine = engine_resolver() if callable(engine_resolver) else ScoringEngine(config)
    include_research = bool(ctx.config.settings.get("include_research", True))
    measurement_loader = ctx.config.settings.get("feature_measurement_loader")
    if callable(measurement_loader):
        loaded = measurement_loader(ctx.record)
        if not isinstance(loaded, type(ctx.record)):
            raise TypeError("feature_measurement_loader must return a HouseholdSnapshot")
        ctx = ctx.model_copy(update={"record": loaded})
    # ADR-0023 keeps this package closed over its existing household-snapshot contract.
    # The composition root may supply a profile-aware adapter that prepares isolated
    # snapshots and projects their already-computed rows back into the familiar household
    # ``ScoreRow``.  This module deliberately knows neither profile contracts nor the
    # evidence-record vocabulary, so it cannot create a new scoring admission path.
    profile_adapter = ctx.config.settings.get("profile_score_adapter")
    if callable(profile_adapter) and callable(getattr(engine, "assess_household", None)):
        projected = profile_adapter(ctx, engine, include_research)
        if projected is not None:
            return projected
    assess = getattr(engine, "assess_household", None)
    if not callable(assess):  # compatibility for injected legacy test engines
        row = engine.score_household(ctx.record, include_research=include_research)
        return StageResult(
            status=StageStatus.advanced, detail={"score": row.model_dump(mode="json")}
        )
    row, assessment = assess(ctx.record, include_research=include_research)
    if ctx.evaluation is not None:
        row = row.model_copy(
            update={
                "evaluation_run_id": ctx.evaluation.run_id,
                "run_id": str(ctx.evaluation.run_id),
            }
        )
    return StageResult(
        status=StageStatus.advanced,
        detail={
            "score": row.model_dump(mode="json"),
            "assessment": assessment.model_dump(mode="json"),
        },
    )


__all__ = ["score"]
