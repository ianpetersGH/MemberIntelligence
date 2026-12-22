"""PostgreSQL parity for #596 S7's durable engine-version authority."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from mip_contracts.adoption import ServiceRegressionSignal
from mip_contracts.config import AppConfig
from mip_orchestrator.assessment_version import (
    ensure_assessment_candidate,
    recompute_assessments_for_active_version,
    resolve_assessment_model_version,
)
from mip_orchestrator.bridges import make_result_sink
from mip_orchestrator.composition import build_adoption_service
from mip_scoring.fixtures import SIXDIM_COHORT
from mip_scoring.versioning import (
    ASSESSMENT_ENGINE_SUBJECT_KEY,
    LEGACY_ASSESSMENT_ARTIFACT,
    SIXDIM_ASSESSMENT_ARTIFACT,
)


class Clock:
    now = datetime(2026, 9, 10, 8, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Regressed:
    def observe(self, **_values):
        return {
            ServiceRegressionSignal.review_pass_rate: 0.03,
            ServiceRegressionSignal.measured_cost: 1.0,
            ServiceRegressionSignal.latency_p95: 1.0,
            ServiceRegressionSignal.error_rate: 0.0,
        }


@pytest.mark.postgres
def test_postgres_switch_retry_and_rollback_match_memory(pg_store) -> None:
    fixture = SIXDIM_COHORT["A_capacity_unknown"]
    pg_store.create_household(fixture.household_id, fixture.label or "Assessment lifecycle")
    snapshot = pg_store.snapshot(fixture.household_id)
    clock = Clock()
    config = AppConfig.model_validate({"assessment": {"active_model_version": "scoring-mvp-0.1.3"}})
    service = build_adoption_service(
        pg_store,
        config=config,
        clock=clock,
        regression_monitor=Regressed(),
    )

    decision = ensure_assessment_candidate(service, pg_store, as_of=clock.now)
    assert decision is not None
    service.run_cadence(as_of=clock.now)
    assert resolve_assessment_model_version(pg_store, config) == "scoring-sixdim-1.0.0"
    assert ensure_assessment_candidate(service, pg_store, as_of=clock.now) is None

    production = SimpleNamespace(
        store=pg_store,
        config=config,
        runner=SimpleNamespace(
            stage_settings={
                "score": {
                    "assessment_engine_resolver": lambda: __import__(
                        "mip_orchestrator.assessment_version",
                        fromlist=["build_assessment_engine"],
                    ).build_assessment_engine(pg_store, config)
                }
            },
            on_result=make_result_sink(pg_store),
        ),
    )
    assert recompute_assessments_for_active_version(production) == 1
    assert recompute_assessments_for_active_version(production) == 0
    assert [row.model_version for row in pg_store.scores_for(snapshot.household_id)] == [
        SIXDIM_ASSESSMENT_ARTIFACT.model_version
    ]
    assert len(pg_store.assessments_for(snapshot.household_id)) == 1

    window = pg_store.canary_window_for_decision(decision.content_checksum)
    assert window is not None
    clock.now += timedelta(days=2)
    rollback = service.check_and_rollback(decision.decision_id, window_id=window.window_id)
    assert rollback is not None
    assert resolve_assessment_model_version(pg_store, config) == "scoring-mvp-0.1.3"
    assert recompute_assessments_for_active_version(production) == 1
    assert recompute_assessments_for_active_version(production) == 0
    assert [row.model_version for row in pg_store.scores_for(snapshot.household_id)] == [
        SIXDIM_ASSESSMENT_ARTIFACT.model_version,
        LEGACY_ASSESSMENT_ARTIFACT.model_version,
    ]
    assert len(pg_store.assessments_for(snapshot.household_id)) == 1
    assert len(pg_store.adoption_events(ASSESSMENT_ENGINE_SUBJECT_KEY)) == 2
