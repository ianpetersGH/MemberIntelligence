"""Phase 7.1 regression coverage for provider-search call accounting."""

from __future__ import annotations

import json

import httpx
import pytest

from mip_contracts.config import RoutingEntry, RoutingTable
from mip_contracts.enums import CallSite, TaskKind
from mip_contracts.errors import LLMProviderOutcomeUnknown, LLMUnavailable
from mip_contracts.ids import ModelRef, Money
from mip_contracts.research import ResearchOutput, ResearchSeed, ResearchTaskPayload
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_llm import MipLLMService
from mip_llm.prompts import RenderedPrompt
from mip_llm.providers import ProviderRequest, ProviderResponse
from mip_llm.providers.gateway import GatewayAdapter
from mip_llm.settings import LLMConfig

PRODUCER = ModelRef("anthropic/claude-opus-5")
REVIEWER = ModelRef("google/gemini-2.5-pro")


class SearchReportingAdapter:
    name = "anthropic"

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            text=json.dumps(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload),
            searches_used=3,
            search_telemetry_source="fixture.server_tool_use",
            reported_model=request.model,
            provider_generation_id="gen-billed",
            provider_reported_cost=Money("0.123456"),
            provider_input_cost=Money("0.02"),
            provider_output_cost=Money("0.003456"),
            provider_tool_cost=Money("0.10"),
        )


def test_call_log_entry_carries_searches_used_from_provider_response() -> None:
    config = LLMConfig(
        routing=RoutingTable(
            entries=[
                RoutingEntry(task=TaskKind.research_r2, chain=[PRODUCER]),
                RoutingEntry(task=TaskKind.research_review, chain=[REVIEWER]),
            ]
        ),
        pricing={
            PRODUCER: {"input_per_mtok": "5.00", "output_per_mtok": "25.00"},
            REVIEWER: {"input_per_mtok": "1.25", "output_per_mtok": "10.00"},
        },
    )
    payload = ResearchTaskPayload(
        seed=ResearchSeed(
            name="Jordan Vale",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint=None,
        ),
        call_site=CallSite.R2,
        prompt_version="12-v1.1",
        max_searches=3,
        max_tokens=1_000,
    )
    prompt = RenderedPrompt(system="system", user="user")
    service = MipLLMService(
        config,
        adapters={"anthropic": SearchReportingAdapter()},
    )

    service.complete(TaskKind.research_r2, payload, ResearchOutput, prompt=prompt)

    [entry] = service.cost_report().calls
    assert entry.model == PRODUCER
    assert entry.searches_used == 3
    assert entry.search_telemetry_source == "fixture.server_tool_use"
    assert entry.cost == Money("0.123456")
    assert entry.provider_reported_cost == Money("0.123456")
    assert entry.provider_generation_id == "gen-billed"
    assert entry.provider_input_cost == Money("0.02")
    assert entry.provider_output_cost == Money("0.003456")
    assert entry.provider_tool_cost == Money("0.10")
    assert entry.cost_source == "provider_reported"


def test_provider_native_with_zero_search_telemetry_is_not_silently_accepted() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": str(PRODUCER),
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )

    adapter = GatewayAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)),
        base_url="https://openrouter.test/api/v1",
    )
    request = ProviderRequest(
        model=str(PRODUCER), system="system", user="user", max_output_tokens=100, max_searches=3
    )
    with pytest.raises(LLMUnavailable, match="no server_tool_use telemetry"):
        adapter.complete(request)


def test_missing_search_telemetry_preserves_provider_billing_metadata() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "gen-missing-telemetry",
                "model": str(PRODUCER),
                "provider": "Anthropic",
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                "usage": {
                    "prompt_tokens": 101,
                    "completion_tokens": 23,
                    "cost": 0.456789,
                    "cost_details": {
                        "upstream_inference_cost": 0.400000,
                        "upstream_inference_prompt_cost": 0.300000,
                        "upstream_inference_completions_cost": 0.100000,
                    },
                },
            },
        )

    adapter = GatewayAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)),
        base_url="https://openrouter.test/api/v1",
    )
    with pytest.raises(LLMUnavailable) as caught:
        adapter.complete(
            ProviderRequest(
                model=str(PRODUCER),
                system="system",
                user="user",
                max_output_tokens=100,
                max_searches=3,
            )
        )

    response = caught.value.response
    assert response.provider_generation_id == "gen-missing-telemetry"
    assert response.provider_reported_cost == Money("0.456789")
    assert (response.tokens_in, response.tokens_out) == (101, 23)
    assert response.searches_used == 0
    assert response.search_telemetry_source is None


def test_failed_search_telemetry_is_logged_as_unknown_with_actual_cost() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "gen-service-missing-telemetry",
                "model": str(PRODUCER),
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                "usage": {
                    "prompt_tokens": 101,
                    "completion_tokens": 23,
                    "cost": 0.456789,
                },
            },
        )

    config = LLMConfig(
        routing=RoutingTable(
            entries=[
                RoutingEntry(task=TaskKind.research_r2, chain=[PRODUCER]),
                RoutingEntry(task=TaskKind.research_review, chain=[REVIEWER]),
            ]
        ),
        gateway={"enabled": True},
        pricing={
            PRODUCER: {"input_per_mtok": "5.00", "output_per_mtok": "25.00"},
            REVIEWER: {"input_per_mtok": "1.25", "output_per_mtok": "10.00"},
        },
    )
    service = MipLLMService(
        config,
        adapters={
            "gateway": GatewayAdapter(
                httpx.Client(transport=httpx.MockTransport(handler)),
                base_url="https://openrouter.test/api/v1",
            )
        },
    )
    payload = ResearchTaskPayload(
        seed=ResearchSeed(
            name="Jordan Vale",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint=None,
        ),
        call_site=CallSite.R2,
        prompt_version="12-v1.1",
        max_searches=3,
        max_tokens=1_000,
    )

    with pytest.raises(LLMProviderOutcomeUnknown):
        service.complete(
            TaskKind.research_r2,
            payload,
            ResearchOutput,
            prompt=RenderedPrompt(system="system", user="user"),
        )

    [entry] = service.cost_report().calls
    assert entry.outcome == "provider_outcome_unknown"
    assert entry.error_code == "ProviderResponseError"
    assert entry.provider_generation_id == "gen-service-missing-telemetry"
    assert entry.provider_reported_cost == Money("0.456789")
    assert entry.cost == Money("0.456789")
    assert (entry.tokens_in, entry.tokens_out) == (101, 23)
    assert entry.searches_used == 0
    assert entry.search_telemetry_source is None


def test_anthropic_search_telemetry_is_parsed_from_the_actual_response_shape() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": str(PRODUCER),
                "provider": "Anthropic",
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "server_tool_use": {"web_search_requests": 4},
                },
            },
        )

    adapter = GatewayAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)),
        base_url="https://openrouter.test/api/v1",
    )
    response = adapter.complete(
        ProviderRequest(
            model=str(PRODUCER),
            system="system",
            user="user",
            max_output_tokens=100,
            max_searches=8,
        )
    )
    assert response.searches_used == 4
    assert response.citations == ()
    assert response.search_telemetry_source == "usage.server_tool_use.web_search_requests"


def test_live_gateway_search_telemetry_details_are_accepted() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": str(PRODUCER),
                "provider": "Google",
                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "server_tool_use_details": {"web_search_requests": 3},
                },
            },
        )

    adapter = GatewayAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)),
        base_url="https://openrouter.test/api/v1",
    )
    response = adapter.complete(
        ProviderRequest(
            model=str(PRODUCER),
            system="system",
            user="user",
            max_output_tokens=100,
            max_searches=8,
        )
    )
    assert response.searches_used == 3
    assert response.search_telemetry_source == "usage.server_tool_use_details.web_search_requests"
