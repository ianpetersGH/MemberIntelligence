"""Phase 7.1 regression coverage for real-service search telemetry."""

from __future__ import annotations

import json

from mip_contracts.config import ResearchBounds
from mip_contracts.enums import RunOutcome, TaskKind
from mip_contracts.ids import Money
from mip_contracts.research import ResearchSeed
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS, HH_JORDAN
from mip_llm import MipLLMService
from mip_llm.providers import ProviderRequest, ProviderResponse
from mip_llm.settings import LLMConfig, ModelPricing
from mip_research import DeepResearchConnector, decide, mvp_research_config


class SearchReportingAdapter:
    name = "anthropic"

    def __init__(self, searches_used: int) -> None:
        self.searches_used = searches_used
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        payload = dict(GOLDEN_RESEARCH_RUNS["truncated_partial"].payload)
        payload["narrative"] = ""
        return ProviderResponse(
            text=json.dumps(payload),
            tokens_in=100,
            tokens_out=50,
            searches_used=self.searches_used,
            reported_model=request.model,
            search_engine="anthropic_web_search",
            reported_provider=self.name,
        )


def _real_service(config, adapter: SearchReportingAdapter) -> MipLLMService:
    producer = config.routing.chain_for(TaskKind.research_r2)[0]
    pricing = {model: ModelPricing() for entry in config.routing.entries for model in entry.chain}
    pricing[producer] = ModelPricing(per_search=Money("0.01"))
    llm_config = LLMConfig(
        routing=config.routing,
        pricing=pricing,
    )
    return MipLLMService(llm_config, adapters={"anthropic": adapter})


def _run(store, *, max_searches: int, used: int):
    config = mvp_research_config(
        research=ResearchBounds(r2_max_searches=max_searches, r2_max_tokens=60_000)
    )
    adapter = SearchReportingAdapter(used)
    connector = DeepResearchConnector(
        household=HH_JORDAN,
        llm=_real_service(config, adapter),
        runs=store,
        config=config,
    )
    run = connector.research(
        ResearchSeed(
            name="Jordan Vale",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint=None,
        ),
        "2026-H2",
    )
    return run, store.lookup(run.cache_key), adapter


def test_research_run_persists_searches_used_through_the_real_service(store) -> None:
    run, persisted, adapter = _run(store, max_searches=10, used=3)

    assert len(adapter.requests) == 1
    assert run.searches_used == 3
    assert persisted is not None and persisted.searches_used == 3


def test_run_hitting_max_searches_is_marked_truncated(store) -> None:
    run, _persisted, _adapter = _run(store, max_searches=3, used=3)

    decision = decide(run)
    assert run.outcome is RunOutcome.truncated
    assert run.searches_used == 3
    assert decision.reason_code == "research_truncated"
    assert "truncation lowers completeness" in decision.note
