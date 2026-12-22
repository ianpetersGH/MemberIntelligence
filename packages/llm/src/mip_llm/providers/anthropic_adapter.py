"""Anthropic direct adapter — the `12` §5 tier-1 producer, with the web-search tool.

`13` §4: Anthropic is "the only one of the three that gives you cited research *and*
enforced structured output in the same call", which is why it is tier 1 in `12` §5 rather
than a stylistic preference.

Two deliberate choices:

* **No provider-side JSON mode.** Structured output is prompt-instructed and then validated
  by ``llm`` with bounded retry, exactly as Tech §6 specifies. Provider JSON modes are
  model-generation dependent and several are mutually exclusive with citations; the
  validator is the rail either way, so betting on the knob buys nothing.
* **No domain exclusion sent.** Domain exclusion policy is retired per #465 (2026-08-29);
  requests do not send blocked_domains, exclude_domains, or include_domains.
"""

from __future__ import annotations

from typing import Any

import anthropic

from mip_contracts.errors import LLMRefused, LLMTimeout, LLMUnavailable

from .base import Citation, ProviderRequest, ProviderResponse

#: ``stop_reason`` values that mean the model declined, not that it answered badly.
_REFUSAL_STOP_REASONS = frozenset({"refusal"})


class AnthropicAdapter:
    """Wraps the official ``anthropic`` SDK. The client is injected so transport is
    testable without a key."""

    name = "anthropic"

    def __init__(
        self,
        client: Any,
        *,
        web_search_tool_type: str = "web_search_20260209",
        search_engine: str = "anthropic_web_search",
    ) -> None:
        self._client = client
        self.web_search_tool_type = web_search_tool_type
        self.search_engine = search_engine

    @classmethod
    def from_key(
        cls,
        api_key: str,
        *,
        web_search_tool_type: str = "web_search_20260209",
        search_engine: str = "anthropic_web_search",
        timeout_s: float = 600.0,
        base_url: str | None = None,
    ) -> AnthropicAdapter:
        kwargs: dict[str, Any] = {"api_key": api_key, "timeout": timeout_s, "max_retries": 2}
        if base_url:
            kwargs["base_url"] = base_url
        return cls(
            anthropic.Anthropic(**kwargs),
            web_search_tool_type=web_search_tool_type,
            search_engine=search_engine,
        )

    # -- request ------------------------------------------------------------------------

    def _tools(self, request: ProviderRequest) -> list[dict[str, Any]]:
        if request.max_searches <= 0:
            return []
        return [
            {
                "type": self.web_search_tool_type,
                "name": "web_search",
                "max_uses": request.max_searches,
            }
        ]

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        kwargs: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_output_tokens,
            "messages": [{"role": "user", "content": request.user}],
        }
        if request.system:
            kwargs["system"] = request.system
        tools = self._tools(request)
        if tools:
            kwargs["tools"] = tools

        try:
            message = self._client.messages.create(**kwargs)
        except anthropic.APITimeoutError as exc:
            raise LLMTimeout(self.name, "transport timeout") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMUnavailable(self.name, f"transport: {exc}") from exc
        except anthropic.APIStatusError as exc:
            raise LLMUnavailable(self.name, f"HTTP {exc.status_code}: {exc}") from exc
        except anthropic.APIError as exc:  # pragma: no cover - SDK catch-all
            raise LLMUnavailable(self.name, str(exc)) from exc

        stop_reason = getattr(message, "stop_reason", None)
        if stop_reason in _REFUSAL_STOP_REASONS:
            raise LLMRefused(self.name, _refusal_detail(message))

        text = _text_of(message)
        if not text.strip():
            # An empty body with no refusal marker is still nothing to validate. Treat it
            # as a refusal so the caller's routing chain advances (F3.13) rather than
            # burning the bounded retry budget on a model that said nothing.
            raise LLMRefused(self.name, f"empty response (stop_reason={stop_reason!r})")

        usage = getattr(message, "usage", None)
        return ProviderResponse(
            text=text,
            tokens_in=int(getattr(usage, "input_tokens", 0) or 0),
            tokens_out=int(getattr(usage, "output_tokens", 0) or 0),
            searches_used=_searches_used(message),
            citations=_citations_of(message),
            reported_model=str(getattr(message, "model", request.model)),
            gateway=None,
            search_engine=self.search_engine if request.max_searches > 0 else None,
            reported_provider=self.name,
        )


# -- response parsing --------------------------------------------------------------------


def _blocks(message: Any) -> list[Any]:
    content = getattr(message, "content", None) or []
    return list(content)


def _text_of(message: Any) -> str:
    parts = [
        block.text
        for block in _blocks(message)
        if getattr(block, "type", None) == "text" and getattr(block, "text", None)
    ]
    return "\n".join(parts)


def _refusal_detail(message: Any) -> str:
    details = getattr(message, "stop_details", None)
    category = getattr(details, "category", None)
    explanation = getattr(details, "explanation", None)
    if category or explanation:
        return f"policy refusal ({category or 'uncategorised'}): {explanation or ''}".strip()
    return "policy refusal"


def _searches_used(message: Any) -> int:
    usage = getattr(message, "usage", None)
    server_tool_use = getattr(usage, "server_tool_use", None)
    reported = getattr(server_tool_use, "web_search_requests", None)
    if isinstance(reported, int):
        return reported
    return sum(
        1
        for block in _blocks(message)
        if getattr(block, "type", None) == "server_tool_use"
        and getattr(block, "name", None) == "web_search"
    )


def _citations_of(message: Any) -> tuple[Citation, ...]:
    found: list[Citation] = []
    seen: set[str] = set()

    def add(url: Any, title: Any = "", snippet: Any = "") -> None:
        if not isinstance(url, str) or not url or url in seen:
            return
        seen.add(url)
        found.append(Citation(url=url, title=str(title or ""), snippet=str(snippet or "")[:500]))

    for block in _blocks(message):
        kind = getattr(block, "type", None)
        if kind == "web_search_tool_result":
            results = getattr(block, "content", None)
            if isinstance(results, list):
                for result in results:
                    add(
                        getattr(result, "url", None),
                        getattr(result, "title", ""),
                        getattr(result, "encrypted_content", ""),
                    )
        elif kind == "text":
            for citation in getattr(block, "citations", None) or []:
                add(
                    getattr(citation, "url", None),
                    getattr(citation, "title", ""),
                    getattr(citation, "cited_text", ""),
                )
    return tuple(found)


__all__ = ["AnthropicAdapter"]
