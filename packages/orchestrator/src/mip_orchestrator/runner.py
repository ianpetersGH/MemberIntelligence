"""The ladder execution engine (Architecture B.6).

The runner owns no domain logic. It walks a record through a configured sequence of
registered stage functions, writes ``run_state``, enforces budgets, and logs stage
admission decisions — and that is the complete list. If this file starts to know what a
stage *means*, that knowledge is in the wrong component.

Cut/route/defer semantics come from config (FR2): ``advanced`` continues the ladder;
``cut`` removes the record from this run; ``deferred`` routes it to the next pass without
discarding it (FR4); ``held_budget`` holds it, ranked, flagged ``insufficient_data``
(F3.3); ``error`` stops the record and leaves the stage owed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from mip_contracts.config import StageSpec
from mip_contracts.domain import HouseholdSnapshot, RunStateRow
from mip_contracts.enums import StageStatus
from mip_contracts.errors import (
    BudgetExhausted,
    EvaluationCancellationRequested,
    LLMProviderOutcomeUnknown,
)
from mip_contracts.evaluation import EvaluationExecutionContext
from mip_contracts.first_party import CandidateExecutionStore
from mip_contracts.ids import HouseholdId, Money, RunId
from mip_contracts.stages import (
    PRE_RESERVATION_ADMISSION,
    StageConfig,
    StageContext,
    StageResult,
)

from .budget import INSUFFICIENT_DATA, BudgetBook, RecordBudget
from .registry import StageRegistry
from .run_state import RunStateStore, completion_row, run_id_for

#: Statuses that end a record's walk down the ladder.
TERMINAL_STATUSES = frozenset(
    {StageStatus.cut, StageStatus.deferred, StageStatus.held_budget, StageStatus.error}
)


def _now() -> datetime:
    return datetime.now(tz=UTC)


@dataclass
class StageOutcome:
    """One rung, as it actually went. The runner logs ``detail`` verbatim (C.3)."""

    stage: str
    status: StageStatus
    cost: Money = Money(0)
    detail: dict[str, Any] = field(default_factory=dict)
    #: True when ``run_state`` already had this ``(record, stage)`` complete.
    skipped: bool = False
    reserved: Money | None = None
    #: True when the stage answered from its own cache. ``cost`` is then the marginal
    #: spend — zero — and ``cached_cost`` is what the reused answer cost when first made.
    cached: bool = False
    cached_cost: Money | None = None

    @property
    def admitted(self) -> bool:
        return not self.skipped


@dataclass
class RunReport:
    """A record's whole walk, plus the per-run cost report the AC asks to print."""

    run_id: RunId
    household: HouseholdId
    stages: list[StageOutcome] = field(default_factory=list)
    started_at: datetime = field(default_factory=_now)

    @property
    def total_cost(self) -> Money:
        return Money(sum((outcome.cost for outcome in self.stages), Money(0)))

    @property
    def executed(self) -> list[StageOutcome]:
        return [outcome for outcome in self.stages if not outcome.skipped]

    @property
    def completed(self) -> bool:
        """Every rung either ran and advanced, or was already complete."""
        return bool(self.stages) and all(
            outcome.skipped or outcome.status is StageStatus.advanced for outcome in self.stages
        )

    def cost_report(self) -> str:
        """Per-run cost report. Printed by ``mip run``; the AC's second clause.

        A cache hit prints ``0.00`` and is marked ``cached``. Re-reporting the cached run's
        original price as if this run had spent it is the single most misleading thing this
        report could do at pool scale — a thousand households resuming off cache would read
        as thousands of dollars that were never spent. The original price is not lost: it
        rides in the marker, where it reads as the price of the work being *reused*.
        """
        width = max((len(o.stage) for o in self.stages), default=5)
        lines = [f"cost report · run {self.run_id} · household {self.household}"]
        for outcome in self.stages:
            note = "skipped (already complete)" if outcome.skipped else outcome.status.value
            if outcome.cached:
                original = "" if outcome.cached_cost is None else f", was {outcome.cached_cost}"
                note = f"{note}  cached (no marginal spend{original})"
            reserved = "" if outcome.reserved is None else f"  reserved {outcome.reserved}"
            lines.append(f"  {outcome.stage:<{width}}  {outcome.cost:>8.2f}  {note}{reserved}")
        lines.append(f"  {'TOTAL':<{width}}  {self.total_cost:>8.2f}")
        return "\n".join(lines)


class LegacyManualCandidateExecutionAdapter:
    """Explicit compatibility boundary for records without canonical candidate effects."""

    def validate_candidate_execution(self, household_id: str, effect_id: str | None) -> bool:
        del household_id
        return effect_id is None

    @contextmanager
    def candidate_execution(
        self, household_id: str, effect_id: str | None = None
    ) -> Iterator[str | None]:
        del household_id
        if effect_id is not None:
            raise PermissionError("legacy/manual execution cannot authorize a candidate effect")
        yield None


class Runner:
    """Walks records down the configured ladder.

    Every collaborator is injected: the ladder is config, the stages come from the
    registry, the store and run_state are protocols. Nothing here knows the name of a
    component.
    """

    def __init__(
        self,
        *,
        store: Any,
        run_state: RunStateStore,
        registry: StageRegistry,
        ladder: Sequence[StageSpec],
        budgets: BudgetBook | None = None,
        stage_settings: dict[str, dict[str, Any]] | None = None,
        on_result: Callable[[HouseholdId, str, StageResult], None] | None = None,
        on_stage_start: Callable[[HouseholdId, str], None] | None = None,
        evaluation_context: EvaluationExecutionContext | None = None,
        log: Callable[[str], None] | None = None,
        now: Callable[[], datetime] = _now,
        candidate_execution_store: CandidateExecutionStore | None = None,
    ) -> None:
        self.store = store
        self.candidate_execution_store: CandidateExecutionStore = (
            candidate_execution_store
            if candidate_execution_store is not None
            else store
            if isinstance(store, CandidateExecutionStore)
            else LegacyManualCandidateExecutionAdapter()
        )
        self.run_state = run_state
        self.registry = registry
        self.ladder = list(ladder)
        if registry.strict:
            for spec in self.ladder:
                registry.resolve(spec)
        self.budgets = budgets or BudgetBook()
        #: Per-stage ``StageConfig.settings``, supplied by the composition root. The runner
        #: passes them through and never reads them: what a stage needs to do its job is
        #: the stage's business, and a runner that inspected these would be growing the
        #: domain knowledge it exists not to have.
        self.stage_settings = dict(stage_settings or {})
        #: Called with every stage result. The composition root uses it to persist what a
        #: pure stage returned (a score row at a stage transition — Architecture B.6).
        self.on_result = on_result
        self.on_stage_start = on_stage_start
        self.evaluation_context = evaluation_context
        self.log = log or (lambda _message: None)
        self._now = now

    # -- public surface -----------------------------------------------------------------

    def run_record(
        self,
        household: HouseholdId | str,
        *,
        run_id: RunId | None = None,
        attempt: int = 0,
        candidate_effect_id: str | None = None,
    ) -> RunReport:
        record = HouseholdId(str(household))
        with self.candidate_execution_store.candidate_execution(
            str(record), candidate_effect_id
        ) as resolved_effect:
            return self._run_record_claimed(
                record,
                run_id=run_id,
                attempt=attempt,
                candidate_effect_id=resolved_effect,
            )

    def _run_record_claimed(
        self,
        record: HouseholdId,
        *,
        run_id: RunId | None,
        attempt: int,
        candidate_effect_id: str | None = None,
    ) -> RunReport:
        rid = run_id or run_id_for(record, attempt=attempt)
        report = RunReport(run_id=rid, household=record)
        already = self.run_state.completed(rid, record)
        budget = self.budgets.budget_for(record)

        for spec in self.ladder:
            if spec.name in already:
                # Idempotency (Architecture C.3): a completed (record, stage) is skipped.
                # This, plus the research cache, is "no second research call on a resume".
                self.log(f"{rid} {record} {spec.name}: skipped, already complete")
                report.stages.append(
                    StageOutcome(stage=spec.name, status=StageStatus.advanced, skipped=True)
                )
                continue

            outcome = self._run_stage(
                rid, record, spec, budget, candidate_effect_id=candidate_effect_id
            )
            report.stages.append(outcome)
            if outcome.status in TERMINAL_STATUSES:
                self.log(f"{rid} {record} {spec.name}: {outcome.status.value} — ladder stops here")
                break

        return report

    def run_all(
        self, households: Iterable[HouseholdId | str], *, attempt: int = 0
    ) -> list[RunReport]:
        return [self.run_record(hh, attempt=attempt) for hh in households]

    def resume(self, run_id: RunId | str) -> list[RunReport]:
        """Re-enter an existing run. Completed stages are skipped, the rest are owed."""
        rid = RunId(str(run_id))
        rows = self.run_state.rows(rid)
        if not rows:
            raise ValueError(f"run {rid} has no recorded rows")
        records: list[HouseholdId] = []
        for row in rows:
            if row.record_id not in records:
                records.append(row.record_id)
        return [self.run_record(record, run_id=rid) for record in records]

    # -- one rung -----------------------------------------------------------------------

    def _run_stage(
        self,
        run_id: RunId,
        record: HouseholdId,
        spec: StageSpec,
        budget: RecordBudget,
        *,
        candidate_effect_id: str | None = None,
    ) -> StageOutcome:
        if not self.candidate_execution_store.validate_candidate_execution(
            str(record), candidate_effect_id
        ):
            outcome = StageOutcome(
                stage=spec.name,
                status=StageStatus.cut,
                cost=Money(0),
                detail={"reason": "canonical_candidate_no_longer_spendable"},
                reserved=None,
            )
            self._write(run_id, record, outcome)
            return outcome
        stage_fn = self.registry.resolve(spec)
        snapshot = self._snapshot(record)

        ctx = StageContext(
            record=snapshot,
            stage=spec.name,
            budget=budget,
            config=StageConfig(
                name=spec.name,
                semantics=spec.semantics.value,
                budget=spec.budget,
                settings=self.stage_settings.get(spec.name, {}),
            ),
            evaluation=self.evaluation_context,
            candidate_effect_id=candidate_effect_id,
        )

        # Reserve first. The estimate is ladder config, so the runner never has to know
        # which stage is the expensive one — it only has to know that reserving before
        # calling and reconciling after is the rule (Tech tenet 7).  A self-metered stage
        # may supply a generic pre-reservation context through its settings.  That context
        # is intentionally keyed by protocol, not stage name: it is the narrow escape hatch
        # for an admission policy that must include this temporary outer lease.
        lease = None
        llm = ctx.config.settings.get("llm")
        call_mark = len(llm.cost_report().calls) if llm is not None else 0
        try:
            with self._pre_reservation_admission(ctx):
                if spec.budget:
                    self.budgets.check_stage(spec.name, spec.budget)
                    lease = budget.reserve(spec.budget)

                if self.on_stage_start is not None:
                    self.on_stage_start(record, spec.name)
                result = stage_fn(ctx)

                cost = Money(result.cost)
                if lease is not None:
                    # A self-metered stage already reconciled its own lease to measured actual.
                    # The configured runner reservation remains the outer admission bound only.
                    if result.self_metered:
                        lease.release()
                    else:
                        lease.commit(cost)
                elif not result.self_metered:
                    budget.charge(cost)
                # Any lease the stage opened and forgot is released rather than left outstanding.
                # Do this *inside* a pre-reservation context so its temporary capacity includes
                # the runner's outer lease until that lease is actually settled.
                self._release_outstanding(budget)
        except Exception as exc:  # noqa: BLE001 - preserve stage failure routing below
            if lease is not None:
                lease.release()
            self._release_outstanding(budget)
            # Even an unfinished stage has paid calls. Use only this invocation's rows;
            # subscription calls retain the dollar cost recorded by the provider lane.
            cost = (
                Money(sum((row.cost for row in llm.cost_report().calls[call_mark:]), Money(0)))
                if llm is not None
                else Money(0)
            )
            self.budgets.record_spend_for(record, spec.name, cost)
            if isinstance(exc, BudgetExhausted):
                return self._held(run_id, record, spec, str(exc), cost=cost)
            outcome = StageOutcome(
                stage=spec.name,
                status=StageStatus.error,
                cost=cost,
                detail={"error": type(exc).__name__, "message": str(exc)},
                reserved=spec.budget,
            )
            self._write(run_id, record, outcome)
            if isinstance(exc, (EvaluationCancellationRequested, LLMProviderOutcomeUnknown)):
                raise
            return outcome

        # These bookkeeping callbacks deliberately remain outside the stage/admission
        # failure boundary.  In particular a result sink failure must retain its legacy
        # behavior rather than being rewritten into a zero-cost stage error after spend
        # has already been recorded.
        self.budgets.record_spend_for(record, spec.name, cost)
        if self.on_result is not None:
            self.on_result(record, spec.name, result)

        outcome = StageOutcome(
            stage=spec.name,
            status=result.status,
            cost=cost,
            detail=dict(result.detail),
            reserved=spec.budget,
            cached=result.cached,
            cached_cost=result.cached_cost,
        )
        self._write(run_id, record, outcome)
        cached_note = " (cached)" if result.cached else ""
        self.log(f"{run_id} {record} {spec.name}: {result.status.value} ({cost}){cached_note}")
        return outcome

    # -- helpers ------------------------------------------------------------------------

    def _held(
        self,
        run_id: RunId,
        record: HouseholdId,
        spec: StageSpec,
        reason: str,
        *,
        cost: Money = Money(0),
    ) -> StageOutcome:
        outcome = StageOutcome(
            stage=spec.name,
            status=StageStatus.held_budget,
            cost=cost,
            detail={"reason": INSUFFICIENT_DATA, "message": reason},
            reserved=spec.budget,
        )
        self._write(run_id, record, outcome)
        return outcome

    @staticmethod
    def _release_outstanding(budget: RecordBudget) -> None:
        for lease in budget.unsettled():
            lease.release()

    @staticmethod
    def _pre_reservation_admission(ctx: StageContext) -> AbstractContextManager[None]:
        """Return a stage-owned admission context without teaching the runner its policy."""

        factory = ctx.config.settings.get(PRE_RESERVATION_ADMISSION)
        if factory is None:
            return nullcontext()
        if not callable(factory):
            raise TypeError(f"{PRE_RESERVATION_ADMISSION} must be callable")
        admission = factory(ctx)
        if not hasattr(admission, "__enter__") or not hasattr(admission, "__exit__"):
            raise TypeError(f"{PRE_RESERVATION_ADMISSION} must return a context manager")
        return admission

    def _write(self, run_id: RunId, record: HouseholdId, outcome: StageOutcome) -> None:
        row: RunStateRow = completion_row(
            run_id, record, outcome.stage, outcome.status, outcome.cost, at=self._now()
        )
        self.run_state.record(row)

    def _snapshot(self, record: HouseholdId) -> HouseholdSnapshot:
        return self.store.snapshot(record)


def stage_result(status: StageStatus, cost: Money = Money(0), **detail: Any) -> StageResult:
    """Small convenience for stage authors; the contract is unchanged."""
    return StageResult(status=status, cost=Money(cost), detail=detail)


__all__ = [
    "TERMINAL_STATUSES",
    "LegacyManualCandidateExecutionAdapter",
    "RunReport",
    "Runner",
    "StageOutcome",
    "stage_result",
]
