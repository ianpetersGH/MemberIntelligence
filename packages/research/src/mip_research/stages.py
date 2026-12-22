"""Registered stage functions (Architecture C.3, config ``MVP_LADDER``).

``mip_research.stages:research_deep`` is the entry point the MVP ladder names and
``mip_research.stages:research_r1`` is Stage 1.5's (Phase 2 step 2.8), which is what makes
the ladder configuration rather than code: inserting the triage rung is a config edit and
touches nothing here. The two differ in exactly the ways the spec says they should — R1
reserves cents rather than dollars, and it never returns anything but ``advanced``.

A ``StageFn`` receives only a :class:`StageContext`; its collaborators are carried by the
stage's ``StageConfig.settings``. The composition root supplies protocol-shaped store,
LLM, gate and config objects per runtime (Architecture E.1), so concurrent ladders never
share process-global wiring.

Failure is a *status*, not an exception: an unconfigured or refused stage returns
``StageStatus.error`` with an audit payload the runner logs verbatim.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from mip_contracts.config import AppConfig
from mip_contracts.domain import ScoreRow
from mip_contracts.enums import CallSite, Disambiguator, StageStatus
from mip_contracts.errors import BudgetExhausted, NotInMVP
from mip_contracts.ids import HouseholdId, Money
from mip_contracts.person_profile import PersonProfile
from mip_contracts.research import ResearchSeed, standing_refresh_window
from mip_contracts.research_anchor import anchor_digest, effective_anchors
from mip_contracts.stages import BudgetLease, StageContext, StageResult
from mip_contracts.store import Store

from .note_context import (
    NoteContextSelectionReceipt,
    effective_context_for_household,
    effective_contexts_for_profile,
    project_note_context,
)
from .panel import run_panel
from .profile_orchestration import (
    ProfileBudgetLedger,
    ProfileResearchBudget,
    ProfileResearchMetrics,
    ProfileResearchOrchestrator,
    ProfileResearchResult,
    profiles_due_for_refresh,
    superseded_profile_ids_for,
)
from .seed import seed_from_profile, seed_from_snapshot
from .service import ResearchPass


@dataclass
class ResearchDependencies:
    """What a research stage needs that a ``StageContext`` does not carry."""

    store: Store
    llm: Any
    gates: Any
    config: AppConfig


SETTING_STORE = "store"
SETTING_CONFIG = "app_config"
SETTING_LLM = "llm"
SETTING_GATES = "gates"


class ProfileRefreshBudgetBook(Protocol):
    """The narrow budget-book seam used by the automatic profile refresh cadence."""

    def budget_for(self, record: HouseholdId) -> BudgetLease: ...

    def check_profile_ladder_stage(
        self,
        stage: str,
        *,
        profile_count: int,
        per_profile_ceiling: Money,
    ) -> None: ...

    def record_spend_for(self, record: HouseholdId, stage: str, amount: Money) -> None: ...


@dataclass(frozen=True)
class ProfileRefreshAttempt:
    """One cadence-owned, due-profile attempt; no operator event is involved."""

    household_id: HouseholdId
    profile_ids: tuple[str, ...]
    results: tuple[ProfileResearchResult, ...] = ()
    metrics: ProfileResearchMetrics | None = None
    held_budget: bool = False
    note_context_receipts: tuple[NoteContextSelectionReceipt, ...] = ()

    @property
    def marginal_spend(self) -> Money:
        return sum((result.marginal_spend for result in self.results), Money(0))


@dataclass(frozen=True)
class _ResearchInput:
    seed: ResearchSeed
    receipts: tuple[NoteContextSelectionReceipt, ...] = ()


def _receipt_payloads(
    receipts: tuple[NoteContextSelectionReceipt, ...],
) -> list[dict[str, Any]]:
    return [row.model_dump(mode="json") for row in receipts]


def _attach_effective_notes(
    seed: ResearchSeed,
    *,
    store: Store,
    household_id: HouseholdId,
    as_of: datetime,
    profile: PersonProfile | None,
) -> _ResearchInput:
    """Attach current rows and retain explicit receipts for every omitted history row."""

    contexts = [effective_context_for_household(store, household_id, as_of=as_of)]
    current_person_subject = None
    if profile is not None:
        person_contexts = effective_contexts_for_profile(store, profile, as_of=as_of)
        contexts.extend(person_contexts)
        current_person_subject = person_contexts[-1].subject
    projected = seed
    receipts: list[NoteContextSelectionReceipt] = []
    for context in contexts:
        expected = (
            current_person_subject if context.subject.person_id is not None else context.subject
        )
        projection = project_note_context(projected, context, expected_subject=expected)
        projected = projection.seed
        receipts.append(projection.receipt)
    return _ResearchInput(seed=projected, receipts=tuple(receipts))


@dataclass(frozen=True)
class ProfileRefreshReport:
    """The concrete automatic-refresh report consumed by nightly cadence."""

    attempts: tuple[ProfileRefreshAttempt, ...] = ()

    @property
    def profile_count(self) -> int:
        return sum(len(attempt.profile_ids) for attempt in self.attempts)

    @property
    def household_count(self) -> int:
        return len(self.attempts)

    @property
    def held_count(self) -> int:
        return sum(attempt.held_budget for attempt in self.attempts)


def _resolve_dependencies(ctx: StageContext) -> ResearchDependencies | None:
    settings = ctx.config.settings
    store = settings.get(SETTING_STORE)
    llm = settings.get(SETTING_LLM)
    gates = settings.get(SETTING_GATES)
    config = settings.get(SETTING_CONFIG)
    if store is None or llm is None or gates is None or not isinstance(config, AppConfig):
        return None
    return ResearchDependencies(store=store, llm=llm, gates=gates, config=config)


def _ttl_window(ctx: StageContext, config: AppConfig) -> str:
    """The research cache window for a standing stage run (ADR-0017).

    An explicit window from the composition root — an evaluation replicate generation, a
    bench fixture — still wins. What changed in Phase 8.7 is the default: the bare literal
    ``"current"`` named no cadence and never expired, so the standing sweep silently
    became "never re-research". The default is now the configured refresh window, which
    both rides in the cache key and is what the freshness check measures against.
    """
    configured = ctx.config.settings.get("ttl_window")
    if configured:
        return str(configured)
    return standing_refresh_window(config.research.refresh_days)


def _live_research_profiles(store: Store, household: HouseholdId) -> tuple[PersonProfile, ...]:
    """The household's profiles that are still research subjects (issue #295 slice 5).

    ``person_profile`` is append-only, so a repair cannot remove the profile it retires:
    ``profiles_for_household`` keeps returning a merge's superseded row forever, belonging to
    a person who has been tombstoned into someone else.  Counting it here would buy that
    profile a full R1+R2 ladder whose mapper writes the baseline's freeze trigger then refuses,
    and would size the N-profile budget for an adult who is not there.

    Both readers below derive from this one set on purpose.  ``_singleton_profile`` returning
    ``None`` because a *retired* second row exists would silently drop profile attribution off
    every run for that household, which is the opposite failure to the ladder's and would be
    much harder to see.
    """

    superseded = superseded_profile_ids_for(store, household)
    return tuple(
        profile
        for profile in store.profiles_for_household(household)
        if profile.profile_id not in superseded
    )


def _co_primary_profiles(store: Store, household: HouseholdId) -> tuple[PersonProfile, ...]:
    """Return a real multi-profile surface, or the legacy empty/singleton shape.

    A one-profile household deliberately continues through the historic stage path so its
    cache keys, score, and render inputs stay byte-compatible.  The co-primary path is
    entered only when two independently instantiated *live* adult profiles exist.
    """

    profiles = _live_research_profiles(store, household)
    return profiles if len(profiles) > 1 else ()


def _singleton_profile(store: Store, household: HouseholdId) -> PersonProfile | None:
    """Return the sole durable profile without entering the co-primary surface.

    A migrated household now has an origin profile even when it still has one adult.  R1
    and R2 must stamp that profile/person on new run rows, while every legacy cache key,
    seed, mapper, score and render surface remains exactly the one-profile path.
    """

    profiles = _live_research_profiles(store, household)
    return profiles[0] if len(profiles) == 1 else None


def _profile_ladder_admission(
    budget: object | None,
    *,
    profile_count: int,
    per_profile_ceiling: Money,
    outer_reservation: Money | None = None,
) -> AbstractContextManager[None]:
    """Open the optional runner-owned N-profile admission window.

    The stage contract intentionally exposes only ``reserve``.  Production's
    ``RecordBudget`` additionally provides this narrow context manager; fakes and other
    budget implementations retain their ordinary reserve-only behaviour.
    """

    admit = getattr(budget, "profile_ladder_admission", None)
    if callable(admit):
        if outer_reservation:
            return admit(
                profile_count,
                per_profile_ceiling,
                outer_reservation=outer_reservation,
            )
        return admit(profile_count, per_profile_ceiling)
    return nullcontext()


def profile_ladder_reservation_admission(ctx: StageContext) -> AbstractContextManager[None]:
    """Open the N-profile window before Runner reserves its temporary outer lease.

    This is registered into the generic stage-settings hook by the composition root.  It
    intentionally recognizes only this research component's multi-profile R2 path: legacy
    one-profile research and every other stage retain the normal fixed per-record rail.
    ``research_deep`` still opens the same context around direct invocation, so its pure
    stage contract remains usable outside Runner.
    """

    deps = _resolve_dependencies(ctx)
    if deps is None or ctx.budget is None:
        return nullcontext()
    profiles = _co_primary_profiles(deps.store, ctx.record.household_id)
    if not profiles:
        return nullcontext()
    return _profile_ladder_admission(
        ctx.budget,
        profile_count=len(profiles),
        per_profile_ceiling=deps.config.budgets.profile_research_ceiling,
        # Runner opens this context *before* reserving its config estimate.  Include it
        # explicitly so high prior spend cannot make that temporary compatibility lease
        # preempt the policy's literal full ladder.
        outer_reservation=ctx.config.budget or Money(0),
    )


def _check_profile_ladder_monthly(
    ctx: StageContext,
    *,
    profile_count: int,
    per_profile_ceiling: Money,
) -> None:
    """Keep the normal stage-monthly rail honest for an explicit N-profile ladder.

    The runner can only reserve its generic one-profile stage estimate before it knows
    which profiles a research stage will admit.  Once the stage has that exact set, the
    composition-injected BudgetBook checks N full profile caps before call one.  Fakes
    without the production book deliberately retain their existing behaviour.
    """

    book = ctx.config.settings.get("budget_book")
    check = getattr(book, "check_profile_ladder_stage", None)
    if callable(check):
        check(
            ctx.stage,
            profile_count=profile_count,
            per_profile_ceiling=per_profile_ceiling,
        )


def _run_co_primary_ladder(
    ctx: StageContext,
    deps: ResearchDependencies,
    profiles: tuple[Any, ...],
) -> StageResult:
    """Run R1 and R2 atomically under one full ladder per profiled adult.

    The runner's outer stage lease remains the durable household admission reservation.
    Within it, every profile gets its own durable sub-lease, settled to that profile's
    measured R1+R2 spend.  The profile ledger is the narrower pre-call rail: each adult
    can consume only their own ceiling and the household can consume exactly N named
    ceilings for N profiles.  The outer lease is released by the runner once these
    attributed sub-leases have settled, so the dollars are committed once rather than
    twice.
    """

    budget = ProfileResearchBudget(per_profile_ceiling=deps.config.budgets.profile_research_ceiling)
    note_receipts: dict[str, tuple[NoteContextSelectionReceipt, ...]] = {}

    def _profile_seed(profile: PersonProfile) -> ResearchSeed:
        base = seed_from_profile(
            ctx.record,
            profile,
            disambiguators=_disambiguators(ctx),
        )
        selected = _attach_effective_notes(
            base,
            store=deps.store,
            household_id=profile.household_id,
            as_of=ctx.record.as_of,
            profile=profile,
        )
        note_receipts[str(profile.profile_id)] = selected.receipts
        return selected.seed

    coordinator = ProfileResearchOrchestrator(
        store=deps.store,
        make_pass=lambda profile: ResearchPass(
            household=profile.household_id,
            store=deps.store,
            llm=deps.llm,
            gates=deps.gates,
            config=deps.config,
            call_site=CallSite.R2,
            evaluation_run_id=(ctx.evaluation.run_id if ctx.evaluation is not None else None),
            profile=profile,
        ),
        seed_for_profile=_profile_seed,
        budget=ProfileBudgetLedger(
            budget,
            profile_ids=frozenset(profile.profile_id for profile in profiles),
        ),
        ladder_estimate=budget.per_profile_ceiling,
        durable_budget=ctx.budget,
        refresh_days=deps.config.research.refresh_days,
    )
    try:
        _check_profile_ladder_monthly(
            ctx,
            profile_count=len(profiles),
            per_profile_ceiling=budget.per_profile_ceiling,
        )
        with _profile_ladder_admission(
            ctx.budget,
            profile_count=len(profiles),
            per_profile_ceiling=budget.per_profile_ceiling,
        ):
            results = coordinator.run_profiles(profiles, ttl_window=_ttl_window(ctx, deps.config))
    except BudgetExhausted as exhausted:
        return StageResult(
            status=StageStatus.held_budget,
            detail={"reason": "budget_exhausted", "note": str(exhausted)},
        )
    metrics = coordinator.metrics(results)
    cost = sum((result.marginal_spend for result in results), Money(0))
    cached = all(result.r1_cached and result.r2_cached for result in results)
    cached_cost = (
        sum((Money(result.r1.cost) + Money(result.r2.cost) for result in results), Money(0))
        if cached
        else None
    )
    return StageResult(
        status=StageStatus.advanced,
        cost=cost,
        cached=cached,
        cached_cost=cached_cost,
        self_metered=ctx.budget is not None,
        detail={
            "profile_ladder": [
                {
                    "profile_id": result.profile.profile_id,
                    "person_id": result.profile.person_id,
                    "r1_run_id": result.r1.run_id,
                    "r2_run_id": result.r2.run_id,
                    "posture": result.resulting_posture.value,
                    "next_refresh_due_at": result.next_refresh_due_at,
                    "marginal_spend": result.marginal_spend,
                }
                for result in results
            ],
            "profile_metrics": metrics.model_dump(mode="json"),
            "note_context_receipts": {
                profile_id: _receipt_payloads(receipts)
                for profile_id, receipts in note_receipts.items()
            },
            "cache_hit": cached,
        },
    )


def run_due_profile_refreshes(
    *,
    store: Store,
    config: AppConfig,
    llm: object,
    gates: object,
    budgets: ProfileRefreshBudgetBook,
    now: datetime,
) -> ProfileRefreshReport:
    """Execute the real ADR-0017 profile scheduler for profiles due *now*.

    This is intentionally a cadence seam rather than a synthetic queue event: the
    scheduling surface is ``PersonProfile.next_refresh_due_at``, and a due quiet adult
    must receive R1+R2 without an operator trigger or a household-wide rerun.  Results
    atomically advance each attempted profile's cadence through
    ``record_profile_research_posture``; a repeat nightly invocation therefore sees no
    longer-due profile and is idempotent in the ordinary/retry case.  A held budget leaves
    the due timestamp untouched, so the next cadence can retry honestly.
    """

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("profile refresh cadence requires an aware timestamp")
    policy = ProfileResearchBudget(per_profile_ceiling=config.budgets.profile_research_ceiling)
    attempts: list[ProfileRefreshAttempt] = []
    for household in sorted(store.list_households(), key=str):
        profiles = store.profiles_for_household(household)
        # ADR-0024 §2 / issue #295 slice 5: a retired profile keeps the very refresh date its
        # successor inherited, so the household's profile rows alone would select the merged
        # person twice — once live, once tombstoned.
        due = profiles_due_for_refresh(
            profiles,
            now=now,
            superseded_profile_ids=superseded_profile_ids_for(store, household),
        )
        if not due:
            continue

        record_budget = budgets.budget_for(household)
        snapshot = store.snapshot(household)
        legacy_profile_compatibility = len(profiles) == 1
        anchors_by_profile = {
            profile.profile_id: effective_anchors(
                store.research_anchors_for_profile(profile.profile_id)
            )
            for profile in due
        }
        note_receipts: dict[str, tuple[NoteContextSelectionReceipt, ...]] = {}

        def _make_pass(
            profile: PersonProfile,
            legacy_profile_compatibility: bool = legacy_profile_compatibility,
            anchors_by_profile: Any = anchors_by_profile,
        ) -> ResearchPass:
            anchors = anchors_by_profile[profile.profile_id]
            digest = anchor_digest(anchors)
            latest_r1 = store.latest_profile_run(profile.profile_id, CallSite.R1)
            latest_r2 = store.latest_profile_run(profile.profile_id, CallSite.R2)
            return ResearchPass(
                household=profile.household_id,
                store=store,
                llm=llm,
                gates=gates,
                config=config,
                call_site=CallSite.R2,
                # ``now`` is authoritative for the scheduler: the run's ``completed_at``
                # becomes ``attempted_at`` and seeds ``next_refresh_due_at``.
                clock=lambda: now,
                profile=profile,
                # A one-profile household remains on its historical prompt/cache shape
                # until a lawful hint requires a fresh profile-scoped cache key.
                legacy_profile_compatibility=(legacy_profile_compatibility and digest is None),
                anchor_digest=digest,
                parent_r1_run_id=latest_r1.run_id if latest_r1 is not None else None,
                parent_r2_run_id=latest_r2.run_id if latest_r2 is not None else None,
            )

        def _seed_for_profile(
            profile: PersonProfile,
            snapshot: Any = snapshot,
            anchors_by_profile: Any = anchors_by_profile,
            note_receipts: dict[str, tuple[NoteContextSelectionReceipt, ...]] = note_receipts,
        ) -> Any:
            anchors = anchors_by_profile[profile.profile_id]
            base = seed_from_profile(
                snapshot,
                profile,
                anchors=anchors,
            )
            selected = _attach_effective_notes(
                base,
                store=store,
                household_id=profile.household_id,
                as_of=snapshot.as_of,
                profile=profile,
            )
            note_receipts[str(profile.profile_id)] = selected.receipts
            return selected.seed

        coordinator = ProfileResearchOrchestrator(
            store=store,
            make_pass=_make_pass,
            seed_for_profile=_seed_for_profile,
            budget=ProfileBudgetLedger(
                policy,
                profile_ids=frozenset(profile.profile_id for profile in due),
            ),
            ladder_estimate=policy.per_profile_ceiling,
            durable_budget=record_budget,
            refresh_days=config.research.refresh_days,
            clock=lambda: now,
        )
        try:
            check_monthly = getattr(budgets, "check_profile_ladder_stage", None)
            if callable(check_monthly):
                check_monthly(
                    "research_deep",
                    profile_count=len(due),
                    per_profile_ceiling=policy.per_profile_ceiling,
                )
            with _profile_ladder_admission(
                record_budget,
                profile_count=len(due),
                per_profile_ceiling=policy.per_profile_ceiling,
            ):
                results = coordinator.run_profiles(
                    due,
                    ttl_window=standing_refresh_window(config.research.refresh_days),
                )
        except BudgetExhausted:
            attempts.append(
                ProfileRefreshAttempt(
                    household_id=household,
                    profile_ids=tuple(str(profile.profile_id) for profile in due),
                    held_budget=True,
                    note_context_receipts=tuple(
                        receipt for receipts in note_receipts.values() for receipt in receipts
                    ),
                )
            )
            continue
        metrics = coordinator.metrics(results)
        cost = sum((result.marginal_spend for result in results), Money(0))
        budgets.record_spend_for(household, "research_deep", cost)
        attempts.append(
            ProfileRefreshAttempt(
                household_id=household,
                profile_ids=tuple(str(profile.profile_id) for profile in due),
                results=results,
                metrics=metrics,
                note_context_receipts=tuple(
                    receipt for receipts in note_receipts.values() for receipt in receipts
                ),
            )
        )
    return ProfileRefreshReport(attempts=tuple(attempts))


def research_deep(ctx: StageContext) -> StageResult:
    """Stage ``research_deep`` — the R2 call site over one household.

    Budget: reserve the configured estimate, reconcile to the run's measured cost
    (Tech tenet 7). A research run charges after the fact, so reserve-then-commit is the
    only honest shape.
    """
    deps = _resolve_dependencies(ctx)
    if deps is None:
        return StageResult(
            status=StageStatus.error,
            detail={
                "reason": "research_not_configured",
                "note": "stage settings must provide store, llm, gates, and app_config",
            },
        )
    profiles = _co_primary_profiles(deps.store, ctx.record.household_id)
    if profiles:
        return _run_co_primary_ladder(ctx, deps, profiles)
    singleton = _singleton_profile(deps.store, ctx.record.household_id)
    pass_ = ResearchPass(
        household=ctx.record.household_id,
        store=deps.store,
        llm=deps.llm,
        gates=deps.gates,
        config=deps.config,
        call_site=CallSite.R2,
        evaluation_run_id=(ctx.evaluation.run_id if ctx.evaluation is not None else None),
        profile=singleton,
        legacy_profile_compatibility=singleton is not None,
    )
    research_input = _research_input(ctx, store=deps.store, profile=singleton)
    seed = research_input.seed
    ttl_window = _ttl_window(ctx, deps.config)

    lease = None
    if ctx.budget is not None:
        try:
            lease = ctx.budget.reserve(deps.config.budgets.research_run_estimate)
        except BudgetExhausted as exhausted:
            # On breach the queue holds, ranked. Never overspend, never force-enrich (F3.3).
            return StageResult(
                status=StageStatus.held_budget,
                detail={"reason": "budget_exhausted", "note": str(exhausted)},
            )

    try:
        run = pass_.research(seed, CallSite.R2, ttl_window)
    except NotInMVP as unwired:
        if lease is not None:
            lease.release()
        return StageResult(
            status=StageStatus.error,
            self_metered=lease is not None,
            detail={"reason": "not_in_mvp", "note": str(unwired)},
        )

    cached = bool(pass_.last_cache_hit)
    # A cache hit made no model call, so this run's marginal spend is zero. Committing the
    # cached run's original price would charge the record twice for one answer and would
    # print a dollar figure the operator never spent (Tech tenet 7: reconcile to the
    # *measured actual*). The original price stays visible on the result.
    spent = Money(0) if cached else Money(run.cost)
    if lease is not None:
        lease.commit(spent)

    decision = pass_.last_decision
    report = pass_.last_report
    return StageResult(
        # Stage 3's research is a *route*, never a cut: a household with no findable
        # footprint is not thereby a worse candidate (FR8, Functional §3).
        status=StageStatus.deferred if decision and decision.parked else StageStatus.advanced,
        cost=spent,
        cached=cached,
        cached_cost=Money(run.cost) if cached else None,
        self_metered=lease is not None,
        detail={
            "run_id": run.run_id,
            "cache_hit": cached,
            "identity_status": run.identity_status.value if run.identity_status else None,
            "outcome": run.outcome.value,
            "review_state": run.review_state.value,
            "model": str(run.model) if run.model else None,
            "cache_key": run.cache_key,
            "claims_returned": run.claims_returned,
            "claims_mapped": report.claims_mapped if report else 0,
            "slots_resolved": list(report.slots_resolved) if report else [],
            "quarantined": [list(entry) for entry in report.quarantined] if report else [],
            "note_context_receipts": _receipt_payloads(research_input.receipts),
            "reason_code": decision.reason_code if decision else None,
            "note": decision.note if decision else "",
        },
    )


def research_panel(ctx: StageContext) -> StageResult:
    """Run Phase 4.4's bounded completeness panel after R2 and deterministic scoring."""
    deps = _resolve_dependencies(ctx)
    if deps is None:
        return StageResult(
            status=StageStatus.error,
            detail={"reason": "research_not_configured"},
        )
    parent = deps.store.latest_run(ctx.record.household_id, CallSite.R2)
    if parent is None:
        return StageResult(
            status=StageStatus.advanced,
            detail={"fired": False, "reason": "no parent R2 run"},
        )
    if ctx.budget is None:
        return StageResult(
            status=StageStatus.error,
            detail={"fired": False, "reason": "panel requires a budget lease"},
        )

    research_input = _research_input(
        ctx,
        store=deps.store,
        profile=_singleton_profile(deps.store, ctx.record.household_id),
    )
    seed = research_input.seed
    try:
        result = run_panel(
            seed,
            ctx.record.household_id,
            parent_run=parent,
            score=_latest_score(deps.store, ctx.record.household_id),
            store=deps.store,
            llm=deps.llm,
            gates=deps.gates,
            config=deps.config,
            budget=ctx.budget,
            ttl_window=_ttl_window(ctx, deps.config),
            evaluation_run_id=(ctx.evaluation.run_id if ctx.evaluation is not None else None),
        )
    except BudgetExhausted as exhausted:
        return StageResult(
            status=StageStatus.held_budget,
            detail={"fired": False, "reason": "budget_exhausted", "note": str(exhausted)},
        )

    return StageResult(
        status=StageStatus.advanced,
        cost=result.cost,
        cached=result.cached,
        self_metered=result.self_metered,
        detail={
            "fired": result.fired,
            "reason": result.reason,
            "member_run_ids": [run.run_id for run in result.member_runs],
            "synthesis_run_id": (
                result.synthesis_run.run_id if result.synthesis_run is not None else None
            ),
            "note_context_receipts": _receipt_payloads(research_input.receipts),
        },
    )


def _latest_score(store: Any, household: Any) -> ScoreRow | None:
    rows = list(store.scores_for(household))
    return rows[-1] if rows else None


def research_r1(ctx: StageContext) -> StageResult:
    """Stage ``research_r1`` — the R1 footprint triage over one household (F3.9).

    **Routes, never cuts.** Every outcome returns ``advanced``: a household whose footprint
    could not be found is not thereby a worse candidate (FR2, FR8, Functional §3 "Stage 1.5
    is not a cut"). What the verdict changes is where the *next* stage's dollars go, and it
    changes that as data — the planner reads ``research_run.footprint_verdict`` from the
    store rather than calling back into this component (Architecture B.7).

    An AMBIGUOUS triage is the one case worth naming: it still advances, because parking a
    household is the deep pass's decision to make on its own evidence (F3.12). The verdict
    is on the record either way.
    """
    deps = _resolve_dependencies(ctx)
    if deps is None:
        return StageResult(
            status=StageStatus.error,
            detail={
                "reason": "research_not_configured",
                "note": "stage settings must provide store, llm, gates, and app_config",
            },
        )
    if _co_primary_profiles(deps.store, ctx.record.household_id):
        # The multi-profile deep rung owns the complete R1+R2 operation so the profile
        # ledger can reserve the exact household ceiling before either call. Running a
        # standalone R1 here would both duplicate the provider call and split that
        # pre-call reservation across two stages.
        return StageResult(
            status=StageStatus.advanced,
            detail={
                "profile_ladder_owned_by": "research_deep",
                "note": "co-primary R1 and R2 execute together under the profile budget",
            },
        )
    singleton = _singleton_profile(deps.store, ctx.record.household_id)
    pass_ = ResearchPass(
        household=ctx.record.household_id,
        store=deps.store,
        llm=deps.llm,
        gates=deps.gates,
        config=deps.config,
        call_site=CallSite.R1,
        evaluation_run_id=(ctx.evaluation.run_id if ctx.evaluation is not None else None),
        profile=singleton,
        legacy_profile_compatibility=singleton is not None,
    )
    research_input = _research_input(ctx, store=deps.store, profile=singleton)
    seed = research_input.seed
    ttl_window = _ttl_window(ctx, deps.config)

    lease = None
    if ctx.budget is not None:
        try:
            lease = ctx.budget.reserve(deps.config.budgets.research_r1_estimate)
        except BudgetExhausted as exhausted:
            return StageResult(
                status=StageStatus.held_budget,
                detail={"reason": "budget_exhausted", "note": str(exhausted)},
            )

    try:
        run = pass_.research(seed, CallSite.R1, ttl_window)
    except NotInMVP as unwired:  # pragma: no cover - R1 is wired; kept for symmetry
        if lease is not None:
            lease.release()
        return StageResult(
            status=StageStatus.error,
            self_metered=lease is not None,
            detail={"reason": "not_in_mvp", "note": str(unwired)},
        )

    cached = bool(pass_.last_cache_hit)
    spent = Money(0) if cached else Money(run.cost)
    if lease is not None:
        lease.commit(spent)

    return StageResult(
        # Always advanced. The verdict routes the spend; it never eliminates the record.
        status=StageStatus.advanced,
        cost=spent,
        cached=cached,
        cached_cost=Money(run.cost) if cached else None,
        self_metered=lease is not None,
        detail={
            "run_id": run.run_id,
            "cache_hit": cached,
            "footprint_verdict": run.footprint_verdict.value if run.footprint_verdict else None,
            "source_leads": [lead.url for lead in run.source_leads],
            "identity_status": run.identity_status.value if run.identity_status else None,
            "outcome": run.outcome.value,
            "review_state": run.review_state.value,
            "model": str(run.model) if run.model else None,
            "cache_key": run.cache_key,
            "searches_used": run.searches_used,
            "slots_resolved": [],
            "note_context_receipts": _receipt_payloads(research_input.receipts),
            "note": (
                "R1 routes Stage-2/3 spend and writes nothing to the household; "
                "'none_found' is a completeness statement, never a negative signal (FR2)."
            ),
        },
    )


def _disambiguators(ctx: StageContext) -> tuple[Disambiguator, ...]:
    """Closed enum in, closed enum out. An unrecognised hint is dropped, not passed
    through as free text (F9.10)."""
    raw = ctx.config.settings.get("disambiguators") or []
    out: list[Disambiguator] = []
    for value in raw:
        try:
            out.append(Disambiguator(value))
        except ValueError:
            continue
    return tuple(out)


def _research_input(
    ctx: StageContext,
    *,
    store: Store | None = None,
    profile: PersonProfile | None = None,
) -> _ResearchInput:
    """Evaluation execution consumes the immutable revision seed byte-for-byte."""
    if ctx.evaluation is not None and ctx.evaluation.research_seed is not None:
        return _ResearchInput(seed=ctx.evaluation.research_seed)
    seed = seed_from_snapshot(
        ctx.record,
        disambiguators=_disambiguators(ctx),
    )
    if store is None:
        return _ResearchInput(seed=seed)
    return _attach_effective_notes(
        seed,
        store=store,
        household_id=ctx.record.household_id,
        as_of=ctx.record.as_of,
        profile=profile,
    )


def _research_seed(
    ctx: StageContext,
    *,
    store: Store | None = None,
    profile: PersonProfile | None = None,
) -> ResearchSeed:
    """Compatibility helper for callers that need only the provider seed."""

    return _research_input(ctx, store=store, profile=profile).seed


__all__ = [
    "ProfileRefreshAttempt",
    "ProfileRefreshBudgetBook",
    "ProfileRefreshReport",
    "ResearchDependencies",
    "SETTING_CONFIG",
    "SETTING_GATES",
    "SETTING_LLM",
    "SETTING_STORE",
    "research_deep",
    "research_panel",
    "research_r1",
    "run_due_profile_refreshes",
]
