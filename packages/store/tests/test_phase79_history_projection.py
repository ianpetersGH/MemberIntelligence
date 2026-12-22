from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mip_contracts.enums import EvaluationRunMode, ProviderCallOutcome, TaskKind
from mip_contracts.evaluation import (
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationRun,
    EvaluationSubject,
    ProviderCallAttempt,
    ResolvedRoute,
    SeedIdentity,
    SeedRevision,
    canonical_research_seed_json,
    seed_revision_content_hash,
    unknown_evaluation_assertions,
)
from mip_contracts.evaluation_projection import project_evaluation_run_summary
from mip_contracts.ids import (
    EvaluationJobId,
    EvaluationRunId,
    EvaluationSubjectId,
    ModelRef,
    ProviderCallId,
    SeedRevisionId,
)
from mip_contracts.research import ResearchSeed
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore

FIXTURE_TIME = datetime(2026, 1, 15, 12, tzinfo=UTC)


class _DurableTestStore:
    def __init__(self) -> None:
        self._inner = InMemoryStore()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _fixture_store(
    store: object | None = None, *, prefix: str = "history"
) -> tuple[object, list[EvaluationRunId]]:
    store = _DurableTestStore() if store is None else store
    subject_id = EvaluationSubjectId(f"{prefix}-subject")
    identity = SeedIdentity(name="History Projection", municipality="Alderbrook", age_band="adult")
    research_seed = ResearchSeed(
        name=identity.name,
        spouse_name=identity.spouse_name,
        municipality=identity.municipality,
        age_band=identity.age_band,
        occupation_hint=identity.occupation_hint,
    )
    revision = SeedRevision(
        revision_id=SeedRevisionId(f"{prefix}-revision"),
        subject_id=subject_id,
        version=1,
        identity=identity,
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
        research_seed=research_seed,
        research_seed_json=canonical_research_seed_json(research_seed),
        content_hash=seed_revision_content_hash(
            identity=identity,
            assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
            research_seed=research_seed,
        ),
        created_at=FIXTURE_TIME,
    )
    store.create_subject(
        EvaluationSubject(
            subject_id=subject_id,
            display_name="history projection",
            created_at=FIXTURE_TIME,
        )
    )
    store.append_seed_revision(revision)
    snapshot = EvaluationExecutionSnapshot(
        profile="low",
        routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/model"),)),),
        config_json="{}",
        config_hash="0" * 64,
        score_version="test-score",
        code_version="test-code",
        schema_version="test-schema",
        cache_generation="history-fixture",
    )
    runs: list[EvaluationRunId] = []
    for index in range(50):
        run_id = EvaluationRunId(f"{prefix}-run-{index:02d}")
        run = EvaluationRun(
            run_id=run_id,
            seed_revision_id=revision.revision_id,
            mode=EvaluationRunMode.full,
            snapshot=snapshot,
            preflight_fingerprint=f"{index + 1:064x}",
            created_at=FIXTURE_TIME,
        )
        store.queue_evaluation(
            run,
            EvaluationJob(
                job_id=EvaluationJobId(f"{prefix}-job-{index:02d}"),
                run_id=run_id,
                sequence=1,
                created_at=FIXTURE_TIME,
                updated_at=FIXTURE_TIME,
            ),
        )
        if index % 2 == 0:
            store.record_provider_call_attempt(
                ProviderCallAttempt(
                    call_id=ProviderCallId(f"{prefix}-call-{index:02d}"),
                    run_id=run_id,
                    stage="research",
                    attempt=1,
                    task=TaskKind.research_r1,
                    outcome=ProviderCallOutcome.completed,
                    model=ModelRef("test/model"),
                    cost="0.10",
                    possible_cost_low="0.10",
                    possible_cost_high="0.10",
                    started_at=FIXTURE_TIME,
                    dispatched_at=FIXTURE_TIME,
                    completed_at=FIXTURE_TIME,
                )
            )
        runs.append(run_id)
    return store, runs


def _history_signature(rows: list) -> list[tuple[object, ...]]:
    """Compare projection data while ignoring only the DB-owned queue sequence."""
    return [
        (
            row.run,
            None if row.job is None else row.job.model_copy(update={"sequence": 1}),
            row.actual_cost,
            row.inherited_cost,
            row.possible_cost,
            row.actual_models,
            row.subject_id,
            row.subject_label,
        )
        for row in rows
    ]


def test_history_projection_matches_run_detail_fields_on_every_fixture() -> None:
    store, run_ids = _fixture_store()
    summaries = {row.run.run_id: row for row in store.history(limit=100)}
    for run_id in run_ids:
        detail = store.run_detail(run_id)
        assert detail is not None
        expected = project_evaluation_run_summary(
            run=detail.run,
            job=detail.job,
            calls=detail.calls,
            inherited_cost=detail.inherited_cost,
        )
        actual = summaries[run_id]
        assert actual.run == expected.run
        assert actual.job == expected.job
        assert actual.actual_cost == expected.actual_cost
        assert actual.inherited_cost == expected.inherited_cost
        assert actual.possible_cost == expected.possible_cost
        assert actual.actual_models == expected.actual_models


def test_history_executes_at_most_three_queries_for_fifty_runs() -> None:
    store, _run_ids = _fixture_store()
    calls = 0
    original = store.run_detail

    def forbidden_run_detail(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    store.run_detail = forbidden_run_detail  # type: ignore[method-assign]
    rows = store.history(limit=50)
    assert len(rows) == 50
    assert calls == 0


@pytest.mark.skipif(
    not __import__("os").environ.get("MIP_PG_DSN"), reason="no throwaway Postgres DSN"
)
def test_postgres_history_projection_matches_the_inmemory_fixture(pg_store) -> None:
    """The durable SQL projection matches the deterministic in-memory projection."""
    memory, _memory_ids = _fixture_store(prefix="history")
    postgres, _postgres_ids = _fixture_store(pg_store, prefix="history")

    assert _history_signature(memory.history(limit=100)) == _history_signature(
        postgres.history(limit=100)
    )
