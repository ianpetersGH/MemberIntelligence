from __future__ import annotations

import json

from conftest import RecordingAdapter

from mip_contracts.enums import CallSite, TaskKind
from mip_contracts.ids import EvaluationRunId
from mip_contracts.llm import CallLogEntry
from mip_contracts.research import ResearchOutput, ResearchTaskPayload
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS, GOLDEN_RESEARCH_SEED
from mip_llm import MipLLMService
from mip_llm.prompts import RenderedPrompt
from mip_llm.settings import LLMConfig


class _EvaluationSink:
    def __init__(self) -> None:
        self.intents: list[CallLogEntry] = []
        self.calls: list[CallLogEntry] = []

    def record_call_intent(self, entry: CallLogEntry) -> None:
        self.intents.append(entry)

    def record_call(self, entry: CallLogEntry) -> None:
        self.calls.append(entry)


def test_evaluation_call_context_writes_intent_before_final_observation(
    mvp_config: LLMConfig,
) -> None:
    sink = _EvaluationSink()
    adapter = RecordingAdapter(
        replies=[json.dumps(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)]
    )
    run_id = EvaluationRunId("eval-run-1")
    service = MipLLMService(
        mvp_config,
        adapters={"anthropic": adapter},
        call_log=sink,
        call_context=lambda _task, _model: {
            "evaluation_run_id": run_id,
            "evaluation_stage": "research",
            "evaluation_attempt": 2,
        },
    )
    service.complete(
        TaskKind.research_r2,
        ResearchTaskPayload(
            seed=GOLDEN_RESEARCH_SEED,
            call_site=CallSite.R2,
            prompt_version="12-v1",
            max_searches=25,
            max_tokens=60_000,
        ),
        ResearchOutput,
        prompt=RenderedPrompt(system="system", user="user"),
    )

    assert [
        (item.outcome, item.evaluation_run_id, item.evaluation_stage) for item in sink.intents
    ] == [("intended", run_id, "research")]
    assert [(item.outcome, item.evaluation_attempt) for item in sink.calls] == [("completed", 2)]
