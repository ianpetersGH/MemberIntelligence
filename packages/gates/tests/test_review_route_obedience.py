"""Review routes are configuration, including in the local-only execution lane."""

from __future__ import annotations

from typing import Any

from test_render_review import context, dossier

from mip_contracts.config import AppConfig, ReviewPolicy, ReviewPolicyConfig
from mip_contracts.enums import TaskKind
from mip_contracts.errors import LLMUnavailable
from mip_contracts.ids import ModelRef
from mip_contracts.llm import CostReport
from mip_contracts.render_review import RenderReviewResponse, ReviewDepth, ReviewFailureClass
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_gates import ReviewGates


class RoutedScript:
    def __init__(
        self, route: tuple[str, ...], script: list[Any], *, local_only: bool = False
    ) -> None:
        self.route = tuple(ModelRef(model) for model in route)
        self.script = iter(script)
        self.local_only = local_only
        self.models: list[str] = []

    def route_for(self, task: TaskKind):
        assert task in {TaskKind.render_review, TaskKind.research_review}
        return self.route

    def is_local_only(self) -> bool:
        return self.local_only

    def complete(self, task, payload, schema, *, model=None, **kwargs):
        self.models.append(str(model))
        value = next(self.script)
        if isinstance(value, Exception):
            raise value
        return schema.model_validate(value)

    def cost_report(self) -> CostReport:
        return CostReport()


def _config() -> AppConfig:
    return AppConfig(
        dossier_prose_enabled=True,
        adversarial_render_review_enabled=True,
        review=ReviewPolicyConfig(
            policies=(
                ReviewPolicy(
                    task=TaskKind.render_review,
                    independence="separate_model",
                    fallback="factual",
                ),
            )
        ),
    )


def test_a_routed_service_walks_an_alternate_and_names_it() -> None:
    llm = RoutedScript(
        ("openai/gpt-5.6-terra", "google/gemini-2.5-pro"),
        [LLMUnavailable("openai"), RenderReviewResponse(passed=True)],
    )
    verdict = ReviewGates(llm, config=_config()).review_render(dossier(), context=context())

    assert verdict.passed and verdict.depth is ReviewDepth.alternate
    assert verdict.reviewer_model == "google/gemini-2.5-pro"
    assert llm.models == ["openai/gpt-5.6-terra", "google/gemini-2.5-pro"]


def test_local_only_refuses_an_injected_remote_rung_before_dispatch() -> None:
    llm = RoutedScript(
        ("openai/gpt-5.6-terra", "codex/gpt-5.6-luna"),
        [RenderReviewResponse(passed=True)],
        local_only=True,
    )
    verdict = ReviewGates(llm, config=_config()).review_render(dossier(), context=context())

    assert verdict.passed and verdict.depth is ReviewDepth.alternate
    assert llm.models == ["codex/gpt-5.6-luna"]
    assert verdict.attempts[0].failure_class is ReviewFailureClass.route_forbidden


def test_local_only_allows_a_configured_local_rung() -> None:
    llm = RoutedScript(
        ("local/fixture-reviewer",),
        [RenderReviewResponse(passed=True)],
        local_only=True,
    )

    verdict = ReviewGates(llm, config=_config()).review_render(dossier(), context=context())

    assert verdict.passed and verdict.depth is ReviewDepth.full
    assert llm.models == ["local/fixture-reviewer"]


def test_research_walks_the_same_route_and_retains_attempt_history() -> None:
    llm = RoutedScript(
        ("openai/gpt-5.6-terra", "google/gemini-2.5-pro"),
        [LLMUnavailable("openai"), {"findings": []}],
    )
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record

    gates = ReviewGates(llm)
    verdict = gates.review_research(run, run.claims)

    assert verdict.passed
    assert verdict.reviewer_model == "google/gemini-2.5-pro"
    assert gates.last_research_review is not None
    assert [attempt.outcome for attempt in gates.last_research_review.attempts] == [
        "failed",
        "passed",
    ]
    assert llm.models == ["openai/gpt-5.6-terra", "google/gemini-2.5-pro"]
