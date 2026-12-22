"""Production composition injects, but never synthesizes, reviewer routes."""

from __future__ import annotations

import json
from typing import Any

from mip_contracts.config import AppConfig, RoutingEntry, RoutingTable
from mip_contracts.enums import ReviewState, TaskKind
from mip_contracts.errors import LLMTimeout, LLMUnavailable
from mip_contracts.render_review import ReviewFailureClass
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_gates import ReviewGates
from mip_llm import MipLLMService
from mip_llm.providers.base import ProviderRequest, ProviderResponse
from mip_llm.settings import build_llm_config
from mip_orchestrator.composition import _build_gates
from mip_research import ResearchPass

PRIMARY = "openai/review-primary"
ALTERNATE = "google/review-alternate"
PRODUCER = "anthropic/research-producer"


class _CapturingGate:
    def __init__(self, llm, *, config, reviewer_routes) -> None:
        self.llm = llm
        self.config = config
        self.reviewer_routes = reviewer_routes


class _ScriptedAdapter:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return ProviderResponse(text=str(reply), reported_model=request.model)


def _configs(*, schema_retries: int = 0) -> tuple[AppConfig, Any]:
    entries = (
        RoutingEntry(task=TaskKind.research_r2, chain=[PRODUCER]),
        RoutingEntry(task=TaskKind.research_review, chain=[PRIMARY, ALTERNATE]),
    )
    routing = RoutingTable(entries=entries)
    app_config = AppConfig(routing=routing)
    llm_config = build_llm_config(
        {
            "routing": [entry.model_dump(mode="json") for entry in entries],
            "limits": {"max_schema_retries": schema_retries},
            "pricing": {model: {} for model in (PRODUCER, PRIMARY, ALTERNATE)},
        }
    )
    return app_config, llm_config


def test_production_gate_factory_passes_only_the_configured_reviewer_chains() -> None:
    routing = RoutingTable(
        entries=(
            RoutingEntry(task=TaskKind.research_review, chain=["codex/research-review"]),
            RoutingEntry(task=TaskKind.render_review, chain=["codex/render-review"]),
            RoutingEntry(task=TaskKind.research_r2, chain=["openai/producer"]),
        )
    )
    config = AppConfig().model_copy(update={"routing": routing})

    gate = _build_gates(_CapturingGate, object(), config)

    assert {task: tuple(map(str, route)) for task, route in gate.reviewer_routes.items()} == {
        TaskKind.research_review: ("codex/research-review",),
        TaskKind.render_review: ("codex/render-review",),
    }


def test_production_research_route_preserves_one_attempt_per_provider_call() -> None:
    app_config, llm_config = _configs()
    primary = _ScriptedAdapter(LLMUnavailable("openai", "fixture outage"))
    alternate = _ScriptedAdapter(json.dumps({"findings": []}))
    llm = MipLLMService(llm_config, adapters={"openai": primary, "google": alternate})
    gates = _build_gates(ReviewGates, llm, app_config)
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record

    verdict = gates.review_research(run, run.claims)

    calls = llm.cost_report().calls
    assert verdict.passed and verdict.reviewer_model == ALTERNATE
    assert [str(call.model) for call in calls] == [PRIMARY, ALTERNATE]
    assert gates.last_research_review is not None
    attempts = gates.last_research_review.attempts
    assert verdict.attempts == attempts
    assert [attempt.outcome for attempt in attempts] == ["failed", "passed"]
    assert [attempt.provider_call_id for attempt in attempts] == [
        call.provider_call_id for call in calls
    ]


def test_production_research_rejection_persists_truthful_aligned_history() -> None:
    app_config, llm_config = _configs()
    primary = _ScriptedAdapter(
        json.dumps(
            {
                "findings": [
                    {
                        "code": "claim_missing_source_url",
                        "detail": "claim 1 has no source URL",
                        "claim_index": 1,
                    }
                ],
                "grounding_ok": False,
            }
        )
    )
    alternate = _ScriptedAdapter(json.dumps({"findings": []}))
    llm = MipLLMService(llm_config, adapters={"openai": primary, "google": alternate})
    gates = _build_gates(ReviewGates, llm, app_config)
    store = InMemoryStore()
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    store.persist(run)
    research = ResearchPass(
        household=run.household_id,
        store=store,
        llm=llm,
        gates=gates,
    )

    observed = research.apply_persisted_run(run.run_id)

    calls = llm.cost_report().calls
    verdict = research.last_verdict
    outcome = gates.last_research_review
    assert observed.review_state is ReviewState.rejected
    assert [reason.code for reason in observed.review_reasons] == ["claim_missing_source_url"]
    assert verdict is not None and verdict.passed is False
    assert outcome is not None and outcome.verdict == verdict
    assert verdict.attempts == outcome.attempts
    assert [attempt.outcome for attempt in verdict.attempts] == ["rejected"]
    assert [attempt.provider_call_id for attempt in verdict.attempts] == [
        call.provider_call_id for call in calls
    ]
    assert len(primary.requests) == 1
    assert alternate.requests == []


def test_schema_repairs_remain_distinct_truthful_review_attempts() -> None:
    app_config, llm_config = _configs(schema_retries=1)
    primary = _ScriptedAdapter("not-json", json.dumps({"findings": []}))
    llm = MipLLMService(llm_config, adapters={"openai": primary, "google": _ScriptedAdapter()})
    gates = _build_gates(ReviewGates, llm, app_config)
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record

    verdict = gates.review_research(run, run.claims)

    calls = llm.cost_report().calls
    assert verdict.passed and len(calls) == 2
    assert gates.last_research_review is not None
    attempts = gates.last_research_review.attempts
    assert verdict.attempts == attempts
    assert [attempt.outcome for attempt in attempts] == ["failed", "passed"]
    assert attempts[0].failure_class is ReviewFailureClass.malformed_response
    assert [attempt.provider_call_id for attempt in attempts] == [
        call.provider_call_id for call in calls
    ]


def test_exhausted_production_research_route_persists_a_truthful_hold() -> None:
    app_config, llm_config = _configs()
    llm = MipLLMService(
        llm_config,
        adapters={
            "openai": _ScriptedAdapter(LLMTimeout("openai", "fixture timeout")),
            "google": _ScriptedAdapter(LLMUnavailable("google", "fixture outage")),
        },
    )
    gates = _build_gates(ReviewGates, llm, app_config)
    store = InMemoryStore()
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    store.persist(run)

    observed = ResearchPass(
        household=run.household_id,
        store=store,
        llm=llm,
        gates=gates,
    ).apply_persisted_run(run.run_id)

    calls = llm.cost_report().calls
    assert observed.review_state is ReviewState.pending
    assert [reason.code for reason in observed.review_reasons] == [
        "review_unreachable:timeout",
        "review_unreachable:outage",
    ]
    assert [str(call.model) for call in calls] == [PRIMARY, ALTERNATE]
    assert all(call.research_run_id == run.run_id for call in calls)
    assert all(call.provider_call_id is not None for call in calls)
    assert len(observed.review_reasons) == len(calls)
