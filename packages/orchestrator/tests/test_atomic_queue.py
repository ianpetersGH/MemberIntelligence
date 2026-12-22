"""Phase 7.7 queue aggregate and replay proofs."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest

from mip_contracts.config import AppConfig
from mip_contracts.enums import EvaluationJobState, EvaluationRunMode, EvaluationRunState, TaskKind
from mip_contracts.evaluation import (
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationRun,
    ResolvedRoute,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import (
    EvaluationJobId,
    EvaluationRunId,
    ModelRef,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.evaluation import EvaluationApplicationService
from mip_store import PostgresStore
from mip_workbench.commands import WorkbenchCommands


def _snapshot() -> EvaluationExecutionSnapshot:
    return EvaluationExecutionSnapshot(
        profile="low",
        routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r1"),)),),
        config_json="{}",
        config_hash="0" * 64,
        score_version="v1",
        code_version="test",
        schema_version="phase7.7",
        cache_generation="current",
    )


def _seed(store: InMemoryStore, candidate_effect_id: str | None = None):
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("queue subject")
    return commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(store.inventory),
        candidate_effect_id=candidate_effect_id,
    )


def _run(revision, name: str, fingerprint: str, request_hash: str | None = None) -> EvaluationRun:
    return EvaluationRun(
        run_id=EvaluationRunId(name),
        seed_revision_id=revision.revision_id,
        mode=EvaluationRunMode.full,
        snapshot=_snapshot(),
        preflight_fingerprint=fingerprint,
        request_hash=request_hash,
        created_at=datetime.now(tz=UTC),
    )


def _job(run_id: EvaluationRunId, name: str) -> EvaluationJob:
    return EvaluationJob(
        job_id=EvaluationJobId(name),
        run_id=run_id,
        state=EvaluationJobState.queued,
        sequence=1,
        created_at=datetime.now(tz=UTC),
        updated_at=datetime.now(tz=UTC),
    )


def test_queue_evaluation_is_atomic_under_fault_injection(monkeypatch) -> None:
    store = InMemoryStore()
    revision = _seed(store)
    run = _run(revision, "queue-fault", "1" * 64, "2" * 64)

    def fail_before_sequence() -> int:
        raise RuntimeError("injected queue boundary failure")

    monkeypatch.setattr(store, "_next_evaluation_sequence", fail_before_sequence)
    with pytest.raises(RuntimeError, match="injected queue boundary failure"):
        store.queue_evaluation(run, _job(run.run_id, "job-fault"))
    assert store.evaluation_runs == {}
    assert store.evaluation_jobs == {}
    assert store.evaluation_job_events == []

    monkeypatch.undo()
    store.queue_evaluation(run, _job(run.run_id, "job-fault"))
    detail = store.run_detail(run.run_id)
    assert detail is not None
    assert detail.run.state is EvaluationRunState.queued
    assert detail.job is not None and detail.job.sequence == 1
    assert len(detail.job_events) == 1


def test_resubmitting_the_same_preflight_returns_the_same_run() -> None:
    # The application service intentionally rejects the bare test fake, so this wrapper
    # preserves the production facade's Postgres-only boundary while exercising the full
    # InMemoryStore queue implementation underneath it.
    inner = InMemoryStore()
    revision = _seed(inner)

    class DurableTestStore:
        def __getattr__(self, name):
            return getattr(inner, name)

    store = DurableTestStore()
    service = EvaluationApplicationService(store=store, config=AppConfig())
    from mip_contracts.evaluation import EvaluationRequest

    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    preflight = service.preflight(request)
    first = service.queue(request, preflight.fingerprint)
    replay = service.queue(request, preflight.fingerprint)
    assert replay == first
    assert len(inner.evaluation_runs) == 1
    assert len(inner.evaluation_jobs) == 1
    assert inner.run_detail(first).run.state is EvaluationRunState.queued


def test_orphaned_created_runs_are_recovered_and_reported() -> None:
    store = InMemoryStore()
    revision = _seed(store)
    run = _run(revision, "orphan", "3" * 64)
    store.create_evaluation_run(run)
    assert store.recover_orphaned_evaluation_runs() == (run.run_id,)
    recovered = store.run_detail(run.run_id)
    assert recovered is not None
    assert recovered.run.state is EvaluationRunState.failed
    assert recovered.run.failure_reason == "orphaned_submission"
    assert any(event.object_id == run.run_id for event in store.audit)


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get("MIP_PG_DSN"), reason="requires MIP_PG_DSN")
def test_sequence_is_unique_across_two_store_instances(destructive_postgres_guard) -> None:
    dsn = os.environ["MIP_PG_DSN"]
    first = PostgresStore.connect(dsn, migrate=False)
    second = PostgresStore.connect(dsn, migrate=False)
    try:
        destructive_postgres_guard.execute(
            first._conn,
            "TRUNCATE TABLE evaluation_subject, evaluation_run, evaluation_job, evaluation_job_event CASCADE",
            scope="primary",
            family="truncate",
        )
        commands = WorkbenchCommands(store=first)
        subject = commands.create_subject("sequence subject")
        revision = commands.save_revision(
            subject_id=subject.subject_id,
            identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
            assertions=unknown_evaluation_assertions(first.inventory),
        )
        for store, name, fingerprint in (
            (first, "pg-sequence-one", "4" * 64),
            (second, "pg-sequence-two", "5" * 64),
        ):
            run = _run(revision, name, fingerprint, fingerprint)
            store.queue_evaluation(run, _job(run.run_id, f"job-{name}"))
        rows = first._conn.execute(
            "SELECT sequence FROM evaluation_job ORDER BY sequence"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["sequence"] < rows[1]["sequence"]
    finally:
        first.close()
        second.close()
