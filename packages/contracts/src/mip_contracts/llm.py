"""``LLMService`` (Architecture C.6, Tech §6).

One interface, per-task routing. The component owns routing, cost and structured output;
it owns no prompt content and makes no decision about *when* to call.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, Sequence, TypeVar, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .enums import TaskKind
from .ids import (
    EvaluationRunId,
    HouseholdId,
    ModelRef,
    Money,
    ProviderCallId,
    RenderId,
    RunId,
    SearchBackendRef,
)

T = TypeVar("T", bound=BaseModel)


class SearchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    title: str = ""
    snippet: str = ""
    published_at: str | None = None


class SearchResults(BaseModel):
    """Vestigial search results container; see :mod:`mip_contracts.retrieval` for the live retrieval seam."""

    model_config = ConfigDict(extra="forbid")

    query: str
    backend: SearchBackendRef
    results: list[SearchResult] = Field(default_factory=list)


class CallLogEntry(BaseModel):
    """The provenance substrate FR7 needs — one row per model call."""

    model_config = ConfigDict(extra="forbid")

    task: TaskKind
    model: ModelRef
    gateway: str | None = None
    search_engine: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost: Money = Money(0)
    modeled_cost: Money = Money(0)
    provider_reported_cost: Money | None = None
    provider_input_cost: Money | None = None
    provider_output_cost: Money | None = None
    provider_tool_cost: Money | None = None
    provider_generation_id: str | None = None
    cost_source: str = "configured_pricing"
    duration_ms: int = 0
    at: datetime | None = None
    #: Optional for every legacy producer path. Evaluation cost is *only* this exact ID,
    #: never inferred from household or timestamp.
    evaluation_run_id: EvaluationRunId | None = None
    evaluation_stage: str | None = None
    evaluation_attempt: int | None = Field(default=None, ge=1)
    #: The research run this call was made *for*, stamped before dispatch so spend stays
    #: attributable even when the run record never lands (issue #103). It is a correlation
    #: id, not an enforced reference: the call log is written while the run is still in
    #: flight. The household is reachable through ``research_run`` and is deliberately
    #: absent here — telemetry carries no person-scoped identity.
    research_run_id: RunId | None = None
    #: The render this call was made *for* (issue #186). Only ``render_review`` carries it:
    #: the render row is committed and moved to ``review_pending`` before the reviewer is
    #: called, so unlike ``research_run_id`` this one is an enforced foreign key in the
    #: store. ``dossier_prose`` has no render yet when it runs and is attributed to its
    #: research run instead.
    render_id: RenderId | None = None
    #: One logical attempt keeps this ID from pre-dispatch intent through its terminal
    #: observation.  Legacy non-evaluation call rows leave it unset.
    provider_call_id: ProviderCallId | None = None
    provider_attempt_ordinal: int = Field(default=1, ge=1)
    outcome: str | None = None
    searches_used: int = Field(default=0, ge=0)
    #: How search count was measured. Citations remain provenance, not usage telemetry.
    search_telemetry_source: str | None = None
    error_code: str | None = None


class CostReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calls: list[CallLogEntry] = Field(default_factory=list)
    total_cost: Money = Money(0)


class SpendAttributionCause(StrEnum):
    """Why a ``call_log`` row carries no research run (issue #185).

    ``NULL`` is not one answer, and it is never zero. Two populations wear it for
    unrelated reasons, and a report that merges them lets pre-cutover work read as free.
    """

    #: Logged before the attribution cutover. Not backfillable — a synthesized
    #: parent would be a guess wearing a join key — so this is unmeasured, not unspent.
    PRE_CUTOVER = "pre_cutover"
    #: At or after the cutover, from a call site that is not correlated. Render and
    #: delivery calls sit here, as does a prose call for a household with no research run
    #: to attribute it to. A non-zero total here is the gap reporting itself, not a defect.
    UNCORRELATED_SITE = "uncorrelated_site"
    #: The migration ledger has no row for the attribution cutover, so the boundary is unknown and the
    #: two causes above cannot be told apart. Reported as itself rather than guessed.
    CUTOVER_UNKNOWN = "cutover_unknown"


class TaskSpend(BaseModel):
    """One task's share of a run's provider spend."""

    model_config = ConfigDict(extra="forbid")

    task: TaskKind
    calls: int = 0
    cost: Money = Money(0)
    searches_used: int = 0


class RunSpend(BaseModel):
    """What one research run's provider calls cost.

    ``household_id`` is reached *through* ``research_run`` — ``call_log`` carries no
    person-scoped identity — and is ``None`` when no run row exists for the id: the
    correlation is stamped before dispatch, so a process that died mid-chain leaves real
    spend with no parent. That is a finding, not a row to drop.

    ``by_task`` matters as much as the total: a run's spend can span call sites made
    weeks apart (dossier prose is attributed to the run it summarises, which may have
    completed in an earlier UTC month), so a bare total is not a per-month figure.
    """

    model_config = ConfigDict(extra="forbid")

    run_id: RunId
    household_id: HouseholdId | None = None
    calls: int = 0
    cost: Money = Money(0)
    searches_used: int = 0
    by_task: tuple[TaskSpend, ...] = ()


class UnattributedSpend(BaseModel):
    """Provider spend that no research run claims, named by cause and task."""

    model_config = ConfigDict(extra="forbid")

    cause: SpendAttributionCause
    task: TaskKind
    calls: int = 0
    cost: Money = Money(0)
    searches_used: int = 0


class ResearchSpendReport(BaseModel):
    """Per-run provider spend, with the unattributed remainder as part of the answer.

    The invariant this type exists for: ``total_cost == attributed_cost +
    unattributed_cost``. The report cannot be read as "the runs cost X" without X's
    companion — spend that could not be attributed is a quantity here, not an absence.

    ``cutover_at`` comes from ``schema_migrations``, never from a date in code: the
    migration lands when production next deploys, not when it merged.
    """

    model_config = ConfigDict(extra="forbid")

    #: When the attribution-cutover migration was applied to *this* database; ``None`` if never recorded.
    cutover_at: datetime | None = None
    #: The lower bound the caller asked for, echoed back so a report can be read alone.
    since: datetime | None = None
    runs: tuple[RunSpend, ...] = ()
    unattributed: tuple[UnattributedSpend, ...] = ()

    @property
    def attributed_cost(self) -> Money:
        return Money(sum((run.cost for run in self.runs), Money(0)))

    @property
    def unattributed_cost(self) -> Money:
        return Money(sum((row.cost for row in self.unattributed), Money(0)))

    @property
    def total_cost(self) -> Money:
        return self.attributed_cost + self.unattributed_cost

    def unattributed_for(self, cause: SpendAttributionCause) -> Money:
        return Money(sum((row.cost for row in self.unattributed if row.cause is cause), Money(0)))


@runtime_checkable
class LLMService(Protocol):
    """Errors: :class:`~mip_contracts.errors.LLMRefused` (policy refusal — never internally
    retried for research tasks, F3.13; the *caller's* routing chain decides),
    :class:`~mip_contracts.errors.LLMSchemaError` (validation failed after bounded
    retries), :class:`~mip_contracts.errors.LLMUnavailable` (transport/outage).

    Load-time assertion, enforced by the implementation and refusing to start otherwise:
    reviewer models are not producer models at any call site (F8.2b).
    """

    def complete(
        self,
        task: TaskKind,
        payload: BaseModel,
        schema: type[T],
        *,
        model: ModelRef | None = None,
        prompt: Any | None = None,
    ) -> T:
        """Run one typed task, optionally pinning its configured model and prompt.

        ``model`` and ``prompt`` are keyword-only so callers cannot accidentally swap
        routing or prompt data. Payload is typed: person research accepts
        ``ResearchTaskPayload``; R3 accepts its narrower entity-only payload. The
        concrete prompt type belongs to the ``llm`` package and is intentionally kept out
        of this lower-level contract package.
        """
        ...

    def search(self, query: str, backend: SearchBackendRef) -> SearchResults: ...

    def cost_report(self) -> CostReport: ...


@runtime_checkable
class RoutedLLMService(Protocol):
    """Optional routing extension consumed by review gates.

    ``LLMService`` deliberately remains frozen.  A reviewer that can expose its configured
    route lets the gate walk exactly that route; older/fake implementations still use the
    explicitly supplied reviewer model.
    """

    def route_for(self, task: TaskKind) -> Sequence[ModelRef]: ...

    def is_local_only(self) -> bool: ...


__all__ = [
    "CallLogEntry",
    "CostReport",
    "LLMService",
    "RoutedLLMService",
    "ResearchSpendReport",
    "RunSpend",
    "SearchResult",
    "SearchResults",
    "SpendAttributionCause",
    "TaskSpend",
    "UnattributedSpend",
]
