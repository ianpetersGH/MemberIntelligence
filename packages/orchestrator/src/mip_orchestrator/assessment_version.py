"""Production bridge from #622's adoption ledger to #596's assessment engines."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    REQUIRED_CHECKS_BY_RELEASE_CLASS,
    AcceptanceEvidence,
    AdoptionCandidate,
    AdoptionMetric,
    CandidateSubjectKind,
    DataOrigin,
    ExecutedCheckArtifacts,
    PreRegistration,
    ReleaseClass,
    ReplayCorrectionObservation,
    RequiredCheckReceipt,
    UnavailableInputInventory,
    adoption_checksum,
    build_acceptance_evidence,
    build_evaluation_record,
    build_preregistration,
)
from mip_contracts.assessment import AssessmentDimension, HouseholdAssessment
from mip_contracts.config import AppConfig
from mip_contracts.domain import HouseholdSnapshot, ScoreRow
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing.integrity_cases import CandidateIntegrityExecution, IntegrityFixture

from .entrypoints import load_entrypoint

ASSESSMENT_COHORT_REF = adoption_checksum(
    {"cohort": "mip_scoring.fixtures:SIXDIM_COHORT", "version": "issue-596-s0"}
)
_DECLARED_AT = datetime(2026, 9, 10, 7, 23, 33, tzinfo=UTC)


def _versioning() -> Any:
    return __import__("mip_scoring.versioning", fromlist=["assessment_artifact"])


def resolve_assessment_model_version(store: Any, config: AppConfig) -> str:
    """Read one active engine version, preferring the durable #622 authority.

    Config remains the explicit bootstrap fallback required by #596.  Once the subject has
    any adoption event, its newest checksum is authoritative, including a rollback to the
    legacy artifact.  Unknown or disabled ledger state is refused instead of silently
    selecting a different formula.
    """

    versioning = _versioning()
    reader = getattr(store, "adoption_status", None)
    statuses = tuple(reader(CandidateSubjectKind.engine_version)) if callable(reader) else ()
    matches = [
        row for row in statuses if row.subject_key == versioning.ASSESSMENT_ENGINE_SUBJECT_KEY
    ]
    if len(matches) > 1:
        raise ValueError("assessment engine adoption authority is ambiguous")
    if not matches:
        configured = config.assessment.active_model_version
        if versioning.assessment_artifact(configured) is None:
            raise ValueError(f"configured assessment engine {configured!r} is unknown")
        return configured
    active = matches[0]
    if active.disabled:
        raise ValueError("the active assessment engine version is disabled")
    artifact = versioning.assessment_artifact(active.version_checksum)
    if artifact is None or artifact.content_checksum != active.payload_ref:
        raise ValueError("active assessment engine artifact is unknown or inconsistent")
    return artifact.model_version


def build_assessment_engine(store: Any, config: AppConfig) -> Any:
    """Construct the current engine at score-call time, not composition-build time."""

    return _versioning().engine_for_version(resolve_assessment_model_version(store, config), config)


def resolve_assessment_weights_version(store: Any, config: AppConfig) -> str:
    """The ``weights_version`` the engine this store and config resolve actually stamps.

    Built by constructing the engine :func:`build_assessment_engine` would construct — the
    #622 authority first, config as the explicit bootstrap fallback — and reading the
    formula off it. It is deliberately not ``config.assessment.weights_version``: an
    adopted or rolled-back generation resolves a different engine, and the point of asking
    the engine is that it answers for the generation actually running.

    #597 S8's version-consistency check compares this against what a run persisted and
    rendered, which is the only side of that comparison the run cannot produce from itself.
    """

    return str(build_assessment_engine(store, config).weights.version)


def recompute_assessments_for_active_version(composition: Any) -> int:
    """Append missing active-generation results through the production score stage.

    The durable event is the trigger and each household's newest ``ScoreRow`` is the
    retry receipt.  A killed sweep therefore resumes only unfinished households; rollback
    appends legacy rows while retaining the six-dimensional assessment history.
    """

    versioning = _versioning()
    statuses = tuple(composition.store.adoption_status(CandidateSubjectKind.engine_version))
    if not any(row.subject_key == versioning.ASSESSMENT_ENGINE_SUBJECT_KEY for row in statuses):
        return 0
    active_version = resolve_assessment_model_version(composition.store, composition.config)
    stage_settings = (
        composition.runner.stage_settings.get("score_final")
        or composition.runner.stage_settings.get("score")
        or {}
    )
    score_fn = load_entrypoint("mip_scoring.stages:score")
    sink = composition.runner.on_result
    if sink is None:
        raise ValueError("assessment recompute requires the production result sink")
    recomputed = 0
    for household in composition.store.list_households():
        rows = tuple(composition.store.scores_for(household))
        if rows and rows[-1].model_version == active_version:
            continue
        result = score_fn(
            StageContext(
                record=composition.store.snapshot(household),
                stage="score_final",
                config=StageConfig(
                    name="score_final",
                    semantics="route",
                    settings=stage_settings,
                ),
            ),
            config=composition.config,
        )
        sink(household, "score_final", result)
        recomputed += 1
    return recomputed


@dataclass(frozen=True)
class AssessmentReplayResult:
    run_ref: str
    result_ref: str
    before_ref: str
    after_ref: str
    correction_observed: bool
    unavailable_inputs: tuple[str, ...]
    comparisons: tuple[Any, ...]
    sample_size: int
    household_count: int
    started_at: datetime
    completed_at: datetime


def _candidate_rows(
    artifact: Any,
    snapshots: Mapping[str, HouseholdSnapshot],
    config: AppConfig,
) -> tuple[dict[str, ScoreRow], dict[str, HouseholdAssessment]]:
    engine = _versioning().engine_for_version(artifact.model_version, config)
    scores: dict[str, ScoreRow] = {}
    assessments: dict[str, HouseholdAssessment] = {}
    for name, snapshot in snapshots.items():
        assess = getattr(engine, "assess_household", None)
        if callable(assess):
            row, assessment = assess(snapshot)
            assessments[name] = assessment
        else:
            row = engine.score_household(snapshot)
        scores[name] = row
    return scores, assessments


class AssessmentEngineReplay:
    """Run the frozen regression cohort plus every currently readable live snapshot."""

    def __init__(
        self,
        store: Any,
        config: AppConfig,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._config = config
        self._clock = clock or (lambda: datetime.now(UTC))
        self._results: dict[tuple[str, str], AssessmentReplayResult] = {}

    def snapshots(self) -> dict[str, HouseholdSnapshot]:
        fixture_module = __import__("mip_scoring.fixtures", fromlist=["SIXDIM_COHORT"])
        rows = {f"fixture:{key}": value for key, value in fixture_module.SIXDIM_COHORT.items()}
        household_reader = getattr(self._store, "list_households", None)
        snapshot_reader = getattr(self._store, "snapshot", None)
        if callable(household_reader) and callable(snapshot_reader):
            for household in household_reader():
                rows[f"live:{household}"] = snapshot_reader(household)
        return rows

    def run(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: Any,
        preregistration: PreRegistration,
    ) -> AssessmentReplayResult:
        key = (candidate.content_checksum, preregistration.content_checksum)
        if key in self._results:
            return self._results[key]
        versioning = _versioning()
        candidate_artifact = versioning.assessment_artifact(candidate.payload_ref)
        incumbent_artifact = versioning.assessment_artifact(preregistration.incumbent_ref)
        if candidate_artifact is None or incumbent_artifact is None:
            raise ValueError("assessment replay names an unknown engine artifact")
        if candidate_artifact.content_checksum != artifact.artifact_ref:
            raise ValueError("assessment replay artifact differs from the candidate")
        snapshots = self.snapshots()
        started_at = self._clock()
        before_scores, _ = _candidate_rows(incumbent_artifact, snapshots, self._config)
        after_scores, assessments = _candidate_rows(candidate_artifact, snapshots, self._config)
        production_row = load_entrypoint("mip_learning.shadow:ProductionRow")
        compare = load_entrypoint("mip_learning.shadow:compare")
        production = tuple(
            production_row(
                household_ref=name,
                score=before_scores[name].fit,
                tier=before_scores[name].tier.value,
                model_version=before_scores[name].model_version,
            )
            for name in sorted(snapshots)
        )
        comparable = type(
            "AssessmentComparable",
            (),
            {
                "content_checksum": candidate_artifact.content_checksum,
                "candidate_version_id": candidate_artifact.model_version,
            },
        )()
        comparisons = compare(
            candidate=comparable,
            cohort_ref=preregistration.cohort_ref,
            production=production,
            candidate_scores={name: row.fit for name, row in after_scores.items()},
            candidate_tiers={name: row.tier.value for name, row in after_scores.items()},
            now=started_at,
        )
        regression_key = "fixture:A_capacity_unknown"
        correction = (
            before_scores[regression_key].fit == 0.0 and after_scores[regression_key].fit > 0.0
        )
        unavailable = tuple(
            sorted(
                {
                    dimension.value
                    for assessment in assessments.values()
                    for dimension in AssessmentDimension
                    if next(
                        row for row in assessment.dimensions if row.dimension is dimension
                    ).state.value
                    == "unavailable"
                }
            )
        )
        completed_at = self._clock()
        run_ref = adoption_checksum(
            {
                "candidate_ref": candidate.content_checksum,
                "preregistration_ref": preregistration.content_checksum,
                "households": sorted(snapshots),
                "started_at": started_at,
            }
        )
        result_ref = adoption_checksum(
            {
                "run_ref": run_ref,
                "before": {key: row.fit for key, row in before_scores.items()},
                "after": {key: row.fit for key, row in after_scores.items()},
                "correction_observed": correction,
                "unavailable_inputs": unavailable,
            }
        )
        result = AssessmentReplayResult(
            run_ref=run_ref,
            result_ref=result_ref,
            before_ref=incumbent_artifact.content_checksum,
            after_ref=candidate_artifact.content_checksum,
            correction_observed=correction,
            unavailable_inputs=unavailable,
            comparisons=comparisons,
            sample_size=len(snapshots),
            household_count=len(snapshots),
            started_at=started_at,
            completed_at=completed_at,
        )
        self._results[key] = result
        return result

    def semantic_check(self, **values: Any) -> ExecutedCheckArtifacts:
        result = self.run(
            candidate=values["candidate"],
            artifact=values["artifact"],
            preregistration=values["preregistration"],
        )
        return ExecutedCheckArtifacts(
            run_ref=result.run_ref,
            result_ref=result.result_ref,
            candidate_ref=values["candidate"].content_checksum,
            artifact_ref=values["artifact"].artifact_ref,
            check=values["check"],
            check_version=values["check_version"],
            started_at=result.started_at,
            completed_at=result.completed_at,
        )


def _check_artifacts(values: Mapping[str, Any], *, observed: object, at: datetime):
    run_ref = adoption_checksum(
        {
            "candidate_ref": values["candidate"].content_checksum,
            "artifact_ref": values["artifact"].artifact_ref,
            "check": values["check"].value,
            "check_version": values["check_version"],
            "at": at,
        }
    )
    return ExecutedCheckArtifacts(
        run_ref=run_ref,
        result_ref=adoption_checksum({"run_ref": run_ref, "observed": observed}),
        candidate_ref=values["candidate"].content_checksum,
        artifact_ref=values["artifact"].artifact_ref,
        check=values["check"],
        check_version=values["check_version"],
        started_at=at,
        completed_at=at,
    )


class AssessmentEngineChecks:
    def __init__(self, replay: AssessmentEngineReplay, *, clock: Callable[[], datetime]) -> None:
        self._replay = replay
        self._clock = clock

    def __call__(self, **values: Any) -> ExecutedCheckArtifacts:
        if values["check"].value == "functional_replay":
            return self._replay.semantic_check(**values)
        artifact = _versioning().AssessmentEngineArtifact.model_validate_json(
            values["artifact"].document_json
        )
        engine = _versioning().engine_for_version(artifact.model_version)
        observed = {
            "model_version": artifact.model_version,
            "engine": type(engine).__module__ + "." + type(engine).__name__,
        }
        return _check_artifacts(values, observed=observed, at=self._clock())


class AssessmentEngineIntegrityProcessor:
    def __call__(self, *, candidate: Any, artifact: Any, fixture: IntegrityFixture):
        native = _versioning().AssessmentEngineArtifact.model_validate_json(artifact.document_json)
        _versioning().engine_for_version(native.model_version)

        def future_guard(payload: Any) -> str | None:
            return (
                "candidate accepted feature data after the replay cutoff"
                if any(
                    row.as_of > payload.cutoff
                    or (row.retrieved_at is not None and row.retrieved_at > payload.cutoff)
                    for row in payload.features
                )
                else None
            )

        guards = load_entrypoint("mip_gates.integrity_floor:integrity_guards")(future_guard)
        detail = guards[fixture.case.kind](fixture.payload)
        return CandidateIntegrityExecution(
            candidate_ref=candidate.content_checksum,
            artifact_ref=artifact.artifact_ref,
            subject_kind=candidate.subject_kind,
            case_id=fixture.case.case_id,
            kind=fixture.case.kind,
            fixture_ref=fixture.case.fixture_ref,
            refused=detail is not None,
            observed=f"assessment engine {native.model_version} "
            + ("refused" if detail is not None else "admitted"),
            detail=detail or "candidate engine did not preserve the protected guard",
        )


class AssessmentEngineEvidenceProducer:
    def __init__(self, replay: AssessmentEngineReplay) -> None:
        self._replay = replay

    def produce(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: Any,
        preregistration: PreRegistration,
        integrity_result: Any,
        check_receipts: tuple[RequiredCheckReceipt, ...],
    ) -> tuple[Any, AcceptanceEvidence]:
        replay = self._replay.run(
            candidate=candidate, artifact=artifact, preregistration=preregistration
        )
        computed_at = max(
            replay.completed_at,
            integrity_result.ran_at,
            *(row.completed_at for row in check_receipts),
        )
        evaluation = build_evaluation_record(
            preregistration_ref=preregistration.content_checksum,
            candidate_ref=candidate.content_checksum,
            release_class=preregistration.release_class,
            data_origin=DataOrigin.reference_fixture,
            comparisons=(),
            integrity_result_ref=integrity_result.content_checksum,
            replay_before_ref=replay.before_ref,
            replay_after_ref=replay.after_ref,
            unavailable_inputs=replay.unavailable_inputs,
            sample_size=replay.sample_size,
            household_count=replay.household_count,
            excluded_row_counts={},
            holdout_touch_count=0,
            computed_at=computed_at,
        )
        evidence = build_acceptance_evidence(
            preregistration_ref=preregistration.content_checksum,
            evaluation_ref=evaluation.content_checksum,
            integrity_result_ref=integrity_result.content_checksum,
            candidate=candidate,
            required_checks=check_receipts,
            replay_correction=ReplayCorrectionObservation(
                before_ref=replay.before_ref,
                after_ref=replay.after_ref,
                result_ref=replay.result_ref,
                correction_observed=replay.correction_observed,
                observed_at=replay.completed_at,
            ),
            unavailable_input_inventory=UnavailableInputInventory(
                inventory_ref=adoption_checksum(
                    {
                        "cohort_ref": preregistration.cohort_ref,
                        "unavailable_inputs": replay.unavailable_inputs,
                    }
                ),
                result_ref=replay.result_ref,
                unavailable_inputs=replay.unavailable_inputs,
                observed_at=replay.completed_at,
            ),
            split_observation=None,
            primary_metric_observation=None,
            observed_at=computed_at,
        )
        return evaluation, evidence


class AssessmentEngineCanaryExecutor:
    """Execute the candidate/comparator pair without writing production score rows."""

    def __init__(self, store: Any, replay: AssessmentEngineReplay) -> None:
        del store
        self._replay = replay

    def execute(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: Any,
        preregistration: PreRegistration,
        window: Any,
        unit_refs: tuple[str, ...],
    ) -> tuple[Any, ...]:
        result = self._replay.run(
            candidate=candidate, artifact=artifact, preregistration=preregistration
        )
        wanted = set(unit_refs)
        rows = tuple(row for row in result.comparisons if row.household_ref in wanted)
        if len(rows) != len(wanted):
            raise ValueError("assessment canary units differ from the frozen replay cohort")
        return rows


def assessment_preregistration(candidate: AdoptionCandidate) -> PreRegistration:
    """The frozen functional declaration for the built-in missingness correction."""

    versioning = _versioning()
    return build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=ReleaseClass.functional_measurement,
        incumbent_ref=versioning.LEGACY_ASSESSMENT_ARTIFACT.content_checksum,
        baseline_ref=None,
        target_spec_ref=None,
        cohort_ref=ASSESSMENT_COHORT_REF,
        primary_metric=AdoptionMetric.replay_correction,
        secondary_metrics=(AdoptionMetric.unavailable_input_exposure,),
        metric_parameters=(),
        top_k=18,
        materiality=0.01,
        non_inferiority_bound=-0.01,
        min_relative_improvement=0.05,
        resampling_unit="household",
        resamples=2,
        seed="issue-596-s0-functional-replay",
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=_DECLARED_AT,
    )


def assessment_lifecycle_components(
    store: Any,
    config: AppConfig,
    *,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Return adapters consumed by the shared #622 service without changing its contract."""

    resolved_clock = clock or (lambda: datetime.now(UTC))
    replay = AssessmentEngineReplay(store, config, clock=resolved_clock)
    checks = AssessmentEngineChecks(replay, clock=resolved_clock)
    versioning = _versioning()
    return {
        "subject_key": versioning.ASSESSMENT_ENGINE_SUBJECT_KEY,
        "artifact_reader": versioning.assessment_artifact,
        "checks": {
            check: checks
            for check in REQUIRED_CHECKS_BY_RELEASE_CLASS[ReleaseClass.functional_measurement]
        },
        "evidence_producer": AssessmentEngineEvidenceProducer(replay),
        "integrity_processor": AssessmentEngineIntegrityProcessor(),
        "canary_executor": AssessmentEngineCanaryExecutor(store, replay),
        "canary_units": lambda **_values: tuple(sorted(replay.snapshots())),
        "replay": replay,
    }


def ensure_assessment_candidate(service: Any, store: Any, *, as_of: datetime | None = None) -> Any:
    """Idempotently persist and evaluate the shipped six-dimensional candidate.

    Existing decisions or any engine-version event are left untouched.  In particular a
    completed rollback is never mistaken for permission to promote the same candidate
    again.
    """

    versioning = _versioning()
    if as_of is not None and as_of <= _DECLARED_AT:
        return None
    statuses = tuple(store.adoption_status(CandidateSubjectKind.engine_version))
    if any(row.subject_key == versioning.ASSESSMENT_ENGINE_SUBJECT_KEY for row in statuses):
        return None
    candidate = versioning.assessment_candidate(
        versioning.SIXDIM_ASSESSMENT_ARTIFACT.model_version,
        created_at=_DECLARED_AT,
    )
    existing = store.adoption_candidate(candidate.candidate_id)
    if existing is None:
        service.submit(candidate)
    decisions = store.adoption_decisions_for_candidate(candidate.content_checksum)
    if decisions:
        return decisions[-1]
    preregistration = assessment_preregistration(candidate)
    if store.preregistration(preregistration.preregistration_id) is None:
        service.preregister(preregistration)
    return service.evaluate(preregistration.preregistration_id)


__all__ = [
    "ASSESSMENT_COHORT_REF",
    "AssessmentEngineEvidenceProducer",
    "AssessmentEngineCanaryExecutor",
    "AssessmentEngineIntegrityProcessor",
    "AssessmentEngineReplay",
    "assessment_lifecycle_components",
    "assessment_preregistration",
    "build_assessment_engine",
    "ensure_assessment_candidate",
    "recompute_assessments_for_active_version",
    "resolve_assessment_model_version",
    "resolve_assessment_weights_version",
]
