"""Phase 7.1 regressions for exactly-once research budget settlement."""

from __future__ import annotations

from runner_fixtures import HH, make_runner, spec

from mip_contracts.enums import StageStatus
from mip_contracts.errors import BudgetExhausted
from mip_contracts.ids import Money
from mip_contracts.stages import StageContext, StageResult
from mip_orchestrator import BudgetBook


class SelfReservingStage:
    def __init__(
        self,
        *,
        estimate: Money,
        actual: Money,
        held_on_exhaustion: bool = False,
    ) -> None:
        self.estimate = estimate
        self.actual = actual
        self.held_on_exhaustion = held_on_exhaustion
        self.budget = None

    def __call__(self, ctx: StageContext) -> StageResult:
        self.budget = ctx.budget
        try:
            lease = ctx.budget.reserve(self.estimate)
        except BudgetExhausted:
            if not self.held_on_exhaustion:
                raise
            return StageResult(status=StageStatus.held_budget)
        lease.commit(self.actual)
        return StageResult(
            status=StageStatus.advanced,
            cost=self.actual,
            self_metered=True,
        )


def test_metered_rung_commits_actual_cost_exactly_once() -> None:
    stage = SelfReservingStage(estimate=Money("2.00"), actual=Money("1.53"))
    runner = make_runner(
        {"research_deep": stage},
        ladder=[spec("research_deep", budget=Money("2.00"))],
        budgets=BudgetBook(per_record_ceiling=Money("10.00")),
    )

    report = runner.run_record(HH)

    assert report.stages[0].status is StageStatus.advanced
    assert report.stages[0].cost == Money("1.53")
    assert stage.budget.spent == Money("1.53")
    assert stage.budget.outstanding == Money(0)


def test_panel_is_not_held_after_a_max_estimate_r2() -> None:
    deep = SelfReservingStage(estimate=Money("2.00"), actual=Money("2.00"))
    panel = SelfReservingStage(
        estimate=Money("6.00"),
        actual=Money("6.00"),
        held_on_exhaustion=True,
    )
    ladder = [
        spec("research_deep", budget=Money("2.00")),
        spec("research_panel", budget=Money("6.00")),
    ]
    runner = make_runner(
        {"research_deep": deep, "research_panel": panel},
        ladder=ladder,
        budgets=BudgetBook(per_record_ceiling=Money("15.00")),
    )

    report = runner.run_record(HH)

    assert [outcome.status for outcome in report.stages] == [
        StageStatus.advanced,
        StageStatus.advanced,
    ]
    assert panel.budget.spent == Money("8.00")
    assert panel.budget.outstanding == Money(0)


def test_non_metered_stage_budgeting_is_unchanged() -> None:
    seen = []

    def plain(ctx: StageContext) -> StageResult:
        seen.append(ctx.budget)
        return StageResult(status=StageStatus.advanced, cost=Money("0.41"))

    runner = make_runner(
        {"plain": plain},
        ladder=[spec("plain", budget=Money("0.75"))],
        budgets=BudgetBook(per_record_ceiling=Money("5.00")),
    )

    runner.run_record(HH)

    assert seen[0].spent == Money("0.41")
    assert seen[0].outstanding == Money(0)
