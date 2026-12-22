"""The bounded multi-model R2 panel (Phase 4.4, F3.16, Tech §6).

The panel buys completeness, never identity confidence: its trigger is a thin-picture
condition, and an ambiguous household is structurally refused before budget, counter, or
model calls. Member fan-out is sequential in v1 (bounded at three); the semantics are
independent attempts, not threading.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any

from mip_contracts.call_attribution import attributed_calls
from mip_contracts.config import AppConfig
from mip_contracts.domain import ResearchFlags, ScoreRow
from mip_contracts.enums import (
    CallSite,
    DateStatus,
    FootprintVerdict,
    IdentityStatus,
    Quadrant,
    ReviewState,
    RunKind,
    RunOutcome,
    TaskKind,
)
from mip_contracts.errors import BudgetExhausted, LLMError, LLMRefused
from mip_contracts.ids import ClaimId, EvaluationRunId, HouseholdId, ModelRef, Money, RunId
from mip_contracts.llm import LLMService
from mip_contracts.research import (
    ResearchClaim,
    ResearchOutput,
    ResearchOutputClaim,
    ResearchRunRecord,
    ResearchSeed,
    ResearchTaskPayload,
)
from mip_contracts.stages import BudgetLease
from mip_contracts.store import ResearchRunStore, Store

from .connector import BROKEN_DATE_REASON
from .note_context import research_context_cache_binding
from .prompts import RenderedPrompt, render_prompt
from .routing import cache_key, chain_id
from .service import ResearchPass


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _run_id() -> RunId:
    return RunId(f"run-{uuid.uuid4().hex[:12]}")


@dataclass(frozen=True)
class PanelResult:
    fired: bool
    reason: str
    member_runs: tuple[ResearchRunRecord, ...] = ()
    synthesis_run: ResearchRunRecord | None = None
    cost: Money = Money(0)
    cached: bool = False
    self_metered: bool = False


def should_run_panel(
    *,
    score: ScoreRow | None,
    footprint_verdict: FootprintVerdict | str | None,
    identity_status: IdentityStatus,
    flags: ResearchFlags,
) -> bool:
    """F3.16's complete truth table, before any side effect."""
    if identity_status is not IdentityStatus.CONFIRMED or flags.research_blocked_ambiguous:
        return False
    thin_score = score is not None and score.quadrant is Quadrant.promising_thin
    thin_footprint = getattr(footprint_verdict, "value", footprint_verdict) in {
        "thin",
        "none_found",
    }
    return thin_score or thin_footprint


def reserve_weekly_panel_slot(store: ResearchRunStore, config: AppConfig, *, now: datetime) -> bool:
    """The process-safe weekly counter seam, deliberately owned by the store."""
    iso = now.isocalendar()
    return store.reserve_panel_slot(f"{iso.year}-W{iso.week:02d}", config.panel.max_per_week)


def run_panel(
    seed: ResearchSeed,
    household: HouseholdId,
    *,
    parent_run: ResearchRunRecord,
    score: ScoreRow | None,
    store: Store,
    llm: LLMService,
    gates: Any,
    config: AppConfig,
    budget: BudgetLease,
    ttl_window: str = "current",
    flags: ResearchFlags | None = None,
    footprint_verdict: FootprintVerdict | None = None,
    clock: Callable[[], datetime] = _now,
    run_id_factory: Callable[[], RunId] = _run_id,
    evaluation_run_id: EvaluationRunId | None = None,
) -> PanelResult:
    """Fan out, synthesise without tools, then enter the normal gate → mapper path."""
    current_flags = flags
    if current_flags is None:
        current_flags = store.snapshot(household).research
    effective_footprint = footprint_verdict or parent_run.footprint_verdict
    if effective_footprint is None:
        # ASSUMPTION(Phase 4.4): the lead R2 row is the required lineage parent but R2's
        # schema has no footprint verdict. The verdict belongs to the preceding R1 row,
        # so use the existing latest-run seam rather than copying it onto the R2 record.
        triage = store.latest_run(household, CallSite.R1)
        effective_footprint = triage.footprint_verdict if triage is not None else None
    if not should_run_panel(
        score=score,
        footprint_verdict=effective_footprint,
        identity_status=parent_run.identity_status,
        flags=current_flags,
    ):
        return PanelResult(fired=False, reason="completeness trigger not met")

    panel_chain = [*config.panel.members, config.panel.synthesis_model]
    cache_subject = str(household)
    context_binding = research_context_cache_binding(seed)
    if context_binding is not None:
        cache_subject = f"{cache_subject}|context:{context_binding}"
    synthesis_key = (
        cache_key(
            cache_subject,
            CallSite.R2,
            config.research.prompt_version,
            chain_id(panel_chain),
            ttl_window,
        )
        + "|panel_synthesis"
    )
    cached = store.lookup(synthesis_key)
    if cached is not None:
        return PanelResult(
            fired=True,
            reason="cached panel",
            synthesis_run=cached,
            cost=Money(0),
            cached=True,
        )

    lease = budget.reserve(config.panel.ceiling_usd_per_panel)
    if not reserve_weekly_panel_slot(store, config, now=clock()):
        lease.release()
        return PanelResult(
            fired=False,
            reason="weekly panel ceiling reached",
            self_metered=True,
        )

    panel = _PanelExecution(
        seed=seed,
        household=household,
        parent_run=parent_run,
        store=store,
        llm=llm,
        gates=gates,
        config=config,
        synthesis_key=synthesis_key,
        clock=clock,
        run_id_factory=run_id_factory,
        evaluation_run_id=evaluation_run_id,
    )
    try:
        result = panel.execute()
    except Exception:
        lease.commit(panel.actual_cost)
        raise
    lease.commit(result.cost)
    if result.cost > config.panel.ceiling_usd_per_panel:
        raise BudgetExhausted(
            f"panel cost {result.cost} exceeded its configured ceiling "
            f"{config.panel.ceiling_usd_per_panel}"
        )
    return replace(result, self_metered=True)


class _PanelExecution:
    def __init__(
        self,
        *,
        seed: ResearchSeed,
        household: HouseholdId,
        parent_run: ResearchRunRecord,
        store: Store,
        llm: LLMService,
        gates: Any,
        config: AppConfig,
        synthesis_key: str,
        clock: Callable[[], datetime],
        run_id_factory: Callable[[], RunId],
        evaluation_run_id: EvaluationRunId | None,
    ) -> None:
        self.seed = seed
        self.household = household
        self.parent_run = parent_run
        self.store = store
        self.llm = llm
        self.gates = gates
        self.config = config
        self.synthesis_key = synthesis_key
        self.clock = clock
        self.run_id_factory = run_id_factory
        self.actual_cost = Money(0)
        self.evaluation_run_id = evaluation_run_id

    def execute(self) -> PanelResult:
        member_runs: list[ResearchRunRecord] = []
        member_outputs: list[tuple[ModelRef, ResearchOutput]] = []
        for member in self.config.panel.members:
            run, output, marginal = self._member(member)
            member_runs.append(run)
            self.actual_cost = Money(self.actual_cost + marginal)
            if output is not None:
                member_outputs.append((member, output))

        synthesis_output, synthesis_cost, synthesis_run_id = self._synthesise(member_outputs)
        self.actual_cost = Money(self.actual_cost + synthesis_cost)
        synthesis = self._synthesis_run(
            synthesis_output, member_outputs, synthesis_cost, synthesis_run_id
        )
        self.store.persist(synthesis)
        applied = ResearchPass(
            household=self.household,
            store=self.store,
            llm=None,
            gates=self.gates,
            config=self.config,
            evaluation_run_id=self.evaluation_run_id,
        ).apply_persisted_run(synthesis.run_id)
        return PanelResult(
            fired=True,
            reason="panel completed",
            member_runs=tuple(member_runs),
            synthesis_run=applied,
            cost=self.actual_cost,
        )

    def _member(self, model: ModelRef) -> tuple[ResearchRunRecord, ResearchOutput | None, Money]:
        key = f"{self.synthesis_key}:member:{model}"
        cached = self.store.lookup(key)
        if cached is not None:
            return (
                cached,
                _output_from_run(cached) if cached.outcome is RunOutcome.completed else None,
                Money(0),
            )

        started = self.clock()
        mark = _call_mark(self.llm)
        # The member's run id is minted before its call, not after its answer, so a
        # refusal's cost is attributable to the same run the refusal is recorded on
        # (issue #103). One factory call per uncached member either way.
        run_id = self.run_id_factory()
        try:
            with attributed_calls(self.llm, run_id):
                output = _complete(
                    self.llm,
                    model=model,
                    payload=self._payload("panel_member"),
                    prompt=render_prompt(self.seed, self.config.research.prompt_version),
                )
        except LLMRefused as exc:
            cost = _cost_since(self.llm, mark)
            run = self._failed_member(
                model, key, started, RunOutcome.refused, exc.reason, cost, run_id
            )
            self.store.persist(run)
            return run, None, cost
        except LLMError as exc:
            cost = _cost_since(self.llm, mark)
            run = self._failed_member(model, key, started, RunOutcome.error, str(exc), cost, run_id)
            self.store.persist(run)
            return run, None, cost

        cost = _cost_since(self.llm, mark)
        run = self._run_from_output(
            output,
            model=model,
            key=key,
            kind=RunKind.panel_member,
            cost=cost,
            started=started,
            run_id=run_id,
        )
        self.store.persist(run)
        return run, output, cost

    def _synthesise(
        self, outputs: Sequence[tuple[ModelRef, ResearchOutput]]
    ) -> tuple[ResearchOutput, Money, RunId]:
        prompt = _synthesis_prompt(self.seed, outputs, self.config.research.prompt_version)
        mark = _call_mark(self.llm)
        run_id = self.run_id_factory()
        with attributed_calls(self.llm, run_id):
            output = _complete(
                self.llm,
                model=self.config.panel.synthesis_model,
                payload=self._payload("panel_synthesis"),
                prompt=prompt,
            )
        return output, _cost_since(self.llm, mark), run_id

    def _payload(self, mode: str) -> ResearchTaskPayload:
        return ResearchTaskPayload(
            seed=self.seed,
            call_site=CallSite.R2,
            prompt_version=self.config.research.prompt_version,
            max_searches=(0 if mode == "panel_synthesis" else self.config.research.r2_max_searches),
            max_tokens=self.config.research.r2_max_tokens,
            mode=mode,
        )

    def _synthesis_run(
        self,
        output: ResearchOutput,
        members: Sequence[tuple[ModelRef, ResearchOutput]],
        cost: Money,
        run_id: RunId,
    ) -> ResearchRunRecord:
        conflict_slots, contradictions = _member_disagreements(members)
        filtered = output.model_copy(
            update={
                "claims": [claim for claim in output.claims if claim.slot not in conflict_slots],
                "contradictions": list(dict.fromkeys([*output.contradictions, *contradictions])),
            }
        )
        return self._run_from_output(
            filtered,
            model=self.config.panel.synthesis_model,
            key=self.synthesis_key,
            kind=RunKind.panel_synthesis,
            cost=cost,
            started=self.clock(),
            run_id=run_id,
            corroboration=_corroboration_counts(members),
        )

    def _run_from_output(
        self,
        output: ResearchOutput,
        *,
        model: ModelRef,
        key: str,
        kind: RunKind,
        cost: Money,
        started: datetime,
        run_id: RunId,
        corroboration: Counter[tuple[str, str]] | None = None,
    ) -> ResearchRunRecord:
        counts = corroboration or Counter()
        claims = [
            _claim(run_id, index, raw, counts[(raw.claim.strip(), raw.source_url.strip())])
            for index, raw in enumerate(output.claims, start=1)
        ]
        return ResearchRunRecord(
            run_id=run_id,
            evaluation_run_id=self.evaluation_run_id,
            household_id=self.household,
            call_site=CallSite.R2,
            prompt_version=self.config.research.prompt_version,
            model=model,
            identity_status=output.identity_status,
            identity_anchors_used=list(output.identity_anchors_used),
            ambiguous_candidates=list(output.ambiguous_candidates),
            outcome=RunOutcome.completed,
            cost=cost,
            claims=claims,
            claims_returned=len(claims),
            review_state=ReviewState.pending,
            run_kind=kind,
            parent_run_id=self.parent_run.run_id,
            cache_key=key,
            narrative=output.narrative,
            unknowns=list(output.unknowns),
            contradictions=list(output.contradictions),
            sources_checked_but_empty=list(output.sources_checked_but_empty),
            started_at=started,
            completed_at=self.clock(),
        )

    def _failed_member(
        self,
        model: ModelRef,
        key: str,
        started: datetime,
        outcome: RunOutcome,
        reason: str,
        cost: Money,
        run_id: RunId,
    ) -> ResearchRunRecord:
        return ResearchRunRecord(
            run_id=run_id,
            evaluation_run_id=self.evaluation_run_id,
            household_id=self.household,
            call_site=CallSite.R2,
            prompt_version=self.config.research.prompt_version,
            model=model,
            identity_status=IdentityStatus.NOT_FOUND,
            outcome=outcome,
            cost=cost,
            review_state=ReviewState.pending,
            run_kind=RunKind.panel_member,
            parent_run_id=self.parent_run.run_id,
            cache_key=key,
            refusal_reason=reason,
            started_at=started,
            completed_at=self.clock(),
        )


def _complete(
    llm: LLMService,
    *,
    model: ModelRef,
    payload: ResearchTaskPayload,
    prompt: RenderedPrompt,
) -> ResearchOutput:
    return llm.complete(
        TaskKind.research_r2_panel,
        payload,
        ResearchOutput,
        model=model,
        prompt=prompt,
    )


def _synthesis_prompt(
    seed: ResearchSeed,
    outputs: Sequence[tuple[ModelRef, ResearchOutput]],
    version: str,
) -> RenderedPrompt:
    base = render_prompt(seed, version)
    evidence = [
        {"model": str(model), "output": output.model_dump(mode="json")} for model, output in outputs
    ]
    return RenderedPrompt(
        system=base.system,
        user=(
            f"{base.user}\n\nPANEL SYNTHESIS — reconcile the independent outputs below. "
            "Use only this supplied material; do not search. Preserve genuine disagreements "
            "as contradictions and never resolve them by vote. Return the same research "
            f"JSON contract.\n{json.dumps(evidence, sort_keys=True)}"
        ),
        version=version,
    )


def _claim(
    run_id: RunId, index: int, raw: ResearchOutputClaim, corroborating_models: int
) -> ResearchClaim:
    source_date, status, broken = _source_date(raw.source_date)
    return ResearchClaim(
        claim_id=ClaimId(f"{run_id}-c{index}"),
        run_id=run_id,
        category=raw.category,
        state=raw.state,
        claim=raw.claim,
        source_url=raw.source_url,
        source_title=raw.source_title,
        source_date=source_date,
        date_status=status,
        confidence=raw.confidence,
        anchors=list(raw.anchors),
        slot=raw.slot,
        # Issue #321: carried like ``slot``. The panel reconciles claims and does not retype
        # anybody's schooling — a synthesis that merged two institutions would be inventing
        # a third statement neither source made.
        education=raw.education,
        corroborating_models=corroborating_models,
        quarantine_reason=BROKEN_DATE_REASON if broken else None,
    )


def _source_date(value: str) -> tuple[date | None, DateStatus, bool]:
    text = (value or "").strip()
    if text.lower() == "undated":
        return None, DateStatus.undated, False
    try:
        return date.fromisoformat(text), DateStatus.dated, False
    except ValueError:
        return None, DateStatus.undated, True


def _corroboration_counts(
    outputs: Sequence[tuple[ModelRef, ResearchOutput]],
) -> Counter[tuple[str, str]]:
    seen: defaultdict[tuple[str, str], set[ModelRef]] = defaultdict(set)
    for model, output in outputs:
        for claim in output.claims:
            seen[(claim.claim.strip(), claim.source_url.strip())].add(model)
    return Counter({key: len(models) for key, models in seen.items()})


def _member_disagreements(
    outputs: Sequence[tuple[ModelRef, ResearchOutput]],
) -> tuple[set[str], list[str]]:
    by_slot: defaultdict[str, list[tuple[ModelRef, ResearchOutputClaim]]] = defaultdict(list)
    for model, output in outputs:
        for claim in output.claims:
            if claim.slot:
                by_slot[claim.slot].append((model, claim))

    conflicts: set[str] = set()
    contradictions: list[str] = []
    for slot, rows in by_slot.items():
        signatures = {(claim.state, claim.claim.strip()) for _, claim in rows}
        if len({model for model, _ in rows}) < 2 or len(signatures) < 2:
            continue
        # ASSUMPTION(Phase 4.4): the frozen claim shape has no explicit proposition key.
        # Distinct sourced values naming the same producer-selected slot are therefore the
        # narrowest deterministic definition of a genuine disagreement; unnamed claims
        # are never grouped merely because their broad category matches.
        conflicts.add(slot)
        rendered = " <> ".join(
            f'{model}: "{claim.claim}" ({claim.source_url})' for model, claim in rows
        )
        contradictions.append(f"panel disagreement on {slot}: {rendered}")
    return conflicts, contradictions


def _output_from_run(run: ResearchRunRecord) -> ResearchOutput:
    return ResearchOutput(
        identity_status=run.identity_status,
        identity_anchors_used=run.identity_anchors_used,
        ambiguous_candidates=run.ambiguous_candidates,
        claims=[
            ResearchOutputClaim(
                category=claim.category,
                state=claim.state,
                claim=claim.claim,
                source_url=claim.source_url,
                source_title=claim.source_title,
                source_date=(claim.source_date.isoformat() if claim.source_date else "undated"),
                confidence=claim.confidence,
                anchors=claim.anchors,
                slot=claim.slot,
            )
            for claim in run.claims
        ],
        unknowns=run.unknowns,
        contradictions=run.contradictions,
        sources_checked_but_empty=run.sources_checked_but_empty,
        narrative=run.narrative,
    )


def _call_mark(llm: LLMService) -> int:
    return len(llm.cost_report().calls)


def _cost_since(llm: LLMService, mark: int) -> Money:
    return Money(sum((row.cost for row in llm.cost_report().calls[mark:]), Money(0)))


__all__ = [
    "PanelResult",
    "reserve_weekly_panel_slot",
    "run_panel",
    "should_run_panel",
]
