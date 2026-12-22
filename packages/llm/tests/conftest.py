"""Shared fixtures, plus the ``live`` marker.

Registered here rather than in the root ``pyproject`` so the marker travels with the
package that owns it — no other component needs to know this one has a live lane.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from mip_contracts.enums import CallSite, TaskKind
from mip_contracts.errors import LLMRefused, LLMUnavailable
from mip_contracts.ids import ModelRef
from mip_contracts.research import ResearchTaskPayload
from mip_contracts.testing.golden import GOLDEN_RESEARCH_SEED
from mip_llm.prompts import RenderedPrompt
from mip_llm.providers.base import Citation, ProviderRequest, ProviderResponse
from mip_llm.settings import LLMConfig, build_llm_config

CONFIG_EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yaml"

PRODUCER = ModelRef("anthropic/claude-opus-5")
FALLBACK = ModelRef("anthropic/claude-sonnet-5")
REVIEWER = ModelRef("google/gemini-2.5-pro")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "live: hits a real provider. Skipped unless the relevant API key is exported "
        "(see packages/llm/README.md).",
    )


def has_key(*names: str) -> bool:
    return any(os.environ.get(name) for name in names)


class RecordingAdapter:
    """A provider adapter whose replies are handed in — the whole transport, faked.

    Scripted per call so the bounded-retry path can be exercised: reply 1 is malformed,
    reply 2 is valid, and the test asserts on how many calls it took.
    """

    def __init__(
        self,
        *,
        name: str = "anthropic",
        replies: list[Any] | None = None,
        tokens: tuple[int, int] = (1_000, 400),
    ) -> None:
        self.name = name
        self.replies = list(replies or [])
        self.tokens = tokens
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else ""
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, ProviderResponse):
            return reply
        return ProviderResponse(
            text=str(reply),
            tokens_in=self.tokens[0],
            tokens_out=self.tokens[1],
            searches_used=3,
            citations=(Citation(url="https://www.sec.gov/x", title="EDGAR"),),
            reported_model=request.model,
            search_engine="anthropic_web_search",
            reported_provider=self.name,
        )


@pytest.fixture
def mvp_config() -> LLMConfig:
    """The shipped example config, minus the file read."""
    return build_llm_config(
        {
            "routing": [
                {
                    "task": "research_r2",
                    "chain": [str(PRODUCER), str(FALLBACK)],
                    "search_backend": "provider_native",
                },
                {"task": "research_review", "chain": [str(REVIEWER)]},
            ],
            "limits": {"max_schema_retries": 2, "max_output_tokens": 16_000},
            "pricing": {
                str(PRODUCER): {
                    "input_per_mtok": "5.00",
                    "output_per_mtok": "25.00",
                    "per_search": "0.01",
                },
                str(FALLBACK): {
                    "input_per_mtok": "3.00",
                    "output_per_mtok": "15.00",
                },
                str(REVIEWER): {
                    "input_per_mtok": "1.25",
                    "output_per_mtok": "10.00",
                },
            },
        }
    )


@pytest.fixture
def r2_payload() -> ResearchTaskPayload:
    return ResearchTaskPayload(
        seed=GOLDEN_RESEARCH_SEED,
        call_site=CallSite.R2,
        prompt_version="12-v1",
        max_searches=25,
        max_tokens=60_000,
    )


@pytest.fixture
def prompt() -> RenderedPrompt:
    """Stands in for what ``research`` will hand over at step 5. ``llm`` owns no prompt
    content, so tests must supply it too."""
    return RenderedPrompt(
        system="[research owns the `12` §2 system prompt]",
        user="[research owns the `12` §3 user prompt]",
    )


def refusal(provider: str = "anthropic") -> LLMRefused:
    return LLMRefused(provider, "policy refusal (fixture)")


def outage(provider: str = "anthropic") -> LLMUnavailable:
    return LLMUnavailable(provider, "connection reset (fixture)")


__all__ = [
    "CONFIG_EXAMPLE",
    "FALLBACK",
    "PRODUCER",
    "REVIEWER",
    "RecordingAdapter",
    "TaskKind",
    "has_key",
    "outage",
    "refusal",
]
