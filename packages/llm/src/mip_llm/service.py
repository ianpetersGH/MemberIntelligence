"""The real, narrow ``LLMService`` (Architecture B.3 / C.6, Tech §6, MVP §2 + §4 step 2).

Narrow on purpose. ``complete()`` serves only the explicit ``SERVED_TASK_KINDS``; every
other :class:`~mip_contracts.enums.TaskKind` raises
:class:`~mip_contracts.errors.NotInMVP`. The surface widens one audited task at a time,
never by default; Phase 4.4 adds the R2-shaped panel task and its search-free synthesis
mode.

What this module owns, and the rule each piece exists for:

* **Routing** — one attempt per model. For research tasks the chain is *caller* policy
  (F3.13): a refusal propagates so ``research``'s routing chain advances, and nothing is
  ever retried against the model that just declined.
* **Structured output** — every research payload is validated twice: against the frozen
  `12` §4 JSON Schema in ``contracts``, then into the caller's pydantic model. A mismatch
  gets a *bounded* repair retry and then :class:`~mip_contracts.errors.LLMSchemaError`.
* **PII posture** — research task kinds accept :class:`ResearchTaskPayload` and nothing
  else, and ``light_score`` accepts :class:`LightScorePayload` and nothing else. A ``dict``
  is rejected by type, which is what keeps behavioural data structurally incapable of
  reaching a prompt (Tech §6, Architecture B.3, F9.10).
* **Cost logging** — one :class:`~mip_contracts.llm.CallLogEntry` per *provider call*,
  including the attempts that failed validation. Money spent is money spent.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Callable, TypeVar

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError
from mip_contracts.dossier_prose import DossierProseRequest
from mip_contracts.enums import TaskKind
from mip_contracts.errors import (
    ConfigError,
    LLMPreDispatchFailure,
    LLMProviderOutcomeUnknown,
    LLMRefused,
    LLMSchemaError,
    LLMTimeout,
    NotInMVP,
)
from mip_contracts.ids import ModelRef, ProviderCallId, SearchBackendRef
from mip_contracts.light_score import LightScorePayload
from mip_contracts.llm import CallLogEntry, CostReport, SearchResults
from mip_contracts.render_review import RenderReviewRequest
from mip_contracts.research import EntityHypothesisPayload, ResearchTaskPayload
from mip_contracts.schemas import (
    dossier_prose_schema,
    entity_hypotheses_schema,
    footprint_triage_schema,
    footprint_triage_v2_schema,
    light_score_output_schema,
    render_review_schema,
    research_prompt_output_v4_schema,
    research_output_schema,
)
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from .calllog import CallLogSink, MemoryCallLog, TeeCallLog
from .prompts import PromptRenderer, RenderedPrompt, repair_envelope, with_envelope
from .providers import (
    GATEWAY_KEY,
    LOCAL_HTTP_KEY,
    ProviderAdapter,
    ProviderRequest,
    ProviderResponse,
    ProviderResponseError,
    model_id_of,
    vendor_of,
)
from .settings import LLMConfig, ProviderSecrets

T = TypeVar("T", bound=BaseModel)

#: The MVP's narrow surface (MVP §2): the deep pass and its reviewer, and nothing else.
MVP_TASK_KINDS: frozenset[TaskKind] = frozenset({TaskKind.research_r2, TaskKind.research_review})

#: Later phases widen the surface one audited kind at a time. ``light_score`` is the
#: Stage-1 screen (Tech §6 job 1, step 2.7) — cheap, batched, and structurally unable to
#: carry a person. ``research_r1`` is the footprint triage (F3.9, step 2.8) — a real
#: research producer under the full gate, differing from R2 in depth and question, not in
#: discipline. Everything still outside this set raises ``NotInMVP``; the surface grows one
#: audited task at a time, which is the point of having a surface at all.
SERVED_TASK_KINDS: frozenset[TaskKind] = MVP_TASK_KINDS | {
    TaskKind.light_score,
    TaskKind.research_r1,
    TaskKind.research_r2_panel,
    TaskKind.research_r3,
    TaskKind.research_r4,
    TaskKind.dossier_prose,
    TaskKind.render_review,
}

#: Research *producer* kinds. These carry a person and therefore accept exactly one payload
#: shape — the typed :class:`ResearchTaskPayload` (F9.10).
RESEARCH_PRODUCER_TASKS: frozenset[TaskKind] = frozenset(
    {
        TaskKind.research_r1,
        TaskKind.research_r2,
        TaskKind.research_r2_panel,
        TaskKind.research_r3,
        TaskKind.research_r4,
    }
)

# NOTE on chain fallthrough. Architecture B.3: "one attempt per model per call — chain
# fallthrough is caller policy for research (F3.13) but internal for non-research tasks."
# Both MVP task kinds are research kinds, so *no* error is internally retried here: a
# refusal, an outage, and an exhausted schema budget all propagate to research, whose
# routing chain advances. The bounded retry below is for schema mismatch only, and it is
# a re-ask of the *same* model, which is not chain fallthrough.

#: Task kinds that are never given a search budget, for different reasons that come to the
#: same rule: the reviewer must not go looking for what the producer missed (F8.2), and the
#: Stage-1 screen must not turn a 100%-of-pool pass into research (Architecture B.7).
_NEVER_SEARCHES: frozenset[TaskKind] = frozenset(
    {TaskKind.research_review, TaskKind.light_score, TaskKind.research_r3}
)

_ARRIVES_LATER = "a post-MVP build step"
_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def _is_timeout_exception(exc: BaseException) -> bool:
    """Recognise the timeout causes adapters retain below ``LLMUnavailable``.

    Provider adapters deliberately expose one transport-shaped error at their public
    boundary.  They retain the provider timeout as ``__cause__`` (including the local CLI's
    ``subprocess.TimeoutExpired``), so inspect that causal chain rather than parsing an
    adapter's human-readable error detail.
    """
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (
            isinstance(current, (LLMTimeout, TimeoutError))
            or type(current).__name__.endswith("TimeoutError")
            or type(current).__name__ == "TimeoutExpired"
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


class MipLLMService:
    """The MVP ``LLMService``. Conformant to :class:`mip_contracts.llm.LLMService`."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        adapters: Mapping[str, ProviderAdapter] | None = None,
        secrets: ProviderSecrets | None = None,
        prompt_renderer: PromptRenderer | None = None,
        call_log: CallLogSink | None = None,
        call_context: Callable[[TaskKind, ModelRef], Mapping[str, object]] | None = None,
        cancellation_check: Callable[[], None] | None = None,
        clock: Any = None,
    ) -> None:
        self.config = config
        self.prompt_renderer = prompt_renderer
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._log = TeeCallLog(call_log) if call_log is not None else MemoryCallLog()
        # Instance-scoped context only.  A global "current run" would corrupt concurrent
        # work and make the exact evaluation correlation untrustworthy.
        self._call_context = call_context
        self._cancellation_check = cancellation_check
        self._attempt_ordinals: dict[tuple[object, ...], int] = defaultdict(int)
        #: The research run currently being produced, if a caller opened a scope for it.
        #: Instance-scoped for the same reason the evaluation context is: a global would
        #: bill one household's calls to another's run.
        self._research_run_id: str | None = None
        #: The render currently being reviewed, if a caller opened a scope for it (#186).
        #: Instance-scoped for the same reason.
        self._render_id: str | None = None

        if adapters is not None:
            self._adapters: dict[str, ProviderAdapter] = dict(adapters)
        else:
            from .providers import build_adapters

            self._adapters = build_adapters(config, secrets or ProviderSecrets.from_environment())

    # -- public surface (contracts C.6) --------------------------------------------------

    def complete(
        self,
        task: TaskKind,
        payload: BaseModel,
        schema: type[T],
        *,
        model: ModelRef | None = None,
        prompt: RenderedPrompt | None = None,
    ) -> T:
        """Run one typed task and return a validated model.

        ``model`` is an optional extension to the frozen protocol (structural typing keeps
        it compatible): research owns its routing chain (F3.13) but ``complete()`` alone
        gives it no way to say *which* rung it is on, so it may pin one. The pin must be a
        model already in that task's configured chain — a caller cannot conjure a route
        that config did not authorise.
        """
        if task not in SERVED_TASK_KINDS:
            raise NotInMVP(f"llm.complete({task})", _ARRIVES_LATER)

        self._check_payload_type(task, payload)
        chosen = self._resolve_model(task, model)
        rendered = self._resolve_prompt(task, payload, prompt)
        json_schema = self._json_schema_for(task, schema, payload)

        base = with_envelope(rendered, json_schema)
        attempts = 1 + self.config.limits.max_schema_retries
        last_detail = ""

        for attempt in range(attempts):
            user = base.user if attempt == 0 else f"{base.user}\n\n{repair_envelope(last_detail)}"
            response = self._call_provider(
                task,
                chosen,
                RenderedPrompt(system=base.system, user=user),
                payload,
                json_schema,
            )
            try:
                return self._validate(task, response.text, schema, json_schema)
            except _SchemaMismatch as mismatch:
                last_detail = str(mismatch)

        raise LLMSchemaError(attempts, f"{task} on {chosen}: {last_detail}")

    def search(self, query: str, backend: SearchBackendRef) -> SearchResults:
        """Standalone search is the R1 / local-model lane, not the MVP's deep pass.

        R2 searches through the provider's own tool inside :meth:`complete`; a separate
        ``SearchBackend`` (Brave / Tavily / SearXNG, Tech §1) exists for the tiers the MVP
        does not build. Answering here with a fabricated empty result set would tell a
        caller "nothing found" — a finding — when the truth is "not implemented".
        """
        raise NotInMVP("llm.search", "the R1 / local-model lane (post-MVP)")

    def cost_report(self) -> CostReport:
        return self._log.report()

    def route_for(self, task: TaskKind) -> list[ModelRef]:
        """Return the configured route verbatim; callers may select, never invent, rungs."""
        return self.config.chain_for(task)

    def is_local_only(self) -> bool:
        """Whether this service is prohibited from dispatching to a remote provider."""
        return self.config.execution.kind == "local"

    @contextmanager
    def attributed_to_research_run(self, run_id: object) -> Iterator[None]:
        """Stamp every call made inside this scope with the research run it belongs to.

        An extension to the frozen protocol, discovered by name (``research`` cannot import
        ``llm``, Architecture E.1). It exists because ``call_log`` otherwise records what a
        provider call cost without recording *what it was for*: the only correlation column
        was ``evaluation_run_id``, so a normal ``mip run`` produced unattributable spend
        (issue #103).

        The scope opens *before* the routing chain runs, which is the whole point — a
        refusal, an outage and a schema failure each cost money and each lands a row, and
        all three happen before any ``research_run`` row exists. Nesting restores the
        previous value rather than clearing it, so a panel member inside a parent pass does
        not silently disown the parent's remaining calls.
        """
        previous = self._research_run_id
        self._research_run_id = str(run_id) if run_id is not None else None
        try:
            yield
        finally:
            self._research_run_id = previous

    @contextmanager
    def attributed_to_render(self, render_id: object) -> Iterator[None]:
        """Stamp every call made inside this scope with the render it belongs to.

        The render counterpart of :meth:`attributed_to_research_run`, discovered by name for
        the same reason (``gates`` cannot import ``llm``). It exists for ``render_review``:
        the adversarial reviewer is a provider call whose parent is a render, not a run, and
        without this its spend is indistinguishable from a pre-cutover row (issue #186).

        Unlike the research scope, the parent here is already durable when the scope opens —
        ``assembler.review_dossier`` commits the render row and moves it to
        ``review_pending`` before handing the document to the gate — so the column this
        feeds is a real foreign key.
        """
        previous = self._render_id
        self._render_id = str(render_id) if render_id is not None else None
        try:
            yield
        finally:
            self._render_id = previous

    # -- routing -------------------------------------------------------------------------

    def _resolve_model(self, task: TaskKind, pinned: ModelRef | None) -> ModelRef:
        chain = self.config.chain_for(task)
        if not chain:
            raise ConfigError(f"no routing chain configured for {task}")
        if pinned is None:
            return chain[0]
        if pinned not in chain:
            raise ConfigError(
                f"{pinned!r} is not in the configured chain for {task} ({list(chain)}); "
                "routing is config, not a caller argument"
            )
        return pinned

    def _adapter_for(self, model: ModelRef) -> ProviderAdapter:
        if vendor_of(model) == LOCAL_HTTP_KEY:
            if not self.config.local_http.enabled:
                raise ConfigError("local/* routing requires local_http.enabled")
            adapter = self._adapters.get(LOCAL_HTTP_KEY)
            if adapter is None:
                raise ConfigError(
                    "local/* routing requires the local HTTP adapter; "
                    f"loaded adapters: {sorted(self._adapters)}"
                )
            return adapter
        if self.config.execution.kind == "local":
            adapter = self._adapters.get("codex")
            if adapter is None:
                raise ConfigError(
                    "local LLM execution requires the codex CLI adapter; "
                    f"loaded adapters: {sorted(self._adapters)}"
                )
            return adapter
        if self.config.gateway.enabled or GATEWAY_KEY in self._adapters:
            gateway = self._adapters.get(GATEWAY_KEY)
            if gateway is not None:
                return gateway
        vendor = vendor_of(model)
        adapter = self._adapters.get(vendor)
        if adapter is None:
            raise ConfigError(
                f"no adapter for vendor {vendor!r} (model {model!r}); "
                f"loaded adapters: {sorted(self._adapters)}"
            )
        return adapter

    def _wire_model_id(self, model: ModelRef) -> str:
        """Direct calls want the provider-native id; a gateway wants the whole ref."""
        if vendor_of(model) == LOCAL_HTTP_KEY:
            return model_id_of(model)
        if self.config.execution.kind == "local":
            return model_id_of(model)
        if self.config.gateway.enabled or GATEWAY_KEY in self._adapters:
            return str(model)
        return model_id_of(model)

    # -- payload / prompt ----------------------------------------------------------------

    @staticmethod
    def _check_payload_type(task: TaskKind, payload: Any) -> None:
        if not isinstance(payload, BaseModel):
            raise TypeError(
                f"llm.complete({task}) takes a typed payload, not "
                f"{type(payload).__name__}. An untyped bag is how spend or a folio note "
                "eventually travels (F9.10, Tech §6)."
            )
        if task is TaskKind.research_r3 and not isinstance(payload, EntityHypothesisPayload):
            raise TypeError(
                f"llm.complete({task}) accepts EntityHypothesisPayload only, not "
                f"{type(payload).__name__}: R3 receives an entity name, not a person seed."
            )
        if (
            task in RESEARCH_PRODUCER_TASKS
            and task is not TaskKind.research_r3
            and not isinstance(payload, ResearchTaskPayload)
        ):
            raise TypeError(
                f"llm.complete({task}) accepts ResearchTaskPayload only, not "
                f"{type(payload).__name__}: the typed ResearchSeed is the only "
                "person-identifying structure that leaves the box (F9.10)."
            )
        if task is TaskKind.light_score and not isinstance(payload, LightScorePayload):
            raise TypeError(
                f"llm.complete({task}) accepts LightScorePayload only, not "
                f"{type(payload).__name__}. The Stage-1 screen runs over 100% of the pool, "
                "so its payload is the one that must be structurally incapable of carrying "
                "a person — LightScorePayload has no free-text field at all (Tech tenet 2, "
                "F9.10)."
            )
        if task is TaskKind.dossier_prose and not isinstance(payload, DossierProseRequest):
            raise TypeError(
                f"llm.complete({task}) accepts DossierProseRequest only, not "
                f"{type(payload).__name__}."
            )
        if task is TaskKind.render_review and not isinstance(payload, RenderReviewRequest):
            raise TypeError(
                f"llm.complete({task}) accepts RenderReviewRequest only, not "
                f"{type(payload).__name__}."
            )

    def _resolve_prompt(
        self, task: TaskKind, payload: BaseModel, explicit: RenderedPrompt | None
    ) -> RenderedPrompt:
        if explicit is not None:
            return explicit
        if self.prompt_renderer is not None:
            return self.prompt_renderer(task, payload)
        raise NotInMVP(
            f"llm.complete({task}) without a prompt",
            "the producing component (research owns the `12` prompts, gates owns the "
            "review rubric) — llm owns no prompt content (Architecture B.3)",
        )

    # -- provider call + logging ---------------------------------------------------------

    def _call_provider(
        self,
        task: TaskKind,
        model: ModelRef,
        prompt: RenderedPrompt,
        payload: BaseModel,
        output_schema: dict[str, Any],
    ) -> ProviderResponse:
        if self._cancellation_check is not None:
            self._cancellation_check()
        adapter = self._adapter_for(model)
        reasoning = self.config.reasoning_for(model)
        request = ProviderRequest(
            model=self._wire_model_id(model),
            system=prompt.system,
            user=prompt.user,
            max_output_tokens=self._max_output_tokens(),
            max_searches=self._max_searches(task, payload),
            reasoning_effort=reasoning.effort if reasoning is not None else None,
            exclude_reasoning=reasoning.exclude if reasoning is not None else True,
            timeout_s=self.config.limits.request_timeout_s,
            output_schema=output_schema,
            cancellation_check=self._cancellation_check,
        )
        started = time.monotonic()
        context = self._context_for(task, model)
        key = (
            context.get("evaluation_run_id"),
            context.get("evaluation_stage"),
            context.get("evaluation_attempt"),
        )
        self._attempt_ordinals[key] += 1
        ordinal = self._attempt_ordinals[key]
        call_id = ProviderCallId(f"provider-call-{uuid.uuid4()}")
        self._record_intent(task, model, call_id, ordinal, context)
        try:
            response = adapter.complete(request)
        except Exception as exc:
            # A failed call still consumed wall-clock and possibly tokens we cannot see.
            # Record it so the audit trail has no silent gaps, then let it propagate —
            # LLMRefused in particular is never internally retried for research (F3.13).
            failed_response = exc.response if isinstance(exc, ProviderResponseError) else None
            self._record(
                task,
                model,
                failed_response,
                started,
                gateway=self._gateway_label(model),
                outcome=(
                    "pre_dispatch_failed"
                    if isinstance(exc, LLMPreDispatchFailure)
                    else ("refused" if isinstance(exc, LLMRefused) else "provider_outcome_unknown")
                ),
                error_code="timeout" if _is_timeout_exception(exc) else type(exc).__name__,
                call_id=call_id,
                ordinal=ordinal,
                context=context,
            )
            if not isinstance(exc, (LLMPreDispatchFailure, LLMRefused)):
                raise LLMProviderOutcomeUnknown(str(model).split("/", 1)[0], str(exc)) from exc
            raise
        self._record(
            task,
            model,
            response,
            started,
            outcome="completed",
            call_id=call_id,
            ordinal=ordinal,
            context=context,
        )
        return response

    def _record_intent(
        self,
        task: TaskKind,
        model: ModelRef,
        call_id: ProviderCallId,
        ordinal: int,
        context: dict[str, Any],
    ) -> None:
        if context.get("evaluation_run_id") is None:
            return
        recorder = getattr(self._log, "record_call_intent", None)
        if callable(recorder):
            recorder(
                CallLogEntry(
                    task=task,
                    model=model,
                    gateway=self._gateway_label(model),
                    at=self._clock(),
                    outcome="intended",
                    searches_used=0,
                    provider_call_id=call_id,
                    provider_attempt_ordinal=ordinal,
                    **context,
                )
            )

    def _record(
        self,
        task: TaskKind,
        model: ModelRef,
        response: ProviderResponse | None,
        started: float,
        *,
        gateway: str | None = None,
        outcome: str,
        error_code: str | None = None,
        call_id: ProviderCallId,
        ordinal: int,
        context: dict[str, Any],
    ) -> None:
        tokens_in = response.tokens_in if response else 0
        tokens_out = response.tokens_out if response else 0
        searches = response.searches_used if response else 0
        modeled_cost = self.config.cost_of(
            model, tokens_in=tokens_in, tokens_out=tokens_out, searches=searches
        )
        reported_cost = response.provider_reported_cost if response else None
        cost_source = response.cost_source if response else None
        self._log.record_call(
            CallLogEntry(
                task=task,
                model=model,
                gateway=(response.gateway if response else gateway),
                search_engine=(response.search_engine if response else None),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost=reported_cost if reported_cost is not None else modeled_cost,
                modeled_cost=modeled_cost,
                provider_reported_cost=reported_cost,
                provider_input_cost=(response.provider_input_cost if response else None),
                provider_output_cost=(response.provider_output_cost if response else None),
                provider_tool_cost=(response.provider_tool_cost if response else None),
                provider_generation_id=(response.provider_generation_id if response else None),
                cost_source=(
                    cost_source
                    or ("provider_reported" if reported_cost is not None else "configured_pricing")
                ),
                duration_ms=int((time.monotonic() - started) * 1000),
                at=self._clock(),
                outcome=outcome,
                searches_used=searches,
                search_telemetry_source=(response.search_telemetry_source if response else None),
                error_code=error_code,
                provider_call_id=call_id,
                provider_attempt_ordinal=ordinal,
                **context,
            )
        )

    def _context_for(self, task: TaskKind, model: ModelRef) -> dict[str, Any]:
        context: dict[str, Any] = {}
        if self._call_context is not None:
            context = dict(self._call_context(task, model))
            allowed = {"evaluation_run_id", "evaluation_stage", "evaluation_attempt"}
            unexpected = set(context) - allowed
            if unexpected:
                raise ConfigError(f"call context returned unsupported fields: {sorted(unexpected)}")
        # Research attribution is independent of the evaluation context: production runs
        # have no call context at all, and those are exactly the rows #103 is about.
        if self._research_run_id is not None:
            context["research_run_id"] = self._research_run_id
        if self._render_id is not None:
            context["render_id"] = self._render_id
        return context

    def _gateway_label(self, model: ModelRef | None = None) -> str | None:
        if model is not None and vendor_of(model) == LOCAL_HTTP_KEY:
            return "local-http"
        if self.config.execution.kind == "local":
            return "codex-cli"
        return self.config.gateway.base_url if self.config.gateway.enabled else None

    def _max_output_tokens(self) -> int:
        """Return the provider output cap, not the run's token budget.

        A research payload's ``max_tokens`` is the total run budget (input plus output),
        used by the caller's stage accounting. The provider request's
        ``max_output_tokens`` is output-only. Keeping those meanings separate prevents a
        small run budget from silently shrinking the provider response cap.
        """
        return min(
            self.config.limits.provider_output_ceiling,
            self.config.limits.max_output_tokens,
        )

    @staticmethod
    def _max_searches(task: TaskKind, payload: BaseModel) -> int:
        """The reviewer never searches. Its job is to check what the producer returned
        against the `12` §4 rubric, not to go and find more (Tech §6, F8.2).

        Neither does the Stage-1 screen. ``light_score`` judges *resolved factors only*
        (Architecture B.7): a screen that could search would be an unbudgeted research pass
        running over 100% of the pool, which is the one thing the ladder exists to prevent.
        """
        if task in _NEVER_SEARCHES:
            return 0
        if (
            task is TaskKind.research_r2_panel
            and isinstance(payload, ResearchTaskPayload)
            and payload.mode == "panel_synthesis"
        ):
            return 0
        declared = getattr(payload, "max_searches", None)
        return int(declared) if isinstance(declared, int) and declared > 0 else 0

    # -- structured output ---------------------------------------------------------------

    @staticmethod
    def _json_schema_for(
        task: TaskKind,
        schema: type[BaseModel],
        payload: BaseModel | None = None,
    ) -> dict[str, Any]:
        """Research producers validate against their prompt version's schema.

        Prompt 12-v2.9 introduced typed contact and family payloads, so its direct, panel,
        and R1 calls select the matching versioned schemas using the payload metadata that
        actually produced the prompt. Older prompt versions keep their frozen schemas.
        The caller's pydantic model remains the second validation boundary.
        """
        if task is TaskKind.research_r3:
            return entity_hypotheses_schema()
        uses_prompt_v2_9 = (
            isinstance(payload, ResearchTaskPayload) and payload.prompt_version == "12-v2.9"
        )
        if task is TaskKind.research_r1:
            # R1 answers a different question and therefore has a different frozen
            # artefact: the `12` §4 shape plus ``footprint_verdict`` and ``source_leads``
            # (F3.9). `12` §4 itself stays frozen verbatim.
            return footprint_triage_v2_schema() if uses_prompt_v2_9 else footprint_triage_schema()
        if task in RESEARCH_PRODUCER_TASKS:
            return (
                research_prompt_output_v4_schema() if uses_prompt_v2_9 else research_output_schema()
            )
        if task is TaskKind.light_score:
            return light_score_output_schema()
        if task is TaskKind.dossier_prose:
            return dossier_prose_schema()
        if task is TaskKind.render_review:
            return render_review_schema()
        return schema.model_json_schema()

    def _validate(
        self,
        task: TaskKind,
        text: str,
        schema: type[T],
        json_schema: dict[str, Any],
    ) -> T:
        document = _parse_json(text)
        if task in RESEARCH_PRODUCER_TASKS or task is TaskKind.light_score:
            try:
                Draft202012Validator(json_schema).validate(document)
            except JsonSchemaValidationError as exc:
                path = "/".join(str(part) for part in exc.absolute_path) or "<root>"
                raise _SchemaMismatch(f"at {path}: {exc.message}") from exc
        try:
            return schema.model_validate(document)
        except PydanticValidationError as exc:
            raise _SchemaMismatch(str(exc)) from exc


class _SchemaMismatch(Exception):
    """Internal: one attempt failed validation. Becomes ``LLMSchemaError`` once the
    bounded retry budget is spent."""


def _parse_json(text: str) -> Any:
    """Recover the JSON object from a reply that may be fenced or prefaced.

    Deliberately forgiving about *shape* and not at all forgiving about *content*: it finds
    the object, and the schema validator decides whether it is acceptable.
    """
    stripped = _FENCE.sub("", text.strip())
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    start, end = stripped.find("{"), stripped.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(stripped[start : end + 1])
        except json.JSONDecodeError as exc:
            raise _SchemaMismatch(f"reply was not valid JSON: {exc}") from exc
    raise _SchemaMismatch("reply contained no JSON object")


__all__ = [
    "MVP_TASK_KINDS",
    "RESEARCH_PRODUCER_TASKS",
    "SERVED_TASK_KINDS",
    "MipLLMService",
]
