"""Production R2 adapter for the Phase 4.8 research bench.

The gate-owned harness deliberately knows nothing about ``ResearchPass``.  This adapter is
the only callable it receives, and it enters the same connector -> cache -> production gate
-> mapper transaction used by ``research_deep``.  Bench runs are therefore ordinary
``research_run`` rows and ``mip status`` can see them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from time import monotonic
from typing import Any

from mip_contracts.config import AppConfig
from mip_contracts.enums import CallSite
from mip_contracts.ids import HouseholdId, Money
from mip_contracts.person_profile import PersonProfile
from mip_contracts.research import ResearchRunRecord

from .profile_orchestration import (
    ProfileBudgetLedger,
    ProfileResearchBudget,
    ProfileResearchMetrics,
    ProfileResearchOrchestrator,
    ProfileResearchResult,
    superseded_profile_ids_for,
)
from .seed import seed_from_profile, seed_from_snapshot
from .service import ResearchPass


@dataclass(frozen=True)
class R2BenchExecution:
    """The persisted run plus marginal bench telemetry."""

    run: ResearchRunRecord
    cached: bool
    cost: Money
    latency_seconds: float
    models_called: tuple[str, ...] = ()
    call_count: int = 0
    input_cost: Money = Money(0)
    output_cost: Money = Money(0)
    tool_cost: Money = Money(0)
    modeled_cost: Money = Money(0)
    #: Present only for a profiled household.  The gate-owned report projects its
    #: household metrics from these named rows; it never averages adults together.
    profile_metrics: ProfileResearchMetrics | None = None
    profile_runs: tuple[ResearchRunRecord, ...] = ()


def run_r2_case(
    *,
    household_id: str,
    config: AppConfig,
    store: Any,
    llm: Any,
    gates: Any,
    ttl_window: str,
    wrong_person_checker: Callable[[PersonProfile, ResearchRunRecord], bool | None] | None = None,
) -> R2BenchExecution:
    """Run one household through the complete production R2 path."""
    household = HouseholdId(household_id)
    snapshot = store.snapshot(household)
    # Issue #295 slice 5: a repair retires a profile without deleting it, so the household's
    # rows alone would give the bench two rows for one member — one live, one belonging to a
    # tombstoned person — and would buy the retired one a ladder. A lineage chain is one
    # person, measured once, at the profile that still holds the clock.
    superseded = superseded_profile_ids_for(store, household)
    profiles = tuple(
        profile
        for profile in store.profiles_for_household(household)
        if profile.profile_id not in superseded
    )
    pass_ = ResearchPass(
        household=household,
        store=store,
        llm=llm,
        gates=gates,
        config=config,
        call_site=CallSite.R2,
    )
    before_calls = len(llm.cost_report().calls)
    started = monotonic()
    profile_metrics: ProfileResearchMetrics | None = None
    profile_runs: tuple[ResearchRunRecord, ...] = ()
    if profiles:
        policy = ProfileResearchBudget(per_profile_ceiling=config.budgets.profile_research_ceiling)
        coordinator = ProfileResearchOrchestrator(
            store=store,
            make_pass=lambda profile: ResearchPass(
                household=household,
                store=store,
                llm=llm,
                gates=gates,
                config=config,
                call_site=CallSite.R2,
                profile=profile,
                # A migrated singleton has attribution but retains its old cache/prompt
                # bytes; a real co-primary bench uses the explicit profile surface.
                legacy_profile_compatibility=len(profiles) == 1,
            ),
            seed_for_profile=lambda profile: seed_from_profile(snapshot, profile),
            budget=ProfileBudgetLedger(
                policy,
                profile_ids=frozenset(profile.profile_id for profile in profiles),
            ),
            ladder_estimate=policy.per_profile_ceiling,
            refresh_days=config.research.refresh_days,
        )
        profile_results: tuple[ProfileResearchResult, ...] = coordinator.run_profiles(
            profiles,
            ttl_window=ttl_window,
        )
        profile_metrics = coordinator.metrics(
            profile_results,
            wrong_person_checker=wrong_person_checker,
        )
        profile_runs = tuple(result.r2 for result in profile_results)
        # Retain the historical single-run field for gate compatibility; profiled rows
        # below are the authoritative per-person surface and are all checked by the bench.
        run = profile_runs[0]
        cached = all(result.r1_cached and result.r2_cached for result in profile_results)
    else:
        run = pass_.research(seed_from_snapshot(snapshot), CallSite.R2, ttl_window)
        cached = pass_.last_cache_hit
    elapsed = max(monotonic() - started, 0.0)
    calls = llm.cost_report().calls[before_calls:]
    actual_cost = Money(sum((Decimal(call.cost) for call in calls), Decimal(0)))
    return R2BenchExecution(
        run=run,
        cached=cached,
        cost=Money(0) if cached else actual_cost,
        latency_seconds=elapsed,
        models_called=tuple(str(call.model) for call in calls),
        call_count=len(calls),
        input_cost=Money(
            sum((Decimal(call.provider_input_cost or 0) for call in calls), Decimal(0))
        ),
        output_cost=Money(
            sum((Decimal(call.provider_output_cost or 0) for call in calls), Decimal(0))
        ),
        tool_cost=Money(sum((Decimal(call.provider_tool_cost or 0) for call in calls), Decimal(0))),
        modeled_cost=Money(sum((Decimal(call.modeled_cost) for call in calls), Decimal(0))),
        profile_metrics=profile_metrics,
        profile_runs=profile_runs,
    )


__all__ = ["R2BenchExecution", "run_r2_case"]
