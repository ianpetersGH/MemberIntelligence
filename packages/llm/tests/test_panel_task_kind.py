"""The Phase 4.4 panel task: R2 schema for both modes, no tools for synthesis."""

from __future__ import annotations

import json

from mip_contracts.enums import CallSite, TaskKind
from mip_contracts.ids import ModelRef
from mip_contracts.research import ResearchOutput, ResearchTaskPayload
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS, GOLDEN_RESEARCH_SEED
from mip_llm import MipLLMService
from mip_llm.prompts import RenderedPrompt
from mip_llm.providers import ProviderRequest, ProviderResponse
from mip_llm.settings import build_llm_config

MEMBER = ModelRef("anthropic/claude-opus-5")
SYNTHESIS = ModelRef("anthropic/claude-sonnet-5")
REVIEWER = ModelRef("x-ai/grok-4.3")
PROMPT = RenderedPrompt(system="panel", user="fixture")
REPLY = json.dumps(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)


class RecordingAdapter:
    def __init__(self) -> None:
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        return ProviderResponse(text=REPLY, tokens_in=100, tokens_out=50)


def _service() -> tuple[MipLLMService, RecordingAdapter]:
    config = build_llm_config(
        {
            "routing": [
                {"task": "research_r2", "chain": [str(MEMBER)]},
                {"task": "research_r2_panel", "chain": [str(MEMBER), str(SYNTHESIS)]},
                {"task": "research_review", "chain": [str(REVIEWER)]},
            ],
            "pricing": {
                str(MEMBER): {"input_per_mtok": "5.00", "output_per_mtok": "25.00"},
                str(SYNTHESIS): {"input_per_mtok": "2.00", "output_per_mtok": "10.00"},
                str(REVIEWER): {"input_per_mtok": "1.25", "output_per_mtok": "2.50"},
            },
        }
    )
    adapter = RecordingAdapter()
    return MipLLMService(config, adapters={"anthropic": adapter}), adapter


def _payload(mode: str, searches: int) -> ResearchTaskPayload:
    return ResearchTaskPayload(
        seed=GOLDEN_RESEARCH_SEED,
        call_site=CallSite.R2,
        prompt_version="12-v1.1",
        max_searches=searches,
        max_tokens=60_000,
        mode=mode,
    )


def test_research_r2_panel_members_keep_their_search_bound_and_synthesis_has_no_tools() -> None:
    service, adapter = _service()
    service.complete(
        TaskKind.research_r2_panel,
        _payload("panel_member", 7),
        ResearchOutput,
        model=MEMBER,
        prompt=PROMPT,
    )
    service.complete(
        TaskKind.research_r2_panel,
        _payload("panel_synthesis", 7),
        ResearchOutput,
        model=SYNTHESIS,
        prompt=PROMPT,
    )

    assert adapter.requests[0].max_searches == 7
    assert adapter.requests[1].max_searches == 0
