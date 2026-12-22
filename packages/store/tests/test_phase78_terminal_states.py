"""Phase 7.8 archive-policy parity for the two store implementations."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mip_contracts.enums import EvaluationJobState, EvaluationRunMode, EvaluationRunState, TaskKind
from mip_contracts.evaluation import (
    TERMINAL_EVALUATION_STATES,
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationRun,
    EvaluationSubject,
    ResolvedRoute,
    SeedIdentity,
    SeedRevision,
    canonical_research_seed_json,
    seed_revision_content_hash,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import (
    EvaluationJobId,
    EvaluationRunId,
    EvaluationSubjectId,
    ModelRef,
    SeedRevisionId,
)
from mip_contracts.research import ResearchSeed
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore

AT = datetime(2026, 8, 4, 12, tzinfo=UTC)


def _run(store: object, suffix: str) -> EvaluationRun:
    subject_id = EvaluationSubjectId(f"subject-terminal-{suffix}")
    identity = SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult")
    seed = ResearchSeed(
        name="Casey",
        spouse_name=None,
        municipality="Alderbrook",
        age_band="adult",
        occupation_hint=None,
    )
    assertions = unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY)
    revision = SeedRevision(
        revision_id=SeedRevisionId(f"revision-terminal-{suffix}"),
        subject_id=subject_id,
        version=1,
        identity=identity,
        assertions=assertions,
        research_seed=seed,
        research_seed_json=canonical_research_seed_json(seed),
        content_hash=seed_revision_content_hash(
            identity=identity,
            assertions=assertions,
            research_seed=seed,
        ),
    )
    subject = EvaluationSubject(
        subject_id=subject_id, display_name="Terminal fixture", created_at=AT
    )
    store.create_subject(subject)  # type: ignore[attr-defined]
    store.append_seed_revision(revision)  # type: ignore[attr-defined]
    run = EvaluationRun(
        run_id=EvaluationRunId(f"run-terminal-{suffix}"),
        seed_revision_id=revision.revision_id,
        mode=EvaluationRunMode.full,
        snapshot=EvaluationExecutionSnapshot(
            profile="low",
            routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r1"),)),),
            config_json="{}",
            config_hash="0" * 64,
            score_version="v1",
            code_version="test",
            schema_version="phase7.8",
            cache_generation="current",
        ),
        preflight_fingerprint="1" * 64,
        created_at=AT,
    )
    store.create_evaluation_run(run)  # type: ignore[attr-defined]
    return run


@pytest.mark.parametrize(
    "state", tuple(sorted(TERMINAL_EVALUATION_STATES, key=lambda value: value.value))
)
def test_every_terminal_state_is_archivable_in_both_stores(state: EvaluationRunState) -> None:
    """The canonical terminal set is executable against the in-memory store."""
    memory = InMemoryStore()
    memory_run = _run(memory, f"memory-{state.value}")
    memory.evaluation_runs[memory_run.run_id] = memory_run.model_copy(update={"state": state})
    memory.archive_evaluation_run(memory_run.run_id)
    assert memory.evaluation_runs[memory_run.run_id].state is EvaluationRunState.archived


@pytest.mark.parametrize(
    "state", tuple(sorted(TERMINAL_EVALUATION_STATES, key=lambda value: value.value))
)
def test_every_terminal_state_is_archivable_in_postgres(
    state: EvaluationRunState, pg_store
) -> None:
    production_run = _run(pg_store, f"postgres-{state.value}")
    job = EvaluationJob(
        job_id=EvaluationJobId(f"job-terminal-{state.value}"),
        run_id=production_run.run_id,
        state=EvaluationJobState.queued,
        sequence=1,
    )
    pg_store.submit_evaluation_job(job)
    worker = f"terminal-worker-{state.value}"
    claimed = pg_store.claim_evaluation_job(worker, 60)
    assert claimed is not None
    pg_store.start_evaluation_job(claimed.job_id, worker)
    job_state = "cancelled" if state is EvaluationRunState.cancelled else "completed"
    pg_store.finish_evaluation_job(
        claimed.job_id,
        worker,
        job_state,
        run_state=state.value,
    )
    pg_store.archive_evaluation_run(production_run.run_id)
    assert pg_store.run_detail(production_run.run_id).run.state is EvaluationRunState.archived


@pytest.mark.parametrize(
    "state",
    tuple(
        state
        for state in EvaluationRunState
        if state
        not in {
            EvaluationRunState.completed,
            EvaluationRunState.completed_degraded,
            EvaluationRunState.parked,
            EvaluationRunState.held_budget,
            EvaluationRunState.ambiguous,
            EvaluationRunState.not_found,
            EvaluationRunState.rejected,
            EvaluationRunState.cancelled,
            EvaluationRunState.attention_required,
            EvaluationRunState.failed,
            EvaluationRunState.archived,
        }
    ),
)
def test_no_non_terminal_state_is_archivable(state: EvaluationRunState) -> None:
    memory = InMemoryStore()
    memory_run = _run(memory, f"memory-nonterminal-{state.value}")
    memory.evaluation_runs[memory_run.run_id] = memory_run.model_copy(update={"state": state})
    with pytest.raises(ValueError, match="terminal"):
        memory.archive_evaluation_run(memory_run.run_id)


@pytest.mark.parametrize(
    "state",
    tuple(
        state
        for state in EvaluationRunState
        if state not in TERMINAL_EVALUATION_STATES | {EvaluationRunState.archived}
    ),
)
def test_no_non_terminal_state_is_archivable_in_postgres(
    state: EvaluationRunState, pg_store
) -> None:
    production_run = _run(pg_store, f"postgres-nonterminal-{state.value}")
    if state is EvaluationRunState.created:
        pass
    else:
        job = EvaluationJob(
            job_id=EvaluationJobId(f"job-nonterminal-{state.value}"),
            run_id=production_run.run_id,
            state=EvaluationJobState.queued,
            sequence=1,
        )
        pg_store.submit_evaluation_job(job)
        if state in {EvaluationRunState.leased, EvaluationRunState.running}:
            worker = f"nonterminal-worker-{state.value}"
            claimed = pg_store.claim_evaluation_job(worker, 60)
            assert claimed is not None
            if state is EvaluationRunState.running:
                pg_store.start_evaluation_job(claimed.job_id, worker)
    with pytest.raises(ValueError, match="terminal"):
        pg_store.archive_evaluation_run(production_run.run_id)
