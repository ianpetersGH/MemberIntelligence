"""Development-only populated Phase 6.1 console fixture.

The fixture deliberately builds the production template from contract models. It is never
imported by the workbench runtime and cannot become a fallback for missing persisted data.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mip_contracts.config import AppConfig
from mip_contracts.enums import EvaluationRunMode, EvaluationRunState
from mip_contracts.evaluation import (
    EvaluationExecutionSnapshot,
    EvaluationRun,
    EvaluationRunSummary,
    WorkbenchSystemStatus,
)
from mip_contracts.ids import (
    EvaluationRunId,
    EvaluationSubjectId,
    ModelRef,
    Money,
    SeedRevisionId,
)
from mip_workbench.views import run_lab


def _snapshot(profile: str) -> EvaluationExecutionSnapshot:
    return EvaluationExecutionSnapshot(
        profile=profile,
        routes=(),
        config_json="{}",
        config_hash="1" * 64,
        score_version="phase61-fixture",
        code_version="phase61-fixture",
        schema_version="0029",
        cache_generation="aug-2026-r1",
        expected_cost_low=Money("0.10"),
        expected_cost_high=Money("1.20"),
        budget_reservation=Money("1.20"),
        hard_ceiling=Money("5.00"),
    )


def fixture_history() -> tuple[EvaluationRunSummary, ...]:
    now = datetime(2026, 8, 2, 14, 32, tzinfo=UTC)
    states = (
        EvaluationRunState.running,
        EvaluationRunState.completed,
        EvaluationRunState.completed_degraded,
        EvaluationRunState.completed,
        EvaluationRunState.completed,
        EvaluationRunState.failed,
        EvaluationRunState.completed,
        EvaluationRunState.completed,
    )
    modes = (
        EvaluationRunMode.full,
        EvaluationRunMode.reuse,
        EvaluationRunMode.full,
        EvaluationRunMode.replicate,
        EvaluationRunMode.reuse,
        EvaluationRunMode.full,
        EvaluationRunMode.replicate,
        EvaluationRunMode.reuse,
    )
    labels = (
        "Alexandra Chen",
        "David Mercer",
        "Sofia Patel",
        "Chen household",
        "Robert Langford",
        "Priya Desai",
        "Thomas Gallagher",
        "Marina Márquez",
    )
    models = ("claude-sonnet-5", "gpt-5.2", "gemini-2.5-pro", "claude-opus-5")
    rows = []
    for ordinal, (state, mode, label) in enumerate(
        zip(states, modes, labels, strict=True), start=1
    ):
        run_id = EvaluationRunId(f"run_phase61_fixture_{ordinal:02d}")
        rows.append(
            EvaluationRunSummary(
                run=EvaluationRun(
                    run_id=run_id,
                    seed_revision_id=SeedRevisionId(f"rev_phase61_fixture_{ordinal:02d}"),
                    mode=mode,
                    state=state,
                    snapshot=_snapshot(("low", "medium", "high")[ordinal % 3]),
                    preflight_fingerprint=str(ordinal % 10) * 64,
                    created_at=now - timedelta(minutes=ordinal * 37),
                ),
                subject_id=EvaluationSubjectId(f"subj_phase61_fixture_{ordinal:02d}"),
                subject_label=label,
                actual_models=(ModelRef(models[ordinal % len(models)]),),
                actual_cost=Money(f"0.{ordinal}0"),
                possible_cost=Money("0.20") if ordinal == 1 else Money(0),
            )
        )
    return tuple(rows)


def render_visual_fixture() -> str:
    return run_lab(
        inventory=AppConfig().slot_inventory,
        csrf="development-fixture-only",
        status=WorkbenchSystemStatus(
            schema_version="0029",
            queued_jobs=2,
            running_jobs=1,
            attention_jobs=0,
            active_worker="worker-mbp-01",
            lease_expires_at=datetime(2026, 8, 2, 14, 36, tzinfo=UTC),
            active_run_id=EvaluationRunId("run_phase61_fixture_01"),
            current_stage="research_r2",
            completed_stage_count=3,
        ),
        history_rows=fixture_history(),
        history_query={},
        history_next_cursor="2026-08-02T09:00:00+00:00|run_phase61_fixture_08",
        artifact_root=".mip/evaluations",
    )


__all__ = ["fixture_history", "render_visual_fixture"]
