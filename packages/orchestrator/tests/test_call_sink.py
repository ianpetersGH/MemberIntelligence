from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.enums import TaskKind
from mip_contracts.ids import EvaluationRunId, ModelRef, ProviderCallId
from mip_contracts.llm import CallLogEntry
from mip_orchestrator.evaluation import EvaluationCallLogSink


class _Store:
    def __init__(self) -> None:
        self.calls = []
        self.attempts = []

    def record_call(self, entry):
        self.calls.append(entry)

    def record_provider_call_attempt(self, attempt):
        self.attempts.append(attempt)
        return attempt.call_id

    def run_detail(self, _run_id):
        # The typed sink seam supplies route metadata when a durable evaluation reader is
        # present; this focused ledger double intentionally has no persisted run.
        return None


def test_evaluation_call_sink_keeps_intent_and_terminal_observation_distinct() -> None:
    store = _Store()
    sink = EvaluationCallLogSink(store=store)
    entry = CallLogEntry(
        task=TaskKind.research_r2,
        model=ModelRef("anthropic/test"),
        evaluation_run_id=EvaluationRunId("eval-run-1"),
        evaluation_stage="research",
        evaluation_attempt=1,
        provider_call_id=ProviderCallId("provider-call-1"),
        outcome="completed",
        at=datetime.now(tz=UTC),
    )
    sink.record_call_intent(entry.model_copy(update={"outcome": "intended"}))
    sink.record_call(entry)

    assert len(store.calls) == 1
    assert [attempt.outcome.value for attempt in store.attempts] == ["intended", "completed"]
    assert {attempt.call_id for attempt in store.attempts} == {ProviderCallId("provider-call-1")}
    assert store.attempts[0].started_at == store.attempts[1].started_at
    assert store.attempts[1].completed_at is not None
