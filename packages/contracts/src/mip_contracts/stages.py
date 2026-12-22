"""The stage contract (Architecture C.3).

The orchestrator is pure control flow. A ``StageFn`` may call its own component's services
and store APIs; it may not import another component. Registration is config naming entry
points, which is what makes the ladder — including future insertions like Stage 1.5 —
configuration rather than code (Architecture E.4).
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .domain import HouseholdSnapshot
from .enums import StageStatus
from .evaluation import EvaluationExecutionContext
from .ids import LeaseId, Money


@runtime_checkable
class Lease(Protocol):
    """A reserved slice of a record's budget.

    Research reserves an estimated ceiling and reconciles to the measured actual, because
    a research run charges after the fact rather than a known ``cost_per_call``
    (Tech tenet 7).
    """

    lease_id: LeaseId
    reserved: Money

    def commit(self, actual: Money) -> None: ...

    def release(self) -> None: ...


@runtime_checkable
class BudgetLease(Protocol):
    def reserve(self, estimate: Money) -> Lease: ...


class StageConfig(BaseModel):
    """This stage's slice of ``config.yaml``."""

    model_config = ConfigDict(extra="allow")

    name: str
    semantics: str = "cut"
    budget: Money | None = None
    settings: dict[str, Any] = Field(default_factory=dict)


class StageContext(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    record: HouseholdSnapshot
    stage: str
    budget: BudgetLease | None = None
    config: StageConfig
    #: Optional/defaulted for legacy CLI ladder execution. Evaluation workers always set it
    #: explicitly from their immutable run snapshot; stages must never look at environment.
    evaluation: EvaluationExecutionContext | None = None
    #: Exact immutable Phase 8.3 admission authorizing this stage.  ``None`` is retained
    #: only for legacy/manual households; source-local provisional households are resolved
    #: and claimed by the runner before any stage or budget reservation starts.
    candidate_effect_id: str | None = None


#: Optional stage-settings hook invoked by the runner immediately before its generic
#: reservation.  A self-metered stage can use it to open a narrowly-scoped admission
#: context that must include the runner's temporary outer lease.  The runner knows only
#: this protocol-shaped hook, never a particular stage or business policy.
PRE_RESERVATION_ADMISSION = "pre_reservation_admission"


@runtime_checkable
class PreReservationAdmission(Protocol):
    """Open a stage-owned admission context before the runner reserves its estimate."""

    def __call__(self, ctx: StageContext) -> AbstractContextManager[None]: ...


class StageResult(BaseModel):
    """``cut`` removes from this run; ``deferred`` honours FR4 — a low-completeness screen
    failure defers, never discards."""

    model_config = ConfigDict(extra="forbid")

    status: StageStatus
    #: What this rung actually spent **on this run**. A stage served from its own cache
    #: spent nothing, and says so here: ``cost`` is marginal spend, never the price of the
    #: answer (Tech tenet 7 — reserve, then reconcile to the *measured actual*).
    cost: Money = Money(0)
    #: True when the answer came from cache rather than from a fresh call.
    cached: bool = False
    #: What the cached answer cost when it was originally produced. Carried so the operator
    #: can still see the price of the work being reused; it is never added to a run total.
    cached_cost: Money | None = None
    #: True when the stage settled its own budget lease. The runner still reserves its
    #: configured outer ceiling, but releases that lease instead of charging the measured
    #: cost a second time.
    self_metered: bool = False
    #: Audit payload; the runner logs it verbatim.
    detail: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class StageFn(Protocol):
    def __call__(self, ctx: StageContext) -> StageResult: ...


__all__ = [
    "BudgetLease",
    "Lease",
    "PRE_RESERVATION_ADMISSION",
    "PreReservationAdmission",
    "StageConfig",
    "StageContext",
    "StageFn",
    "StageResult",
]
