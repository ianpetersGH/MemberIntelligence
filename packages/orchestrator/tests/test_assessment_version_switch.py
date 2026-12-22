"""#596 S7 production assessment-version adoption, switch, and rollback evidence."""

from __future__ import annotations

import ast
import inspect
import textwrap
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from mip_contracts.adoption import (
    REQUIRED_CHECKS_BY_RELEASE_CLASS,
    AcceptanceOutcome,
    CandidateSubjectKind,
    ReleaseClass,
    ServiceRegressionSignal,
)
from mip_contracts.config import AppConfig
from mip_contracts.domain import ScoreRow
from mip_contracts.enums import StageStatus
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import InMemoryStore
from mip_orchestrator import cadence, composition
from mip_orchestrator.assessment_version import (
    build_assessment_engine,
    ensure_assessment_candidate,
    recompute_assessments_for_active_version,
    resolve_assessment_model_version,
)
from mip_orchestrator.bridges import make_result_sink
from mip_scoring.fixtures import SIXDIM_COHORT
from mip_scoring.stages import score
from mip_scoring.versioning import (
    ASSESSMENT_ENGINE_SUBJECT_KEY,
    LEGACY_ASSESSMENT_ARTIFACT,
    SIXDIM_ASSESSMENT_ARTIFACT,
    assessment_candidate,
)

NOW = datetime(2026, 9, 10, 8, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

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


class WrongFunctionalProducer:
    def produce(self, **_values):
        raise AssertionError("generic functional producer received an engine-version candidate")


def _run_score(store, config: AppConfig) -> tuple[ScoreRow, dict]:
    snapshot = SIXDIM_COHORT["A_capacity_unknown"]
    result = score(
        StageContext(
            record=snapshot,
            stage="score",
            config=StageConfig(
                name="score",
                semantics="route",
                settings={
                    "assessment_engine_resolver": lambda: build_assessment_engine(store, config)
                },
            ),
        ),
        config=config,
    )
    assert result.status is StageStatus.advanced
    return ScoreRow.model_validate(result.detail["score"]), result.detail


def _production(store, config: AppConfig, *, sink=None):
    return SimpleNamespace(
        store=store,
        config=config,
        runner=SimpleNamespace(
            stage_settings={
                "score": {
                    "assessment_engine_resolver": lambda: build_assessment_engine(store, config)
                }
            },
            on_result=sink or make_result_sink(store),
        ),
    )


def test_config_bootstrap_switches_the_actual_production_stage() -> None:
    store = InMemoryStore()
    legacy_config = AppConfig.model_validate(
        {"assessment": {"active_model_version": "scoring-mvp-0.1.3"}}
    )
    new_config = AppConfig()

    legacy, legacy_detail = _run_score(store, legacy_config)
    new, new_detail = _run_score(store, new_config)

    assert type(build_assessment_engine(store, legacy_config)).__module__ == "mip_scoring.legacy"
    assert type(build_assessment_engine(store, new_config)).__module__ == "mip_scoring.engine"
    assert legacy.model_version == "scoring-mvp-0.1.3"
    assert legacy.fit == 0.0
    assert "assessment" not in legacy_detail
    assert new.model_version == "scoring-sixdim-1.0.0"
    assert new.fit > 0.0
    assert new_detail["assessment"]["household_id"] == str(new.household_id)
    assert (
        assessment_candidate(LEGACY_ASSESSMENT_ARTIFACT.model_version, created_at=NOW).payload_ref
        == LEGACY_ASSESSMENT_ARTIFACT.content_checksum
    )


def test_automatic_decision_becomes_durable_authority_and_retry_is_idempotent() -> None:
    store = InMemoryStore()
    clock = Clock()
    config = AppConfig.model_validate({"assessment": {"active_model_version": "scoring-mvp-0.1.3"}})
    service = composition.build_adoption_service(store, config=config, clock=clock)

    decision = ensure_assessment_candidate(service, store, as_of=clock.now)
    assert decision is not None and decision.outcome is AcceptanceOutcome.promote
    report = service.run_cadence(as_of=clock.now)

    assert report.evidence_unavailable == 0
    assert resolve_assessment_model_version(store, config) == "scoring-sixdim-1.0.0"
    assert ensure_assessment_candidate(service, store, as_of=clock.now) is None
    assert len(store.adoption_decisions_for_candidate(decision.candidate_ref)) == 1
    assert len(store.adoption_events(ASSESSMENT_ENGINE_SUBJECT_KEY)) == 1


def test_engine_version_uses_its_subject_specific_checks_and_evidence() -> None:
    store = InMemoryStore()

    def wrong_check(**_values):
        raise AssertionError("generic semantic check received an engine-version candidate")

    service = composition.build_adoption_service(
        store,
        config=AppConfig(),
        clock=lambda: NOW,
        measurement_executors={
            check: wrong_check
            for check in REQUIRED_CHECKS_BY_RELEASE_CLASS[ReleaseClass.functional_measurement]
        },
        evidence_producers={ReleaseClass.functional_measurement: WrongFunctionalProducer()},
    )

    decision = ensure_assessment_candidate(service, store, as_of=NOW)
    assert decision is not None and decision.outcome is AcceptanceOutcome.promote


def test_rollback_selects_legacy_and_preserves_new_generation_rows() -> None:
    store = InMemoryStore()
    snapshot = SIXDIM_COHORT["A_capacity_unknown"]
    store.seed_from_snapshot(snapshot)
    clock = Clock()
    config = AppConfig()
    service = composition.build_adoption_service(
        store, config=config, clock=clock, regression_monitor=Regressed()
    )
    decision = ensure_assessment_candidate(service, store, as_of=clock.now)
    assert decision is not None
    service.run_cadence(as_of=clock.now)

    production = _production(store, config)
    assert recompute_assessments_for_active_version(production) == 1
    assert store.latest_assessment(snapshot.household_id) is not None

    window = store.canary_window_for_decision(decision.content_checksum)
    assert window is not None
    clock.now += timedelta(days=2)
    rollback = service.check_and_rollback(decision.decision_id, window_id=window.window_id)
    assert rollback is not None
    assert rollback.new_version_checksum == LEGACY_ASSESSMENT_ARTIFACT.content_checksum
    assert resolve_assessment_model_version(store, config) == "scoring-mvp-0.1.3"

    assert recompute_assessments_for_active_version(production) == 1
    assert recompute_assessments_for_active_version(production) == 0
    assert [row.model_version for row in store.scores_for(snapshot.household_id)] == [
        SIXDIM_ASSESSMENT_ARTIFACT.model_version,
        LEGACY_ASSESSMENT_ARTIFACT.model_version,
    ]
    assert store.latest_assessment(snapshot.household_id) is not None
    assert len(store.adoption_events(ASSESSMENT_ENGINE_SUBJECT_KEY)) == 2


def test_recompute_is_triggered_by_authority_and_uses_latest_score_as_retry_receipt() -> None:
    store = InMemoryStore()
    snapshot = SIXDIM_COHORT["A_capacity_unknown"]
    store.seed_from_snapshot(snapshot)
    clock = Clock()
    config = AppConfig.model_validate({"assessment": {"active_model_version": "scoring-mvp-0.1.3"}})
    service = composition.build_adoption_service(store, config=config, clock=clock)
    decision = ensure_assessment_candidate(service, store, as_of=clock.now)
    assert decision is not None
    service.run_cadence(as_of=clock.now)
    production = _production(store, config)

    assert recompute_assessments_for_active_version(production) == 1
    assert recompute_assessments_for_active_version(production) == 0
    assert [row.model_version for row in store.scores_for(snapshot.household_id)] == [
        SIXDIM_ASSESSMENT_ARTIFACT.model_version
    ]
    assert store.latest_assessment(snapshot.household_id) is not None


def test_interrupted_recompute_resumes_only_stale_households() -> None:
    store = InMemoryStore()
    snapshots = (
        SIXDIM_COHORT["A_capacity_unknown"],
        SIXDIM_COHORT["A_engagement_unknown"],
    )
    for snapshot in snapshots:
        store.seed_from_snapshot(snapshot)
    clock = Clock()
    config = AppConfig.model_validate({"assessment": {"active_model_version": "scoring-mvp-0.1.3"}})
    service = composition.build_adoption_service(store, config=config, clock=clock)
    decision = ensure_assessment_candidate(service, store, as_of=clock.now)
    assert decision is not None
    service.run_cadence(as_of=clock.now)

    durable_sink = make_result_sink(store)
    writes = 0

    def interrupted_sink(household, stage, result):
        nonlocal writes
        durable_sink(household, stage, result)
        writes += 1
        if writes == 1:
            raise RuntimeError("simulated interruption after the first durable generation")

    try:
        recompute_assessments_for_active_version(_production(store, config, sink=interrupted_sink))
    except RuntimeError as exc:
        assert "simulated interruption" in str(exc)
    else:  # pragma: no cover - crash-recovery guard
        raise AssertionError("the simulated interruption did not stop the sweep")

    assert sum(len(store.scores_for(row.household_id)) for row in snapshots) == 1
    assert recompute_assessments_for_active_version(_production(store, config)) == 1
    assert recompute_assessments_for_active_version(_production(store, config)) == 0
    assert [len(store.scores_for(row.household_id)) for row in snapshots] == [1, 1]


def test_real_composition_injects_stage_time_durable_resolution(tmp_path) -> None:
    store = InMemoryStore()
    built = composition.build(root=tmp_path, store=store)
    legacy_config = AppConfig.model_validate(
        {"assessment": {"active_model_version": "scoring-mvp-0.1.3"}}
    )
    settings = composition._stage_settings(
        legacy_config,
        built.runtime,
        built.paths,
        store,
        built.ladder,
    )
    score_settings = settings["score"]
    resolver = score_settings["assessment_engine_resolver"]

    assert callable(resolver)
    assert type(resolver()).__module__ == "mip_scoring.legacy"

    clock = Clock()
    service = composition.build_adoption_service(store, config=legacy_config, clock=clock)
    decision = ensure_assessment_candidate(service, store, as_of=clock.now)
    assert decision is not None
    service.run_cadence(as_of=clock.now)

    # Durable authority overtakes the same unchanged legacy bootstrap configuration.
    assert type(resolver()).__module__ == "mip_scoring.engine"
    result = score(
        StageContext(
            record=SIXDIM_COHORT["A_capacity_unknown"],
            stage="score",
            config=StageConfig(name="score", semantics="route", settings=score_settings),
        ),
        config=legacy_config,
    )
    row = ScoreRow.model_validate(result.detail["score"])
    assert row.model_version == SIXDIM_ASSESSMENT_ARTIFACT.model_version
    assert "assessment" in result.detail


def test_frozen_and_live_replay_records_capacity_unknown_churn() -> None:
    store = InMemoryStore()
    store.seed_from_snapshot(SIXDIM_COHORT["A_capacity_unknown"])
    service = composition.build_adoption_service(store, config=AppConfig(), clock=lambda: NOW)
    decision = ensure_assessment_candidate(service, store, as_of=NOW)
    assert decision is not None
    evidence = store.acceptance_evidence_for_evaluation(decision.evaluation_ref)
    evaluation = store.evaluation(f"evaluation-{decision.evaluation_ref}")
    assert evidence is not None and evidence.replay_correction is not None
    assert evidence.replay_correction.correction_observed is True
    assert evaluation is not None and evaluation.household_count == len(SIXDIM_COHORT) + 1
    assert evaluation.replay_before_ref == LEGACY_ASSESSMENT_ARTIFACT.content_checksum
    assert evaluation.replay_after_ref == SIXDIM_ASSESSMENT_ARTIFACT.content_checksum


def test_reachability_is_stage_resolution_then_nightly_automatic_lifecycle() -> None:
    stage_tree = ast.parse(textwrap.dedent(inspect.getsource(composition._stage_settings)))
    score_tree = ast.parse(textwrap.dedent(inspect.getsource(score)))
    cadence_tree = ast.parse(textwrap.dedent(inspect.getsource(cadence.run_nightly)))

    stage_names = {node.id for node in ast.walk(stage_tree) if isinstance(node, ast.Name)}
    score_calls = {
        node.func.id
        for node in ast.walk(score_tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    cadence_calls = {
        node.func.id
        for node in ast.walk(cadence_tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "build_assessment_engine" in stage_names
    assert "engine_resolver" in score_calls
    assert "ensure_assessment_candidate" in cadence_calls
    assert "recompute_assessments_for_active_version" in cadence_calls
    assert "promote" not in cadence_calls


def test_unknown_durable_artifact_is_refused_instead_of_falling_back_to_config() -> None:
    store = InMemoryStore()
    service = composition.build_adoption_service(store, config=AppConfig(), clock=lambda: NOW)
    decision = ensure_assessment_candidate(service, store, as_of=NOW)
    assert decision is not None
    service.run_cadence(as_of=NOW)
    event = store.adoption_events(ASSESSMENT_ENGINE_SUBJECT_KEY)[0]
    store._adoption_events[
        (  # noqa: SLF001 - explicit corrupted-authority mutation
            CandidateSubjectKind.engine_version,
            ASSESSMENT_ENGINE_SUBJECT_KEY,
        )
    ][0] = event.model_copy(update={"new_version_checksum": "f" * 64})

    try:
        resolve_assessment_model_version(store, AppConfig())
    except ValueError as exc:
        assert "unknown or inconsistent" in str(exc)
    else:  # pragma: no cover - mutation guard
        raise AssertionError("corrupt durable authority fell back to configuration")
