"""Gemini direct adapter — Google Search grounding (`12` §5 tier 1, second seat).

Domain exclusion policy is retired per #465 (2026-08-29). Gemini requests search grounding
without domain inclusion or exclusion parameters.

Structured output is prompt-instructed and validated by ``llm``; ``response_schema`` is not
used because Gemini rejects it alongside Search grounding.
"""

from __future__ import annotations

from typing import Any

from google.genai import errors as genai_errors
from google.genai import types as genai_types

from mip_contracts.errors import LLMRefused, LLMUnavailable

from .base import Citation, ProviderRequest, ProviderResponse

#: ``finish_reason`` values that mean the model declined rather than answered.
_REFUSAL_FINISH_REASONS = frozenset(
    {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY", "RECITATION"}
)


class GeminiAdapter:
    """Wraps the official ``google-genai`` SDK. The client is injected so transport is
    testable without a key."""

    name = "google"

    def __init__(self, client: Any, *, search_engine: str = "google_search_grounding") -> None:
        self._client = client
        self.search_engine = search_engine

    @classmethod
    def from_key(
        cls,
        api_key: str,
        *,
        search_engine: str = "google_search_grounding",
        timeout_s: float = 600.0,
    ) -> GeminiAdapter:
        from google.genai import Client

        return cls(
            Client(
                api_key=api_key,
                # google-genai takes the request timeout in milliseconds.
                http_options=genai_types.HttpOptions(timeout=int(timeout_s * 1000)),
            ),
            search_engine=search_engine,
        )

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        config = genai_types.GenerateContentConfig(
            system_instruction=request.system or None,
            max_output_tokens=request.max_output_tokens,
            tools=(
                [genai_types.Tool(google_search=genai_types.GoogleSearch())]
                if request.max_searches > 0
                else None
            ),
        )
        try:
            response = self._client.models.generate_content(
                model=request.model, contents=request.user, config=config
            )
        except genai_errors.ClientError as exc:
            raise LLMUnavailable(self.name, f"client error: {exc}") from exc
        except genai_errors.ServerError as exc:
            raise LLMUnavailable(self.name, f"server error: {exc}") from exc
        except genai_errors.APIError as exc:  # pragma: no cover - SDK catch-all
            raise LLMUnavailable(self.name, str(exc)) from exc

        blocked = _prompt_block_reason(response)
        if blocked:
            raise LLMRefused(self.name, f"prompt blocked: {blocked}")

        candidate = _first_candidate(response)
        finish = _finish_reason(candidate)
        if finish in _REFUSAL_FINISH_REASONS:
            raise LLMRefused(self.name, f"policy refusal (finish_reason={finish})")

        text = _text_of(candidate)
        if not text.strip():
            raise LLMRefused(self.name, f"empty response (finish_reason={finish!r})")

        usage = getattr(response, "usage_metadata", None)
        return ProviderResponse(
            text=text,
            tokens_in=int(getattr(usage, "prompt_token_count", 0) or 0),
            tokens_out=int(getattr(usage, "candidates_token_count", 0) or 0),
            searches_used=_searches_used(candidate),
            citations=_citations_of(candidate),
            reported_model=str(getattr(response, "model_version", "") or request.model),
            gateway=None,
            search_engine=self.search_engine if request.max_searches > 0 else None,
            reported_provider=self.name,
        )


# -- response parsing --------------------------------------------------------------------


def _first_candidate(response: Any) -> Any:
    candidates = getattr(response, "candidates", None) or []
    return candidates[0] if candidates else None


def _prompt_block_reason(response: Any) -> str | None:
    feedback = getattr(response, "prompt_feedback", None)
    reason = getattr(feedback, "block_reason", None)
    return _enum_name(reason)


def _finish_reason(candidate: Any) -> str | None:
    return _enum_name(getattr(candidate, "finish_reason", None))


def _enum_name(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "name", value))


def _text_of(candidate: Any) -> str:
    content = getattr(candidate, "content", None)
    parts = getattr(content, "parts", None) or []
    return "\n".join(part.text for part in parts if getattr(part, "text", None))


def _grounding(candidate: Any) -> Any:
    return getattr(candidate, "grounding_metadata", None)


def _searches_used(candidate: Any) -> int:
    queries = getattr(_grounding(candidate), "web_search_queries", None) or []
    return len(queries)


def _citations_of(candidate: Any) -> tuple[Citation, ...]:
    chunks = getattr(_grounding(candidate), "grounding_chunks", None) or []
    found: list[Citation] = []
    seen: set[str] = set()
    for chunk in chunks:
        web = getattr(chunk, "web", None)
        url = getattr(web, "uri", None)
        if not isinstance(url, str) or not url or url in seen:
            continue
        seen.add(url)
        found.append(Citation(url=url, title=str(getattr(web, "title", "") or "")))
    return tuple(found)


__all__ = ["GeminiAdapter"]
