"""Stage spend comes from recorded calls, including calls before a failure."""

import pytest
from pydantic import BaseModel
from runner_fixtures import HH, CountingStage, make_runner

from mip_contracts.enums import StageStatus, TaskKind
from mip_contracts.errors import (
    BudgetExhausted,
    EvaluationCancellationRequested,
    LLMProviderOutcomeUnknown,
)
from mip_contracts.ids import Money, RenderId
from mip_contracts.llm import CostReport
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import FakeLLMService
from mip_orchestrator import run_id_for
from mip_orchestrator.bridges import RenderOutcome, dossier_stage


class EmptyPayload(BaseModel):
    pass


class PricedFakeLLM(FakeLLMService):
    def __init__(self, *, subscription: bool = False) -> None:
        super().__init__()
        self.subscription = subscription

    def cost_report(self) -> CostReport:
        calls = [
            row.model_copy(
                update={
                    "cost": Money(0) if self.subscription else Money("0.10"),
                    "cost_source": "subscription_included"
                    if self.subscription
                    else "provider_reported",
                }
            )
            for row in super().cost_report().calls
        ]
        return CostReport(calls=calls, total_cost=sum((row.cost for row in calls), Money(0)))

    def call(self, task: TaskKind) -> None:
        self.register(task, {})
        self.complete(task, EmptyPayload(), EmptyPayload)


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize("subscription", [False, True])
def test_dossier_reports_only_its_new_calls(monkeypatch, passed, subscription) -> None:
    llm = PricedFakeLLM(subscription=subscription)
    llm.call(TaskKind.research_r1)  # Earlier work must not count again.
    runner = make_runner({})

    def render(*args, **kwargs):
        llm.call(TaskKind.dossier_prose)
        llm.call(TaskKind.render_review)
        llm.call(TaskKind.render_review)  # Review of a fallback also belongs to this step.
        return RenderOutcome(
            household=HH,
            render_id=RenderId("fallback-render"),
            passed=passed,
            reasons=(),
            path=None,
            states=(),
        )

    monkeypatch.setattr("mip_orchestrator.bridges.render_dossier", render)
    result = dossier_stage(
        StageContext(
            record=runner.store.snapshot(HH),
            stage="dossier",
            budget=None,
            config=StageConfig(name="dossier", settings={"store": runner.store, "llm": llm}),
        )
    )
    assert result.cost == (Money(0) if subscription else Money("0.30"))
    assert result.status is (StageStatus.advanced if passed else StageStatus.deferred)
    if subscription:
        assert all(row.cost_source == "subscription_included" for row in llm.cost_report().calls)


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("failed"),
        EvaluationCancellationRequested("cancelled"),
        LLMProviderOutcomeUnknown("fake", "unknown"),
        BudgetExhausted("exhausted"),
    ],
)
def test_failed_step_records_calls_before_failure(failure) -> None:
    llm = PricedFakeLLM()
    llm.call(TaskKind.research_r1)

    def spend_then_fail(ctx):
        llm.call(TaskKind.research_r1)
        llm.call(TaskKind.research_review)
        raise failure

    runner = make_runner({"research_deep": CountingStage("research_deep", on_call=spend_then_fail)})
    runner.stage_settings = {"research_deep": {"llm": llm}}
    if isinstance(failure, (EvaluationCancellationRequested, LLMProviderOutcomeUnknown)):
        with pytest.raises(type(failure)):
            runner.run_record(HH)
    else:
        report = runner.run_record(HH)
        assert report.stages[0].status is (
            StageStatus.held_budget if isinstance(failure, BudgetExhausted) else StageStatus.error
        )
        assert report.stages[0].cost == Money("0.20")
    assert runner.budgets.record_spend[HH] == Money("0.20")
    assert runner.budgets.stage_spend["research_deep"] == Money("0.20")
    assert runner.run_state.rows(run_id_for(HH))[-1].cost == Money("0.20")
