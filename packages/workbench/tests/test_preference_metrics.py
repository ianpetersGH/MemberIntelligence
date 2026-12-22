"""Hand-calculated Phase 7.8 preference projection cases."""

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


def _fixture() -> tuple[InMemoryStore, tuple[EvaluationRunId, ...]]:
    store = InMemoryStore()
    subject_id = EvaluationSubjectId("subject-preference")
    store.create_subject(
        EvaluationSubject(subject_id=subject_id, display_name="Preference fixture")
    )
    identity = SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult")
    seed = ResearchSeed(
        name="Casey",
        spouse_name=None,
        municipality="Alderbrook",
        age_band="adult",
        occupation_hint=None,
    )
    revision = SeedRevision(
        revision_id=SeedRevisionId("revision-preference"),
        subject_id=subject_id,
        version=1,
        identity=identity,
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
        research_seed=seed,
        research_seed_json=canonical_research_seed_json(seed),
        content_hash=seed_revision_content_hash(
            identity=identity,
            assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
            research_seed=seed,
        ),
    )
    store.append_seed_revision(revision)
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
    run_ids = tuple(EvaluationRunId(f"run-{letter}") for letter in "abc")
    for offset, run_id in enumerate(run_ids):
        store.create_evaluation_run(
            EvaluationRun(
                run_id=run_id,
                seed_revision_id=revision.revision_id,
                mode=EvaluationRunMode.full,
                snapshot=snapshot,
                preflight_fingerprint=f"{offset + 1:064x}",
                created_at=AT,
            )
        )
    return store, run_ids


def _comparison(
    store: InMemoryStore, comparison_id: str, run_ids: tuple[EvaluationRunId, ...]
) -> None:
    store.create_comparison(
        EvaluationComparison(
            comparison_id=EvaluationComparisonId(comparison_id),
            run_ids=run_ids,
            controlled=True,
            varied_dimension="profile",
            created_at=AT,
        )
    )


def _feedback(
    feedback_id: str,
    *,
    run_id: EvaluationRunId | None = None,
    comparison_id: str | None = None,
    label: FeedbackLabel = FeedbackLabel.preferred,
    response: dict[str, object] | None = None,
    supersedes: str | None = None,
) -> FeedbackRecord:
    return FeedbackRecord(
        feedback_id=FeedbackId(feedback_id),
        scope=FeedbackScope.comparison if comparison_id else FeedbackScope.run,
        label=label,
        rubric_version="phase7.8",
        run_id=run_id,
        comparison_id=EvaluationComparisonId(comparison_id) if comparison_id else None,
        response=response or {},
        supersedes=FeedbackId(supersedes) if supersedes else None,
        created_at=AT,
    )


def test_hand_calculated_preference_rate() -> None:
    store, (run_a, run_b, run_c) = _fixture()
    _comparison(store, "comparison-in-cohort", (run_a, run_b))
    _comparison(store, "comparison-mixed", (run_b, run_c))

    # Hand calculation: the superseded direct response contributes nothing; the current
    # direct preferred response contributes 1 numerator / 1 denominator; the in-cohort tie
    # contributes 0 / 1; the mixed comparison contributes 0 / 0 and exclusion count 1.
    store.append_feedback(_feedback("direct-old", run_id=run_a, label=FeedbackLabel.not_preferred))
    store.append_feedback(
        _feedback(
            "direct-current", run_id=run_a, label=FeedbackLabel.preferred, supersedes="direct-old"
        )
    )
    store.append_feedback(
        _feedback("tie", comparison_id="comparison-in-cohort", response={"preferred_run_id": None})
    )
    store.append_feedback(
        _feedback(
            "mixed",
            comparison_id="comparison-mixed",
            response={"preferred_run_id": str(run_b)},
        )
    )

    metric = store.quality_metric((run_a, run_b))

    assert metric.preferred_count == 1
    assert metric.preference_denominator == 2
    assert metric.preference_rate == 0.5
    assert metric.comparison_excluded_count == 1
    assert metric.human_feedback_count == 2


def test_superseded_responses_do_not_count() -> None:
    store, (run_a, run_b, _run_c) = _fixture()
    _comparison(store, "comparison", (run_a, run_b))
    store.append_feedback(
        _feedback("old", comparison_id="comparison", response={"preferred_run_id": str(run_a)})
    )
    store.append_feedback(
        _feedback(
            "current",
            comparison_id="comparison",
            label=FeedbackLabel.not_preferred,
            response={"preferred_run_id": None},
            supersedes="old",
        )
    )

    metric = store.quality_metric((run_a, run_b))

    assert metric.preferred_count == 0
    assert metric.preference_denominator == 1
    assert metric.label_counts == {FeedbackLabel.not_preferred: 1}


def test_mixed_cohort_comparisons_are_excluded_and_reported() -> None:
    store, (run_a, run_b, run_c) = _fixture()
    _comparison(store, "mixed", (run_a, run_c))
    store.append_feedback(
        _feedback(
            "mixed-feedback", comparison_id="mixed", response={"preferred_run_id": str(run_a)}
        )
    )

    metric = store.quality_metric((run_a, run_b))

    assert metric.preferred_count == 0
    assert metric.preference_denominator == 0
    assert metric.comparison_excluded_count == 1
    assert metric.human_feedback_count == 0
