"""``llm`` — the LLMService (Architecture B.3).

**Depth: REAL, but narrow** (MVP §2 through Phase 4.4).
:meth:`MipLLMService.complete` serves only the explicitly audited task kinds in
``SERVED_TASK_KINDS``; Phase 4.4 adds ``research_r2_panel`` with a typed, search-free
synthesis mode.

``light_score`` (Phase 2 step 2.7) is the Stage-1 screen: a cheap, batched, config-named
model reading *resolved factors only*. It arrives through the existing gateway, which is
what keeps the local Ollama lane (Tech §1 hardware note) a one-line config swap rather than
a second code path — the model id and its base URL are config, here as everywhere.

The component owns routing, structured output, cost and the load-time review-policy
assertion. It owns **no prompt content** and makes no decision about *when* to call:
producers own their prompts (``research`` owns the `12` prompts, ``gates`` owns the review
rubric) and hand them in.

Review qualification has a schema-level home in :class:`mip_contracts.config.AppConfig`.
This module exposes the loader-facing assertion so independently loaded LLM settings apply
the same declared policy.
"""

from __future__ import annotations

from typing import Any, TypeVar

from pydantic import BaseModel

from mip_contracts.config import ReviewPolicyConfig, RoutingTable
from mip_contracts.enums import TaskKind
from mip_contracts.errors import NotInMVP
from mip_contracts.ids import ModelRef, Money, SearchBackendRef
from mip_contracts.llm import CostReport, SearchResults

from .calllog import CallLogSink, MemoryCallLog, sink_for_store
from .prompts import PromptRenderer, RenderedPrompt
from .providers import (
    AnthropicAdapter,
    CodexCliAdapter,
    GatewayAdapter,
    GeminiAdapter,
    LocalHTTPAdapter,
    ProviderAdapter,
    ProviderRequest,
    ProviderResponse,
)
from .service import (
    MVP_TASK_KINDS,
    RESEARCH_PRODUCER_TASKS,
    SERVED_TASK_KINDS,
    MipLLMService,
)
from .settings import (
    LLMConfig,
    LLMExecutionConfig,
    LocalHTTPConfig,
    ModelReasoning,
    ProviderSecrets,
    build_llm_config,
    load_llm_config,
)

T = TypeVar("T", bound=BaseModel)

_ARRIVES = "MVP step 2 (llm)"


def assert_review_policies_valid(
    routing: RoutingTable,
    review: ReviewPolicyConfig,
    *,
    local_execution: bool = False,
) -> None:
    """Raise the typed refusal when the configured review policies are unqualified."""
    from mip_contracts.config import assert_review_policies_valid as validate

    validate(routing, review, local_execution=local_execution)


def assert_no_self_grading(routing: RoutingTable) -> None:
    """Deprecated compatibility alias; use :func:`assert_review_policies_valid` instead."""
    assert_review_policies_valid(routing, ReviewPolicyConfig())


class StubLLMService:
    """A contract-conformant no-op.

    Retained past step 2 on purpose: it is what other components' unit tests use when they
    need an ``LLMService``-shaped object and no behaviour at all. For behaviour without a
    provider, use ``mip_contracts.testing.FakeLLMService``.
    """

    def complete(
        self,
        task: TaskKind,
        payload: BaseModel,
        schema: type[T],
        *,
        model: ModelRef | None = None,
        prompt: Any | None = None,
    ) -> T:
        del model, prompt
        raise NotInMVP(f"llm.complete({task})", _ARRIVES)

    def search(self, query: str, backend: SearchBackendRef) -> SearchResults:
        raise NotInMVP("llm.search", _ARRIVES)

    def cost_report(self) -> CostReport:
        return CostReport(calls=[], total_cost=Money(0))


__all__ = [
    "MVP_TASK_KINDS",
    "RESEARCH_PRODUCER_TASKS",
    "SERVED_TASK_KINDS",
    "AnthropicAdapter",
    "CodexCliAdapter",
    "CallLogSink",
    "GatewayAdapter",
    "GeminiAdapter",
    "LLMConfig",
    "LLMExecutionConfig",
    "LocalHTTPAdapter",
    "LocalHTTPConfig",
    "MemoryCallLog",
    "ModelReasoning",
    "MipLLMService",
    "PromptRenderer",
    "ProviderAdapter",
    "ProviderRequest",
    "ProviderResponse",
    "ProviderSecrets",
    "RenderedPrompt",
    "StubLLMService",
    "assert_no_self_grading",
    "assert_review_policies_valid",
    "build_llm_config",
    "load_llm_config",
    "sink_for_store",
]
