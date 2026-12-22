from __future__ import annotations

import os

import pytest

from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.enums import (
    EvaluationJobState,
    EvaluationRunMode,
    EvaluationRunState,
    StageStatus,
    TaskKind,
)
from mip_contracts.evaluation import EvaluationRequest, SeedIdentity, unknown_evaluation_assertions
from mip_contracts.ids import ModelRef, ProviderCallId
from mip_contracts.llm import CallLogEntry
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.stages import StageResult
from mip_contracts.testing.memory_store import InMemoryStore
from mip_ingest.evaluation import EvaluationSeedMaterializer
from mip_orchestrator.evaluation import (
    EvaluationApplicationService,
    EvaluationCallLogSink,
    EvaluationTerminalDecision,
    EvaluationWorker,
    reconcile_evaluation_terminal,
)
from mip_orchestrator.evaluation_runtime import EvaluationProfileCatalog
from mip_orchestrator.modes import plan_for
from mip_orchestrator.registry import StageRegistry
from mip_orchestrator.run_state import InMemoryRunStateStore
from mip_orchestrator.runner import Runner
from mip_workbench.commands import WorkbenchCommands


class DurableUnitStore:
    def __init__(self) -> None:
        self.inner = InMemoryStore()

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def record_call(self, _entry) -> None:
        pass


def _revision(store: DurableUnitStore):
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("execution truth")
    return commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )


def test_selected_profile_and_every_resolved_route_are_persisted_before_queueing() -> None:
    store = DurableUnitStore()
    revision = _revision(store)
    service = EvaluationApplicationService(
        store=store,
        config=AppConfig(),
        profile_resolver=EvaluationProfileCatalog("config.yaml").resolve,
    )
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="medium")
    preflight = service.preflight(request)
    run_id = service.queue(request, preflight.fingerprint)
    detail = store.run_detail(run_id)
    assert detail is not None
    assert detail.run.snapshot == preflight.snapshot
    assert detail.run.snapshot.profile == "medium"
    assert detail.run.snapshot.seed_hash == revision.content_hash
    assert detail.run.snapshot.routes
    assert detail.run.snapshot.price_snapshot
    assert all(route.chain for route in detail.run.snapshot.routes)


def test_low_medium_and_high_execute_their_own_persisted_profile_snapshot() -> None:
    catalog = EvaluationProfileCatalog("config.yaml")
    profiles = {name: catalog.resolve(name) for name in ("low", "medium", "high")}
    assert profiles["low"].config_key == "low"
    assert profiles["medium"].config_key == "mid"
    assert profiles["high"].config_key == "high"
    assert (
        profiles["low"].app.routing.entries[0].chain
        != profiles["medium"].app.routing.entries[0].chain
    )
    assert profiles["medium"].app.routing.entries == profiles["high"].app.routing.entries
    for invalid in ("mid", "unknown", ""):
        with pytest.raises(ValueError):
            EvaluationRequest(seed_revision_id="revision", profile=invalid)


def test_local_execution_selects_the_gpt_only_profile_and_freezes_the_transport() -> None:
    catalog = EvaluationProfileCatalog("config.yaml")
    local = catalog.resolve("low", "local")
    assert local.config_key == "local"
    assert local.components["llm"]["execution"] == {"kind": "local", "local_only": True}
    assert {str(model) for entry in local.app.routing.entries for model in entry.chain} <= {
        "codex/gpt-5.6-luna",
        "codex/gpt-5.6-terra",
        "codex/gpt-5.6-sol",
    }
    store = DurableUnitStore()
    revision = _revision(store)
    service = EvaluationApplicationService(
        store=store,
        config=AppConfig(),
        profile_resolver=catalog.resolve,
    )
    preflight = service.preflight(
        EvaluationRequest(
            seed_revision_id=revision.revision_id,
            profile="low",
            execution="local",
        )
    )
    assert preflight.snapshot.execution == "local"
    assert all(route.gateway == "codex-cli" for route in preflight.snapshot.routes)
    assert all(
        price.input_per_mtok == price.output_per_mtok == price.per_search == 0
        for price in preflight.snapshot.price_snapshot.values()
    )
    assert '"profile_config_key":"local"' in preflight.snapshot.config_json


def test_high_has_no_special_alias_warning_or_badge_metadata() -> None:
    profile = EvaluationProfileCatalog("config.yaml").resolve("high")
    dumped = profile.app.model_dump(mode="json")
    assert profile.profile.value == "high"
    assert profile.config_key == "high"
    assert not {"alias", "warning", "badge"} & set(dumped)


def test_queued_profile_is_unchanged_by_a_conflicting_process_environment() -> None:
    store = DurableUnitStore()
    revision = _revision(store)
    service = EvaluationApplicationService(
        store=store,
        config=AppConfig(),
        profile_resolver=EvaluationProfileCatalog("config.yaml").resolve,
    )
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="medium")
    preflight = service.preflight(request)
    run_id = service.queue(request, preflight.fingerprint)
    before = store.run_detail(run_id).run.snapshot
    original = os.environ.get("MIP_LLM_COST_PROFILE")
    os.environ["MIP_LLM_COST_PROFILE"] = "low"
    try:
        after = store.run_detail(run_id).run.snapshot
    finally:
        if original is None:
            os.environ.pop("MIP_LLM_COST_PROFILE", None)
        else:
            os.environ["MIP_LLM_COST_PROFILE"] = original
    assert after == before
    assert '"profile_config_key":"mid"' in after.config_json


def test_actual_outbound_model_and_fallback_match_the_persisted_route_snapshot() -> None:
    store = DurableUnitStore()
    revision = _revision(store)
    service = EvaluationApplicationService(
        store=store,
        config=AppConfig(),
        profile_resolver=EvaluationProfileCatalog("config.yaml").resolve,
    )
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    run_id = service.queue(request, service.preflight(request).fingerprint)
    route = next(
        item
        for item in store.run_detail(run_id).run.snapshot.routes
        if item.task is TaskKind.research_r2
    )
    sink = EvaluationCallLogSink(store=store)
    call_id = ProviderCallId("persisted-route-attempt")
    base = CallLogEntry(
        task=TaskKind.research_r2,
        model=route.chain[-1],
        evaluation_run_id=run_id,
        evaluation_stage="research_deep",
        evaluation_attempt=1,
        provider_call_id=call_id,
    )
    sink.record_call_intent(base.model_copy(update={"outcome": "intended"}))
    sink.record_call(base.model_copy(update={"outcome": "completed"}))
    attempt = store.run_detail(run_id).calls[0]
    assert attempt.call_id == call_id
    assert attempt.requested_route == route.chain
    assert attempt.model == route.chain[-1]
    with pytest.raises(ValueError, match="outside persisted route"):
        sink.record_call_intent(
            base.model_copy(
                update={
                    "provider_call_id": ProviderCallId("forged-route"),
                    "model": ModelRef("forged/model"),
                    "outcome": "intended",
                }
            )
        )


def test_preflight_routes_payload_and_ceiling_are_exactly_those_used_after_queueing() -> None:
    store = DurableUnitStore()
    revision = _revision(store)
    service = EvaluationApplicationService(
        store=store,
        config=AppConfig(),
        profile_resolver=EvaluationProfileCatalog("config.yaml").resolve,
    )
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="high")
    preflight = service.preflight(request)
    run_id = service.queue(request, preflight.fingerprint)
    persisted = store.run_detail(run_id).run.snapshot
    assert persisted == preflight.snapshot
    assert preflight.outbound_seed_json == revision.research_seed_json
    assert persisted.hard_ceiling == preflight.ceiling
    assert persisted.expected_cost_high == preflight.estimated_cost


def test_worker_and_evaluation_service_refuse_inmemory_store_at_startup() -> None:
    store = InMemoryStore()
    with pytest.raises(RuntimeError, match="requires Postgres"):
        EvaluationApplicationService(store=store, config=AppConfig())
    with pytest.raises(RuntimeError, match="requires Postgres"):
        EvaluationWorker(
            store=store,
            materializer=object(),
            runner_factory=lambda _snapshot, _call_context, _cancel_check: object(),
            worker_id="forbidden-memory-worker",
        )


def test_cancel_before_the_next_stage_prevents_another_provider_call() -> None:
    store = DurableUnitStore()
    revision = _revision(store)
    config = AppConfig.model_validate(
        {"routing": {"entries": [{"task": "research_r2", "chain": ["test/model"]}]}}
    )
    service = EvaluationApplicationService(store=store, config=config)
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    run_id = service.queue(request, service.preflight(request).fingerprint)
    outbound: list[str] = []
    first = StageSpec(name="first", stage_fn_entrypoint="phase6:first", semantics="route")
    second = StageSpec(name="provider", stage_fn_entrypoint="phase6:provider", semantics="route")

    def request_cancel(ctx):
        store.request_evaluation_cancel(ctx.evaluation.run_id)
        return StageResult(status=StageStatus.advanced)

    def provider(_ctx):
        outbound.append("called")
        return StageResult(status=StageStatus.advanced)

    def runner_factory(_snapshot, _call_context, _cancel_check):
        return Runner(
            store=store,
            run_state=InMemoryRunStateStore(),
            registry=StageRegistry(
                overrides={
                    first.stage_fn_entrypoint: request_cancel,
                    second.stage_fn_entrypoint: provider,
                }
            ),
            ladder=[first, second],
        )

    worker = EvaluationWorker(
        store=store,
        materializer=EvaluationSeedMaterializer(store=store),
        runner_factory=runner_factory,
        worker_id="cancel-boundary-worker",
    )
    assert worker.run_once() == run_id
    assert outbound == []
    detail = store.run_detail(run_id)
    assert detail is not None and detail.run.state is EvaluationRunState.cancelled
    assert [event.state.value for event in detail.job_events] == [
        "queued",
        "leased",
        "running",
        "cancelled",
    ]


class _Report:
    def __init__(self, *stages):
        self.stages = stages


class _Outcome:
    def __init__(self, status: StageStatus, detail=None, *, skipped=False):
        self.status = status
        self.detail = detail or {}
        self.skipped = skipped


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (
            _Outcome(StageStatus.advanced),
            EvaluationTerminalDecision(
                EvaluationJobState.completed,
                EvaluationRunState.completed,
                "all required stages advanced",
            ),
        ),
        (
            _Outcome(StageStatus.error),
            EvaluationTerminalDecision(
                EvaluationJobState.failed, EvaluationRunState.failed, "ladder stage failed"
            ),
        ),
        (
            _Outcome(StageStatus.held_budget),
            EvaluationTerminalDecision(
                EvaluationJobState.held_budget,
                EvaluationRunState.held_budget,
                "ladder held at budget boundary",
            ),
        ),
        (
            _Outcome(StageStatus.deferred, {"identity_status": "AMBIGUOUS"}),
            EvaluationTerminalDecision(
                EvaluationJobState.parked,
                EvaluationRunState.ambiguous,
                "research identity remained ambiguous",
            ),
        ),
        (
            _Outcome(StageStatus.deferred),
            EvaluationTerminalDecision(
                EvaluationJobState.parked,
                EvaluationRunState.parked,
                "ladder deferred for later operator attention",
            ),
        ),
        (
            _Outcome(StageStatus.cut),
            EvaluationTerminalDecision(
                EvaluationJobState.completed_degraded,
                EvaluationRunState.rejected,
                "ladder cut or gate rejection",
            ),
        ),
        (
            _Outcome(
                StageStatus.advanced, {"identity_status": "NOT_FOUND", "outcome": "completed"}
            ),
            EvaluationTerminalDecision(
                EvaluationJobState.completed_degraded,
                EvaluationRunState.not_found,
                "research completed with identity not found",
            ),
        ),
        (
            _Outcome(StageStatus.advanced, {"outcome": "refused"}),
            EvaluationTerminalDecision(
                EvaluationJobState.completed_degraded,
                EvaluationRunState.completed_degraded,
                "research completed with refused",
            ),
        ),
    ],
)
def test_result_distinguishes_ambiguous_not_found_refused_rejected_degraded_held_and_failed_states(
    outcome, expected
) -> None:
    assert reconcile_evaluation_terminal(_Report(outcome)) == expected


def test_a_failed_ladder_stage_cannot_complete_the_evaluation_job() -> None:
    decision = reconcile_evaluation_terminal(_Report(_Outcome(StageStatus.error)))
    assert decision.job_state is EvaluationJobState.failed
    assert decision.run_state is EvaluationRunState.failed


def test_every_gui_exposed_run_control_changes_the_promised_runtime_or_snapshot_value() -> None:
    plans = {mode: plan_for(mode) for mode in EvaluationRunMode}
    assert len({plan.model_dump_json() for plan in plans.values()}) == len(EvaluationRunMode)
    assert plans[EvaluationRunMode.full].runs_research
    assert plans[EvaluationRunMode.reuse].reuses_research
    assert plans[EvaluationRunMode.replicate].forces_fresh_cache_generation
    assert plans[EvaluationRunMode.rerender].runs_render
    assert not plans[EvaluationRunMode.rerender].runs_scoring
    assert not plans[EvaluationRunMode.replay].allows_provider_calls


def test_no_evaluation_service_command_can_resolve_smtp_email_alert_crm_or_production_writers() -> (
    None
):
    service = EvaluationApplicationService(
        store=DurableUnitStore(),
        config=AppConfig(),
    )
    forbidden = {
        "email",
        "push",
        "alert",
        "crm",
        "delivery",
        "promote",
        "production_writer",
    }
    assert forbidden.isdisjoint(set(vars(service)))
    assert forbidden.isdisjoint(set(dir(service)))
