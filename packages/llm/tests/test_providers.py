"""Provider adapters, driven through their real SDKs over a recorded transport.

There are no API keys in this environment, so every test here mounts an
``httpx.MockTransport`` under the *actual* ``anthropic`` / ``google-genai`` clients and
serves recorded response bodies. That is deliberately stricter than an SDK-level fake: the
vendors' own parsing runs, so a field the adapter reads by the wrong name fails here rather
than on the operator's first live call.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest

from mip_contracts.errors import LLMRefused, LLMTimeout, LLMUnavailable
from mip_llm.providers import AnthropicAdapter, GatewayAdapter, GeminiAdapter
from mip_llm.providers.base import ProviderRequest


def request_for(**kwargs: Any) -> ProviderRequest:
    defaults: dict[str, Any] = {
        "model": "claude-opus-5",
        "system": "SYS",
        "user": "USER",
        "max_output_tokens": 4_000,
        "max_searches": 5,
    }
    defaults.update(kwargs)
    return ProviderRequest(**defaults)


# --------------------------------------------------------------------------------------
# Anthropic
# --------------------------------------------------------------------------------------


ANTHROPIC_OK = {
    "id": "msg_01",
    "type": "message",
    "role": "assistant",
    "model": "claude-opus-5",
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "content": [
        {
            "type": "server_tool_use",
            "id": "srvtoolu_01",
            "name": "web_search",
            "input": {"query": "vale payments acquisition"},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": "srvtoolu_01",
            "content": [
                {
                    "type": "web_search_result",
                    "url": "https://www.sec.gov/Archives/edgar/data/1/x.htm",
                    "title": "Form 8-K",
                    "encrypted_content": "…",
                    "page_age": "2024-02-20",
                }
            ],
        },
        {"type": "text", "text": '{"identity_status": "CONFIRMED"}'},
    ],
    "usage": {
        "input_tokens": 24_000,
        "output_tokens": 3_100,
        "server_tool_use": {"web_search_requests": 4},
    },
}


def anthropic_adapter(handler: Any, **kwargs: Any) -> AnthropicAdapter:
    import anthropic

    client = anthropic.Anthropic(
        api_key="sk-ant-not-a-real-key",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=0,
    )
    return AnthropicAdapter(client, **kwargs)


def test_anthropic_parses_text_tokens_citations_and_search_count() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=ANTHROPIC_OK)

    response = anthropic_adapter(handler).complete(request_for())

    assert response.text == '{"identity_status": "CONFIRMED"}'
    assert (response.tokens_in, response.tokens_out) == (24_000, 3_100)
    assert response.searches_used == 4
    assert [c.url for c in response.citations] == [
        "https://www.sec.gov/Archives/edgar/data/1/x.htm"
    ]
    assert response.gateway is None
    assert response.search_engine == "anthropic_web_search"
    assert seen["body"]["system"] == "SYS"


def test_anthropic_sends_the_search_tool_with_its_ceiling_and_no_domain_exclusions() -> None:
    """#465 (2026-08-29): Anthropic sends the search tool with its ceiling and no domain filters."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=ANTHROPIC_OK)

    anthropic_adapter(handler).complete(request_for(max_searches=7))
    body = seen["body"]
    tool = body["tools"][0]
    assert tool["type"] == "web_search_20260209"
    assert tool["max_uses"] == 7, "the F3.14 ceiling reaches the provider"
    assert "blocked_domains" not in tool
    assert "exclude_domains" not in tool
    assert "include_domains" not in tool
    assert "blocked_domains" not in json.dumps(body)


def test_the_web_search_tool_version_is_configuration_not_a_constant() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=ANTHROPIC_OK)

    adapter = anthropic_adapter(handler, web_search_tool_type="web_search_20250305")
    adapter.complete(request_for())
    assert seen["body"]["tools"][0]["type"] == "web_search_20250305"


def test_anthropic_sends_no_tool_when_the_search_ceiling_is_zero() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=ANTHROPIC_OK)

    response = anthropic_adapter(handler).complete(request_for(max_searches=0))
    assert "tools" not in seen["body"]
    assert response.search_engine is None


def test_anthropic_refusal_becomes_llm_refused() -> None:
    body = dict(ANTHROPIC_OK, stop_reason="refusal", content=[])
    body["stop_details"] = {"type": "refusal", "category": "cyber", "explanation": "declined"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(LLMRefused) as caught:
        anthropic_adapter(handler).complete(request_for())
    assert caught.value.provider == "anthropic"
    assert "cyber" in caught.value.reason


def test_anthropic_empty_body_is_a_refusal_not_a_finding() -> None:
    """ "We got nothing back" must reach research as an operational outcome, never as
    evidence about the household (F3.13, Core rail 3)."""
    body = dict(ANTHROPIC_OK, content=[{"type": "text", "text": "   "}])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(LLMRefused, match="empty response"):
        anthropic_adapter(handler).complete(request_for())


@pytest.mark.parametrize("status", [429, 500, 529])
def test_anthropic_http_failures_become_llm_unavailable(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"type": "error", "error": {"message": "boom"}})

    with pytest.raises(LLMUnavailable, match=str(status)):
        anthropic_adapter(handler).complete(request_for())


def test_anthropic_connection_failure_becomes_llm_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    with pytest.raises(LLMUnavailable, match="transport"):
        anthropic_adapter(handler).complete(request_for())


def test_anthropic_timeout_has_a_typed_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fixture timeout", request=request)

    with pytest.raises(LLMTimeout, match="transport timeout"):
        anthropic_adapter(handler).complete(request_for())


# --------------------------------------------------------------------------------------
# Gemini
# --------------------------------------------------------------------------------------


GEMINI_OK = {
    "modelVersion": "gemini-2.5-pro",
    "candidates": [
        {
            "finishReason": "STOP",
            "content": {
                "role": "model",
                "parts": [{"text": '{"identity_status": "NOT_FOUND"}'}],
            },
            "groundingMetadata": {
                "webSearchQueries": ["jane doe brooklyn", "jane doe fintech"],
                "groundingChunks": [
                    {
                        "web": {
                            "uri": "https://projects.propublica.org/nonprofits/x",
                            "title": "ProPublica",
                        }
                    }
                ],
            },
        }
    ],
    "usageMetadata": {"promptTokenCount": 1_200, "candidatesTokenCount": 340},
}


def gemini_adapter(handler: Any) -> GeminiAdapter:
    from google.genai import Client, types

    client = Client(
        api_key="not-a-real-key",
        http_options=types.HttpOptions(
            httpx_client=httpx.Client(transport=httpx.MockTransport(handler))
        ),
    )
    return GeminiAdapter(client)


def test_gemini_parses_text_tokens_grounding_and_query_count() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=GEMINI_OK)

    response = gemini_adapter(handler).complete(request_for(model="gemini-2.5-pro"))

    assert response.text == '{"identity_status": "NOT_FOUND"}'
    assert (response.tokens_in, response.tokens_out) == (1_200, 340)
    assert response.searches_used == 2
    assert [c.url for c in response.citations] == ["https://projects.propublica.org/nonprofits/x"]
    assert response.search_engine == "google_search_grounding"
    assert response.gateway is None


def test_gemini_asks_for_search_grounding_and_never_for_domain_filters() -> None:
    """#465: Gemini search grounding carries no provider-side domain policy."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=GEMINI_OK)

    gemini_adapter(handler).complete(request_for(model="gemini-2.5-pro"))
    body = json.dumps(seen["body"])
    assert "googleSearch" in body
    assert "blocked_domains" not in body
    assert "exclude_domains" not in body
    assert "include_domains" not in body


def test_gemini_sends_no_grounding_tool_when_the_ceiling_is_zero() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=GEMINI_OK)

    response = gemini_adapter(handler).complete(request_for(model="gemini-2.5-pro", max_searches=0))
    assert "googleSearch" not in json.dumps(seen["body"])
    assert response.search_engine is None


def test_gemini_safety_finish_becomes_llm_refused() -> None:
    body = json.loads(json.dumps(GEMINI_OK))
    body["candidates"][0]["finishReason"] = "SAFETY"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(LLMRefused, match="SAFETY"):
        gemini_adapter(handler).complete(request_for(model="gemini-2.5-pro"))


def test_gemini_prompt_block_becomes_llm_refused() -> None:
    body = {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}, "candidates": []}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(LLMRefused, match="prompt blocked"):
        gemini_adapter(handler).complete(request_for(model="gemini-2.5-pro"))


def test_gemini_http_failure_becomes_llm_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "overloaded"}})

    with pytest.raises(LLMUnavailable):
        gemini_adapter(handler).complete(request_for(model="gemini-2.5-pro"))


# --------------------------------------------------------------------------------------
# Gateway (OpenRouter-shaped) — Tech open Q4a
# --------------------------------------------------------------------------------------


GATEWAY_OK = {
    "id": "gen-1",
    "model": "anthropic/claude-opus-5",
    "provider": "Anthropic",
    "choices": [
        {
            "finish_reason": "stop",
            "message": {
                "role": "assistant",
                "content": '{"identity_status": "CONFIRMED"}',
                "annotations": [
                    {
                        "type": "url_citation",
                        "url_citation": {
                            "url": "https://example.gov/quickfacts/larkspur",
                            "title": "QuickFacts",
                            "content": "…",
                            "start_index": 0,
                            "end_index": 12,
                        },
                    }
                ],
            },
        }
    ],
    "usage": {
        "prompt_tokens": 900,
        "completion_tokens": 210,
        "cost": 0.042,
        "cost_details": {
            # Native providers may include search fees in this aggregate. The component
            # split must use the direct prompt/completion rows, not this total.
            "upstream_inference_cost": 0.042,
            "upstream_inference_prompt_cost": 0.01,
            "upstream_inference_completions_cost": 0.02,
        },
        "server_tool_use": {"web_search_requests": 4},
    },
}


def gateway_adapter(handler: Any, **kwargs: Any) -> GatewayAdapter:
    return GatewayAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)),
        base_url="https://openrouter.test/api/v1",
        **kwargs,
    )


def test_gateway_reads_url_citation_annotations_and_the_reported_provider() -> None:
    """The whole point of Q4a: do standardized ``url_citation`` annotations come back,
    and which provider actually served the call (`13` §3)?"""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(200, json=GATEWAY_OK)

    response = gateway_adapter(handler).complete(request_for(model="anthropic/claude-opus-5"))
    assert response.citations[0].url.startswith("https://example.gov/")
    assert response.reported_provider == "Anthropic"
    assert response.gateway == "https://openrouter.test/api/v1"
    assert (response.tokens_in, response.tokens_out) == (900, 210)
    assert response.provider_generation_id == "gen-1"
    assert response.provider_reported_cost == Decimal("0.042")
    assert response.provider_input_cost == Decimal("0.01")
    assert response.provider_output_cost == Decimal("0.02")
    assert response.provider_tool_cost == Decimal("0.012")


def test_gateway_sends_configured_reasoning_effort_without_returning_the_trace() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=GATEWAY_OK)

    gateway_adapter(handler).complete(request_for(reasoning_effort="xhigh"))

    assert seen["body"]["reasoning"] == {"effort": "xhigh", "exclude": True}


def test_the_online_suffix_is_how_the_smoke_test_asks_for_native_search() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=GATEWAY_OK)

    gateway_adapter(handler).complete(
        request_for(model="google/gemini-2.5-pro"), use_online_suffix=True
    )
    assert seen["body"]["model"] == "google/gemini-2.5-pro:online"
    assert "plugins" not in seen["body"]


def test_without_the_suffix_the_web_server_tool_carries_the_ceiling() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=GATEWAY_OK)

    gateway_adapter(handler).complete(request_for(max_searches=9))
    assert seen["body"]["tools"] == [
        {
            "type": "openrouter:web_search",
            "parameters": {"engine": "native", "max_uses": 9},
        }
    ]
    assert "max_tool_calls" not in seen["body"]
    assert not seen["body"]["model"].endswith(":online")


def test_gateway_content_filter_becomes_llm_refused() -> None:
    body = json.loads(json.dumps(GATEWAY_OK))
    body["choices"][0]["finish_reason"] = "content_filter"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(LLMRefused, match="content_filter"):
        gateway_adapter(handler).complete(request_for())


def test_gateway_error_envelope_becomes_llm_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": {"message": "no endpoints found"}})

    with pytest.raises(LLMUnavailable, match="no endpoints"):
        gateway_adapter(handler).complete(request_for())


def test_gateway_http_failure_becomes_llm_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    with pytest.raises(LLMUnavailable, match="502"):
        gateway_adapter(handler).complete(request_for())


def test_gateway_timeout_has_a_typed_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fixture timeout", request=request)

    with pytest.raises(LLMTimeout, match="transport timeout"):
        gateway_adapter(handler).complete(request_for())


def test_gateway_payload_carries_no_domain_policy() -> None:
    """#465 (2026-08-29): Gateway request payload carries no domain exclusion parameters."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=GATEWAY_OK)

    gateway_adapter(handler).complete(request_for(max_searches=5))
    body = json.dumps(seen["body"])
    assert "blocked_domains" not in body
    assert "exclude_domains" not in body
    assert "include_domains" not in body
