"""Authenticated OpenAI-compatible transport for private ``local/*`` routes.

The supported wire surface is intentionally only the chat-completions subset MIP uses.
Search tools, streaming, routing, fallback, and provider-specific extensions do not belong
in this adapter.
"""

from __future__ import annotations

from typing import Any

import httpx

from mip_contracts.errors import LLMPreDispatchFailure, LLMRefused, LLMTimeout, LLMUnavailable

from .base import ProviderRequest, ProviderResponse

_REFUSAL_FINISH_REASONS = frozenset({"content_filter"})


class LocalHTTPAdapter:
    """One authenticated ``/v1/chat/completions`` endpoint, with no search support."""

    name = "local-http"

    def __init__(self, client: httpx.Client, *, base_url: str) -> None:
        self._client = client
        self.base_url = base_url.rstrip("/")

    @classmethod
    def from_key(
        cls,
        api_key: str,
        *,
        base_url: str,
        timeout_s: float = 600.0,
    ) -> LocalHTTPAdapter:
        return cls(
            httpx.Client(
                timeout=timeout_s,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
            ),
            base_url=base_url,
        )

    @staticmethod
    def build_body(request: ProviderRequest) -> dict[str, Any]:
        if request.max_searches > 0:
            raise LLMPreDispatchFailure(
                LocalHTTPAdapter.name,
                "local HTTP completions do not support search",
            )
        messages: list[dict[str, str]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.user})
        return {
            "model": request.model,
            "messages": messages,
            "max_tokens": request.max_output_tokens,
        }

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        body = self.build_body(request)
        if request.cancellation_check is not None:
            request.cancellation_check()
        try:
            response = self._client.post(
                f"{self.base_url}/chat/completions",
                json=body,
                timeout=request.timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise LLMTimeout(self.name, f"transport: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailable(self.name, f"transport: {type(exc).__name__}") from exc

        if response.status_code >= 400:
            raise LLMUnavailable(self.name, f"HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise LLMUnavailable(self.name, "response body was not JSON") from exc
        if not isinstance(payload, dict):
            raise LLMUnavailable(self.name, "response body was not an object")
        if isinstance(payload.get("error"), dict):
            raise LLMUnavailable(self.name, "server returned an error response")

        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMRefused(self.name, "local HTTP server returned no choices")
        choice = choices[0]
        finish = choice.get("finish_reason")
        if finish in _REFUSAL_FINISH_REASONS:
            raise LLMRefused(self.name, f"policy refusal (finish_reason={finish})")
        message = choice.get("message")
        text = message.get("content") if isinstance(message, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise LLMRefused(self.name, f"empty response (finish_reason={finish!r})")

        usage = payload.get("usage")
        if not isinstance(usage, dict):
            raise LLMUnavailable(self.name, "response contained no token usage")
        tokens_in = usage.get("prompt_tokens")
        tokens_out = usage.get("completion_tokens")
        if (
            not isinstance(tokens_in, int)
            or isinstance(tokens_in, bool)
            or tokens_in < 0
            or not isinstance(tokens_out, int)
            or isinstance(tokens_out, bool)
            or tokens_out < 0
        ):
            raise LLMUnavailable(self.name, "response contained invalid token usage")
        reported_model = payload.get("model")
        if not isinstance(reported_model, str) or not reported_model:
            raise LLMUnavailable(self.name, "response contained no reported model")

        return ProviderResponse(
            text=text,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            reported_model=reported_model,
            gateway=self.name,
            reported_provider=self.name,
            provider_generation_id=(str(payload["id"]) if payload.get("id") else None),
        )


__all__ = ["LocalHTTPAdapter"]
