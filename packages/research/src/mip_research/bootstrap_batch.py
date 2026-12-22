"""One attended bootstrap profile through the ordinary, profile-scoped R1/R2 ladder.

The batch ledger lives in orchestrator/store.  This component owns only the paid unit of
work, keeping the pilot on the exact same cache, identity, gate, mapper, provenance, posture,
and budget path as standing profile research.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from mip_contracts.enums import CallSite
from mip_contracts.person_profile import PersonProfile
from mip_contracts.research import standing_refresh_window
from mip_contracts.research_anchor import anchor_digest, effective_anchors

from .profile_orchestration import (
    ProfileBudgetLedger,
    ProfileResearchBudget,
    ProfileResearchOrchestrator,
    ProfileResearchResult,
    superseded_profile_ids_for,
)
from .seed import seed_from_profile
from .service import ResearchPass


def run_bootstrap_profile(
    *,
    store: Any,
    config: Any,
    llm: Any,
    gates: Any,
    budgets: Any,
    profile: PersonProfile,
    now: datetime | None = None,
    expected_anchor_digest: str | None = None,
) -> ProfileResearchResult:
    """Run exactly one reviewed live profile, or raise before its first provider call."""

    clock = now or datetime.now(tz=UTC)
    if clock.tzinfo is None or clock.utcoffset() is None:
        raise ValueError("bootstrap profile research requires an aware timestamp")
    current = store.profile_for_person(profile.household_id, profile.person_id)
    if current is None or current.profile_id != profile.profile_id:
        raise ValueError("bootstrap research profile is no longer live on its person")
    if profile.profile_id in superseded_profile_ids_for(store, profile.household_id):
        raise ValueError("bootstrap research refuses a superseded profile")

    live_profiles = tuple(
        row
        for row in store.profiles_for_household(profile.household_id)
        if row.profile_id not in superseded_profile_ids_for(store, profile.household_id)
    )
    anchor_rows = store.research_anchors_for_profile(profile.profile_id)
    anchors = effective_anchors(anchor_rows)
    digest = anchor_digest(anchors)
    if expected_anchor_digest is not None and digest != expected_anchor_digest:
        raise ValueError("bootstrap research anchor state changed after the batch was sealed")
    # A real hint must always select a fresh profile-scoped key. Keeping the legacy
    # household key here would replay the same ambiguous answer for one-person households.
    legacy_profile_compatibility = len(live_profiles) == 1 and digest is None
    policy = ProfileResearchBudget(per_profile_ceiling=config.budgets.profile_research_ceiling)
    record_budget = budgets.budget_for(profile.household_id)
    check_monthly = getattr(budgets, "check_profile_ladder_stage", None)
    if callable(check_monthly):
        check_monthly(
            "research_deep",
            profile_count=1,
            per_profile_ceiling=policy.per_profile_ceiling,
        )
    snapshot = store.snapshot(profile.household_id)
    latest_r1 = store.latest_profile_run(profile.profile_id, CallSite.R1)
    latest_r2 = store.latest_profile_run(profile.profile_id, CallSite.R2)
    coordinator = ProfileResearchOrchestrator(
        store=store,
        make_pass=lambda row: ResearchPass(
            household=row.household_id,
            store=store,
            llm=llm,
            gates=gates,
            config=config,
            call_site=CallSite.R2,
            profile=row,
            legacy_profile_compatibility=legacy_profile_compatibility,
            anchor_digest=digest,
            parent_r1_run_id=latest_r1.run_id if latest_r1 is not None else None,
            parent_r2_run_id=latest_r2.run_id if latest_r2 is not None else None,
            clock=lambda: clock,
        ),
        seed_for_profile=lambda row: seed_from_profile(snapshot, row, anchors=anchors),
        budget=ProfileBudgetLedger(policy, profile_ids=frozenset({profile.profile_id})),
        ladder_estimate=policy.per_profile_ceiling,
        durable_budget=record_budget,
        refresh_days=config.research.refresh_days,
        clock=lambda: clock,
    )
    admission = getattr(record_budget, "profile_ladder_admission", None)
    context = admission(1, policy.per_profile_ceiling) if callable(admission) else nullcontext()
    with context:
        result = coordinator.run_profiles(
            (profile,), ttl_window=standing_refresh_window(config.research.refresh_days)
        )[0]
    record_spend = getattr(budgets, "record_spend_for", None)
    if callable(record_spend):
        record_spend(profile.household_id, "research_deep", result.marginal_spend)
    return result


__all__ = ["run_bootstrap_profile"]
