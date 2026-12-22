"""Cross-store quality-metric projection conformance for Phase 7.8."""

from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.enums import EvaluationRunMode, FeedbackLabel, FeedbackScope, TaskKind
from mip_contracts.evaluation import (
    EvaluationComparison,
    EvaluationExecutionSnapshot,
    EvaluationRun,
    EvaluationSubject,
    FeedbackRecord,
    ResolvedRoute,
    SeedIdentity,
    SeedRevision,
    canonical_research_seed_json,
    seed_revision_content_hash,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import (
    EvaluationComparisonId,
    EvaluationRunId,
    EvaluationSubjectId,
    FeedbackId,
    ModelRef,
    SeedRevisionId,
)
from mip_contracts.research import ResearchSeed
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore

AT = datetime(2026, 8, 4, 12, tzinfo=UTC)
RUBRIC_VERSION = "phase6-v1"


def _populate(store: object, prefix: str) -> tuple[EvaluationRunId, ...]:
    subject_id = EvaluationSubjectId(f"{prefix}-subject")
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
        revision_id=SeedRevisionId(f"{prefix}-revision"),
        subject_id=subject_id,
        version=1,
        identity=identity,
        assertions=assertions,
        research_seed=seed,
        research_seed_json=canonical_research_seed_json(seed),
        content_hash=seed_revision_content_hash(
            identity=identity, assertions=assertions, research_seed=seed
        ),
    )
    store.create_subject(
        EvaluationSubject(subject_id=subject_id, display_name="Metric fixture", created_at=AT)
    )  # type: ignore[attr-defined]
    store.append_seed_revision(revision)  # type: ignore[attr-defined]
    snapshot = EvaluationExecutionSnapshot(
        profile="low",
        routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r1"),)),),
        config_json="{}",
        config_hash="0" * 64,
        score_version="v1",
        code_version="test",
        schema_version="phase7.8",
        cache_generation="current",
    )
    run_ids = tuple(EvaluationRunId(f"{prefix}-run-{letter}") for letter in "abc")
    for index, run_id in enumerate(run_ids):
        store.create_evaluation_run(
            EvaluationRun(
                run_id=run_id,
                seed_revision_id=revision.revision_id,
                mode=EvaluationRunMode.full,
                snapshot=snapshot,
                preflight_fingerprint=f"{index + 1:064x}",
                created_at=AT,
            )
        )  # type: ignore[attr-defined]
    store.create_comparison(  # type: ignore[attr-defined]
        EvaluationComparison(
            comparison_id=EvaluationComparisonId(f"{prefix}-inside"),
            run_ids=run_ids[:2],
            controlled=True,
            created_at=AT,
        )
    )
    store.create_comparison(  # type: ignore[attr-defined]
        EvaluationComparison(
            comparison_id=EvaluationComparisonId(f"{prefix}-mixed"),
            run_ids=(run_ids[1], run_ids[2]),
            controlled=True,
            created_at=AT,
        )
    )
    store.append_feedback(  # type: ignore[attr-defined]
        FeedbackRecord(
            feedback_id=FeedbackId(f"{prefix}-old"),
            scope=FeedbackScope.run,
            label=FeedbackLabel.not_preferred,
            rubric_version=RUBRIC_VERSION,
            run_id=run_ids[0],
            created_at=AT,
        )
    )
    store.append_feedback(  # type: ignore[attr-defined]
        FeedbackRecord(
            feedback_id=FeedbackId(f"{prefix}-current"),
            scope=FeedbackScope.run,
            label=FeedbackLabel.preferred,
            rubric_version=RUBRIC_VERSION,
            run_id=run_ids[0],
            supersedes=FeedbackId(f"{prefix}-old"),
            created_at=AT,
        )
    )
    store.append_feedback(  # type: ignore[attr-defined]
        FeedbackRecord(
            feedback_id=FeedbackId(f"{prefix}-tie"),
            scope=FeedbackScope.comparison,
            label=FeedbackLabel.preferred,
            rubric_version=RUBRIC_VERSION,
            comparison_id=EvaluationComparisonId(f"{prefix}-inside"),
            response={"preferred_run_id": None},
            created_at=AT,
        )
    )
    store.append_feedback(  # type: ignore[attr-defined]
        FeedbackRecord(
            feedback_id=FeedbackId(f"{prefix}-mixed-feedback"),
            scope=FeedbackScope.comparison,
            label=FeedbackLabel.preferred,
            rubric_version=RUBRIC_VERSION,
            comparison_id=EvaluationComparisonId(f"{prefix}-mixed"),
            response={"preferred_run_id": str(run_ids[1])},
            created_at=AT,
        )
    )
    return run_ids


def _metric_values(metric) -> tuple[object, ...]:
    return (
        metric.human_feedback_count,
        metric.preferred_count,
        metric.preference_denominator,
        metric.comparison_excluded_count,
        metric.preference_rate,
        metric.label_counts,
    )


def test_both_stores_agree_on_every_fixture(pg_store) -> None:
    memory = InMemoryStore()
    memory_ids = _populate(memory, "memory")
    production_ids = _populate(pg_store, "postgres")

    memory_metric = memory.quality_metric(memory_ids[:2])
    production_metric = pg_store.quality_metric(production_ids[:2])

    assert _metric_values(memory_metric) == _metric_values(production_metric)
    assert _metric_values(memory_metric) == (2, 1, 2, 1, 0.5, {FeedbackLabel.preferred: 2})
