"""Durable Phase 6 evaluation service and serial worker.

The service returns after Postgres queueing.  The worker is deliberately separate and
receives the stored snapshot, never a mutable environment-selected profile.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Callable, cast
from uuid import uuid4

from mip_contracts.bounded import BoundedTTLCache
from mip_contracts.config import AppConfig
from mip_contracts.enums import (
    CacheOutcome,
    EvaluationJobState,
    EvaluationRunState,
    EvaluationStageState,
    LLMExecutionKind,
    ProviderCallOutcome,
    StageStatus,
)
from mip_contracts.errors import (
    EvaluationCancellationRequested,
    LLMProviderOutcomeUnknown,
)
from mip_contracts.evaluation import (
    DerivationKind,
    EvaluationExecutionContext,
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationPreflight,
    EvaluationRequest,
    EvaluationRun,
    EvaluationRunDetail,
    EvaluationRunMode,
    EvaluationService,
    EvaluationStageEvent,
    ProviderCallAttempt,
    ProviderPrice,
    ResolvedRoute,
)
from mip_contracts.ids import (
    EvaluationJobId,
    EvaluationRunId,
    EvaluationStageEventId,
    ModelRef,
    Money,
    ProviderCallId,
    RunId,
)
from mip_contracts.llm import CallLogEntry
from mip_contracts.research import standing_refresh_window

from .modes import plan_for


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode()).hexdigest()


class StalePreflight(ValueError):
    """The exact inputs used for a displayed preflight are no longer queueable."""


class ProviderOutcomeUnknown(LLMProviderOutcomeUnknown):
    """A request may have escaped the process; retrying automatically could double-spend."""


class EvaluationCancelled(EvaluationCancellationRequested):
    """Raised at a durable stage boundary after the operator requested cancellation."""


class WorkerState(str, Enum):
    """Worker-visible lifecycle states; every state change is an explicit table entry."""

    idle = "idle"
    recovery_checked = "recovery_checked"
    leased = "leased"
    running = "running"
    mode_running = "mode_running"
    stage_running = "stage_running"
    terminal = "terminal"
    attention_required = "attention_required"
    cancelled = "cancelled"
    failed = "failed"


class WorkerEvent(str, Enum):
    recovery_checked = "recovery_checked"
    no_job = "no_job"
    job_claimed = "job_claimed"
    job_started = "job_started"
    mode_started = "mode_started"
    mode_completed = "mode_completed"
    stage_started = "stage_started"
    stage_completed = "stage_completed"
    job_completed = "job_completed"
    provider_outcome_unknown = "provider_outcome_unknown"
    cancelled = "cancelled"
    job_failed = "job_failed"


TRANSITIONS: dict[tuple[WorkerState, WorkerEvent], WorkerState] = {
    (WorkerState.idle, WorkerEvent.recovery_checked): WorkerState.recovery_checked,
    (WorkerState.recovery_checked, WorkerEvent.no_job): WorkerState.idle,
    (WorkerState.recovery_checked, WorkerEvent.job_claimed): WorkerState.leased,
    (WorkerState.leased, WorkerEvent.job_started): WorkerState.running,
    (WorkerState.running, WorkerEvent.mode_started): WorkerState.mode_running,
    (WorkerState.mode_running, WorkerEvent.mode_completed): WorkerState.running,
    (
        WorkerState.mode_running,
        WorkerEvent.provider_outcome_unknown,
    ): WorkerState.attention_required,
    (WorkerState.mode_running, WorkerEvent.cancelled): WorkerState.cancelled,
    (WorkerState.mode_running, WorkerEvent.job_failed): WorkerState.failed,
    (WorkerState.running, WorkerEvent.stage_started): WorkerState.stage_running,
    (WorkerState.stage_running, WorkerEvent.stage_completed): WorkerState.running,
    (
        WorkerState.stage_running,
        WorkerEvent.provider_outcome_unknown,
    ): WorkerState.attention_required,
    (WorkerState.stage_running, WorkerEvent.cancelled): WorkerState.cancelled,
    (WorkerState.stage_running, WorkerEvent.job_failed): WorkerState.failed,
    (WorkerState.running, WorkerEvent.job_completed): WorkerState.terminal,
    (WorkerState.running, WorkerEvent.provider_outcome_unknown): WorkerState.attention_required,
    (WorkerState.running, WorkerEvent.cancelled): WorkerState.cancelled,
    (WorkerState.running, WorkerEvent.job_failed): WorkerState.failed,
}


def next_worker_state(state: WorkerState, event: WorkerEvent) -> WorkerState:
    """Apply the closed transition table; undeclared pairs are programming errors."""
    try:
        return TRANSITIONS[(state, event)]
    except KeyError as exc:
        raise ValueError(
            f"undeclared evaluation-worker transition: {state.value} + {event.value}"
        ) from exc


@dataclass
class ActiveEvaluationCallContext:
    """Runner-scoped mutable boundary state; never global and never shared between jobs."""

    run_id: EvaluationRunId
    stage: str = "worker"
    attempt: int = 1

    def set_stage(self, stage: str, attempt: int) -> None:
        self.stage = stage
        self.attempt = attempt

    def __call__(self, _task: Any, _model: Any) -> dict[str, object]:
        return {
            "evaluation_run_id": self.run_id,
            "evaluation_stage": self.stage,
            "evaluation_attempt": self.attempt,
        }


@dataclass(frozen=True)
class EvaluationTerminalDecision:
    job_state: EvaluationJobState
    run_state: EvaluationRunState
    reason: str


def reconcile_evaluation_terminal(report: Any) -> EvaluationTerminalDecision:
    """Reduce the complete ladder report into one honest durable terminal projection."""
    outcomes = [item for item in report.stages if not item.skipped]
    if any(item.status is StageStatus.error for item in outcomes):
        return EvaluationTerminalDecision(
            EvaluationJobState.failed, EvaluationRunState.failed, "ladder stage failed"
        )
    if any(item.status is StageStatus.held_budget for item in outcomes):
        return EvaluationTerminalDecision(
            EvaluationJobState.held_budget,
            EvaluationRunState.held_budget,
            "ladder held at budget boundary",
        )
    for item in outcomes:
        identity = item.detail.get("identity_status")
        outcome = item.detail.get("outcome")
        if identity == "AMBIGUOUS":
            return EvaluationTerminalDecision(
                EvaluationJobState.parked,
                EvaluationRunState.ambiguous,
                "research identity remained ambiguous",
            )
        if identity == "NOT_FOUND" and outcome not in {"error", "refused", "exhausted"}:
            return EvaluationTerminalDecision(
                EvaluationJobState.completed_degraded,
                EvaluationRunState.not_found,
                "research completed with identity not found",
            )
        if outcome in {"refused", "exhausted", "truncated"}:
            return EvaluationTerminalDecision(
                EvaluationJobState.completed_degraded,
                EvaluationRunState.completed_degraded,
                f"research completed with {outcome}",
            )
    if any(item.status is StageStatus.cut for item in outcomes):
        return EvaluationTerminalDecision(
            EvaluationJobState.completed_degraded,
            EvaluationRunState.rejected,
            "ladder cut or gate rejection",
        )
    if any(item.status is StageStatus.deferred for item in outcomes):
        return EvaluationTerminalDecision(
            EvaluationJobState.parked,
            EvaluationRunState.parked,
            "ladder deferred for later operator attention",
        )
    return EvaluationTerminalDecision(
        EvaluationJobState.completed, EvaluationRunState.completed, "all required stages advanced"
    )


class EvaluationCallLogSink:
    """Bridge one LLM instance to its exact evaluation-run provider-call ledger.

    It is intentionally duck-typed: ``llm`` still depends only on contracts and need not
    import the orchestrator.  Intent is written immediately before dispatch; final call
    observation is a distinct immutable record, preserving the uncertainty window.
    """

    def __init__(self, *, store: Any) -> None:
        self.store = store
        self._intents: dict[ProviderCallId, ProviderCallAttempt] = {}

    def record_call_intent(self, entry: CallLogEntry) -> None:
        self._record(entry, ProviderCallOutcome.intended, terminal=False)

    def record_call(self, entry: CallLogEntry) -> None:
        self.store.record_call(entry)
        if entry.evaluation_run_id is not None:
            self._record(
                entry,
                ProviderCallOutcome(entry.outcome or ProviderCallOutcome.failed.value),
                terminal=True,
            )

    def _record(self, entry: CallLogEntry, outcome: ProviderCallOutcome, *, terminal: bool) -> None:
        if entry.evaluation_run_id is None or entry.evaluation_stage is None:
            return
        at = entry.at or _now()
        call_id = entry.provider_call_id
        if call_id is None:
            # Compatibility for callers outside MipLLMService.  Evaluation production
            # always creates the ID before intent; a legacy direct sink call can still be
            # audited, but cannot pretend to be a matched production attempt.
            call_id = ProviderCallId(str(uuid4()))
        run_detail = self.store.run_detail(entry.evaluation_run_id)
        snapshot = run_detail.run.snapshot if run_detail is not None else None
        route = (
            next((item for item in snapshot.routes if item.task is entry.task), None)
            if snapshot is not None
            else None
        )
        if route is not None and entry.model not in route.chain:
            raise ValueError(
                f"actual model {entry.model} is outside persisted route {list(route.chain)}"
            )
        price = snapshot.price_snapshot.get(entry.model) if snapshot is not None else None
        possible_high = (
            snapshot.budget_reservation or snapshot.hard_ceiling
            if snapshot is not None
            else Money(0)
        )
        intended = self._intents.get(call_id)
        attempt = ProviderCallAttempt(
            call_id=call_id,
            run_id=entry.evaluation_run_id,
            stage=entry.evaluation_stage,
            attempt=entry.evaluation_attempt or 1,
            provider_attempt_ordinal=entry.provider_attempt_ordinal,
            task=entry.task,
            outcome=outcome,
            requested_route=route.chain if route is not None else (),
            provider=str(entry.model).split("/", 1)[0],
            model=entry.model,
            gateway=entry.gateway or (route.gateway if route is not None else None),
            search_backend=entry.search_engine
            or (route.search_backend if route is not None else None),
            prompt_version=(
                snapshot.prompt_versions.get("research") if snapshot is not None else None
            ),
            prompt_hash=(snapshot.prompt_hashes.get("research") if snapshot is not None else None),
            input_price_per_mtok=(price.input_per_mtok if price is not None else Money(0)),
            output_price_per_mtok=(price.output_per_mtok if price is not None else Money(0)),
            search_price=(price.per_search if price is not None else Money(0)),
            tokens_in=entry.tokens_in,
            tokens_out=entry.tokens_out,
            searches_used=entry.searches_used,
            duration_ms=entry.duration_ms,
            cost=entry.cost,
            possible_cost_low=Money(0) if outcome is ProviderCallOutcome.intended else entry.cost,
            possible_cost_high=(
                possible_high
                if outcome
                in {
                    ProviderCallOutcome.intended,
                    ProviderCallOutcome.provider_outcome_unknown,
                }
                else entry.cost
            ),
            error_code=entry.error_code,
            started_at=(intended.started_at if intended is not None else at),
            dispatched_at=(intended.dispatched_at if intended is not None else at),
            completed_at=at if terminal else None,
        )
        self.store.record_provider_call_attempt(attempt)
        if terminal:
            self._intents.pop(call_id, None)
        else:
            self._intents[call_id] = attempt


class EvaluationApplicationService(EvaluationService):
    """The only application facade used by browser/CLI adapters.

    ``store`` is a structural protocol on purpose: components retain the repository's
    contracts-only build dependency while composition supplies the concrete Postgres store.
    """

    def __init__(
        self,
        *,
        store: Any,
        config: AppConfig,
        profile_resolver: Callable[..., Any] | None = None,
        code_version: str = "unknown",
        schema_version: str = "phase6",
        max_preflight_entries: int = 1_000,
        preflight_ttl_seconds: float = 900.0,
    ) -> None:
        if type(store).__name__ == "InMemoryStore":
            raise RuntimeError("evaluation service requires Postgres; InMemoryStore is test-only")
        self.store = store
        self.config = config
        self.profile_resolver: Callable[..., Any] = profile_resolver or (lambda _profile: config)
        self.code_version = code_version
        self.schema_version = schema_version
        self._issued_preflights = BoundedTTLCache[str, EvaluationPreflight](
            max_entries=max_preflight_entries, ttl_seconds=preflight_ttl_seconds
        )
        self._queue_lock = threading.RLock()

    def for_store(self, store: Any) -> EvaluationApplicationService:
        """Bind the facade to a request store while sharing only cache/idempotency state."""
        bound = EvaluationApplicationService(
            store=store,
            config=self.config,
            profile_resolver=self.profile_resolver,
            code_version=self.code_version,
            schema_version=self.schema_version,
            max_preflight_entries=self._issued_preflights.max_entries,
            preflight_ttl_seconds=self._issued_preflights.ttl_seconds,
        )
        bound._issued_preflights = self._issued_preflights
        bound._queue_lock = self._queue_lock
        return bound

    def _resolved_profile(
        self, profile: str, execution: LLMExecutionKind
    ) -> tuple[AppConfig, dict[str, Any]]:
        if execution is LLMExecutionKind.local:
            try:
                resolved = self.profile_resolver(profile, execution)
            except TypeError as exc:
                raise ValueError(
                    "the configured profile catalog does not provide local LLM execution"
                ) from exc
        else:
            resolved = self.profile_resolver(profile)
        if isinstance(resolved, AppConfig):
            return resolved, {}
        app = getattr(resolved, "app", None)
        if not isinstance(app, AppConfig):
            raise TypeError(
                "evaluation profile resolver must return AppConfig or a materialized profile"
            )
        runtime = getattr(resolved, "runtime", None)
        components = getattr(resolved, "components", None)
        return app, {
            "runtime": runtime.model_dump(mode="json") if runtime is not None else {},
            "components": components if isinstance(components, dict) else {},
            "config_key": getattr(resolved, "config_key", str(profile)),
        }

    def _snapshot(
        self,
        request: EvaluationRequest,
        config: AppConfig,
        materialized: dict[str, Any],
        revision: Any,
        source: EvaluationRunDetail | None,
        cache_generation: str | None = None,
    ) -> EvaluationExecutionSnapshot:
        llm_block = materialized.get("components", {}).get("llm", {})
        llm_routes = {
            item.get("task"): item
            for item in llm_block.get("routing", ())
            if isinstance(item, dict)
        }
        routes = tuple(
            ResolvedRoute(
                task=entry.task,
                chain=tuple(entry.chain),
                gateway=(
                    entry.gateway
                    or (
                        "codex-cli"
                        if llm_block.get("execution", {}).get("kind") == "local"
                        else (
                            llm_block.get("gateway", {}).get("base_url")
                            if llm_block.get("gateway", {}).get("enabled")
                            else None
                        )
                    )
                ),
                search_backend=(
                    entry.search_backend
                    or llm_routes.get(entry.task.value, {}).get("search_backend")
                ),
                reasoning_effort={
                    model: settings["effort"]
                    for model, settings in llm_block.get("model_reasoning", {}).items()
                    if model in entry.chain and isinstance(settings, dict) and "effort" in settings
                },
                panel_members=(
                    tuple(config.panel.members) if entry.task.value == "research_r2_panel" else ()
                ),
            )
            for entry in config.routing.entries
        )
        envelope = {
            "app": config.model_dump(mode="json"),
            "runtime": materialized.get("runtime", {}),
            "components": materialized.get("components", {}),
            "profile_config_key": materialized.get("config_key", str(request.profile)),
        }
        config_json = _canonical_json(envelope)
        # ADR-0017: the standing generation names the configured refresh window rather
        # than the old open-ended ``"current"``, so the intended cadence rides in every
        # research cache key a standing run produces. A replicate still forces a fresh
        # generation and an explicit request still wins.
        standing = standing_refresh_window(config.research.refresh_days)
        generation = (
            request.cache_generation
            or cache_generation
            or (f"replicate-{uuid4()}" if request.mode is EvaluationRunMode.replicate else standing)
        )
        prices = {
            ModelRef(model): ProviderPrice.model_validate(value)
            for model, value in llm_block.get("pricing", {}).items()
        }
        estimate = sum((stage.budget or Decimal(0) for stage in config.ladder), Decimal(0))
        if estimate == 0 and request.mode is not EvaluationRunMode.replay:
            estimate = config.budgets.research_run_estimate
        if request.mode is EvaluationRunMode.replay:
            estimate = Decimal(0)
        prompt_versions = {"research": config.research.prompt_version}
        eligible: tuple[str, ...] = ()
        if request.mode is EvaluationRunMode.reuse and source is not None:
            eligible = tuple(
                [str(item) for item in source.research_run_ids]
                + [item.artifact_id for item in source.artifacts]
            )
        return EvaluationExecutionSnapshot(
            profile=request.profile.value,
            execution=request.execution,
            seed_hash=revision.content_hash,
            routes=routes,
            config_json=config_json,
            config_hash=hashlib.sha256(config_json.encode()).hexdigest(),
            prompt_versions=prompt_versions,
            prompt_hashes={name: _hash(version) for name, version in prompt_versions.items()},
            price_snapshot=prices,
            pricing_version=_hash(
                {key: value.model_dump(mode="json") for key, value in prices.items()}
            ),
            score_version="configured-score-v1",
            reason_registry_version="configured-reasons-v1",
            code_version=self.code_version,
            schema_version=self.schema_version,
            cache_generation=generation,
            cache_policy=(
                "fresh" if request.mode is EvaluationRunMode.replicate else request.mode.value
            ),
            eligible_reused_artifact_ids=eligible,
            mode_truth={mode.value: request.mode is mode for mode in EvaluationRunMode},
            mode_plan=plan_for(request.mode),
            expected_cost_low=Money(0 if request.mode is EvaluationRunMode.replay else estimate),
            expected_cost_high=Money(estimate),
            budget_reservation=Money(estimate),
            hard_ceiling=config.budgets.per_record_ceiling,
        )

    def _source(self, request: EvaluationRequest) -> EvaluationRunDetail | None:
        modes_requiring_source = {
            EvaluationRunMode.reuse,
            EvaluationRunMode.replicate,
            EvaluationRunMode.rerender,
            EvaluationRunMode.replay,
        }
        if request.mode not in modes_requiring_source:
            return None
        if request.source_run_id is None:
            raise ValueError(f"{request.mode.value} requires an explicit source evaluation run")
        source = self.store.run_detail(request.source_run_id)
        if source is None:
            raise ValueError("source evaluation run does not exist")
        if source.run.seed_revision_id != request.seed_revision_id:
            raise ValueError("derived evaluation must retain the source immutable seed revision")
        if source.run.state not in {
            EvaluationRunState.completed,
            EvaluationRunState.completed_degraded,
            EvaluationRunState.ambiguous,
            EvaluationRunState.not_found,
        }:
            raise ValueError("derived evaluation requires a terminal reusable source")
        if source.job is None or source.job.state not in {
            EvaluationJobState.completed,
            EvaluationJobState.completed_degraded,
            EvaluationJobState.parked,
        }:
            raise ValueError("derived evaluation source has no consistent terminal job")
        if source.run.sandbox is None:
            raise ValueError("derived evaluation source has no isolated sandbox")
        return source

    def preflight(
        self, request: EvaluationRequest, *, cache_generation: str | None = None
    ) -> EvaluationPreflight:
        revision = self.store.seed_revision(request.seed_revision_id)
        if revision is None:
            raise ValueError("unknown immutable seed revision")
        source = self._source(request)
        config, materialized = self._resolved_profile(request.profile.value, request.execution)
        snapshot = self._snapshot(request, config, materialized, revision, source, cache_generation)
        if request.mode is EvaluationRunMode.reuse and source is not None:
            source_routes = {
                route.task: route.chain
                for route in source.run.snapshot.routes
                if route.task.value.startswith("research_")
            }
            target_routes = {
                route.task: route.chain
                for route in snapshot.routes
                if route.task.value.startswith("research_")
            }
            if (
                source_routes != target_routes
                or source.run.snapshot.prompt_hashes != snapshot.prompt_hashes
                or source.run.snapshot.schema_version != snapshot.schema_version
            ):
                raise ValueError(
                    "reuse source does not match the complete research cache safety key"
                )
        # The already-validated canonical revision string is the one and only serializer.
        payload = revision.research_seed_json
        estimate = snapshot.expected_cost_high
        fingerprint = _hash(
            {
                "request": request.model_dump(mode="json"),
                "revision": revision.content_hash,
                "snapshot": snapshot.model_dump(mode="json"),
                "payload": payload,
            }
        )
        preflight = EvaluationPreflight(
            fingerprint=fingerprint,
            snapshot=snapshot,
            outbound_seed_json=payload,
            estimated_cost=Money(estimate),
            ceiling=config.budgets.per_record_ceiling,
            blocking_reasons=("estimated spend exceeds ceiling",)
            if estimate > config.budgets.per_record_ceiling
            else (),
            stage_plan=(
                ("dossier", "render_review")
                if request.mode is EvaluationRunMode.rerender
                else (
                    ("replay",)
                    if request.mode is EvaluationRunMode.replay
                    else (
                        tuple(
                            stage.name
                            for stage in config.ladder
                            if "research" not in stage.name
                            and "research" not in stage.stage_fn_entrypoint
                        )
                        if request.mode is EvaluationRunMode.reuse
                        else tuple(stage.name for stage in config.ladder)
                    )
                )
            ),
        )
        self._issued_preflights.put(preflight.fingerprint, preflight)
        return preflight

    def queue(
        self,
        request: EvaluationRequest,
        preflight_fingerprint: str,
        *,
        candidate_effect_id: str | None = None,
    ) -> EvaluationRunId:
        with self._queue_lock:
            seed = self.store.seed_revision(request.seed_revision_id)
            if seed is None:
                raise ValueError("evaluation seed revision does not exist")
            if seed.candidate_effect_id != candidate_effect_id:
                raise ValueError(
                    "candidate-bound seeds require the dedicated exact-effect queue path"
                )
            request_hash = _hash(
                request.model_dump(mode="json")
                if candidate_effect_id is None
                else {
                    "request": request.model_dump(mode="json"),
                    "candidate_effect_id": candidate_effect_id,
                }
            )
            existing = self.store.evaluation_run_for_request(preflight_fingerprint, request_hash)
            if existing is not None:
                self._issued_preflights.pop(preflight_fingerprint, None)
                return existing
            issued = self._issued_preflights.get(preflight_fingerprint)
            generation = (
                issued.snapshot.cache_generation
                if issued is not None and request.mode is EvaluationRunMode.replicate
                else None
            )
            preflight = self.preflight(request, cache_generation=generation)
            if preflight.fingerprint != preflight_fingerprint:
                raise StalePreflight(
                    "preflight inputs, routes, price/config, or seed changed; refresh first"
                )
            if preflight.blocking_reasons:
                raise ValueError("; ".join(preflight.blocking_reasons))
            run_id = EvaluationRunId(str(uuid4()))
            derivations = {
                EvaluationRunMode.replicate: DerivationKind.replicate,
                EvaluationRunMode.rerender: DerivationKind.rerender,
                EvaluationRunMode.replay: DerivationKind.replay,
            }
            run = EvaluationRun(
                run_id=run_id,
                seed_revision_id=request.seed_revision_id,
                experiment_id=request.experiment_id,
                mode=request.mode,
                snapshot=preflight.snapshot,
                retry_of=request.source_run_id
                if getattr(request, "derivation", None)
                and getattr(request, "derivation").value == "retry"
                else None,
                derived_from=request.source_run_id if request.source_run_id is not None else None,
                derivation=getattr(request, "derivation", None) or derivations.get(request.mode),
                preflight_fingerprint=preflight.fingerprint,
                request_hash=request_hash,
                created_at=_now(),
            )
            persisted = self.store.queue_evaluation(
                run,
                EvaluationJob(
                    job_id=EvaluationJobId(str(uuid4())),
                    run_id=run_id,
                    # The store owns the durable sequence; this is only a contract placeholder.
                    sequence=1,
                    possible_cost=Money(0),
                    candidate_effect_id=candidate_effect_id,
                    created_at=_now(),
                    updated_at=_now(),
                ),
                preflight_fingerprint=preflight.fingerprint,
                request_hash=request_hash,
            )
            self._issued_preflights.pop(preflight_fingerprint, None)
            return persisted

    def queue_candidate(
        self,
        request: EvaluationRequest,
        preflight_fingerprint: str,
        candidate_effect_id: str,
    ) -> EvaluationRunId:
        """Queue a Phase-8.3 evaluation without a nullable/legacy downgrade path."""
        if not candidate_effect_id.strip():
            raise ValueError("canonical candidate evaluation requires its exact effect ID")
        return self.queue(
            request,
            preflight_fingerprint,
            candidate_effect_id=candidate_effect_id,
        )

    def cancel(self, run: EvaluationRunId) -> None:
        self.store.request_evaluation_cancel(run)

    def archive(self, run: EvaluationRunId) -> None:
        """Archive through the execution owner; reproducibility rows remain immutable."""
        self.store.archive_evaluation_run(run)

    def derive(self, source: EvaluationRunId, request: Any) -> EvaluationRunId:
        detail = self.store.run_detail(source)
        if detail is None:
            raise ValueError("source evaluation run does not exist")
        request = request.model_copy(update={"source_run_id": source})
        return self.queue(request, self.preflight(request).fingerprint)

    def status(self, run: EvaluationRunId):
        detail = self.store.run_detail(run)
        if detail is None:
            raise ValueError("evaluation run does not exist")
        return detail


class EvaluationWorker:
    """One claim/run/finish cycle. A process supervisor may call ``run_once`` repeatedly."""

    def __init__(
        self,
        *,
        store: Any,
        materializer: Any,
        runner_factory: Callable[
            [EvaluationExecutionSnapshot, ActiveEvaluationCallContext, Callable[[], None]], Any
        ],
        mode_executor_factory: Callable[[EvaluationExecutionSnapshot, Any, Any], Any] | None = None,
        worker_id: str,
        lease_seconds: int = 60,
        heartbeat_seconds: int = 15,
        heartbeat_store_factory: Callable[[], Any] | None = None,
    ) -> None:
        if type(store).__name__ == "InMemoryStore":
            raise RuntimeError("evaluation worker requires Postgres; InMemoryStore is test-only")
        self.store = store
        self.materializer = materializer
        self.runner_factory = runner_factory
        self.mode_executor_factory = mode_executor_factory
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        if heartbeat_seconds * 2 >= lease_seconds:
            raise ValueError("worker heartbeat must be safely below half the lease interval")
        self.heartbeat_seconds = heartbeat_seconds
        self.heartbeat_store_factory = heartbeat_store_factory
        self._stage_attempts: dict[tuple[EvaluationRunId, str], int] = {}
        self._call_context: ActiveEvaluationCallContext | None = None
        self._heartbeat_lost: BaseException | None = None
        self._worker_state = WorkerState.idle

    def _transition(self, event: WorkerEvent) -> WorkerState:
        self._worker_state = next_worker_state(self._worker_state, event)
        return self._worker_state

    def _recover(self) -> None:
        self.store.recover_orphaned_evaluation_runs()
        self._transition(WorkerEvent.recovery_checked)

    def _claim(self) -> EvaluationJob | None:
        job = self.store.claim_evaluation_job(self.worker_id, self.lease_seconds)
        if job is None:
            self._transition(WorkerEvent.no_job)
            return None
        self._transition(WorkerEvent.job_claimed)
        return job

    def _start_claimed_job(self, job: EvaluationJob) -> None:
        self.store.start_evaluation_job(job.job_id, self.worker_id)
        self._transition(WorkerEvent.job_started)

    def _project_terminal(
        self,
        job: EvaluationJob,
        *,
        job_state: str,
        run_state: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Persist the terminal projection only after the worker table reaches terminal."""
        self._transition(WorkerEvent.job_completed)
        self.store.finish_evaluation_job(
            job.job_id,
            self.worker_id,
            job_state,
            run_state=run_state,
            detail=detail,
        )

    def run_once(self) -> EvaluationRunId | None:
        self._worker_state = WorkerState.idle
        self._recover()
        job = self._claim()
        if job is None:
            return None
        self._start_claimed_job(job)
        return self._run_claimed(job)

    def _run_claimed(self, job: EvaluationJob) -> EvaluationRunId:
        detail: EvaluationRunDetail = self.store.run_detail(job.run_id)
        assert detail is not None
        run = detail.run
        stop_heartbeat = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(job.job_id, stop_heartbeat),
            name=f"evaluation-heartbeat-{job.job_id}",
            daemon=True,
        )
        self._heartbeat_lost = None
        heartbeat.start()
        try:
            self._call_context = ActiveEvaluationCallContext(run.run_id)

            def cancel_check() -> None:
                self._check_cancel_or_lease(job.job_id)

            mode_executor = (
                self.mode_executor_factory(run.snapshot, self._call_context, cancel_check)
                if self.mode_executor_factory is not None
                and run.mode
                in {
                    EvaluationRunMode.reuse,
                    EvaluationRunMode.rerender,
                    EvaluationRunMode.replay,
                }
                else None
            )
            source = (
                self.store.run_detail(run.derived_from) if run.derived_from is not None else None
            )
            if run.mode in {EvaluationRunMode.rerender, EvaluationRunMode.replay}:
                if mode_executor is None or source is None:
                    raise RuntimeError("typed evaluation mode executor is not configured")
                stage_name = run.mode.value
                self._evaluation_mode_start(job.job_id, run.run_id, stage_name)
                mode_result = (
                    mode_executor.rerender(run, source)
                    if run.mode is EvaluationRunMode.rerender
                    else mode_executor.replay(run, source)
                )
                self.store.record_evaluation_stage(
                    EvaluationStageEvent(
                        event_id=EvaluationStageEventId(str(uuid4())),
                        run_id=run.run_id,
                        stage=stage_name,
                        attempt=self._stage_attempt(run.run_id, stage_name),
                        state=EvaluationStageState.completed,
                        detail=mode_result.model_dump(mode="json"),
                        completed_at=_now(),
                    )
                )
                self._transition(WorkerEvent.mode_completed)
                self._project_terminal(job, job_state="completed")
            else:
                sandbox = run.sandbox
                if sandbox is None:
                    revision = self.store.seed_revision(run.seed_revision_id)
                    if revision is None:
                        raise RuntimeError("evaluation seed was lost")
                    sandbox = self.materializer.materialize(revision, run.run_id)
                    self.store.attach_evaluation_sandbox(sandbox)
                revision = self.store.seed_revision(run.seed_revision_id)
                if revision is None:
                    raise RuntimeError("evaluation seed was lost")

                runner = self.runner_factory(run.snapshot, self._call_context, cancel_check)
                if run.mode is EvaluationRunMode.reuse:
                    if mode_executor is None or source is None:
                        raise RuntimeError("typed evaluation reuse executor is not configured")
                    self._evaluation_mode_start(job.job_id, run.run_id, "reuse")
                    mode_result = mode_executor.reuse(run, source, sandbox)
                    self.store.record_evaluation_stage(
                        EvaluationStageEvent(
                            event_id=EvaluationStageEventId(str(uuid4())),
                            run_id=run.run_id,
                            stage="reuse",
                            attempt=self._stage_attempt(run.run_id, "reuse"),
                            state=EvaluationStageState.completed,
                            detail=mode_result.model_dump(mode="json"),
                            completed_at=_now(),
                        )
                    )
                    self._transition(WorkerEvent.mode_completed)
                    runner.ladder = [
                        spec
                        for spec in runner.ladder
                        if "research" not in spec.name
                        and "research" not in spec.stage_fn_entrypoint
                    ]
                # Runner instances are fresh per job. Set the additive context and start
                # callback on this instance rather than any module/global collaborator.
                runner.evaluation_context = EvaluationExecutionContext(
                    run_id=run.run_id,
                    sandbox_person_id=sandbox.person_id,
                    sandbox_household_id=sandbox.household_id,
                    snapshot=run.snapshot,
                    research_seed=revision.research_seed,
                )
                original_on_result = runner.on_result

                def on_result(household: Any, stage: str, result: Any) -> None:
                    if original_on_result is not None:
                        original_on_result(household, stage, result)
                    stage_state = {
                        StageStatus.advanced: EvaluationStageState.advanced,
                        StageStatus.deferred: EvaluationStageState.deferred,
                        StageStatus.cut: EvaluationStageState.cut,
                        StageStatus.held_budget: EvaluationStageState.held_budget,
                        StageStatus.error: EvaluationStageState.failed,
                    }[result.status]
                    self.store.record_evaluation_stage(
                        EvaluationStageEvent(
                            event_id=EvaluationStageEventId(str(uuid4())),
                            run_id=run.run_id,
                            stage=stage,
                            attempt=self._stage_attempt(run.run_id, stage),
                            state=stage_state,
                            detail={
                                "status": result.status.value,
                                "cost": str(result.cost),
                                "detail": result.detail,
                            },
                            cache_outcome=cast(CacheOutcome, "hit" if result.cached else "miss"),
                            completed_at=_now(),
                        )
                    )
                    self._transition(WorkerEvent.stage_completed)
                    self.store.heartbeat_evaluation_job(
                        job.job_id, self.worker_id, self.lease_seconds
                    )

                runner.on_result = on_result
                runner.on_stage_start = lambda _household, stage: self._evaluation_stage_start(
                    job.job_id, run.run_id, stage
                )
                report = runner.run_record(sandbox.household_id, run_id=RunId(str(run.run_id)))
                for outcome in report.stages:
                    if outcome.skipped:
                        # The kill can land after run_state commits but before the worker
                        # appends its terminal lifecycle event. Complete that open attempt
                        # exactly once; a stage with an existing terminal event remains
                        # untouched.
                        recovery_attempt = self._unclosed_skipped_stage_attempt(
                            run.run_id, outcome.stage
                        )
                        if recovery_attempt is not None:
                            self.store.record_evaluation_stage(
                                EvaluationStageEvent(
                                    event_id=EvaluationStageEventId(str(uuid4())),
                                    run_id=run.run_id,
                                    stage=outcome.stage,
                                    attempt=recovery_attempt,
                                    state=EvaluationStageState.completed,
                                    detail={"status": "advanced", "recovered_from_run_state": True},
                                    completed_at=_now(),
                                )
                            )
                        continue
                    current = self.store.run_detail(run.run_id)
                    attempt = self._stage_attempt(run.run_id, outcome.stage)
                    already_terminal = current is not None and any(
                        event.stage == outcome.stage
                        and event.attempt == attempt
                        and event.completed_at is not None
                        for event in current.stages
                    )
                    if not already_terminal:
                        stage_state = {
                            StageStatus.advanced: EvaluationStageState.advanced,
                            StageStatus.deferred: EvaluationStageState.deferred,
                            StageStatus.cut: EvaluationStageState.cut,
                            StageStatus.held_budget: EvaluationStageState.held_budget,
                            StageStatus.error: EvaluationStageState.failed,
                        }[outcome.status]
                        self.store.record_evaluation_stage(
                            EvaluationStageEvent(
                                event_id=EvaluationStageEventId(str(uuid4())),
                                run_id=run.run_id,
                                stage=outcome.stage,
                                attempt=attempt,
                                state=stage_state,
                                detail={
                                    "status": outcome.status.value,
                                    "cost": str(outcome.cost),
                                    "detail": outcome.detail,
                                },
                                cache_outcome=cast(
                                    CacheOutcome, "hit" if outcome.cached else "miss"
                                ),
                                completed_at=_now(),
                            )
                        )
                decision = reconcile_evaluation_terminal(report)
                self._project_terminal(
                    job,
                    job_state=decision.job_state.value,
                    run_state=decision.run_state.value,
                    detail={"reason": decision.reason},
                )
        except (ProviderOutcomeUnknown, LLMProviderOutcomeUnknown) as exc:
            self._transition(WorkerEvent.provider_outcome_unknown)
            self._record_active_terminal(
                run.run_id,
                EvaluationStageState.provider_outcome_unknown,
                {"error": str(exc)},
            )
            self.store.finish_evaluation_job(job.job_id, self.worker_id, "attention_required")
        except EvaluationCancelled as exc:
            self._transition(WorkerEvent.cancelled)
            self._record_active_terminal(
                run.run_id, EvaluationStageState.cancelled, {"reason": str(exc)}
            )
            self.store.finish_evaluation_job(job.job_id, self.worker_id, "cancelled")
        except Exception as exc:
            self._transition(WorkerEvent.job_failed)
            self._record_active_terminal(
                run.run_id,
                EvaluationStageState.failed,
                {"error": type(exc).__name__, "message": str(exc)},
            )
            self.store.finish_evaluation_job(job.job_id, self.worker_id, "failed")
            raise
        finally:
            stop_heartbeat.set()
            heartbeat.join(timeout=max(1, self.heartbeat_seconds * 2))
            self._call_context = None
        return job.run_id

    def _evaluation_stage_start(
        self, job_id: EvaluationJobId, run_id: EvaluationRunId, stage: str
    ) -> EvaluationStageEventId:
        if self.store.evaluation_cancel_requested(job_id):
            raise EvaluationCancelled("cancellation requested before the next stage")
        attempt = self._stage_attempt(run_id, stage)
        if self._call_context is not None:
            self._call_context.set_stage(stage, attempt)
        self._transition(WorkerEvent.stage_started)
        return self.store.record_evaluation_stage(
            EvaluationStageEvent(
                event_id=EvaluationStageEventId(str(uuid4())),
                run_id=run_id,
                stage=stage,
                attempt=attempt,
                state=EvaluationStageState.running,
                started_at=_now(),
            )
        )

    def _evaluation_mode_start(
        self, job_id: EvaluationJobId, run_id: EvaluationRunId, stage: str
    ) -> EvaluationStageEventId:
        if self.store.evaluation_cancel_requested(job_id):
            raise EvaluationCancelled("cancellation requested before the next mode")
        attempt = self._stage_attempt(run_id, stage)
        if self._call_context is not None:
            self._call_context.set_stage(stage, attempt)
        self._transition(WorkerEvent.mode_started)
        return self.store.record_evaluation_stage(
            EvaluationStageEvent(
                event_id=EvaluationStageEventId(str(uuid4())),
                run_id=run_id,
                stage=stage,
                attempt=attempt,
                state=EvaluationStageState.running,
                started_at=_now(),
            )
        )

    def _stage_attempt(self, run_id: EvaluationRunId, stage: str) -> int:
        """Return this worker's durable attempt number for a stage.

        A process can die after recording ``running`` but before a terminal event.  The
        recovery worker must preserve that abandoned attempt and append the retry as the
        next attempt; otherwise the immutable stage-event uniqueness key turns a safe
        restart into a failed job.
        """
        key = (run_id, stage)
        if key not in self._stage_attempts:
            detail = self.store.run_detail(run_id)
            previous = (
                []
                if detail is None
                else [event.attempt for event in detail.stages if event.stage == stage]
            )
            self._stage_attempts[key] = max(previous, default=0) + 1
        return self._stage_attempts[key]

    def _unclosed_skipped_stage_attempt(self, run_id: EvaluationRunId, stage: str) -> int | None:
        """Find a committed runner stage which still lacks its lifecycle terminal event."""
        detail = self.store.run_detail(run_id)
        events = (
            [] if detail is None else [event for event in detail.stages if event.stage == stage]
        )
        if any(event.completed_at is not None for event in events):
            return None
        return max((event.attempt for event in events), default=1)

    def _check_cancel_or_lease(self, job_id: EvaluationJobId) -> None:
        if self._heartbeat_lost is not None:
            raise EvaluationCancelled(f"evaluation lease was lost: {self._heartbeat_lost}")
        if self.store.evaluation_cancel_requested(job_id):
            raise EvaluationCancelled("cancellation requested before outbound provider attempt")

    def _heartbeat_loop(self, job_id: EvaluationJobId, stop: threading.Event) -> None:
        heartbeat_store = (
            self.heartbeat_store_factory()
            if self.heartbeat_store_factory is not None
            else self.store
        )
        owns_store = heartbeat_store is not self.store
        try:
            while not stop.wait(self.heartbeat_seconds):
                heartbeat_store.heartbeat_evaluation_job(job_id, self.worker_id, self.lease_seconds)
        except BaseException as exc:  # noqa: BLE001 - conveyed to the owning execution thread
            self._heartbeat_lost = exc
            stop.set()
        finally:
            if owns_store:
                heartbeat_store.close()

    def _record_active_terminal(
        self,
        run_id: EvaluationRunId,
        state: EvaluationStageState,
        detail: dict[str, Any],
    ) -> None:
        if self._call_context is None:
            return
        current = self.store.run_detail(run_id)
        events = () if current is None else current.stages
        matching = [
            event
            for event in events
            if event.stage == self._call_context.stage
            and event.attempt == self._call_context.attempt
        ]
        if not matching or any(event.completed_at is not None for event in matching):
            return
        self.store.record_evaluation_stage(
            EvaluationStageEvent(
                event_id=EvaluationStageEventId(str(uuid4())),
                run_id=run_id,
                stage=self._call_context.stage,
                attempt=self._call_context.attempt,
                state=state,
                detail=detail,
                completed_at=_now(),
            )
        )


__all__ = [
    "EvaluationApplicationService",
    "EvaluationCallLogSink",
    "EvaluationCancelled",
    "EvaluationWorker",
    "TRANSITIONS",
    "ProviderOutcomeUnknown",
    "StalePreflight",
    "WorkerEvent",
    "WorkerState",
    "next_worker_state",
]
