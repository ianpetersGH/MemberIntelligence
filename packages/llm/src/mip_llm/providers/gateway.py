"""Gateway adapter (OpenRouter-shaped) — the other half of Tech open Q4a.

`13` §3: a gateway collapses the `12` §5 chain into "one client with one key, one bill, one
log, and per-model fallback declared in a single ``models: [...]`` array", *if* provider-
native search survives the hop. The docs say it does; the live ``supported_parameters``
list is ambiguous. That question is settled empirically by
:func:`mip_llm.live.gateway_smoke_test`, which drives this adapter.

Raw ``httpx`` rather than an SDK, because the surface is one POST and the interesting part
is the ``url_citation`` annotation shape we are testing for.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import httpx

from mip_contracts.errors import LLMRefused, LLMTimeout, LLMUnavailable
from mip_contracts.ids import Money

from .base import Citation, ProviderRequest, ProviderResponse, ProviderResponseError

_REFUSAL_FINISH_REASONS = frozenset({"content_filter"})


class GatewayAdapter:
    """One key, one bill, one log — behind the same :class:`ProviderAdapter` interface."""

    name = "gateway"

    def __init__(
        self,
        client: httpx.Client,
        *,
        base_url: str = "https://openrouter.ai/api/v1",
        online_suffix: str = ":online",
        search_engine: str = "gateway_server_tool",
    ) -> None:
        self._client = client
        self.base_url = base_url.rstrip("/")
        self.online_suffix = online_suffix
        self.search_engine = search_engine

    @classmethod
    def from_key(
        cls,
        api_key: str,
        *,
        base_url: str = "https://openrouter.ai/api/v1",
        online_suffix: str = ":online",
        referer: str | None = None,
        title: str | None = None,
        timeout_s: float = 600.0,
    ) -> GatewayAdapter:
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        if referer:
            headers["HTTP-Referer"] = referer
        if title:
            headers["X-Title"] = title
        return cls(
            httpx.Client(timeout=timeout_s, headers=headers),
            base_url=base_url,
            online_suffix=online_suffix,
        )

    # -- request ------------------------------------------------------------------------

    def build_body(
        self, request: ProviderRequest, *, use_online_suffix: bool = False
    ) -> dict[str, Any]:
        model = request.model
        if use_online_suffix and request.max_searches > 0:
            model = f"{model}{self.online_suffix}"

        messages: list[dict[str, str]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.user})

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": request.max_output_tokens,
        }
        if request.reasoning_effort is not None:
            body["reasoning"] = {
                "effort": request.reasoning_effort,
                "exclude": request.exclude_reasoning,
            }
        if request.max_searches > 0 and not use_online_suffix:
            # OpenRouter's server tool exposes actual query count in usage telemetry. The
            # deprecated web plugin exposed only result citations, which made Anthropic
            # search look like a real zero and conflated retrieval with provenance.
            body["tools"] = [
                {
                    "type": "openrouter:web_search",
                    "parameters": {
                        "engine": "native",
                        "max_uses": request.max_searches,
                    },
                }
            ]
        return body

    def complete(
        self, request: ProviderRequest, *, use_online_suffix: bool = False
    ) -> ProviderResponse:
        body = self.build_body(request, use_online_suffix=use_online_suffix)
        try:
            response = self._client.post(
                f"{self.base_url}/chat/completions", json=body, timeout=request.timeout_s
            )
        except httpx.TimeoutException as exc:
            raise LLMTimeout(self.name, "transport timeout") from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailable(self.name, f"transport: {exc}") from exc

        if response.status_code >= 400:
            raise LLMUnavailable(self.name, f"HTTP {response.status_code}: {response.text[:500]}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise LLMUnavailable(self.name, "response body was not JSON") from exc

        if isinstance(payload.get("error"), dict):
            raise LLMUnavailable(self.name, str(payload["error"].get("message", payload["error"])))

        choices = payload.get("choices") or []
        if not choices:
            raise LLMRefused(self.name, "gateway returned no choices")
        choice = choices[0]
        finish = choice.get("finish_reason") or choice.get("native_finish_reason")
        if finish in _REFUSAL_FINISH_REASONS:
            raise LLMRefused(self.name, f"policy refusal (finish_reason={finish})")

        message = choice.get("message") or {}
        text = message.get("content") or ""
        if not isinstance(text, str) or not text.strip():
            raise LLMRefused(self.name, f"empty response (finish_reason={finish!r})")

        usage = payload.get("usage") or {}
        citations = _citations_of(message)
        reported_cost = Money(str(usage["cost"])) if usage.get("cost") is not None else None
        cost_details = usage.get("cost_details") or {}
        input_cost = _money(cost_details.get("upstream_inference_prompt_cost"))
        output_cost = _money(cost_details.get("upstream_inference_completions_cost"))
        tool_cost = (
            Money(max(Money(0), reported_cost - input_cost - output_cost))
            if reported_cost is not None and input_cost is not None and output_cost is not None
            else None
        )
        response_metadata = ProviderResponse(
            text=text,
            tokens_in=int(usage.get("prompt_tokens") or 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
            citations=citations,
            reported_model=str(payload.get("model") or request.model),
            gateway=self.base_url,
            search_engine=self.search_engine if request.max_searches > 0 else None,
            reported_provider=payload.get("provider"),
            provider_generation_id=(str(payload["id"]) if payload.get("id") else None),
            provider_reported_cost=reported_cost,
            provider_input_cost=input_cost,
            provider_output_cost=output_cost,
            provider_tool_cost=tool_cost,
        )
        try:
            searches_used, telemetry_source = _search_telemetry(
                usage, requested=request.max_searches
            )
        except LLMUnavailable as exc:
            # Search telemetry is required for provider-native calls, but its absence must
            # not erase billing metadata from a response that may already have incurred a
            # charge. The service records this as an unknown outcome and does not retry it.
            raise ProviderResponseError(self.name, exc.detail, response=response_metadata) from exc
        return replace(
            response_metadata,
            searches_used=searches_used,
            search_telemetry_source=telemetry_source,
        )


def _money(value: Any) -> Money | None:
    return Money(str(value)) if value is not None else None


def _citations_of(message: dict[str, Any]) -> tuple[Citation, ...]:
    """The standardized ``url_citation`` annotations — the thing Q4a is actually asking
    about (`13` §3)."""
    found: list[Citation] = []
    seen: set[str] = set()
    for annotation in message.get("annotations") or []:
        if not isinstance(annotation, dict) or annotation.get("type") != "url_citation":
            continue
        cite = annotation.get("url_citation") or {}
        url = cite.get("url")
        if not isinstance(url, str) or not url or url in seen:
            continue
        seen.add(url)
        found.append(
            Citation(
                url=url,
                title=str(cite.get("title") or ""),
                snippet=str(cite.get("content") or "")[:500],
            )
        )
    return tuple(found)


def _search_telemetry(usage: dict[str, Any], *, requested: int) -> tuple[int, str | None]:
    if requested <= 0:
        return 0, None
    # The guide documents ``server_tool_use`` while live Chat Completions and
    # Responses payloads currently emit ``server_tool_use_details``. Accept both.
    server_tool_use = usage.get("server_tool_use_details") or usage.get("server_tool_use")
    if not isinstance(server_tool_use, dict):
        raise LLMUnavailable(
            "gateway",
            "provider_native search returned no server_tool_use telemetry; zero is not measurable",
        )
    count = server_tool_use.get("web_search_requests")
    if not isinstance(count, int) or count <= 0:
        raise LLMUnavailable(
            "gateway",
            "provider_native search returned no positive web_search_requests telemetry",
        )
    source = (
        "usage.server_tool_use_details.web_search_requests"
        if usage.get("server_tool_use_details") is server_tool_use
        else "usage.server_tool_use.web_search_requests"
    )
    return count, source


__all__ = ["GatewayAdapter"]
