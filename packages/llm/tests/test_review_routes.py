"""The real LLM service exposes configured routes and names timeout call-log rows."""

from __future__ import annotations

import pytest

from mip_contracts.enums import TaskKind
from mip_contracts.errors import LLMProviderOutcomeUnknown
from mip_contracts.llm import RoutedLLMService
from mip_contracts.research import ResearchOutput
from mip_llm import MipLLMService


class TimeoutAdapter:
    name = "anthropic"

    def complete(self, request):
        raise TimeoutError("fixture timeout")


def test_route_extension_returns_the_configured_chain(mvp_config) -> None:
    service = MipLLMService(mvp_config, adapters={})

    assert isinstance(service, RoutedLLMService)
    assert service.route_for(TaskKind.research_review) == mvp_config.chain_for(
        TaskKind.research_review
    )
    assert service.is_local_only() is False


def test_timeout_call_log_uses_the_distinct_timeout_code(mvp_config, r2_payload, prompt) -> None:
    adapter = TimeoutAdapter()
    service = MipLLMService(mvp_config, adapters={"anthropic": adapter})

    with pytest.raises(LLMProviderOutcomeUnknown):
        service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)

    entry = service.cost_report().calls[-1]
    assert str(entry.model) == "anthropic/claude-opus-5"
    assert entry.error_code == "timeout"
