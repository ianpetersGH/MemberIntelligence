"""R3 entity-name hypotheses: generate search directions, persist zero claims.

R3 is deliberately smaller than the person-research connector. It receives one entity
name, has no web/search budget, returns a schema whose items cannot carry evidence, and
persists only operational run metadata. The hypothesis text itself remains transient: the
entity resolver must corroborate it with deterministic records or drop it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from mip_contracts.call_attribution import attributed_calls
from mip_contracts.config import AppConfig
from mip_contracts.enums import CallSite, ReviewState, RunOutcome, TaskKind
from mip_contracts.errors import LLMError
from mip_contracts.ids import DeedId, ModelRef, Money, RunId
from mip_contracts.research import (
    EntityHypothesesOutput,
    EntityHypothesis,
    EntityHypothesisPayload,
    ResearchRunRecord,
)
from mip_contracts.store import ResearchRunStore

from .prompts import RenderedPrompt
from .routing import assert_review_policies_valid, chain_for, chain_id

# r3-v2 (ADR-0029, issue #589): the user message no longer carries an instruction about
# street addresses. The text is a cache-key component, so the change is a version bump.
R3_PROMPT_VERSION = "r3-v2"
# ASSUMPTION(Phase 4.3): the plan calls R3 "small" but gives no token ceiling. 1,200
# output tokens accommodates several three-field leads while keeping this name-semantics
# pass far below the full person-research budget.
R3_MAX_TOKENS = 1_200


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _new_run_id() -> RunId:
    return RunId(f"run-{uuid.uuid4().hex[:12]}")


def render_hypothesis_prompt(entity_name: str) -> RenderedPrompt:
    """Render the R3-only prompt; it has no person or behavioural fields."""
    return RenderedPrompt(
        system=(
            "Generate name-semantics search directions for a business or trust grantee. "
            "A direction is not evidence: do not assert ownership, identity, residence, "
            "confidence, or facts. Return only the requested JSON schema."
        ),
        user=(
            f"Entity name: {entity_name}\n"
            "Suggest conservative surname, prior-business, or naming-pattern links that a "
            "deterministic public-record search could test."
        ),
        version=R3_PROMPT_VERSION,
    )


class EntityHypothesisRunner:
    """Execute one bounded R3 chain and persist a zero-claim audit row."""

    def __init__(
        self,
        *,
        llm: Any,
        runs: ResearchRunStore,
        config: AppConfig,
        clock: Callable[[], datetime] = _now,
        run_id_factory: Callable[[], RunId] = _new_run_id,
    ) -> None:
        assert_review_policies_valid(config.routing, config.review)
        self._llm = llm
        self._runs = runs
        self._clock = clock
        self._new_run_id = run_id_factory
        # Resolve lazily on the first actual R3 request: deployments that do not route R3
        # may still run every non-entity command, while an attempted R3 remains a loud
        # configuration error rather than an empty result.
        self._config = config
        self.routing_chain = config.routing.chain_for(TaskKind.research_r3)
        self.last_cache_hit = False

    def hypothesize(self, entity_name: str, deed_id: DeedId) -> list[EntityHypothesis]:
        clean_name = " ".join(entity_name.split())
        if not clean_name:
            return []
        self.routing_chain = chain_for(self._config, CallSite.R3)
        stable_cache_key = (
            f"{deed_id}|R3|{R3_PROMPT_VERSION}|{chain_id(self.routing_chain)}|current"
        )
        if self._runs.lookup(stable_cache_key) is not None:
            # ASSUMPTION(Phase 4.3): hypothesis text is forbidden from persistence, so a
            # warm R3 cache can replay only the fact that this exact deed/prompt/chain was
            # attempted. Returning no transient directions avoids both repeat spend and
            # manufacturing model output; the deterministic routes still run normally.
            self.last_cache_hit = True
            return []
        self.last_cache_hit = False
        started = self._clock()
        run_id = self._new_run_id()
        output: EntityHypothesesOutput | None = None
        answered_by: ModelRef | None = None
        mark = self._telemetry_mark()

        # Stamped before dispatch, so a chain that answers on its third tier still bills
        # the two failed attempts to this run (issue #103).
        with attributed_calls(self._llm, run_id):
            for model in self.routing_chain:
                try:
                    output = self._complete(clean_name, model)
                except LLMError:
                    # One attempt per configured tier, matching every research call site.
                    continue
                answered_by = model
                break

        telemetry = self._telemetry_since(mark)
        self._runs.persist(
            ResearchRunRecord(
                run_id=run_id,
                deed_id=deed_id,
                call_site=CallSite.R3,
                prompt_version=R3_PROMPT_VERSION,
                model=telemetry[0] or answered_by,
                gateway=telemetry[1],
                search_engine=None,
                outcome=RunOutcome.completed if output is not None else RunOutcome.exhausted,
                searches_used=0,
                tokens_in=telemetry[2],
                tokens_out=telemetry[3],
                cost=telemetry[4],
                claims=[],
                claims_returned=0,
                claims_mapped=0,
                # No adversarial evidence review is needed: the frozen schema makes an
                # evidentiary field unrepresentable and the resolver still corroborates or
                # drops. "passed" means schema-valid, not evidence-approved.
                review_state=ReviewState.passed if output is not None else ReviewState.pending,
                cache_key=stable_cache_key,
                started_at=started,
                completed_at=self._clock(),
            )
        )
        if output is None:
            return []
        # A model may not redirect the resolver toward a different entity. Filtering is
        # safer than rewriting model output because the latter would manufacture a lead.
        wanted = clean_name.casefold()
        return [item for item in output.hypotheses if item.entity_name.casefold() == wanted]

    def hypothesize_entities(self, entity_name: str, deed_id: DeedId) -> list[EntityHypothesis]:
        """The resolver-facing name for the same deed-bound operation."""
        return self.hypothesize(entity_name, deed_id)

    def _complete(self, entity_name: str, model: ModelRef) -> EntityHypothesesOutput:
        payload = EntityHypothesisPayload(
            entity_name=entity_name,
            prompt_version=R3_PROMPT_VERSION,
            max_tokens=R3_MAX_TOKENS,
        )
        return self._llm.complete(
            TaskKind.research_r3,
            payload,
            EntityHypothesesOutput,
            model=model,
            prompt=render_hypothesis_prompt(entity_name),
        )

    def _telemetry_mark(self) -> int:
        return len(self._calls())

    def _calls(self) -> list[Any]:
        try:
            return list(self._llm.cost_report().calls)
        except Exception:  # pragma: no cover - telemetry never defeats the run
            return []

    def _telemetry_since(self, mark: int) -> tuple[ModelRef | None, str | None, int, int, Money]:
        calls = self._calls()[mark:]
        if not calls:
            return None, None, 0, 0, Money(0)
        return (
            calls[-1].model,
            calls[-1].gateway,
            sum(call.tokens_in for call in calls),
            sum(call.tokens_out for call in calls),
            Money(sum((call.cost for call in calls), Money(0))),
        )


def build_hypothesis_source(
    *, runs: ResearchRunStore, llm: Any, config: AppConfig
) -> EntityHypothesisRunner:
    """Composition entry point for the real no-search R3 consumer."""
    return EntityHypothesisRunner(llm=llm, runs=runs, config=config)


__all__ = [
    "EntityHypothesisRunner",
    "R3_MAX_TOKENS",
    "R3_PROMPT_VERSION",
    "build_hypothesis_source",
    "render_hypothesis_prompt",
]
