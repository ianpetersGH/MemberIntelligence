"""Registered stage functions (Architecture C.3, E.4).

``mip_enrichment.stages:enrich_free`` is the config-named entry point for the free
deterministic rung of ladder v2, and ``mip_enrichment.stages:light_score`` is the Stage-1
screen that follows it (Phase 2 step 2.7; Architecture B.7 puts the screen in this component
as "a pseudo-connector stage function") — the same pattern ``mip_research.stages:research_deep`` and
``mip_scoring.stages:score`` already follow. Registering it here is what lets step 2.9 add
the rung with a config edit and zero code.

A ``StageFn`` receives only a :class:`StageContext`; its collaborators arrive in the
stage's ``StageConfig.settings``. The composition root injects those settings per runtime,
which keeps concurrent ladders isolated and makes the stage contract explicit.

**Free means free.** This rung runs only connectors at zero marginal cost (registry
``is_free``), so a mis-tiered paid connector cannot ride in on the free stage's ticket.
Paid tiers stay stubbed for the whole of Phase 2.

Failure is a *status*, not an exception (C.3). Enrichment routes; it never eliminates a
record for being hard to enrich (FR2, FR4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mip_contracts.config import AppConfig
from mip_contracts.connectors import EnrichmentConnector
from mip_contracts.enums import LightScoreVerdict, StageSemantics, StageStatus
from mip_contracts.ids import Money
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.stages import StageContext, StageResult

from .light_score import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_TOKENS,
    PROMPT_VERSION,
    LightScoreScreen,
    record_for,
)
from .planner import CONFIDENT_HIT
from .registry import entries
from .service import EnrichmentPass

#: The settings keys the composition root injects (mip_orchestrator.bridges).
SETTING_STORE = "store"
SETTING_CONFIG = "app_config"
#: The LLM is injected because the light-score rung calls the model through its protocol.
SETTING_LLM = "llm"
SETTING_CONNECTORS = "connector_registry"


@dataclass
class EnrichmentDependencies:
    """What an enrichment stage needs that a ``StageContext`` does not carry."""

    store: Any
    config: AppConfig
    registry: dict[str, EnrichmentConnector]
    #: Protocol-shaped ``LLMService``. Only the ``light_score`` rung uses it, and only
    #: through ``complete()`` — this component never imports ``mip_llm`` (Architecture E.1).
    llm: Any = None


def _resolve_dependencies(ctx: StageContext) -> EnrichmentDependencies | None:
    settings = ctx.config.settings
    store = settings.get(SETTING_STORE)
    config = settings.get(SETTING_CONFIG)
    registry = settings.get(SETTING_CONNECTORS)
    if store is None or not isinstance(config, AppConfig) or not isinstance(registry, dict):
        return None
    return EnrichmentDependencies(
        store=store,
        config=config,
        registry=dict(registry),
        llm=settings.get(SETTING_LLM),
    )


def enrich_free(ctx: StageContext) -> StageResult:
    """Stage ``enrich_free`` — the zero-cost deterministic waterfall over one household.

    No budget lease is taken: every connector on this rung costs nothing, so reserving
    against a ceiling would be theatre. The rung reports its measured cost anyway (it is
    always ``0``), because the cost report's per-stage lines should show a real zero rather
    than a missing row — "this cost nothing" and "this did not run" are different facts.
    """
    deps = _resolve_dependencies(ctx)
    if deps is None:
        return StageResult(
            status=StageStatus.error,
            detail={
                "reason": "enrichment_not_configured",
                "note": ("stage settings must provide store, app_config, and connector_registry"),
            },
        )

    registered = entries(deps.registry, free_only=True)
    pass_ = EnrichmentPass(
        store=deps.store,
        config=deps.config,
        registered=registered,
        confident_hit=float(ctx.config.settings.get("confident_hit", CONFIDENT_HIT)),
    )
    report = pass_.run(ctx.record)

    return StageResult(
        # Enrichment routes, it never cuts for thinness (FR2/FR4).
        status=StageStatus.advanced,
        cost=Money(report.cost),
        detail={
            "connectors": [item.name for item in registered],
            "calls": [call.model_dump(mode="json") for call in report.calls],
            "fields_resolved": dict(report.fields_resolved),
            "degraded": list(report.degraded),
            "cache_hits": list(report.cache_hits),
            "completeness_gain": report.completeness_gain,
            "field_log": [entry.model_dump(mode="json") for entry in report.field_log],
        },
    )


def light_score(ctx: StageContext) -> StageResult:
    """Stage ``light_score`` — the Stage-1 screen over one household (Tech §6 job 1).

    The rung the ladder names (step 2.9 adds the row; this function is what it resolves to).
    A ``StageFn`` is handed one record at a time, so this is a batch of one over the same
    batched machinery the pool-wide pass uses — :class:`~mip_enrichment.light_score.
    LightScoreScreen` is the thing that runs over a hundred records for pennies, and the
    stage is its narrowest caller.

    **Route or cut is config, not code.** This function reports the verdict and lets
    ``StageConfig.semantics`` decide: on ``cut`` semantics a ``hold`` returns
    :attr:`~mip_contracts.enums.StageStatus.deferred` — *deferred*, never ``cut``, because
    FR4 is explicit that a low-completeness screen failure defers rather than discards. On
    ``route`` semantics every record advances and the verdict is audit only.

    **Fail closed.** A refusal, an outage or a reply that failed the frozen schema produces
    no feature, and the record advances anyway: an unavailable screen is not evidence about
    a household (FR8). The failure and the spend both ride in ``detail``.
    """
    settings = ctx.config.settings
    llm = settings.get(SETTING_LLM)
    app_config = settings.get(SETTING_CONFIG)
    if llm is None or not isinstance(app_config, AppConfig):
        return StageResult(
            status=StageStatus.error,
            detail={
                "reason": "light_score_not_configured",
                "note": "stage settings must provide llm and app_config",
            },
        )

    screen = LightScoreScreen(
        llm=llm,
        inventory=tuple(app_config.slot_inventory) or DEFAULT_SLOT_INVENTORY,
        batch_size=int(settings.get("batch_size", DEFAULT_BATCH_SIZE)),
        max_tokens=int(settings.get("max_tokens", DEFAULT_MAX_TOKENS)),
    )
    report = screen.screen([ctx.record])

    household = str(ctx.record.household_id)
    row = report.rows.get(household)
    verdict = row.verdict if row is not None else None
    cuts = ctx.config.semantics == StageSemantics.cut.value

    return StageResult(
        status=(
            StageStatus.deferred
            if cuts and verdict is LightScoreVerdict.hold
            else StageStatus.advanced
        ),
        cost=Money(report.cost),
        detail={
            "verdict": verdict.value if verdict is not None else None,
            # The scoring feature. ``None`` when the screen failed — never a zero, which
            # would read as "no signal" rather than "no answer" (F2.6).
            "signal_strength": row.signal_strength if row is not None else None,
            "families_of_interest": (
                [family.value for family in row.families_of_interest] if row is not None else []
            ),
            "factors": len(record_for(ctx.record, inventory=screen.inventory).factors),
            "model": report.model,
            "calls": report.calls,
            "batches": report.batches,
            "failures": [list(entry) for entry in report.failures],
            "prompt_version": PROMPT_VERSION,
            "semantics": ctx.config.semantics,
        },
    )


__all__ = [
    "SETTING_CONFIG",
    "SETTING_CONNECTORS",
    "SETTING_LLM",
    "SETTING_STORE",
    "EnrichmentDependencies",
    "enrich_free",
    "light_score",
]
