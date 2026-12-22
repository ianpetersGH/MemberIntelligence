"""Frozen Phase 6.5 acceptance cases against production-shaped learning seams."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from test_evaluation_modes import _config as _production_config
from test_evaluation_modes import _scenario

from mip_contracts.config import AppConfig
from mip_contracts.enums import (
    Disposition,
    EvaluationRunMode,
    FeedbackLabel,
    FeedbackScope,
    TaskKind,
)
from mip_contracts.evaluation import (
    EvaluationHistoryFilter,
    EvaluationRequest,
    EvaluationRun,
    ProviderPrice,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import EvaluationRunId, ModelRef, Money
from mip_contracts.outcomes import Correction
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_orchestrator.evaluation import EvaluationApplicationService
from mip_orchestrator.evaluation_runtime import GoldenBenchExecutor
from mip_outcomes import apply_correction
from mip_store import PostgresStore
from mip_workbench import WorkbenchLearningService
from mip_workbench.commands import WorkbenchCommands


def _queued_runs(store: PostgresStore, *profiles: str):
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("history learning subject")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    service = EvaluationApplicationService(
        store=store,
        config=AppConfig.model_validate(
            {"routing": {"entries": [{"task": "research_r2", "chain": ["actual/one"]}]}}
        ),
        code_version="history-test",
    )
    run_ids = []
    for profile in profiles:
        request = EvaluationRequest(seed_revision_id=revision.revision_id, profile=profile)
        run_ids.append(service.queue(request, service.preflight(request).fingerprint))
    return commands, subject, revision, service, tuple(run_ids)


def test_history_reconstructs_parameters_models_cost_score_gates_and_dossier_from_one_evaluation_id(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    reopened = pg_store.run_detail(full.run.run_id)
    assert reopened is not None
    assert reopened.run.snapshot.profile == "low"
    assert {call.model for call in reopened.calls} == set(reopened.actual_models)
    assert reopened.actual_cost == sum((call.cost for call in reopened.calls), Money(0))
    assert reopened.research_claims
    assert reopened.slot_values
    assert reopened.scores and reopened.score_count == len(reopened.scores)
    assert reopened.gate_proofs
    assert reopened.dossiers and reopened.render_ids
    assert reopened.artifacts
    assert all(call.run_id == full.run.run_id for call in reopened.calls)


def test_history_filters_on_actual_task_model_not_planned_profile_label(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    details = _scenario(pg_store, tmp_path)
    full = details[EvaluationRunMode.full]
    rows = pg_store.history(
        limit=20,
        filters=EvaluationHistoryFilter(
            actual_task=TaskKind.research_r2,
            actual_model=ModelRef("producer/research"),
        ),
    )
    assert [row.run.run_id for row in rows] == [
        details[EvaluationRunMode.replicate].run.run_id,
        full.run.run_id,
    ]
    assert all(row.run.snapshot.profile == "low" for row in rows)


def test_history_pagination_is_stable_when_runs_share_a_timestamp(pg_store: PostgresStore) -> None:
    *_prefix, run_ids = _queued_runs(pg_store, "low", "medium", "high")
    at = datetime(2026, 8, 2, 12, tzinfo=UTC)
    pg_store._conn.execute(
        "UPDATE evaluation_run SET created_at=%s WHERE run_id=ANY(%s)", (at, list(run_ids))
    )
    first = pg_store.history(limit=2)
    cursor = (first[-1].run.created_at, first[-1].run.run_id)
    second = pg_store.history(limit=2, cursor=cursor)
    assert [row.run.run_id for row in first + second] == sorted(run_ids, reverse=True)
    assert set(row.run.run_id for row in first).isdisjoint(row.run.run_id for row in second)


def test_phase61_postgres_rail_projections_use_persisted_subject_and_active_job_truth(
    pg_store: PostgresStore,
) -> None:
    _commands, subject, _revision, _service, (run_id,) = _queued_runs(pg_store, "medium")
    summary = next(row for row in pg_store.history(limit=20) if row.run.run_id == run_id)
    assert summary.subject_id == subject.subject_id
    assert summary.subject_label == subject.display_name

    job = pg_store.claim_evaluation_job("phase61-rail-worker", 60)
    assert job is not None
    pg_store.start_evaluation_job(job.job_id, "phase61-rail-worker")
    status = pg_store.workbench_system_status()
    assert status.active_worker == "phase61-rail-worker"
    assert status.active_run_id == run_id
    assert status.current_stage is None
    assert status.completed_stage_count == 0


def test_comparison_is_controlled_only_when_every_required_snapshot_dimension_matches(
    pg_store: PostgresStore,
) -> None:
    *_prefix, run_ids = _queued_runs(pg_store, "low", "high")
    comparison = pg_store.compare_runs(run_ids, varied_dimension="profile")
    assert comparison.controlled is True
    assert set(comparison.changed_dimensions) == {"configuration", "profile"}
    assert comparison.varied_dimension == "profile"


def test_an_uncontrolled_comparison_lists_every_changed_dimension(pg_store: PostgresStore) -> None:
    commands, subject, revision, _service, (baseline_id,) = _queued_runs(pg_store, "low")
    second_revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(
            name="Casey", municipality="Alderbrook", age_band="adult", occupation_hint="builder"
        ),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    baseline = pg_store.run_detail(baseline_id).run
    route = baseline.snapshot.routes[0]
    changed_snapshot = baseline.snapshot.model_copy(
        update={
            "profile": "high",
            "seed_hash": "1" * 64,
            "cache_generation": "other",
            "cache_policy": "bypass",
            "config_json": "{}",
            "config_hash": "2" * 64,
            "prompt_versions": {"research": "v2"},
            "prompt_hashes": {"research": "3" * 64},
            "price_snapshot": {ModelRef("actual/two"): ProviderPrice(input_per_mtok=Money("1"))},
            "score_version": "score-v2",
            "code_version": "code-v2",
            "schema_version": "schema-v2",
            "routes": (route.model_copy(update={"chain": (ModelRef("actual/two"),)}),),
            "mode_truth": {"optional_stage": True},
        }
    )
    changed_id = EvaluationRunId(str(uuid4()))
    pg_store.create_evaluation_run(
        EvaluationRun(
            run_id=changed_id,
            seed_revision_id=second_revision.revision_id,
            mode=EvaluationRunMode.replicate,
            snapshot=changed_snapshot,
            preflight_fingerprint="4" * 64,
            created_at=datetime.now(tz=UTC),
        )
    )
    comparison = pg_store.compare_runs((baseline_id, changed_id), varied_dimension="profile")
    assert comparison.controlled is False
    assert set(comparison.changed_dimensions) == {
        "cache_generation",
        "cache_policy",
        "code_version",
        "configuration",
        "optional_stages",
        "pricing",
        "profile",
        "prompt_hashes",
        "prompt_versions",
        "resolved_routes",
        "run_mode",
        "schema_version",
        "score_version",
        "seed_hash",
        "seed_revision",
    }


def test_comparison_never_blends_artifacts_from_another_run_of_the_same_subject(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    details = _scenario(pg_store, tmp_path)
    run_ids = (
        details[EvaluationRunMode.full].run.run_id,
        details[EvaluationRunMode.replicate].run.run_id,
    )
    comparison = pg_store.compare_runs(run_ids, varied_dimension="cache")
    detail = pg_store.comparison_detail(comparison.comparison_id)
    assert detail is not None
    for run in detail.runs:
        assert all(artifact.run_id == run.run.run_id for artifact in run.artifacts)
        assert all(call.run_id == run.run.run_id for call in run.calls)
    assert {run.run.run_id for run in detail.runs} == set(run_ids)


def test_feedback_is_append_only_and_cannot_change_evidence_score_or_artifacts(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    learning = WorkbenchLearningService(store=pg_store, evaluation_service=object())
    before = pg_store.run_detail(full.run.run_id)
    feedback = learning.append_feedback(
        scope=FeedbackScope.run,
        label=FeedbackLabel.accurate,
        rubric_version="phase6-v1",
        run_id=full.run.run_id,
        response={"overall_usefulness": 5, "note": "useful"},
    )
    after = pg_store.run_detail(full.run.run_id)
    assert after.feedback[-1] == feedback
    assert (after.research_claims, after.scores, after.dossiers, after.artifacts) == (
        before.research_claims,
        before.scores,
        before.dossiers,
        before.artifacts,
    )
    try:
        pg_store._conn.execute(
            "UPDATE evaluation_feedback SET label='inaccurate' WHERE feedback_id=%s",
            (feedback.feedback_id,),
        )
    except Exception:
        pass
    else:  # pragma: no cover - the append-only trigger is mandatory
        raise AssertionError("feedback update unexpectedly succeeded")


def test_claim_correction_preserves_the_old_claim_and_links_the_derived_run(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    claim_id = str(full.research_claims[0]["claim_id"])
    service = EvaluationApplicationService(store=pg_store, config=_production_config())
    learning = WorkbenchLearningService(
        store=pg_store, evaluation_service=service, correction_owner=apply_correction
    )
    link = learning.correct_claim(
        source_run_id=full.run.run_id,
        claim_id=claim_id,
        correction=Correction(
            render_id=full.render_ids[0],
            disposition=Disposition.corrected,
            claim_ref=claim_id,
            note="operator correction",
        ),
    )
    reopened = pg_store.run_detail(full.run.run_id)
    assert any(str(claim["claim_id"]) == claim_id for claim in reopened.research_claims)
    assert link in reopened.corrections
    derived = pg_store.run_detail(link.derived_run_id)
    assert derived is not None
    assert derived.run.derived_from == full.run.run_id
    assert derived.run.derivation.value == "correction"
    assert derived.run.mode is EvaluationRunMode.rerender


def test_model_review_verdicts_never_count_as_human_feedback(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    learning = WorkbenchLearningService(store=pg_store, evaluation_service=object())
    cohort = learning.create_quality_cohort(name="review exclusion", run_ids=(full.run.run_id,))
    metric = learning.persist_quality_metric(cohort.cohort_id)
    assert any(
        call.task in {TaskKind.research_review, TaskKind.render_review} for call in full.calls
    )
    assert full.gate_proofs
    assert metric.human_feedback_count == 0
    assert metric.preferred_count == 0


def test_quality_metrics_use_the_exact_selected_cohort_and_persisted_denominator(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    details = _scenario(pg_store, tmp_path)
    selected = (
        details[EvaluationRunMode.full].run.run_id,
        details[EvaluationRunMode.replay].run.run_id,
    )
    learning = WorkbenchLearningService(store=pg_store, evaluation_service=object())
    cohort = learning.create_quality_cohort(name="hand calculated", run_ids=selected)
    old = learning.append_feedback(
        scope=FeedbackScope.run,
        label=FeedbackLabel.inaccurate,
        rubric_version="phase6-v1",
        run_id=selected[0],
        response={"overall_usefulness": 1},
    )
    learning.append_feedback(
        scope=FeedbackScope.run,
        label=FeedbackLabel.accurate,
        rubric_version="phase6-v1",
        run_id=selected[0],
        response={"overall_usefulness": 5},
        supersedes=old.feedback_id,
    )
    metric = learning.persist_quality_metric(cohort.cohort_id)
    assert metric.cohort_run_ids == tuple(sorted(selected))
    assert metric.denominator == 2
    assert metric.human_feedback_count == 1
    assert metric.label_counts == {FeedbackLabel.accurate: 1}
    assert metric.known_cost == sum(
        (details[mode].actual_cost for mode in (EvaluationRunMode.full, EvaluationRunMode.replay)),
        Money(0),
    )
    persisted = pg_store._conn.execute(
        "SELECT denominator,cohort_run_ids FROM evaluation_quality_metric WHERE metric_id=%s",
        (metric.metric_id,),
    ).fetchone()
    assert persisted["denominator"] == 2
    assert tuple(sorted(persisted["cohort_run_ids"])) == tuple(sorted(selected))


def test_golden_case_execution_imports_the_existing_bench_path_instead_of_copying_it(
    pg_store: PostgresStore,
    monkeypatch,
) -> None:
    _commands, _subject, revision, _service, (run_id,) = _queued_runs(pg_store, "low")
    observed = []

    def configured_bench_runner(**kwargs):
        observed.append(kwargs)
        return "existing-bench-result"

    class Gates:
        def __init__(self, _llm, *, config):
            self.config = config

    monkeypatch.setattr(
        "mip_orchestrator.evaluation_runtime.load_entrypoint",
        lambda entrypoint: configured_bench_runner if entrypoint == "existing:bench" else Gates,
    )
    sandbox = SimpleNamespace(household_id="golden-household")
    detail = SimpleNamespace(run=SimpleNamespace(sandbox=sandbox))
    composition = SimpleNamespace(
        store=SimpleNamespace(run_detail=lambda _run: detail),
        runtime=SimpleNamespace(bench_runner="existing:bench", gates="existing:gates"),
        llm=object(),
        config=AppConfig(),
    )
    learning = WorkbenchLearningService(
        store=pg_store,
        evaluation_service=object(),
        bench_executor=GoldenBenchExecutor(composition),
    )
    link = learning.link_golden_case(
        seed_revision_id=revision.revision_id,
        source_run_id=run_id,
        expected={"identity": "CONFIRMED"},
    )
    assert learning.execute_golden_case(link.golden_case_id) == "existing-bench-result"
    assert observed[0]["household_id"] == "golden-household"
    assert observed[0]["ttl_window"] == f"golden:{link.golden_case_id}"


def test_archiving_a_run_hides_by_default_without_deleting_reproducibility_records(
    pg_store: PostgresStore,
    tmp_path,
) -> None:
    full = _scenario(pg_store, tmp_path)[EvaluationRunMode.full]
    service = EvaluationApplicationService(store=pg_store, config=_production_config())
    learning = WorkbenchLearningService(store=pg_store, evaluation_service=service)
    before = pg_store.run_detail(full.run.run_id)
    learning.archive(full.run.run_id)
    assert full.run.run_id not in {row.run.run_id for row in pg_store.history(limit=20)}
    archived = pg_store.history(limit=20, filters=EvaluationHistoryFilter(include_archived=True))
    assert full.run.run_id in {row.run.run_id for row in archived}
    after = pg_store.run_detail(full.run.run_id)
    assert after.run.state.value == "archived"
    assert (after.run.snapshot, after.calls, after.artifacts, after.scores, after.dossiers) == (
        before.run.snapshot,
        before.calls,
        before.artifacts,
        before.scores,
        before.dossiers,
    )


def test_history_snapshot_filter_has_measured_index_plan_on_a_realistic_corpus(
    pg_store: PostgresStore,
) -> None:
    """F9 query-plan evidence uses enough rows that the planner has a real choice."""
    *_prefix, (rare_run_id,) = _queued_runs(pg_store, "high")
    pg_store._conn.execute(
        """INSERT INTO evaluation_run
           (run_id,seed_revision_id,mode,state,snapshot,preflight_fingerprint,created_at)
           SELECT 'history-corpus-' || value,
                  source.seed_revision_id,source.mode,source.state,
                  jsonb_set(source.snapshot,'{profile}','\"low\"'::jsonb),
                  encode(sha256(('history-corpus-' || value)::bytea),'hex'),
                  source.created_at - (value || ' seconds')::interval
           FROM evaluation_run source CROSS JOIN generate_series(1,3000) value
           WHERE source.run_id=%s""",
        (rare_run_id,),
    )
    pg_store._conn.execute("ANALYZE evaluation_run")
    plan = pg_store._conn.execute(
        """EXPLAIN (FORMAT TEXT)
           SELECT run_id FROM evaluation_run
           WHERE snapshot->>'profile'='high' AND snapshot->>'score_version'='phase6-v1'
           ORDER BY created_at DESC,run_id DESC LIMIT 20"""
    ).fetchall()
    assert "evaluation_history_snapshot_idx" in "\n".join(row["QUERY PLAN"] for row in plan)
