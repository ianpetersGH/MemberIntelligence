"""Budget enforcement and the reserve-then-reconcile lease (Tech tenet 7, F3.3).

Every other connector knows what it costs before it runs. A research run does not:
``max_searches`` and ``max_tokens`` classify returned usage and can stop a later routing
call, but they cannot interrupt a single provider call that overruns them. The runner
therefore reserves a conservative estimate against the record's budget, the stage does its
work, and the lease reconciles to measured actual cost. Provider account/key spend caps are
the hard external backstop for one oversized call (ADR-0016).

The failure mode this exists to prevent is not overspending by a little. It is a batch of
crashed research runs each holding a reservation nobody ever released, until the ceiling
says the month is gone and no work was done.

On breach the queue **holds, ranked** (F3.3). It never force-enriches, and it never quietly
proceeds with a cheaper call; the record is flagged ``insufficient_data`` and waits.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import count
from typing import TYPE_CHECKING

from mip_contracts.domain import RunStateRow
from mip_contracts.errors import BudgetExhausted
from mip_contracts.ids import HouseholdId, LeaseId, Money

if TYPE_CHECKING:  # pragma: no cover
    pass

_lease_counter = count(1)

#: The reason code a record carries when its ladder stopped on a budget breach (F3.3).
INSUFFICIENT_DATA = "insufficient_data"


class RecordLease:
    """A reserved slice of one record's budget.

    Reserved money is *outstanding*, not spent: it counts against the ceiling so a second
    reservation cannot overcommit, and it turns into spend only at ``commit``.
    """

    def __init__(self, budget: RecordBudget, reserved: Money) -> None:
        self.lease_id = LeaseId(f"lease-{next(_lease_counter):06d}")
        self.reserved = reserved
        self.actual: Money | None = None
        self.released = False
        self._budget = budget

    @property
    def settled(self) -> bool:
        return self.actual is not None or self.released

    def commit(self, actual: Money) -> None:
        """Reconcile to the measured cost. Committing twice is a no-op, not a double charge."""
        if self.settled:
            return
        self.actual = Money(actual)
        self._budget._settle(self, self.actual)

    def release(self) -> None:
        """Give the reservation back. The stage spent nothing it can account for."""
        if self.settled:
            return
        self.released = True
        self._budget._settle(self, Money(0))


class RecordBudget:
    """A :class:`~mip_contracts.stages.BudgetLease` scoped to one record.

    This is what a stage receives on its :class:`~mip_contracts.stages.StageContext`, so a
    stage that knows its own cost shape (research) reserves for itself, while a stage that
    does not is reserved for by the runner from its ladder config.
    """

    def __init__(self, record: HouseholdId, ceiling: Money, *, spent: Money = Money(0)) -> None:
        self.record = record
        self.ceiling = Money(ceiling)
        self.spent = Money(spent)
        self.outstanding = Money(0)
        self.leases: list[RecordLease] = []

    @property
    def committed(self) -> Money:
        return self.spent

    @property
    def remaining(self) -> Money:
        return self.ceiling - self.spent - self.outstanding

    def reserve(self, estimate: Money) -> RecordLease:
        estimate = Money(estimate)
        if estimate > self.remaining:
            raise BudgetExhausted(
                f"reserving {estimate} for {self.record} would exceed the per-record ceiling "
                f"{self.ceiling} (spent {self.spent}, outstanding {self.outstanding}); the "
                "queue holds, ranked — it never force-enriches (F3.3)"
            )
        lease = RecordLease(self, estimate)
        self.outstanding += estimate
        self.leases.append(lease)
        return lease

    def charge(self, actual: Money) -> None:
        """Spend without a reservation — for stages whose cost is known after the fact and
        small enough that the ladder config gave them no estimate."""
        actual = Money(actual)
        if actual and actual > self.remaining:
            raise BudgetExhausted(f"{self.record} spent {actual} beyond its ceiling {self.ceiling}")
        self.spent += actual

    @contextmanager
    def profile_ladder_admission(
        self,
        profile_count: int,
        per_profile_ceiling: Money,
        *,
        outer_reservation: Money | None = None,
    ) -> Iterator[None]:
        """Temporarily admit an explicit full ladder for every profiled adult.

        The runner may open this context immediately *before* its ordinary outer lease, or
        ``research_deep`` may open it directly after that lease is already held.  A
        co-primary stage then reserves one named full-ladder lease per adult before its
        first provider call.  The static record ceiling is intentionally retained for all
        other stages, but it must not silently turn the explicit ``N × cap`` policy back
        into a two- or six-person maximum.  During this one admission window retain enough
        capacity for prior committed spend, the temporary outer lease, and all N profile
        reservations; restoration keeps ordinary later-stage semantics unchanged.
        """

        if profile_count < 1:
            raise ValueError("profile ladder admission requires at least one profile")
        cap = Money(per_profile_ceiling)
        if cap < 0:
            raise ValueError("profile ladder ceiling cannot be negative")
        outer = Money(0) if outer_reservation is None else Money(outer_reservation)
        if outer < 0:
            raise ValueError("profile ladder outer reservation cannot be negative")
        original_ceiling = self.ceiling
        required = self.spent + self.outstanding + outer + (cap * profile_count)
        self.ceiling = max(self.ceiling, required)
        try:
            yield
        finally:
            self.ceiling = original_ceiling

    def unsettled(self) -> list[RecordLease]:
        return [lease for lease in self.leases if not lease.settled]

    def _settle(self, lease: RecordLease, actual: Money) -> None:
        self.outstanding -= lease.reserved
        if self.outstanding < 0:
            self.outstanding = Money(0)
        self.spent += actual


@dataclass
class BudgetBook:
    """Per-record ceilings and the per-stage monthly ceiling, in one place.

    A composition seeds the book from completed ``run_state`` rows in ``month_key``. New
    in-process spend accumulates on top, and a fresh UTC month naturally derives an empty
    book. ``run_state`` is the source rather than ``call_log`` because it is the runner's
    one measured rung row with all four required dimensions: stage, record, cost and time.
    """

    per_record_ceiling: Money = Money("5.00")
    per_stage_monthly_ceiling: Money = Money("500.00")
    month_key: str = field(default_factory=lambda: datetime.now(tz=UTC).strftime("%Y-%m"))
    stage_spend: dict[str, Money] = field(default_factory=dict)
    record_spend: dict[HouseholdId, Money] = field(default_factory=dict)

    @classmethod
    def from_run_state(
        cls,
        rows: Iterable[RunStateRow],
        *,
        at: datetime | None = None,
        per_record_ceiling: Money = Money("5.00"),
        per_stage_monthly_ceiling: Money = Money("500.00"),
    ) -> BudgetBook:
        """Derive month-to-date spend from the durable measured-rung boundary.

        Both persistence paths retain one row per concluded attempt. Every row with a
        ``completed_at`` timestamp is measured spend, regardless of its routing status.
        A paid rung may legitimately defer or cut after doing work, then retry from cache
        at zero marginal cost; retaining both outcomes prevents the later current-state
        projection from erasing the original spend. Rows without a timestamp cannot be
        assigned to a month and are not part of this derivation.
        """
        now = at or datetime.now(tz=UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        month_key = now.astimezone(UTC).strftime("%Y-%m")
        stage_spend: dict[str, Money] = {}
        record_spend: dict[HouseholdId, Money] = {}
        for row in rows:
            completed_at = row.completed_at
            if completed_at is None:
                continue
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=UTC)
            if completed_at.astimezone(UTC).strftime("%Y-%m") != month_key:
                continue
            amount = Money(row.cost)
            stage_spend[row.stage] = stage_spend.get(row.stage, Money(0)) + amount
            record_spend[row.record_id] = record_spend.get(row.record_id, Money(0)) + amount

        return cls(
            per_record_ceiling=per_record_ceiling,
            per_stage_monthly_ceiling=per_stage_monthly_ceiling,
            month_key=month_key,
            stage_spend=stage_spend,
            record_spend=record_spend,
        )

    def budget_for(self, record: HouseholdId) -> RecordBudget:
        return RecordBudget(
            record,
            self.per_record_ceiling,
            spent=self.record_spend.get(record, Money(0)),
        )

    def check_stage(self, stage: str, estimate: Money) -> None:
        spent = self.stage_spend.get(stage, Money(0))
        if spent + Money(estimate) > self.per_stage_monthly_ceiling:
            raise BudgetExhausted(
                f"stage {stage!r} has spent {spent} against a monthly ceiling of "
                f"{self.per_stage_monthly_ceiling}; the queue holds, ranked (F3.3)"
            )

    def check_profile_ladder_stage(
        self,
        stage: str,
        *,
        profile_count: int,
        per_profile_ceiling: Money,
    ) -> None:
        """Preflight a declared N-profile ladder against the ordinary monthly rail.

        The profile-ladder ruling changes the *per-record* admission shape: every named
        adult receives a full ceiling before call one.  It does not create a second,
        profile-specific monthly allowance.  This check therefore preserves the existing
        stage-month control while using the explicit N-times estimate rather than the
        runner's temporary one-profile outer lease.
        """

        if profile_count < 1:
            raise ValueError("profile ladder monthly admission requires at least one profile")
        cap = Money(per_profile_ceiling)
        if cap < 0:
            raise ValueError("profile ladder monthly ceiling cannot be negative")
        self.check_stage(stage, cap * profile_count)

    def record_spend_for(self, record: HouseholdId, stage: str, amount: Money) -> None:
        amount = Money(amount)
        self.stage_spend[stage] = self.stage_spend.get(stage, Money(0)) + amount
        self.record_spend[record] = self.record_spend.get(record, Money(0)) + amount

    def total(self) -> Money:
        return Money(sum(self.stage_spend.values(), Money(0)))


__all__ = [
    "INSUFFICIENT_DATA",
    "BudgetBook",
    "BudgetExhausted",
    "RecordBudget",
    "RecordLease",
]
