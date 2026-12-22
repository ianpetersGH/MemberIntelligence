"""Research review outages stay durable pending work, never accidental admissions."""

from __future__ import annotations

from mip_contracts.enums import ReviewState, TaskKind
from mip_contracts.errors import LLMUnavailable
from mip_contracts.ids import ModelRef
from mip_contracts.llm import CostReport
from mip_contracts.testing import FakeLLMService, InMemoryStore
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_gates import ReviewGates
from mip_research import ResearchPass


class UnavailableRoute(FakeLLMService):
    def route_for(self, task: TaskKind):
        assert task is TaskKind.research_review
        return (ModelRef("openai/gpt-5.6-terra"), ModelRef("google/gemini-2.5-pro"))

    def is_local_only(self) -> bool:
        return False

    def complete(self, task, payload, schema, *, model=None, **kwargs):
        raise LLMUnavailable(str(model), "review transport unavailable")

    def cost_report(self) -> CostReport:
        return CostReport()


def test_exhausted_research_review_route_persists_pending_attempt_reasons() -> None:
    store = InMemoryStore()
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    store.persist(run)
    gates = ReviewGates(UnavailableRoute())
    service = ResearchPass(household=run.household_id, store=store, llm=None, gates=gates)

    observed = service.apply_persisted_run(run.run_id)

    assert observed.review_state is ReviewState.pending
    assert [reason.code for reason in observed.review_reasons] == [
        "review_unreachable:outage",
        "review_unreachable:outage",
    ]
    assert observed.claims_mapped == 0
    assert all(slot.state.value == "UNKNOWN" for slot in store.snapshot(run.household_id).slots)
