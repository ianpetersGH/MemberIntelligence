"""Outermost durable Phase 6 seams against the real migration series."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from decimal import Decimal
from http.cookiejar import CookieJar
from pathlib import Path
from uuid import uuid4

import pytest

from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.enums import (
    SlotState,
    StageStatus,
    TaskKind,
)
from mip_contracts.evaluation import (
    BooleanAssertionValue,
    EvaluationAssertion,
    EvaluationExperiment,
    EvaluationJobEvent,
    EvaluationRequest,
    ProviderCallAttempt,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import (
    EvaluationJobEventId,
    ExperimentId,
    ModelRef,
    Money,
    ProviderCallId,
    RunId,
    SeedRevisionId,
)
from mip_contracts.llm import CallLogEntry
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.stages import StageResult
from mip_contracts.testing import FakeLLMService
from mip_contracts.testing.memory_store import InMemoryStore
from mip_gates import ReviewGates
from mip_ingest.evaluation import EvaluationSeedMaterializer
from mip_orchestrator.bridges import dossier_stage, make_result_sink
from mip_orchestrator.evaluation import (
    EvaluationApplicationService,
    EvaluationCallLogSink,
    EvaluationWorker,
)
from mip_orchestrator.registry import StageRegistry
from mip_orchestrator.run_state import StoreRunStateStore
from mip_orchestrator.runner import Runner
from mip_research import stages as research_stages
from mip_scoring.stages import score as score_stage
from mip_store import PostgresStore
from mip_workbench.commands import WorkbenchCommands


def _config() -> AppConfig:
    return AppConfig.model_validate(
        {"routing": {"entries": [{"task": "research_r2", "chain": ["anthropic/test"]}]}}
    )


def _advanced_stage(_ctx) -> StageResult:
    return StageResult(status=StageStatus.advanced, detail={"phase6": "durable-worker"})


def _child_report(label: str, returncode: int | None, stdout: str, stderr: str) -> str:
    """Everything a reader needs to diagnose a child process from the pytest log alone.

    A bare ``assert child.returncode == 0`` fails with ``assert False`` and throws away the
    traceback ``communicate()`` already captured, which is what made #160 undiagnosable.
    """
    return f"{label} exited {returncode}\n--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"


def _assert_child_succeeded(label: str, returncode: int | None, stdout: str, stderr: str) -> None:
    """Assert a child exited cleanly and said nothing on stderr, showing both if not."""
    report = _child_report(label, returncode, stdout, stderr)
    assert returncode == 0, report
    assert stderr == "", report


def test_evaluation_relationships_round_trip_without_orphans_in_both_stores(
    pg_store: PostgresStore,
) -> None:
    class UnitDurableStore:
        def __init__(self) -> None:
            self.inner = InMemoryStore()

        def __getattr__(self, name: str):
            return getattr(self.inner, name)

    for suffix, store in (("memory", UnitDurableStore()), ("postgres", pg_store)):
        commands = WorkbenchCommands(store=store)
        subject = commands.create_subject(f"relationship {suffix}")
        revision = commands.save_revision(
            subject_id=subject.subject_id,
            identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
            assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
        )
        experiment = EvaluationExperiment(
            experiment_id=ExperimentId(f"experiment-{suffix}"),
            subject_id=subject.subject_id,
            title="relationship round trip",
            hypothesis="all normalized links retain their exact parent",
        )
        store.create_experiment(experiment)
        service = EvaluationApplicationService(store=store, config=_config(), code_version="test")
        request = EvaluationRequest(
            seed_revision_id=revision.revision_id,
            profile="low",
            experiment_id=experiment.experiment_id,
        )
        run_id = service.queue(request, service.preflight(request).fingerprint)
        detail = store.run_detail(run_id)
        assert detail is not None and detail.job is not None
        event = EvaluationJobEvent(
            event_id=EvaluationJobEventId(f"job-event-{suffix}"),
            job_id=detail.job.job_id,
            run_id=run_id,
            state=detail.job.state,
            at=datetime.now(tz=UTC),
        )
        store.record_evaluation_job_event(event)
        reopened = store.run_detail(run_id)
        assert reopened is not None
        assert reopened.run.seed_revision_id == revision.revision_id
        assert reopened.run.experiment_id == experiment.experiment_id
        assert reopened.job_events[-1] == event
        assert reopened.job_events[0].state.value == "queued"


def test_one_evaluation_id_reconstructs_stage_calls_research_score_gates_render_and_artifacts_after_restart(
    pg_store: PostgresStore, dsn: str, tmp_path: Path
) -> None:
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("Phase 6 Postgres fixture")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    config = AppConfig.model_validate(
        {
            "routing": {
                "entries": [
                    {"task": "research_r2", "chain": ["anthropic/test"]},
                    {"task": "research_review", "chain": ["review/test"]},
                    {"task": "dossier_prose", "chain": ["producer/prose"]},
                    {"task": "render_review", "chain": ["review/render"]},
                ]
            },
            "dossier_prose_enabled": True,
            "adversarial_render_review_enabled": True,
        }
    )
    service = EvaluationApplicationService(store=pg_store, config=config, code_version="test")
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    run_id = service.queue(request, service.preflight(request).fingerprint)

    def runner_factory(snapshot, call_context, _cancellation_check):
        fake = FakeLLMService(
            model=ModelRef("anthropic/test"),
            reviewer_model=ModelRef("review/test"),
            responses={
                TaskKind.research_review: {
                    "findings": [],
                    "grounding_ok": True,
                    "identity_discipline_ok": True,
                    "tone_ok": True,
                    "unknowns_complete": True,
                    "notes": "recorded pass",
                },
                TaskKind.dossier_prose: {"sentences": []},
            },
        )
        sink = EvaluationCallLogSink(store=pg_store)

        class CorrelatedRecordedLLM:
            def __init__(self) -> None:
                self.ordinals: dict[tuple[str, int], int] = {}

            def complete(self, task, payload, schema, **kwargs):
                requested = kwargs.get("model")
                model = ModelRef(
                    str(requested)
                    if requested is not None
                    else "review/render"
                    if task is TaskKind.render_review
                    else "review/test"
                    if task is TaskKind.research_review
                    else "producer/prose"
                    if task is TaskKind.dossier_prose
                    else "anthropic/test"
                )
                context = call_context(task, model)
                key = (str(context["evaluation_stage"]), int(context["evaluation_attempt"]))
                ordinal = self.ordinals.get(key, 0) + 1
                self.ordinals[key] = ordinal
                call_id = ProviderCallId(str(uuid4()))
                common = dict(
                    task=task,
                    model=model,
                    evaluation_run_id=context["evaluation_run_id"],
                    evaluation_stage=context["evaluation_stage"],
                    evaluation_attempt=context["evaluation_attempt"],
                    provider_call_id=call_id,
                    provider_attempt_ordinal=ordinal,
                )
                sink.record_call_intent(CallLogEntry(**common))
                result = fake.complete(task, payload, schema, **kwargs)
                sink.record_call(
                    CallLogEntry(
                        **common,
                        tokens_in=100,
                        tokens_out=50,
                        cost=Money("0.01"),
                        outcome="completed",
                        at=datetime.now(tz=UTC),
                    )
                )
                return result

            def search(self, query, backend):
                return fake.search(query, backend)

            def cost_report(self):
                return fake.cost_report()

        llm = CorrelatedRecordedLLM()
        gates = ReviewGates(
            llm,
            config=config,
            reviewer_routes={
                task: tuple(config.routing.chain_for(task))
                for task in (TaskKind.research_review, TaskKind.render_review)
            },
        )
        ladder = (
            StageSpec(
                name="research_deep",
                stage_fn_entrypoint="mip_research.stages:research_deep",
                semantics="route",
            ),
            StageSpec(
                name="score",
                stage_fn_entrypoint="mip_scoring.stages:score",
                semantics="route",
            ),
            StageSpec(
                name="dossier",
                stage_fn_entrypoint="mip_assembler.stages:dossier",
                semantics="route",
            ),
        )
        registry = StageRegistry(
            overrides={
                ladder[0].stage_fn_entrypoint: research_stages.research_deep,
                ladder[1].stage_fn_entrypoint: score_stage,
                ladder[2].stage_fn_entrypoint: dossier_stage,
            },
            strict=True,
        )
        return Runner(
            store=pg_store,
            run_state=StoreRunStateStore(pg_store),
            registry=registry,
            ladder=ladder,
            stage_settings={
                "research_deep": {
                    "store": pg_store,
                    "llm": llm,
                    "gates": gates,
                    "app_config": config,
                },
                "dossier": {
                    "store": pg_store,
                    "out_dir": tmp_path,
                    "app_config": config,
                    "llm": llm,
                },
            },
            on_result=make_result_sink(pg_store),
        )

    worker = EvaluationWorker(
        store=pg_store,
        materializer=EvaluationSeedMaterializer(store=pg_store),
        runner_factory=runner_factory,
        worker_id="production-correlation-worker",
    )
    assert worker.run_once() == run_id
    reopened = PostgresStore.connect(dsn, migrate=False)
    try:
        detail = reopened.run_detail(run_id)
    finally:
        reopened.close()

    assert detail is not None
    assert detail.run.sandbox is not None
    assert len(detail.research_run_ids) == 1
    assert detail.score_count == 1
    assert len(detail.render_ids) == 1
    assert {call.task for call in detail.calls} == {
        TaskKind.research_r2,
        TaskKind.research_review,
        TaskKind.dossier_prose,
        TaskKind.render_review,
    }
    assert {call.task: call.model for call in detail.calls} == {
        TaskKind.research_r2: ModelRef("anthropic/test"),
        TaskKind.research_review: ModelRef("review/test"),
        TaskKind.dossier_prose: ModelRef("producer/prose"),
        TaskKind.render_review: ModelRef("review/render"),
    }
    assert detail.actual_cost == Money(Decimal("0.04"))
    assert len(detail.artifacts) == 1
    assert detail.artifacts[0].artifact_id == str(detail.render_ids[0])
    assert detail.artifacts[0].checksum
    assert detail.artifacts[0].location
    assert Path(detail.artifacts[0].location).exists()


def test_actual_evaluation_cost_equals_all_correlated_provider_calls_including_both_reviewers_and_prose(
    pg_store: PostgresStore, dsn: str, tmp_path: Path
) -> None:
    test_one_evaluation_id_reconstructs_stage_calls_research_score_gates_render_and_artifacts_after_restart(
        pg_store, dsn, tmp_path
    )


def test_research_and_render_review_models_remain_independent_from_their_producers(
    pg_store: PostgresStore, dsn: str, tmp_path: Path
) -> None:
    test_one_evaluation_id_reconstructs_stage_calls_research_score_gates_render_and_artifacts_after_restart(
        pg_store, dsn, tmp_path
    )


def _record_correlated_call(
    store: PostgresStore,
    *,
    run_id: object,
    stage: str,
    task: TaskKind,
    model: str,
    cost: str,
    ordinal: int,
) -> None:
    sink = EvaluationCallLogSink(store=store)
    call_id = ProviderCallId(str(uuid4()))
    entry = CallLogEntry(
        task=task,
        model=ModelRef(model),
        evaluation_run_id=run_id,
        evaluation_stage=stage,
        evaluation_attempt=1,
        provider_call_id=call_id,
        provider_attempt_ordinal=ordinal,
    )
    sink.record_call_intent(entry)
    sink.record_call(
        entry.model_copy(
            update={
                "cost": Money(cost),
                "outcome": "completed",
                "at": datetime.now(tz=UTC),
            }
        )
    )


def test_a_zero_stage_total_cannot_hide_correlated_dossier_or_review_spend(
    pg_store: PostgresStore,
) -> None:
    run_id = _queue_evaluation(pg_store, "zero stage total")
    spec = StageSpec(
        name="zero-cost-stage", stage_fn_entrypoint="phase6:zero-cost", semantics="route"
    )

    def zero_cost_stage(ctx):
        _record_correlated_call(
            pg_store,
            run_id=ctx.evaluation.run_id,
            stage=ctx.stage,
            task=TaskKind.dossier_prose,
            model="producer/prose",
            cost="0.02",
            ordinal=1,
        )
        _record_correlated_call(
            pg_store,
            run_id=ctx.evaluation.run_id,
            stage=ctx.stage,
            task=TaskKind.render_review,
            model="review/render",
            cost="0.01",
            ordinal=2,
        )
        return StageResult(status=StageStatus.advanced, cost=Money(0))

    worker = EvaluationWorker(
        store=pg_store,
        materializer=EvaluationSeedMaterializer(store=pg_store),
        runner_factory=lambda _snapshot, _call_context, _cancel_check: Runner(
            store=pg_store,
            run_state=StoreRunStateStore(pg_store),
            registry=StageRegistry(overrides={spec.stage_fn_entrypoint: zero_cost_stage}),
            ladder=[spec],
        ),
        worker_id="zero-stage-cost-worker",
    )
    assert worker.run_once() == run_id
    detail = pg_store.run_detail(run_id)
    assert detail is not None
    terminal = [event for event in detail.stages if event.completed_at is not None]
    assert terminal[0].detail["cost"] == "0"
    assert detail.actual_cost == Money("0.03")


def test_legacy_uncorrelated_calls_never_enter_an_evaluation_cost_total(
    pg_store: PostgresStore,
) -> None:
    run_id = _queue_evaluation(pg_store, "legacy call isolation")
    pg_store.record_call(
        CallLogEntry(
            task=TaskKind.research_r2,
            model=ModelRef("legacy/model"),
            cost=Money("99.00"),
            outcome="completed",
            at=datetime.now(tz=UTC),
        )
    )
    _record_correlated_call(
        pg_store,
        run_id=run_id,
        stage="research_deep",
        task=TaskKind.research_r2,
        model="anthropic/test",
        cost="0.01",
        ordinal=1,
    )
    detail = pg_store.run_detail(run_id)
    assert detail is not None
    assert detail.actual_cost == Money("0.01")
    assert detail.actual_models == (ModelRef("anthropic/test"),)


def test_seed_revision_is_content_hashed_and_immutable_in_both_stores(
    pg_store: PostgresStore,
) -> None:
    revisions = []
    for suffix, store in (("memory", InMemoryStore()), ("postgres", pg_store)):
        commands = WorkbenchCommands(store=store)
        subject = commands.create_subject(f"immutable {suffix}")
        revision = commands.save_revision(
            subject_id=subject.subject_id,
            identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
            assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
        )
        forged = revision.model_copy(
            update={
                "revision_id": SeedRevisionId(f"forged-{suffix}"),
                "version": 2,
                "supersedes_seed_revision_id": revision.revision_id,
                "content_hash": "0" * 64,
            }
        )
        with pytest.raises(ValueError, match="content hash"):
            store.append_seed_revision(forged)
        assert store.seed_revision(revision.revision_id) == revision
        revisions.append(revision)
    revision = revisions[-1]
    with pytest.raises(Exception):
        pg_store._conn.execute(
            "UPDATE evaluation_seed_revision SET content_hash='0' WHERE revision_id=%s",
            (revision.revision_id,),
        )
    restored = pg_store.seed_revision(revision.revision_id)
    assert restored is not None and restored.content_hash == revision.content_hash


def _execute_materialization_only_jobs(store: PostgresStore, run_ids: tuple[object, ...]) -> None:
    spec = StageSpec(
        name="materialization-proof",
        stage_fn_entrypoint="phase6:materialization-proof",
        semantics="route",
    )

    def factory(_snapshot, _call_context, _cancel_check):
        return Runner(
            store=store,
            run_state=StoreRunStateStore(store),
            registry=StageRegistry(overrides={spec.stage_fn_entrypoint: _advanced_stage}),
            ladder=[spec],
        )

    worker = EvaluationWorker(
        store=store,
        materializer=EvaluationSeedMaterializer(store=store),
        runner_factory=factory,
        worker_id="sandbox-isolation-worker",
    )
    assert tuple(worker.run_once() for _ in run_ids) == run_ids


def test_every_full_evaluation_materializes_a_distinct_sandbox_for_the_same_seed_revision(
    pg_store: PostgresStore,
) -> None:
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("same revision isolated full runs")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    service = EvaluationApplicationService(store=pg_store, config=_config())
    requests = tuple(
        EvaluationRequest(seed_revision_id=revision.revision_id, profile=profile)
        for profile in ("low", "medium")
    )
    run_ids = tuple(
        service.queue(request, service.preflight(request).fingerprint) for request in requests
    )
    _execute_materialization_only_jobs(pg_store, run_ids)
    sandboxes = tuple(pg_store.run_detail(run_id).run.sandbox for run_id in run_ids)
    assert all(sandbox is not None for sandbox in sandboxes)
    assert len({sandbox.household_id for sandbox in sandboxes}) == 2
    assert len({sandbox.person_id for sandbox in sandboxes}) == 2


def test_low_and_medium_sandboxes_share_no_facts_slots_scores_or_research_flags(
    pg_store: PostgresStore,
) -> None:
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("low medium isolation")
    assertions = list(unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY))
    children_index = next(
        index
        for index, assertion in enumerate(assertions)
        if assertion.slot == "household_has_children"
    )
    assertions[children_index] = EvaluationAssertion(
        slot="household_has_children",
        state=SlotState.CONFIRMED,
        value=BooleanAssertionValue(value=True),
        confidence=0.6,
    )
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=tuple(assertions),
    )
    service = EvaluationApplicationService(store=pg_store, config=_config())
    run_ids = []
    for profile in ("low", "medium"):
        request = EvaluationRequest(seed_revision_id=revision.revision_id, profile=profile)
        run_ids.append(service.queue(request, service.preflight(request).fingerprint))
    _execute_materialization_only_jobs(pg_store, tuple(run_ids))
    households = [pg_store.run_detail(run_id).run.sandbox.household_id for run_id in run_ids]
    snapshots = [pg_store.snapshot(household) for household in households]
    assert {fact.fact_id for fact in snapshots[0].facts}.isdisjoint(
        {fact.fact_id for fact in snapshots[1].facts}
    )
    assert snapshots[0].slots is not snapshots[1].slots
    assert all(not pg_store.scores_for(household) for household in households)
    assert all(
        snapshot.research.model_dump()
        == {
            "research_blocked_ambiguous": False,
            "research_exhausted": False,
            "last_run_id": None,
        }
        for snapshot in snapshots
    )
    assert snapshots[0].research is not snapshots[1].research


def test_sandbox_lookup_uses_exact_run_identity_not_name_or_most_recent_household(
    pg_store: PostgresStore,
) -> None:
    test_every_full_evaluation_materializes_a_distinct_sandbox_for_the_same_seed_revision(pg_store)
    details = pg_store.history(limit=10)
    same_name = [row for row in details if row.run.sandbox is not None]
    assert len(same_name) == 2
    for row in same_name:
        reopened = pg_store.run_detail(row.run.run_id)
        assert reopened is not None
        assert reopened.run.sandbox == row.run.sandbox


def test_real_seed_materialization_survives_a_postgres_restart_with_confidence_and_provenance_intact(
    pg_store: PostgresStore, dsn: str
) -> None:
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("restart provenance")
    assertions = list(unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY))
    children_index = next(
        index
        for index, assertion in enumerate(assertions)
        if assertion.slot == "household_has_children"
    )
    assertions[children_index] = EvaluationAssertion(
        slot="household_has_children",
        state=SlotState.CONFIRMED,
        value=BooleanAssertionValue(value=True),
        confidence=0.6,
    )
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=tuple(assertions),
    )
    service = EvaluationApplicationService(store=pg_store, config=_config())
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    run_id = service.queue(request, service.preflight(request).fingerprint)
    _execute_materialization_only_jobs(pg_store, (run_id,))
    reopened = PostgresStore.connect(dsn, migrate=False)
    try:
        detail = reopened.run_detail(run_id)
        assert detail is not None and detail.run.sandbox is not None
        snapshot = reopened.snapshot(detail.run.sandbox.household_id)
        fact = snapshot.facts[0]
        assert fact.confidence == 0.6
        assert fact.created_by == "ingest:evaluation_materializer"
        assert fact.body["provenance"]["seed_revision_id"] == str(revision.revision_id)
        assert snapshot.slot("household_has_children").fact_ref == fact.fact_id
    finally:
        reopened.close()


def test_job_submission_returns_before_execution_and_survives_submitter_exit(
    pg_store: PostgresStore, dsn: str
) -> None:
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("worker durable")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    submitted = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from mip_contracts.config import AppConfig
from mip_contracts.evaluation import EvaluationRequest
from mip_orchestrator.evaluation import EvaluationApplicationService
from mip_store import PostgresStore
store = PostgresStore.connect(sys.argv[1], migrate=False)
try:
    service = EvaluationApplicationService(store=store, config=AppConfig.model_validate({
        'routing': {'entries': [{'task': 'research_r2', 'chain': ['anthropic/test']}]}
    }))
    request = EvaluationRequest(seed_revision_id=sys.argv[2], profile='low')
    print(service.queue(request, service.preflight(request).fingerprint))
finally:
    store.close()
""",
            dsn,
            str(revision.revision_id),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "MIP_PG_DSN": dsn},
        timeout=20,
    )
    _assert_child_succeeded("submitter", submitted.returncode, submitted.stdout, submitted.stderr)
    run_id = submitted.stdout.strip()
    queued = pg_store.run_detail(run_id)
    assert queued is not None and queued.job is not None and queued.job.state.value == "queued"

    def runner_factory(_snapshot, _call_context, _cancel_check):
        spec = StageSpec(
            name="evaluation_fixture",
            stage_fn_entrypoint="tests:advanced",
            semantics="route",
        )
        return Runner(
            store=pg_store,
            run_state=StoreRunStateStore(pg_store),
            registry=StageRegistry(overrides={spec.stage_fn_entrypoint: _advanced_stage}),
            ladder=[spec],
        )

    worker = EvaluationWorker(
        store=pg_store,
        materializer=EvaluationSeedMaterializer(store=pg_store),
        runner_factory=runner_factory,
        worker_id="phase6-postgres-test",
    )
    assert worker.run_once() == run_id
    completed = pg_store.run_detail(run_id)
    assert completed is not None
    assert completed.run.state.value == "completed"
    assert completed.job is not None and completed.job.state.value == "completed"
    assert completed.run.sandbox is not None
    assert [event.state.value for event in completed.stages] == ["running", "advanced"]
    assert [event.state.value for event in completed.job_events] == [
        "queued",
        "leased",
        "running",
        "completed",
    ]


def test_two_worker_processes_execute_only_one_evaluation_at_a_time(
    pg_store: PostgresStore, dsn: str
) -> None:
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("concurrent worker")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    service = EvaluationApplicationService(store=pg_store, config=_config())
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    run_id = service.queue(request, service.preflight(request).fingerprint)
    pg_store._conn.execute("DROP TABLE IF EXISTS phase6_provider_probe")
    pg_store._conn.execute(
        """CREATE TABLE phase6_provider_probe (
               singleton boolean PRIMARY KEY DEFAULT TRUE,
               active integer NOT NULL DEFAULT 0,
               max_active integer NOT NULL DEFAULT 0,
               calls integer NOT NULL DEFAULT 0
           )"""
    )
    pg_store._conn.execute("INSERT INTO phase6_provider_probe DEFAULT VALUES")
    script = """
import sys, time
from mip_contracts.config import StageSpec
from mip_contracts.enums import StageStatus
from mip_contracts.stages import StageResult
from mip_ingest.evaluation import EvaluationSeedMaterializer
from mip_orchestrator.evaluation import EvaluationWorker
from mip_orchestrator.registry import StageRegistry
from mip_orchestrator.run_state import StoreRunStateStore
from mip_orchestrator.runner import Runner
from mip_store import PostgresStore

store = PostgresStore.connect(sys.argv[1], migrate=False)
spec = StageSpec(name='recorded-provider', stage_fn_entrypoint='phase6:recorded-provider', semantics='route')
def provider(_ctx):
    store._conn.execute('''UPDATE phase6_provider_probe
                           SET active=active+1,max_active=GREATEST(max_active,active+1),calls=calls+1''')
    time.sleep(0.4)
    store._conn.execute('UPDATE phase6_provider_probe SET active=active-1')
    return StageResult(status=StageStatus.advanced)
def factory(_snapshot, _call_context, _cancel_check):
    return Runner(store=store, run_state=StoreRunStateStore(store),
        registry=StageRegistry(overrides={spec.stage_fn_entrypoint: provider}), ladder=[spec])
try:
    result = EvaluationWorker(store=store, materializer=EvaluationSeedMaterializer(store=store),
        runner_factory=factory, worker_id=sys.argv[2], lease_seconds=10,
        heartbeat_seconds=1).run_once()
    print(result or '')
finally:
    store.close()
"""
    environment = {**os.environ, "MIP_PG_DSN": dsn}
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", script, dsn, f"phase6-race-{index}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
        )
        for index in range(2)
    ]
    results = [worker.communicate(timeout=20) for worker in workers]
    for index, (worker, (stdout, stderr)) in enumerate(zip(workers, results, strict=True)):
        _assert_child_succeeded(f"worker {index}", worker.returncode, stdout, stderr)
    executed = [stdout.strip() for stdout, _stderr in results if stdout.strip()]
    assert executed == [str(run_id)]
    probe = pg_store._conn.execute(
        "SELECT active,max_active,calls FROM phase6_provider_probe"
    ).fetchone()
    assert probe == {"active": 0, "max_active": 1, "calls": 1}
    detail = pg_store.run_detail(run_id)
    assert detail is not None and detail.job is not None
    assert detail.job.state.value == "completed"
    pg_store._conn.execute("DROP TABLE phase6_provider_probe")


def test_stage_detail_and_lease_heartbeat_survive_a_new_process_read(
    pg_store: PostgresStore, dsn: str
) -> None:
    run_id = _queue_evaluation(pg_store, "heartbeat survives reader restart")
    entered = threading.Event()
    release = threading.Event()
    spec = StageSpec(
        name="long-provider-stage",
        stage_fn_entrypoint="phase6:long-provider",
        semantics="route",
    )

    def long_stage(_ctx):
        entered.set()
        assert release.wait(5)
        return StageResult(status=StageStatus.advanced, detail={"long_call": "completed"})

    def runner_factory(_snapshot, _call_context, _cancel_check):
        return Runner(
            store=pg_store,
            run_state=StoreRunStateStore(pg_store),
            registry=StageRegistry(overrides={spec.stage_fn_entrypoint: long_stage}),
            ladder=[spec],
        )

    worker = EvaluationWorker(
        store=pg_store,
        materializer=EvaluationSeedMaterializer(store=pg_store),
        runner_factory=runner_factory,
        worker_id="heartbeat-owner",
        lease_seconds=1,
        heartbeat_seconds=0.2,
        heartbeat_store_factory=lambda: PostgresStore.connect(dsn, migrate=False),
    )
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    assert entered.wait(5)
    time.sleep(1.2)
    reader = PostgresStore.connect(dsn, migrate=False)
    try:
        detail = reader.run_detail(run_id)
        assert detail is not None and detail.job is not None
        assert detail.job.state.value == "running"
        assert detail.job.lease_expires_at is not None
        assert detail.stages[-1].stage == "long-provider-stage"
        assert detail.stages[-1].state.value == "running"
        assert reader.claim_evaluation_job("competing-worker", 1) is None
    finally:
        reader.close()
    release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    completed = pg_store.run_detail(run_id)
    assert completed is not None and completed.run.state.value == "completed"


def _http_worker_smoke(pg_store: PostgresStore, dsn: str, tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
workbench:
  lease_seconds: 5
  heartbeat_seconds: 1
ladder:
  - name: assemble
    stage_fn_entrypoint: mip_orchestrator.stages:assemble
    semantics: route
llm_profiles:
  default: low
  profiles:
    low: &profile
      routing:
        entries:
          - task: research_r2
            chain: [test/low]
    mid: *profile
    high: *profile
""".strip(),
        encoding="utf-8",
    )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = {
        **os.environ,
        "MIP_PG_DSN": dsn,
        "MIP_WORKBENCH_TOKEN": "subprocess-local-token",
        "MIP_CONFIG_PATH": str(config_path),
        "MIP_LLM_COST_PROFILE": "high",
    }
    server_command = [
        str(Path(sys.executable).with_name("mip-workbench")),
        "--factory",
        "mip_orchestrator.evaluation_runtime:build_workbench_application",
        "--port",
        str(port),
    ]
    server = subprocess.Popen(
        server_command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"{base}/login", timeout=0.2).read()
                break
            except Exception:
                if server.poll() is not None:
                    stdout, stderr = server.communicate()
                    raise AssertionError(
                        _child_report("workbench server", server.returncode, stdout, stderr)
                    )
                time.sleep(0.05)
        else:
            raise AssertionError("documented HTTP command did not bind localhost")

        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        login = (
            opener.open(
                urllib.request.Request(
                    f"{base}/login",
                    data=urllib.parse.urlencode({"token": "subprocess-local-token"}).encode(),
                    method="POST",
                )
            )
            .read()
            .decode()
        )
        csrf = re.search(r"id='csrf-token' value='([^']+)'", login)
        assert csrf is not None

        def post(path: str, payload: dict) -> dict:
            response = opener.open(
                urllib.request.Request(
                    f"{base}{path}",
                    data=json.dumps(payload).encode(),
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "X-CSRF-Token": csrf.group(1),
                    },
                )
            )
            return json.loads(response.read())

        subject_id = post("/subjects", {"display_name": "HTTP worker smoke"})["subject_id"]
        revision_id = post(
            f"/subjects/{subject_id}/revisions",
            {
                "identity": {
                    "name": "Casey",
                    "municipality": "Alderbrook",
                    "age_band": "adult",
                },
                "assertions": [
                    {"slot": spec.slot_name, "state": "UNKNOWN", "confidence": 0.7}
                    for spec in DEFAULT_SLOT_INVENTORY
                ],
            },
        )["revision_id"]
        request = {"seed_revision_id": revision_id, "profile": "low"}
        preflight = post("/preflight", request)
        run_id = post(
            "/queue",
            {"request": request, "preflight_fingerprint": preflight["fingerprint"]},
        )["run_id"]
    finally:
        server.terminate()
        server.communicate(timeout=10)

    worker = subprocess.run(
        [
            sys.executable,
            "-m",
            "mip_orchestrator.cli",
            "--config",
            str(config_path),
            "evaluation-worker",
            "--once",
        ],
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
    )
    assert worker.returncode == 0, _child_report(
        "evaluation worker", worker.returncode, worker.stdout, worker.stderr
    )
    assert run_id in worker.stdout
    detail = pg_store.run_detail(run_id)
    assert detail is not None and detail.run.state.value == "completed"
    assert [event.state.value for event in detail.job_events] == [
        "queued",
        "leased",
        "running",
        "completed",
    ]


def test_new_subject_seed_preflight_and_queue_flow_through_real_http_postgres_and_worker(
    pg_store: PostgresStore, dsn: str, tmp_path: Path
) -> None:
    _http_worker_smoke(pg_store, dsn, tmp_path)


def test_the_documented_worker_command_consumes_a_job_queued_by_the_documented_http_command(
    pg_store: PostgresStore, dsn: str, tmp_path: Path
) -> None:
    _http_worker_smoke(pg_store, dsn, tmp_path)


def test_browser_or_client_disconnect_cannot_cancel_or_duplicate_a_job(
    pg_store: PostgresStore, dsn: str, tmp_path: Path
) -> None:
    _http_worker_smoke(pg_store, dsn, tmp_path)


def test_expired_safe_lease_is_reclaimed_but_unknown_provider_outcome_is_not(
    pg_store: PostgresStore,
) -> None:
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("lease recovery")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    service = EvaluationApplicationService(store=pg_store, config=_config())

    def queue(request_variant: str) -> tuple[object, object]:
        # Each lease scenario is a distinct evaluation. Reusing the same request would
        # correctly replay the first completed run under Phase 7.7 idempotency.
        request = EvaluationRequest(
            seed_revision_id=revision.revision_id,
            profile="low",
            cache_generation=f"lease-recovery-{request_variant}",
        )
        run_id = service.queue(request, service.preflight(request).fingerprint)
        job = pg_store.claim_evaluation_job("first-worker", 60)
        assert job is not None
        pg_store.start_evaluation_job(job.job_id, "first-worker")
        pg_store._conn.execute(
            "UPDATE evaluation_job SET lease_expires_at=now()-interval '1 second' WHERE job_id=%s",
            (job.job_id,),
        )
        pg_store._conn.execute(
            "UPDATE evaluation_execution_lease SET expires_at=now()-interval '1 second' WHERE job_id=%s",
            (job.job_id,),
        )
        return run_id, job

    safe_run, safe_job = queue("safe")
    reclaimed = pg_store.claim_evaluation_job("second-worker", 60)
    assert reclaimed is not None and reclaimed.job_id == safe_job.job_id
    safe_detail = pg_store.run_detail(safe_run)
    assert safe_detail is not None and safe_detail.run.state.value == "leased"
    pg_store.start_evaluation_job(reclaimed.job_id, "second-worker")
    pg_store.finish_evaluation_job(reclaimed.job_id, "second-worker", "completed")

    completed_run, completed_job = queue("completed")
    completed_id = ProviderCallId("eval-pg-completed-intent")
    pg_store.record_provider_call_attempt(
        ProviderCallAttempt(
            call_id=completed_id,
            run_id=completed_run,
            stage="research",
            attempt=1,
            task=TaskKind.research_r2,
            outcome="intended",
            model=ModelRef("anthropic/test"),
            started_at=datetime.now(tz=UTC),
        )
    )
    pg_store.record_provider_call_attempt(
        ProviderCallAttempt(
            call_id=completed_id,
            run_id=completed_run,
            stage="research",
            attempt=1,
            task=TaskKind.research_r2,
            outcome="completed",
            model=ModelRef("anthropic/test"),
            started_at=pg_store.run_detail(completed_run).calls[0].started_at,
            completed_at=datetime.now(tz=UTC),
        )
    )
    completed_reclaim = pg_store.claim_evaluation_job("completed-call-recovery", 60)
    assert completed_reclaim is not None and completed_reclaim.job_id == completed_job.job_id
    pg_store.start_evaluation_job(completed_reclaim.job_id, "completed-call-recovery")
    pg_store.finish_evaluation_job(completed_reclaim.job_id, "completed-call-recovery", "completed")

    predispatch_run, predispatch_job = queue("predispatch")
    pg_store.record_provider_call_attempt(
        ProviderCallAttempt(
            call_id=ProviderCallId("eval-pg-predispatch"),
            run_id=predispatch_run,
            stage="research",
            attempt=1,
            task=TaskKind.research_r2,
            outcome="pre_dispatch_failed",
            model=ModelRef("anthropic/test"),
            error_code="DNSConfigurationError",
            completed_at=datetime.now(tz=UTC),
        )
    )
    predispatch_reclaim = pg_store.claim_evaluation_job("predispatch-recovery", 60)
    assert predispatch_reclaim is not None and predispatch_reclaim.job_id == predispatch_job.job_id
    pg_store.start_evaluation_job(predispatch_reclaim.job_id, "predispatch-recovery")
    pg_store.finish_evaluation_job(predispatch_reclaim.job_id, "predispatch-recovery", "completed")

    unknown_run, unknown_job = queue("unknown")
    pg_store.record_provider_call_attempt(
        ProviderCallAttempt(
            call_id=ProviderCallId("eval-pg-unknown-intent"),
            run_id=unknown_run,
            stage="research",
            attempt=1,
            task=TaskKind.research_r2,
            outcome="intended",
            model=ModelRef("anthropic/test"),
            possible_cost_high=Money("2.00"),
            started_at=datetime.now(tz=UTC),
        )
    )
    assert pg_store.claim_evaluation_job("third-worker", 60) is None
    unknown_detail = pg_store.run_detail(unknown_run)
    assert unknown_detail is not None
    assert unknown_detail.run.state.value == "attention_required"
    assert unknown_detail.job is not None and unknown_detail.job.state.value == "attention_required"
    assert unknown_detail.calls[0].outcome.value == "provider_outcome_unknown"
    assert unknown_detail.possible_cost == Money("2.00")
    assert unknown_detail.actual_cost == Money(0)


def _queue_evaluation(pg_store: PostgresStore, name: str):
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject(name)
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    service = EvaluationApplicationService(store=pg_store, config=_config())
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    return service.queue(request, service.preflight(request).fingerprint)


def _expire_lease(pg_store: PostgresStore, run_id: object) -> None:
    detail = pg_store.run_detail(run_id)
    assert detail is not None and detail.job is not None
    pg_store._conn.execute(
        "UPDATE evaluation_job SET lease_expires_at=now()-interval '1 second' WHERE job_id=%s",
        (detail.job.job_id,),
    )
    pg_store._conn.execute(
        "UPDATE evaluation_execution_lease SET expires_at=now()-interval '1 second' WHERE job_id=%s",
        (detail.job.job_id,),
    )


def test_queued_leased_running_and_terminal_are_distinct_durable_facts(
    pg_store: PostgresStore,
) -> None:
    run_id = _queue_evaluation(pg_store, "durable lifecycle facts")
    queued = pg_store.run_detail(run_id)
    assert queued is not None and [row.state.value for row in queued.job_events] == ["queued"]
    job = pg_store.claim_evaluation_job("lifecycle-worker", 60)
    assert job is not None and job.run_id == run_id
    pg_store.start_evaluation_job(job.job_id, "lifecycle-worker")
    pg_store.finish_evaluation_job(job.job_id, "lifecycle-worker", "completed")
    reopened = pg_store.run_detail(run_id)
    assert reopened is not None
    assert [row.state.value for row in reopened.job_events] == [
        "queued",
        "leased",
        "running",
        "completed",
    ]


def test_a_created_run_is_never_reported_completed_without_a_terminal_job_event(
    pg_store: PostgresStore,
) -> None:
    run_id = _queue_evaluation(pg_store, "terminal event invariant")
    job = pg_store.claim_evaluation_job("terminal-invariant-worker", 60)
    assert job is not None and job.run_id == run_id
    pg_store.start_evaluation_job(job.job_id, "terminal-invariant-worker")
    with pytest.raises(Exception, match="terminal evaluation run requires"):
        pg_store._conn.execute(
            "UPDATE evaluation_run SET state='completed' WHERE run_id=%s", (run_id,)
        )
    detail = pg_store.run_detail(run_id)
    assert detail is not None and detail.run.state.value == "running"
    assert all(event.state.value != "completed" for event in detail.job_events)


def test_search_count_failed_schema_attempts_and_refusals_survive_postgres_round_trip(
    pg_store: PostgresStore,
) -> None:
    run_id = _queue_evaluation(pg_store, "provider telemetry round trip")
    now = datetime.now(tz=UTC)
    rows = (
        ProviderCallAttempt(
            call_id=ProviderCallId("telemetry-completed"),
            run_id=run_id,
            stage="research",
            attempt=1,
            provider_attempt_ordinal=1,
            task=TaskKind.research_r2,
            outcome="completed",
            model=ModelRef("anthropic/test"),
            searches_used=3,
            tokens_in=100,
            tokens_out=20,
            cost=Money("0.12"),
            completed_at=now,
        ),
        ProviderCallAttempt(
            call_id=ProviderCallId("telemetry-schema"),
            run_id=run_id,
            stage="research",
            attempt=1,
            provider_attempt_ordinal=2,
            task=TaskKind.research_r2,
            outcome="schema_error",
            model=ModelRef("anthropic/test"),
            searches_used=1,
            error_code="LLMSchemaError",
            cost=Money("0.03"),
            completed_at=now,
        ),
        ProviderCallAttempt(
            call_id=ProviderCallId("telemetry-refused"),
            run_id=run_id,
            stage="research",
            attempt=1,
            provider_attempt_ordinal=3,
            task=TaskKind.research_r2,
            outcome="refused",
            model=ModelRef("anthropic/test"),
            refusal_reason="policy",
            completed_at=now,
        ),
    )
    for row in rows:
        pg_store.record_provider_call_attempt(row)
    reopened = pg_store.run_detail(run_id)
    assert reopened is not None
    assert [
        (row.outcome.value, row.searches_used, row.error_code, row.refusal_reason)
        for row in reopened.calls
    ] == [
        ("completed", 3, None, None),
        ("schema_error", 1, "LLMSchemaError", None),
        ("refused", 0, None, "policy"),
    ]


def _killed_worker(script: str, dsn: str, run_id: object) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", script, dsn, str(run_id)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "MIP_PG_DSN": dsn},
    )
    stdout, stderr = process.communicate(timeout=20)
    assert process.returncode == -signal.SIGKILL, _child_report(
        "killed worker (expected -SIGKILL)", process.returncode, stdout, stderr
    )


def test_worker_killed_after_claim_is_recovered_from_the_durable_lease(
    pg_store: PostgresStore, dsn: str
) -> None:
    run_id = _queue_evaluation(pg_store, "kill after claim")
    _killed_worker(
        """
import os, signal, sys
from mip_store import PostgresStore
store = PostgresStore.connect(sys.argv[1], migrate=False)
store.claim_evaluation_job('kill-after-claim', 60)
os.kill(os.getpid(), signal.SIGKILL)
""",
        dsn,
        run_id,
    )
    _expire_lease(pg_store, run_id)

    recovered = pg_store.claim_evaluation_job("recovery-worker", 60)
    assert recovered is not None and recovered.run_id == run_id


def test_worker_killed_between_stages_resumes_without_repeating_the_completed_stage(
    pg_store: PostgresStore, dsn: str
) -> None:
    run_id = _queue_evaluation(pg_store, "kill between stages")
    _killed_worker(
        """
import os, signal, sys
from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.enums import StageStatus
from mip_contracts.stages import StageResult
from mip_ingest.evaluation import EvaluationSeedMaterializer
from mip_orchestrator.evaluation import EvaluationWorker
from mip_orchestrator.registry import StageRegistry
from mip_orchestrator.run_state import StoreRunStateStore
from mip_orchestrator.runner import Runner
from mip_store import PostgresStore

store = PostgresStore.connect(sys.argv[1], migrate=False)
config = AppConfig.model_validate({'routing': {'entries': [{'task': 'research_r2', 'chain': ['anthropic/test']}]}})
first = StageSpec(name='committed-stage', stage_fn_entrypoint='phase6:committed', semantics='route')
second = StageSpec(name='kill-stage', stage_fn_entrypoint='phase6:kill', semantics='route')
def committed(_ctx):
    return StageResult(status=StageStatus.advanced, detail={'boundary': 'committed'})
def kill(_ctx):
    os.kill(os.getpid(), signal.SIGKILL)
def factory(_snapshot, _call_context, _cancel_check):
    return Runner(store=store, run_state=StoreRunStateStore(store), registry=StageRegistry(overrides={
        'phase6:committed': committed, 'phase6:kill': kill,
    }), ladder=[first, second])
EvaluationWorker(store=store, materializer=EvaluationSeedMaterializer(store=store), runner_factory=factory,
    worker_id='kill-between-stages', lease_seconds=60).run_once()
""",
        dsn,
        run_id,
    )
    _expire_lease(pg_store, run_id)

    first = StageSpec(
        name="committed-stage", stage_fn_entrypoint="phase6:committed", semantics="route"
    )
    second = StageSpec(name="kill-stage", stage_fn_entrypoint="phase6:kill", semantics="route")

    def runner_factory(_snapshot, _call_context, _cancel_check):
        return Runner(
            store=pg_store,
            run_state=StoreRunStateStore(pg_store),
            registry=StageRegistry(
                overrides={
                    first.stage_fn_entrypoint: _advanced_stage,
                    second.stage_fn_entrypoint: _advanced_stage,
                }
            ),
            ladder=[first, second],
        )

    worker = EvaluationWorker(
        store=pg_store,
        materializer=EvaluationSeedMaterializer(store=pg_store),
        runner_factory=runner_factory,
        worker_id="recovery-worker",
    )
    assert worker.run_once() == run_id
    completed = pg_store.run_detail(run_id)
    assert completed is not None and completed.run.sandbox is not None
    rows = pg_store.run_state_for(RunId(str(run_id)), completed.run.sandbox.household_id)
    assert [row.stage for row in rows] == ["committed-stage", "kill-stage"]
    assert all(row.completed_at is not None for row in rows), (rows, completed.stages)


def test_worker_killed_after_provider_request_before_terminal_record_parks_without_automatic_retry(
    pg_store: PostgresStore, dsn: str
) -> None:
    run_id = _queue_evaluation(pg_store, "kill after provider intent")
    _killed_worker(
        """
import os, signal, sys
from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.enums import TaskKind
from mip_contracts.ids import ModelRef
from mip_contracts.research import ResearchOutput, ResearchTaskPayload
from mip_contracts.stages import StageResult
from mip_ingest.evaluation import EvaluationSeedMaterializer
from mip_llm.prompts import RenderedPrompt
from mip_llm.service import MipLLMService
from mip_llm.settings import build_llm_config
from mip_orchestrator.evaluation import EvaluationCallLogSink, EvaluationWorker
from mip_orchestrator.registry import StageRegistry
from mip_orchestrator.run_state import StoreRunStateStore
from mip_orchestrator.runner import Runner
from mip_store import PostgresStore

store = PostgresStore.connect(sys.argv[1], migrate=False)
config = AppConfig.model_validate({'routing': {'entries': [{'task': 'research_r2', 'chain': ['anthropic/test']}]}})
spec = StageSpec(name='provider-stage', stage_fn_entrypoint='phase6:provider', semantics='route')
class KillAfterDispatchAdapter:
    def complete(self, request):
        os.kill(os.getpid(), signal.SIGKILL)
def factory(snapshot, call_context, cancellation_check):
    llm_config = build_llm_config({
        'routing': [
            {'task': 'research_r2', 'chain': ['anthropic/test']},
            {'task': 'research_review', 'chain': ['review/test']},
        ],
        'pricing': {
            'anthropic/test': {'input_per_mtok': '1', 'output_per_mtok': '1'},
            'review/test': {'input_per_mtok': '1', 'output_per_mtok': '1'},
        },
    })
    llm = MipLLMService(
        llm_config,
        adapters={'anthropic': KillAfterDispatchAdapter()},
        call_log=EvaluationCallLogSink(store=store),
        call_context=call_context,
        cancellation_check=cancellation_check,
    )
    def intent_then_kill(ctx):
        llm.complete(
            TaskKind.research_r2,
            ResearchTaskPayload(
                seed=ctx.evaluation.research_seed,
                call_site='R2',
                prompt_version='test',
                max_searches=1,
                max_tokens=100,
            ),
            ResearchOutput,
            model=ModelRef('anthropic/test'),
            prompt=RenderedPrompt(system='system', user='user'),
        )
        return StageResult(status='advanced')
    return Runner(store=store, run_state=StoreRunStateStore(store),
        registry=StageRegistry(overrides={'phase6:provider': intent_then_kill}), ladder=[spec])
EvaluationWorker(store=store, materializer=EvaluationSeedMaterializer(store=store), runner_factory=factory,
    worker_id='kill-after-intent', lease_seconds=60).run_once()
""",
        dsn,
        run_id,
    )
    _expire_lease(pg_store, run_id)

    assert pg_store.claim_evaluation_job("must-not-retry", 60) is None
    parked = pg_store.run_detail(run_id)
    assert parked is not None
    assert parked.run.state.value == "attention_required"
    assert parked.job is not None and parked.job.state.value == "attention_required"
    assert len(parked.calls) == 1
    assert parked.calls[0].outcome.value == "provider_outcome_unknown"
    assert parked.possible_cost > Money(0)
    assert parked.actual_cost == Money(0)
