"""Phase 7.14 remainder: store-backed comparison and boundary parity."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mip_contracts.enums import (
    EvaluationRunMode,
    FeedbackLabel,
    FeedbackScope,
    OutcomeKind,
    RenderKind,
    TaskKind,
)
from mip_contracts.evaluation import (
    EvaluationComparison,
    EvaluationExecutionSnapshot,
    EvaluationHistoryFilter,
    EvaluationRun,
    FeedbackRecord,
    ResolvedRoute,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.evaluation_projection import COMPARISON_ALLOWED_DIMENSIONS, HISTORY_SORT_KEYS
from mip_contracts.ids import (
    EvaluationComparisonId,
    EvaluationRunId,
    FeedbackId,
    ModelRef,
)
from mip_contracts.outcomes import OutcomeEvent
from mip_contracts.render import RenderDoc
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.golden import HH_JORDAN
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_workbench.commands import WorkbenchCommands

AT = datetime(2026, 8, 4, 12, tzinfo=UTC)
NAIVE = datetime(2026, 8, 4, 12)


def _store(store_kind: str, request):
    if store_kind == "memory":
        return InMemoryStore()
    return request.getfixturevalue("pg_store")


def _snapshot(*, profile: str = "low", **updates):
    snapshot = EvaluationExecutionSnapshot(
        profile=profile,
        routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r1"),)),),
        config_json="{}",
        config_hash="0" * 64,
        score_version="score-v1",
        code_version="code-v1",
        schema_version="schema-v1",
        cache_generation="cache-v1",
    )
    return snapshot.model_copy(update=updates)


def _comparison_runs(
    store: object, prefix: str, dimension: str
) -> tuple[EvaluationRunId, EvaluationRunId]:
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject(f"comparison {prefix}")
    first_revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    second_revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Morgan", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    base_id = EvaluationRunId(f"{prefix}-base")
    variant_id = EvaluationRunId(f"{prefix}-variant")
    base = EvaluationRun(
        run_id=base_id,
        seed_revision_id=first_revision.revision_id,
        mode=EvaluationRunMode.full,
        snapshot=_snapshot(),
        preflight_fingerprint="1" * 64,
        created_at=AT,
    )
    variant_updates = {}
    snapshot_updates = {
        "profile": {"profile": "medium"},
        "seed": {},
        "run_mode": {},
        "cache": {"cache_generation": "cache-v2", "cache_policy": "rebuild"},
        "prompts": {
            "prompt_versions": {"research": "prompt-v2"},
            "prompt_hashes": {"research": "a" * 64},
        },
        "configuration": {"config_hash": "1" * 64},
        "scoring": {"score_version": "score-v2", "reason_registry_version": "reasons-v2"},
        "code": {"code_version": "code-v2"},
        "schema": {"schema_version": "schema-v2", "slot_metadata_version": "slots-v2"},
        "pricing": {"pricing_version": "pricing-v2"},
        "panel": {
            "routes": (ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r2"),)),)
        },
        "optional_stages": {"mode_truth": {"panel": True}},
        "uncontrolled": {"config_hash": "f" * 64},
    }[dimension]
    if dimension == "profile":
        variant_snapshot = _snapshot(profile="medium")
    elif dimension == "seed":
        variant_updates["seed_revision_id"] = second_revision.revision_id
        variant_snapshot = _snapshot()
    elif dimension == "run_mode":
        variant_updates["mode"] = EvaluationRunMode.rerender
        variant_snapshot = _snapshot()
    elif dimension == "uncontrolled":
        variant_snapshot = _snapshot(profile="medium", **snapshot_updates)
    else:
        variant_snapshot = _snapshot(**snapshot_updates)
    variant = EvaluationRun(
        run_id=variant_id,
        seed_revision_id=variant_updates.pop("seed_revision_id", first_revision.revision_id),
        mode=variant_updates.pop("mode", EvaluationRunMode.full),
        snapshot=variant_snapshot,
        preflight_fingerprint="2" * 64,
        created_at=AT,
    )
    store.create_evaluation_run(base)
    store.create_evaluation_run(variant)
    return base_id, variant_id


EXPECTED_CHANGED = {
    "profile": ("profile",),
    "seed": ("seed_revision",),
    "run_mode": ("run_mode",),
    "cache": ("cache_generation", "cache_policy"),
    "prompts": ("prompt_hashes", "prompt_versions"),
    "configuration": ("configuration",),
    "scoring": ("reason_registry_version", "score_version"),
    "code": ("code_version",),
    "schema": ("schema_version", "slot_metadata_version"),
    "pricing": ("pricing",),
    "panel": ("resolved_routes",),
    "optional_stages": ("optional_stages",),
}


@pytest.mark.parametrize(
    "store_kind",
    ("memory", pytest.param("postgres", marks=pytest.mark.postgres)),
    ids=("memory", "postgres"),
)
@pytest.mark.parametrize("dimension", tuple(COMPARISON_ALLOWED_DIMENSIONS))
def test_comparison_diff_matrix_matches_the_protocol_inventory(
    store_kind: str, dimension: str, request
) -> None:
    store = _store(store_kind, request)
    run_ids = _comparison_runs(store, f"comparison-{store_kind}-{dimension}", dimension)

    comparison = store.compare_runs(run_ids, varied_dimension=dimension)

    assert comparison.controlled is True
    assert comparison.changed_dimensions == EXPECTED_CHANGED[dimension]
    assert set(comparison.changed_dimensions) <= COMPARISON_ALLOWED_DIMENSIONS[dimension]


@pytest.mark.parametrize(
    "store_kind",
    ("memory", pytest.param("postgres", marks=pytest.mark.postgres)),
    ids=("memory", "postgres"),
)
def test_uncontrolled_comparison_reports_every_changed_dimension(store_kind: str, request) -> None:
    store = _store(store_kind, request)
    base_id, variant_id = _comparison_runs(
        store, f"comparison-uncontrolled-{store_kind}", "uncontrolled"
    )

    comparison = store.compare_runs((base_id, variant_id), varied_dimension="seed")

    assert comparison.controlled is False
    assert comparison.changed_dimensions == ("configuration", "profile")


@pytest.mark.parametrize(
    "store_kind",
    ("memory", pytest.param("postgres", marks=pytest.mark.postgres)),
    ids=("memory", "postgres"),
)
def test_current_feedback_and_comparison_supersession_are_store_parity(
    store_kind: str, request
) -> None:
    store = _store(store_kind, request)
    base_id, variant_id = _comparison_runs(store, f"feedback-{store_kind}", "profile")
    outside_id, _ = _comparison_runs(store, f"feedback-outside-{store_kind}", "profile")
    inside = EvaluationComparison(
        comparison_id=EvaluationComparisonId(f"feedback-inside-{store_kind}"),
        run_ids=(base_id, variant_id),
        controlled=True,
        created_at=AT,
    )
    outside = EvaluationComparison(
        comparison_id=EvaluationComparisonId(f"feedback-outside-comparison-{store_kind}"),
        run_ids=(variant_id, outside_id),
        controlled=False,
        created_at=AT,
    )
    store.create_comparison(inside)
    store.create_comparison(outside)
    store.append_feedback(
        FeedbackRecord(
            feedback_id=FeedbackId(f"feedback-old-{store_kind}"),
            scope=FeedbackScope.run,
            label=FeedbackLabel.not_preferred,
            rubric_version="phase6-v1",
            run_id=base_id,
            created_at=AT,
        )
    )
    store.append_feedback(
        FeedbackRecord(
            feedback_id=FeedbackId(f"feedback-current-{store_kind}"),
            scope=FeedbackScope.run,
            label=FeedbackLabel.preferred,
            rubric_version="phase6-v1",
            run_id=base_id,
            supersedes=FeedbackId(f"feedback-old-{store_kind}"),
            created_at=AT,
        )
    )
    store.append_feedback(
        FeedbackRecord(
            feedback_id=FeedbackId(f"feedback-comparison-{store_kind}"),
            scope=FeedbackScope.comparison,
            label=FeedbackLabel.preferred,
            rubric_version="phase6-v1",
            comparison_id=inside.comparison_id,
            response={"preferred_run_id": str(variant_id)},
            created_at=AT,
        )
    )
    store.append_feedback(
        FeedbackRecord(
            feedback_id=FeedbackId(f"feedback-excluded-{store_kind}"),
            scope=FeedbackScope.comparison,
            label=FeedbackLabel.preferred,
            rubric_version="phase6-v1",
            comparison_id=outside.comparison_id,
            response={"preferred_run_id": str(variant_id)},
            created_at=AT,
        )
    )

    metric = store.quality_metric((base_id, variant_id))

    assert metric.human_feedback_count == 2
    assert metric.preferred_count == 2
    assert metric.preference_denominator == 2
    assert metric.comparison_excluded_count == 1
    assert metric.label_counts == {FeedbackLabel.preferred: 2}


def test_history_sort_and_cursor_pages_match_across_stores(pg_store) -> None:
    from test_phase79_history_projection import _fixture_store

    memory, _memory_ids = _fixture_store(prefix="matrix-memory")
    postgres, _postgres_ids = _fixture_store(pg_store, prefix="matrix-postgres")

    def normalized_ids(rows) -> list[str]:
        return [str(row.run.run_id).split("-run-", 1)[1] for row in rows]

    def cursor_value(row, sort_by: str):
        if sort_by == "created_at":
            return row.run.created_at
        if sort_by == "duration":
            assert row.job is not None
            return int((row.job.updated_at - row.job.created_at).total_seconds() * 1000)
        if sort_by == "known_cost":
            return row.actual_cost
        if sort_by == "possible_cost":
            return row.possible_cost
        return None

    for sort_by in HISTORY_SORT_KEYS:
        for descending in (True, False):
            filters = EvaluationHistoryFilter(sort_by=sort_by, descending=descending)
            memory_first = memory.history(limit=2, filters=filters)
            postgres_first = postgres.history(limit=2, filters=filters)
            assert normalized_ids(memory_first) == normalized_ids(postgres_first)
            assert len(memory_first) == 2

            memory_cursor = (cursor_value(memory_first[-1], sort_by), memory_first[-1].run.run_id)
            postgres_cursor = (
                cursor_value(postgres_first[-1], sort_by),
                postgres_first[-1].run.run_id,
            )
            memory_second = memory.history(limit=2, cursor=memory_cursor, filters=filters)
            postgres_second = postgres.history(limit=2, cursor=postgres_cursor, filters=filters)

            assert normalized_ids(memory_second) == normalized_ids(postgres_second)
            assert not (
                {row.run.run_id for row in memory_first} & {row.run.run_id for row in memory_second}
            )


@pytest.mark.parametrize(
    "store_kind",
    ("memory", pytest.param("postgres", marks=pytest.mark.postgres)),
    ids=("memory", "postgres"),
)
@pytest.mark.parametrize("boundary", ("appearance", "delivery", "outcome", "fastlane"))
def test_store_boundaries_reject_naive_timestamps(store_kind: str, boundary: str, request) -> None:
    store = _store(store_kind, request)
    store.create_household(HH_JORDAN, "Time boundary household")
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier))
    if boundary == "appearance":
        operation = lambda: store.record_appearance(HH_JORDAN, render_id, NAIVE)
    elif boundary == "delivery":
        operation = lambda: store.claim_delivery(
            "time-delivery",
            render_id=render_id,
            channel="file",
            event_id=None,
            now=NAIVE,
            lease_seconds=60,
        )
    elif boundary == "outcome":
        operation = lambda: store.record_outcome(
            OutcomeEvent(
                household=HH_JORDAN,
                kind=OutcomeKind.contacted,
                observed_at=NAIVE,
                crm_ref="time-boundary",
            )
        )
    else:
        operation = lambda: store.record_fastlane_heartbeat(at=NAIVE)

    with pytest.raises(ValueError, match="timezone-aware"):
        operation()
