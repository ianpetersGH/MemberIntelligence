"""The deliberately narrow OpenAI-compatible private-network transport (#573)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from mip_contracts.enums import TaskKind
from mip_contracts.errors import (
    ConfigError,
    EvaluationCancellationRequested,
    LLMPreDispatchFailure,
    LLMRefused,
    LLMTimeout,
    LLMUnavailable,
)
from mip_contracts.ids import ModelRef
from mip_contracts.research import ResearchOutput, ResearchTaskPayload
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_llm import MipLLMService
from mip_llm.prompts import RenderedPrompt
from mip_llm.providers import LocalHTTPAdapter, ProviderRequest, ProviderResponse
from mip_llm.settings import build_llm_config

LOCAL_MODEL = ModelRef("local/fixture-model-id")
REMOTE_MODEL = ModelRef("google/fixture-review-model")
BASE_URL = "https://inference.example.test/v1"
CONFIRMED = json.dumps(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)


def _request(**changes: Any) -> ProviderRequest:
    values: dict[str, Any] = {
        "model": "fixture-model-id",
        "system": "system instructions",
        "user": "typed task body",
        "max_output_tokens": 321,
        "timeout_s": 17.5,
    }
    values.update(changes)
    return ProviderRequest(**values)


def _response(text: str = CONFIRMED) -> dict[str, Any]:
    return {
        "id": "completion-fixture-1",
        "model": "fixture-model-id",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 123, "completion_tokens": 45, "total_tokens": 168},
    }


def test_exact_chat_completions_request_and_response_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url == f"{BASE_URL}/chat/completions"
        assert request.headers["authorization"] == "Bearer fixture-credential"
        assert json.loads(request.content) == {
            "model": "fixture-model-id",
            "messages": [
                {"role": "system", "content": "system instructions"},
                {"role": "user", "content": "typed task body"},
            ],
            "max_tokens": 321,
        }
        assert request.extensions["timeout"] == {
            "connect": 17.5,
            "read": 17.5,
            "write": 17.5,
            "pool": 17.5,
        }
        return httpx.Response(200, json=_response())

    def client_factory(*, timeout: float, headers: dict[str, str]) -> httpx.Client:
        assert timeout == 29.0
        return real_client(transport=httpx.MockTransport(handler), headers=headers)

    monkeypatch.setattr("mip_llm.providers.local_http.httpx.Client", client_factory)
    adapter = LocalHTTPAdapter.from_key("fixture-credential", base_url=BASE_URL, timeout_s=29.0)
    response = adapter.complete(_request())

    assert len(seen) == 1
    assert response == ProviderResponse(
        text=CONFIRMED,
        tokens_in=123,
        tokens_out=45,
        reported_model="fixture-model-id",
        gateway="local-http",
        reported_provider="local-http",
        provider_generation_id="completion-fixture-1",
    )
    assert BASE_URL not in repr(response)
    assert "inference.example.test" not in repr(response)


def test_search_is_rejected_before_the_http_transport_is_called() -> None:
    dispatched = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal dispatched
        dispatched = True
        return httpx.Response(200, json=_response())

    adapter = LocalHTTPAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)), base_url=BASE_URL
    )
    with pytest.raises(LLMPreDispatchFailure, match="do not support search"):
        adapter.complete(_request(max_searches=1))
    assert dispatched is False


def test_cancellation_is_checked_before_the_http_transport_is_called() -> None:
    dispatched = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal dispatched
        dispatched = True
        return httpx.Response(200, json=_response())

    def cancel() -> None:
        raise EvaluationCancellationRequested("fixture cancellation")

    adapter = LocalHTTPAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)), base_url=BASE_URL
    )
    with pytest.raises(EvaluationCancellationRequested):
        adapter.complete(_request(cancellation_check=cancel))
    assert dispatched is False


def test_transport_and_http_failures_are_sanitized() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fixture secret must not escape", request=request)

    timeout_adapter = LocalHTTPAdapter(
        httpx.Client(transport=httpx.MockTransport(timeout_handler)), base_url=BASE_URL
    )
    with pytest.raises(LLMTimeout) as timeout:
        timeout_adapter.complete(_request())
    assert "fixture secret" not in str(timeout.value)
    assert "ReadTimeout" in str(timeout.value)

    error_adapter = LocalHTTPAdapter(
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    500, text="private server output must not escape", request=request
                )
            )
        ),
        base_url=BASE_URL,
    )
    with pytest.raises(LLMUnavailable) as http_error:
        error_adapter.complete(_request())
    assert "private server output" not in str(http_error.value)
    assert "HTTP 500" in str(http_error.value)


@pytest.mark.parametrize(
    ("payload", "error", "detail"),
    [
        ({"choices": []}, LLMRefused, "no choices"),
        (
            {
                "model": "fixture-model-id",
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            },
            LLMUnavailable,
            "token usage",
        ),
        (
            {
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
            LLMUnavailable,
            "reported model",
        ),
    ],
)
def test_incomplete_response_envelopes_fail_closed(
    payload: dict[str, Any], error: type[Exception], detail: str
) -> None:
    adapter = LocalHTTPAdapter(
        httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
        ),
        base_url=BASE_URL,
    )
    with pytest.raises(error, match=detail):
        adapter.complete(_request())


class _ReviewRequest(BaseModel):
    run_id: str


class _Verdict(BaseModel):
    passed: bool


class _RecordingAdapter:
    def __init__(self, name: str, reply: str) -> None:
        self.name = name
        self.reply = reply
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        return ProviderResponse(
            text=self.reply,
            tokens_in=10,
            tokens_out=5,
            reported_model=request.model,
            gateway=(
                "local-http" if self.name == "local-http" else "https://gateway.example.test/v1"
            ),
        )


def _coexisting_config(*, local_enabled: bool = True) -> Any:
    return build_llm_config(
        {
            "routing": [
                {"task": "research_r2", "chain": [str(LOCAL_MODEL)]},
                {"task": "research_review", "chain": [str(REMOTE_MODEL)]},
            ],
            "local_http": (
                {"enabled": True, "base_url": BASE_URL} if local_enabled else {"enabled": False}
            ),
            "gateway": {"enabled": True, "base_url": "https://gateway.example.test/v1"},
            "limits": {"max_schema_retries": 0},
            "pricing": {str(LOCAL_MODEL): {}, str(REMOTE_MODEL): {}},
        }
    )


def test_local_and_gateway_routes_coexist_and_keep_their_model_ids(
    r2_payload: ResearchTaskPayload,
) -> None:
    local = _RecordingAdapter("local-http", CONFIRMED)
    gateway = _RecordingAdapter("gateway", '{"passed": true}')
    service = MipLLMService(_coexisting_config(), adapters={"local": local, "gateway": gateway})
    prompt = RenderedPrompt(system="system", user="user")

    service.complete(
        TaskKind.research_r2,
        r2_payload.model_copy(update={"max_searches": 0}),
        ResearchOutput,
        prompt=prompt,
    )
    service.complete(
        TaskKind.research_review,
        _ReviewRequest(run_id="run-fixture"),
        _Verdict,
        prompt=prompt,
    )

    assert [request.model for request in local.requests] == ["fixture-model-id"]
    assert [request.model for request in gateway.requests] == [str(REMOTE_MODEL)]
    assert [entry.model for entry in service.cost_report().calls] == [LOCAL_MODEL, REMOTE_MODEL]
    local_entry = service.cost_report().calls[0]
    assert local_entry.gateway == "local-http"
    assert BASE_URL not in local_entry.model_dump_json()
    assert "inference.example.test" not in local_entry.model_dump_json()


def test_service_local_search_failure_is_logged_as_pre_dispatch(
    r2_payload: ResearchTaskPayload,
) -> None:
    dispatched = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal dispatched
        dispatched = True
        return httpx.Response(200, json=_response())

    local = LocalHTTPAdapter(
        httpx.Client(transport=httpx.MockTransport(handler)), base_url=BASE_URL
    )
    service = MipLLMService(_coexisting_config(), adapters={"local": local})
    with pytest.raises(LLMPreDispatchFailure, match="do not support search"):
        service.complete(
            TaskKind.research_r2,
            r2_payload,
            ResearchOutput,
            prompt=RenderedPrompt(system="system", user="user"),
        )

    assert dispatched is False
    entry = service.cost_report().calls[0]
    assert entry.outcome == "pre_dispatch_failed"
    assert entry.gateway == "local-http"
    assert BASE_URL not in entry.model_dump_json()
    assert "inference.example.test" not in entry.model_dump_json()


@pytest.mark.parametrize(
    ("local_enabled", "detail"),
    [(False, "local_http.enabled"), (True, "local HTTP adapter")],
)
def test_unavailable_local_route_never_falls_through_to_the_gateway(
    r2_payload: ResearchTaskPayload,
    local_enabled: bool,
    detail: str,
) -> None:
    config = _coexisting_config(local_enabled=local_enabled)
    gateway = _RecordingAdapter("gateway", CONFIRMED)
    service = MipLLMService(config, adapters={"gateway": gateway})

    with pytest.raises(ConfigError, match=detail):
        service.complete(
            TaskKind.research_r2,
            r2_payload.model_copy(update={"max_searches": 0}),
            ResearchOutput,
            prompt=RenderedPrompt(system="system", user="user"),
        )

    assert gateway.requests == []
