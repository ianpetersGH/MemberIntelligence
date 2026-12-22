"""The sole writer for autonomous candidate adoption, canary, and rollback."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from mip_contracts.adoption import (
    CANARY_MAX_SHARE,
    CANARY_MAX_UNITS,
    INTEGRITY_EXECUTION_UNAVAILABLE_OBSERVED,
    REQUIRED_CHECK_VERSION_BY_KIND,
    REQUIRED_CHECKS_BY_RELEASE_CLASS,
    SERVICE_REGRESSION_BOUNDS,
    AcceptanceDecision,
    AcceptanceEvidenceProducer,
    AcceptanceOutcome,
    AdoptionCandidate,
    AdoptionEvent,
    AdoptionEventKind,
    BatchAssemblyReport,
    CandidateArtifactResolver,
    CandidateCanaryExecutor,
    CandidateQualification,
    CandidateSemanticCheckExecutor,
    CandidateSubjectKind,
    ExecutedCheckArtifacts,
    IntegrityCaseResult,
    IntegrityFloorRunner,
    PreRegistration,
    ReplayCorrectionObservation,
    RequiredCheckReceipt,
    RequiredCheckStatus,
    ResolvedCandidateArtifact,
    RollbackTrigger,
    ServiceRegressionMonitor,
    ServiceRegressionSignal,
    UnavailableInputInventory,
    adoption_checksum,
    build_acceptance_evidence,
    build_adoption_event,
    build_canary_assessment,
    build_canary_execution_receipt,
    build_canary_window,
    build_evaluation_record,
    build_integrity_floor_result,
    verify_preregistration,
    verify_scoring_candidate_qualification,
)
from mip_contracts.calibration import (
    CANDIDATE_FEATURE_REGISTRY,
    AdmissionState,
    CandidateFeature,
    FeatureAdmissionDecisionSource,
    FeatureAdmissionEvent,
)
from mip_contracts.learning import (
    PRODUCTION_HEURISTIC_CHECKSUM,
    PRODUCTION_HEURISTIC_PAYLOAD,
    LearningCandidateVersion,
    ModelPromotionEvent,
    ModelPromotionKind,
    ModelPromotionRefused,
    TrainingBatch,
)
from mip_contracts.source_chassis import canonical_json
from mip_contracts.testing.integrity_cases import (
    INTEGRITY_FLOOR_SUITE,
    CandidateIntegrityExecution,
    IntegrityFixture,
)


class EvidenceUnavailable(RuntimeError):
    """An actual producer could not obtain evidence yet; retry remains durable."""


class SemanticCheckFailed(RuntimeError):
    """An executed semantic check completed with a failing result artifact."""

    def __init__(self, message: str, artifacts: ExecutedCheckArtifacts) -> None:
        super().__init__(message)
        self.artifacts = artifacts


class StoreCandidateArtifactResolver:
    """Resolve immutable native artifacts, including stored learning candidates.

    Other subject kinds register their native content-addressed reader at composition.
    A missing reader is an unavailable artifact, never an implicitly valid candidate.
    """

    def __init__(
        self,
        store: Any,
        *,
        readers: Mapping[CandidateSubjectKind, Callable[[str], Any]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._readers = dict(readers or {})
        self._clock = clock or (lambda: datetime.now(UTC))

    def resolve(self, candidate: AdoptionCandidate) -> ResolvedCandidateArtifact:
        document_json = self.resolve_reference(candidate.subject_kind, candidate.payload_ref)
        return ResolvedCandidateArtifact(
            candidate_ref=candidate.content_checksum,
            artifact_ref=candidate.payload_ref,
            subject_kind=candidate.subject_kind,
            document_json=document_json,
            resolved_at=self._clock(),
        )

    def resolve_reference(self, subject_kind: CandidateSubjectKind, artifact_ref: str) -> str:
        if subject_kind is CandidateSubjectKind.scoring_model:
            reader = getattr(self._store, "learning_candidate_by_ref", None)
            native = reader(artifact_ref) if callable(reader) else None
            expected_type: type[Any] | None = LearningCandidateVersion
        else:
            reader = self._readers.get(subject_kind)
            native = reader(artifact_ref) if reader is not None else None
            expected_type = None
        if native is None:
            raise EvidenceUnavailable(
                f"immutable {subject_kind.value} artifact {artifact_ref} is unavailable"
            )
        if expected_type is not None:
            source = native.model_dump(mode="json") if hasattr(native, "model_dump") else native
            native = expected_type.model_validate(source)
        document = (
            native.model_dump(mode="json")
            if hasattr(native, "model_dump")
            else dict(native)
            if isinstance(native, Mapping)
            else None
        )
        if document is None or document.get("content_checksum") != artifact_ref:
            raise ValueError("resolved native artifact does not match the requested reference")
        return canonical_json(document)


class StoredScoringCandidateRuntime:
    """Execute the exact stored scoring candidate against its completed training batch."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @staticmethod
    def candidate(artifact: ResolvedCandidateArtifact) -> LearningCandidateVersion:
        return LearningCandidateVersion.model_validate_json(artifact.document_json)

    def batch(self, native: LearningCandidateVersion) -> TrainingBatch:
        reader = getattr(self._store, "training_batch_by_ref", None)
        batch = reader(native.training_batch_ref) if callable(reader) else None
        if batch is None:
            raise EvidenceUnavailable(
                f"training batch {native.training_batch_ref} for candidate is unavailable"
            )
        return TrainingBatch.model_validate(batch.model_dump(mode="json"))

    def execute(self, artifact: ResolvedCandidateArtifact) -> tuple[tuple[str, float], ...]:
        native = self.candidate(artifact)
        batch = self.batch(native)
        scorer = _load_entrypoint("mip_learning.training:example_score")
        scores = tuple(
            (example.household_ref, float(scorer(native.payload, example)))
            for example in batch.examples
        )
        if not scores or any(not math.isfinite(score) for _household, score in scores):
            raise EvidenceUnavailable("candidate runtime produced no finite stored-batch scores")
        return scores


class StoredCandidateIntegrityExecutor:
    """Run each exact fixture through the candidate-enabled production pipeline."""

    def __init__(
        self,
        *,
        resolver: CandidateArtifactResolver,
        fixture_pipeline: Callable[..., CandidateIntegrityExecution],
    ) -> None:
        self._resolver = resolver
        self._fixture_pipeline = fixture_pipeline

    def execute(
        self,
        *,
        candidate: AdoptionCandidate,
        subject_kind: CandidateSubjectKind,
        fixture: IntegrityFixture,
    ) -> CandidateIntegrityExecution:
        if subject_kind is not candidate.subject_kind:
            raise ValueError("integrity execution subject does not match its candidate")
        artifact = self._resolver.resolve(candidate)
        return self._fixture_pipeline(
            candidate=candidate,
            artifact=artifact,
            fixture=fixture,
        )


class RegisteredCandidateIntegrityPipeline:
    """Dispatch exact fixtures only to a real subject-owned executable boundary."""

    def __init__(
        self,
        processors: Mapping[CandidateSubjectKind, Callable[..., CandidateIntegrityExecution]]
        | None = None,
    ) -> None:
        self._processors = dict(processors or {})

    def __call__(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        fixture: IntegrityFixture,
    ) -> CandidateIntegrityExecution:
        processor = self._processors.get(candidate.subject_kind)
        if processor is None:
            raise EvidenceUnavailable(
                "no shared candidate-enabled fixture boundary is registered for "
                f"{candidate.subject_kind.value}"
            )
        return processor(
            candidate=candidate,
            artifact=artifact,
            fixture=fixture,
        )


class StoredCandidateSemanticCheckExecutor:
    """Produce real common-check receipts and delegate measurement checks when configured."""

    def __init__(
        self,
        *,
        scoring_runtime: StoredScoringCandidateRuntime,
        measurement_executors: Mapping[Any, Callable[..., ExecutedCheckArtifacts]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._scoring_runtime = scoring_runtime
        self._measurement_executors = dict(measurement_executors or {})
        self._clock = clock or (lambda: datetime.now(UTC))

    def execute(
        self,
        *,
        check: Any,
        check_version: str,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration | None,
    ) -> ExecutedCheckArtifacts:
        delegated = self._measurement_executors.get(
            (candidate.subject_kind, candidate.subject_key, check)
        )
        if delegated is None:
            delegated = self._measurement_executors.get((candidate.subject_kind, check))
        if delegated is None:
            delegated = self._measurement_executors.get(check)
        if delegated is not None:
            return delegated(
                check=check,
                check_version=check_version,
                candidate=candidate,
                artifact=artifact,
                preregistration=preregistration,
            )
        started_at = self._clock()
        if check.value == "candidate_artifact_validation":
            native = self._scoring_runtime.candidate(artifact)
            observed: object = {
                "candidate_version_id": native.candidate_version_id,
                "payload_checksum": native.payload_checksum,
            }
        elif check.value == "runtime_compatibility":
            observed = self._scoring_runtime.execute(artifact)
        else:
            raise EvidenceUnavailable(
                f"actual {check.value} evidence is not available for {candidate.candidate_id}"
            )
        completed_at = self._clock()
        run_ref = adoption_checksum(
            {
                "candidate_ref": candidate.content_checksum,
                "artifact_ref": candidate.payload_ref,
                "check": check.value,
                "check_version": check_version,
                "started_at": started_at,
            }
        )
        result_ref = adoption_checksum({"run_ref": run_ref, "observed": observed})
        return ExecutedCheckArtifacts(
            run_ref=run_ref,
            result_ref=result_ref,
            candidate_ref=candidate.content_checksum,
            artifact_ref=candidate.payload_ref,
            check=check,
            check_version=check_version,
            started_at=started_at,
            completed_at=completed_at,
        )


@dataclass(frozen=True)
class _FunctionalReplay:
    run_ref: str
    result_ref: str
    before_ref: str
    after_ref: str
    correction_observed: bool | None
    unavailable_inputs: tuple[str, ...]
    sample_size: int
    household_count: int
    started_at: datetime
    completed_at: datetime


class ScoringFunctionalReplay:
    """Record exact scoring replay without calling predictive movement a correction."""

    def __init__(
        self,
        store: Any,
        runtime: StoredScoringCandidateRuntime,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._runtime = runtime
        self._clock = clock or (lambda: datetime.now(UTC))
        self._results: dict[tuple[str, str], _FunctionalReplay] = {}

    def run(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
    ) -> _FunctionalReplay:
        key = (candidate.content_checksum, preregistration.content_checksum)
        cached = self._results.get(key)
        if cached is not None:
            return cached
        native = self._runtime.candidate(artifact)
        batch = self._runtime.batch(native)
        if preregistration.cohort_ref != batch.content_checksum:
            raise EvidenceUnavailable(
                "functional replay cohort does not identify the candidate training batch"
            )
        incumbent = self._store.active_model_version()
        if incumbent.version_checksum != preregistration.incumbent_ref:
            raise EvidenceUnavailable("functional replay incumbent is no longer live")
        scorer = _load_entrypoint("mip_learning.training:example_score")
        started_at = self._clock()
        before = {
            row.household_ref: float(scorer(incumbent.payload, row)) for row in batch.examples
        }
        after = {row.household_ref: float(scorer(native.payload, row)) for row in batch.examples}
        # This artifact is a predictive weight change. Its own training labels are not an
        # independent functional oracle, so score or rank movement cannot satisfy the
        # functional release class and bypass predictive holdout/sample requirements.
        correction: bool | None = None
        expected_features = set(native.payload.weights)
        unavailable = tuple(
            sorted(
                {
                    feature
                    for row in batch.examples
                    for feature in expected_features - {item.name for item in row.features}
                }
            )
        )
        completed_at = self._clock()
        run_document = {
            "candidate_ref": candidate.content_checksum,
            "artifact_ref": candidate.payload_ref,
            "preregistration_ref": preregistration.content_checksum,
            "cohort_ref": batch.content_checksum,
            "started_at": started_at,
        }
        run_ref = adoption_checksum(run_document)
        result_ref = adoption_checksum(
            {
                "run_ref": run_ref,
                "before": before,
                "after": after,
                "correction_support": "unsupported_for_predictive_weight_artifact",
                "correction_observed": correction,
                "unavailable_inputs": unavailable,
            }
        )
        result = _FunctionalReplay(
            run_ref=run_ref,
            result_ref=result_ref,
            before_ref=preregistration.incumbent_ref,
            after_ref=candidate.payload_ref,
            correction_observed=correction,
            unavailable_inputs=unavailable,
            sample_size=len(batch.examples),
            household_count=len({row.household_ref for row in batch.examples}),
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
            artifact_ref=values["candidate"].payload_ref,
            check=values["check"],
            check_version=values["check_version"],
            started_at=result.started_at,
            completed_at=result.completed_at,
        )


class ScoringFunctionalEvidenceProducer:
    """Persist observations from the actual frozen before/after scoring replay."""

    def __init__(self, replay: ScoringFunctionalReplay) -> None:
        self._replay = replay

    def produce(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
        integrity_result: Any,
        check_receipts: tuple[RequiredCheckReceipt, ...],
    ) -> tuple[Any, Any]:
        replay = self._replay.run(
            candidate=candidate,
            artifact=artifact,
            preregistration=preregistration,
        )
        computed_at = max(
            replay.completed_at,
            integrity_result.ran_at,
            *(receipt.completed_at for receipt in check_receipts),
        )
        evaluation = build_evaluation_record(
            preregistration_ref=preregistration.content_checksum,
            candidate_ref=candidate.content_checksum,
            release_class=preregistration.release_class,
            data_origin="unavailable",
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


class StoreAcceptanceEvidenceProducer:
    """Use configured real producers; otherwise record an honest insufficient attempt."""

    def __init__(
        self,
        *,
        producers: Mapping[Any, AcceptanceEvidenceProducer] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._producers = dict(producers or {})
        self._clock = clock or (lambda: datetime.now(UTC))

    def produce(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
        integrity_result: Any,
        check_receipts: tuple[RequiredCheckReceipt, ...],
    ) -> tuple[Any, Any]:
        producer = self._producers.get(
            (candidate.subject_kind, candidate.subject_key, preregistration.release_class)
        )
        if producer is None:
            producer = self._producers.get((candidate.subject_kind, preregistration.release_class))
        if producer is None:
            producer = self._producers.get(preregistration.release_class)
        if producer is not None:
            return producer.produce(
                candidate=candidate,
                artifact=artifact,
                preregistration=preregistration,
                integrity_result=integrity_result,
                check_receipts=check_receipts,
            )
        computed_at = max(
            self._clock(),
            preregistration.frozen_at + timedelta(microseconds=1),
            integrity_result.ran_at,
            *(receipt.completed_at for receipt in check_receipts),
        )
        evaluation = build_evaluation_record(
            preregistration_ref=preregistration.content_checksum,
            candidate_ref=candidate.content_checksum,
            release_class=preregistration.release_class,
            data_origin="unavailable",
            comparisons=(),
            integrity_result_ref=integrity_result.content_checksum,
            replay_before_ref=(
                preregistration.incumbent_ref
                if preregistration.release_class.value == "functional_measurement"
                else None
            ),
            replay_after_ref=(
                candidate.payload_ref
                if preregistration.release_class.value == "functional_measurement"
                else None
            ),
            unavailable_inputs=(),
            sample_size=0,
            household_count=0,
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
            replay_correction=None,
            unavailable_input_inventory=None,
            split_observation=None,
            primary_metric_observation=None,
            observed_at=computed_at,
        )
        return evaluation, evidence


class MissingServiceRegressionMonitor:
    """Represent absent canary measurements as retryable unknown evidence."""

    def observe(
        self, *, candidate: AdoptionCandidate, window: Any
    ) -> Mapping[ServiceRegressionSignal, float]:
        raise EvidenceUnavailable(
            f"service-regression observations are unavailable for {candidate.candidate_id}"
        )


class ScoringModelCanaryExecutor:
    """Run and persist the existing shadow comparator over the selected stored examples."""

    def __init__(self, store: Any, scoring_runtime: StoredScoringCandidateRuntime) -> None:
        self._store = store
        self._runtime = scoring_runtime

    def execute(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
        window: Any,
        unit_refs: tuple[str, ...],
    ) -> tuple[Any, ...]:
        if candidate.subject_kind is not CandidateSubjectKind.scoring_model:
            raise EvidenceUnavailable(
                f"no canary runtime is registered for {candidate.subject_kind.value}"
            )
        native = self._runtime.candidate(artifact)
        batch = self._runtime.batch(native)
        examples = {row.household_ref: row for row in batch.examples}
        if set(unit_refs) - set(examples):
            raise EvidenceUnavailable("selected canary units are absent from the candidate batch")
        events = self._store.model_promotion_events()
        confirmation = f"decision:{window.decision_ref}"
        if not events or events[-1].confirmation != confirmation:
            raise ModelPromotionRefused("the canary candidate is not the live scoring model")
        promotion = events[-1]
        prior_payload = PRODUCTION_HEURISTIC_PAYLOAD
        if promotion.prior_version_checksum != PRODUCTION_HEURISTIC_CHECKSUM:
            prior = next(
                (
                    row.new_payload
                    for row in reversed(events[:-1])
                    if row.new_version_checksum == promotion.prior_version_checksum
                ),
                None,
            )
            if prior is None:
                raise ModelPromotionRefused("the canary incumbent payload is unavailable")
            prior_payload = prior
        scorer = _load_entrypoint("mip_learning.training:example_score")
        shadow = _load_entrypoint("mip_learning.shadow:compare")
        tier_for = _load_entrypoint("mip_learning.shadow:tier_for")
        production_row = _load_entrypoint("mip_learning.shadow:ProductionRow")
        selected = tuple(examples[ref] for ref in unit_refs)
        production = tuple(
            production_row(
                household_ref=row.household_ref,
                score=scorer(prior_payload, row),
                tier=tier_for(scorer(prior_payload, row), prior_payload.tier_thresholds),
                model_version=prior_payload.label,
            )
            for row in selected
        )
        candidate_scores = {row.household_ref: scorer(native.payload, row) for row in selected}
        candidate_tiers = {
            household: tier_for(score, native.payload.tier_thresholds)
            for household, score in candidate_scores.items()
        }
        rows = shadow(
            candidate=native,
            cohort_ref=window.shadow_cohort_ref,
            production=production,
            candidate_scores=candidate_scores,
            candidate_tiers=candidate_tiers,
            now=window.opens_at,
        )
        self._store.record_shadow_comparison(rows)
        return rows


class DispatchingCanaryExecutor:
    """Select a subject-owned canary runtime while retaining scoring-model support."""

    def __init__(
        self,
        default: CandidateCanaryExecutor,
        executors: Mapping[CandidateSubjectKind, CandidateCanaryExecutor],
    ) -> None:
        self._default = default
        self._executors = dict(executors)

    def execute(self, **values: Any) -> tuple[Any, ...]:
        candidate = values["candidate"]
        executor = self._executors.get(candidate.subject_kind, self._default)
        return tuple(executor.execute(**values))


class StoreCanaryUnitProvider:
    """Resolve real bounded-unit populations, with native scoring-batch support."""

    def __init__(
        self,
        scoring_runtime: StoredScoringCandidateRuntime,
        *,
        providers: Mapping[CandidateSubjectKind, Callable[..., Sequence[str]]] | None = None,
    ) -> None:
        self._scoring_runtime = scoring_runtime
        self._providers = dict(providers or {})

    def units(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
    ) -> tuple[str, ...]:
        provider = self._providers.get(candidate.subject_kind)
        if provider is not None:
            return tuple(
                provider(
                    candidate=candidate,
                    artifact=artifact,
                    preregistration=preregistration,
                )
            )
        if candidate.subject_kind is CandidateSubjectKind.scoring_model:
            native = self._scoring_runtime.candidate(artifact)
            return tuple(row.household_ref for row in self._scoring_runtime.batch(native).examples)
        raise EvidenceUnavailable(
            f"canary units are unavailable for {candidate.subject_kind.value}"
        )


def _load_entrypoint(reference: str) -> Any:
    from .entrypoints import load_entrypoint

    return load_entrypoint(reference)


def select_canary_households(
    window_decision_ref: str, household_refs: Sequence[str]
) -> tuple[str, ...]:
    """Select a stable bounded 20% cohort by decision-bound household hashing."""
    unique = sorted(set(household_refs))
    if not unique:
        return ()
    requested = math.floor(len(unique) * CANARY_MAX_SHARE)
    count = min(CANARY_MAX_UNITS, requested)
    return tuple(
        sorted(
            unique,
            key=lambda household: hashlib.sha256(
                f"{window_decision_ref}\0{household}".encode()
            ).hexdigest(),
        )[:count]
    )


class AdoptionService:
    """Persist the complete decision chain before the sole version-changing effect."""

    def __init__(
        self,
        *,
        store: Any,
        artifact_resolver: CandidateArtifactResolver,
        integrity_runner: IntegrityFloorRunner,
        check_executor: CandidateSemanticCheckExecutor,
        evidence_producer: AcceptanceEvidenceProducer,
        regression_monitor: ServiceRegressionMonitor,
        canary_executor: CandidateCanaryExecutor,
        canary_unit_provider: StoreCanaryUnitProvider,
        evaluator: Callable[..., AcceptanceDecision],
        model_promoter: Callable[..., ModelPromotionEvent],
        model_rollback: Callable[..., ModelPromotionEvent],
        clock: Callable[[], datetime] | None = None,
        actor: str = "service.adoption",
    ) -> None:
        self._store = store
        self._artifact_resolver = artifact_resolver
        self._integrity_runner = integrity_runner
        self._check_executor = check_executor
        self._evidence_producer = evidence_producer
        self._regression_monitor = regression_monitor
        self._canary_executor = canary_executor
        self._canary_unit_provider = canary_unit_provider
        self._evaluator = evaluator
        self._model_promoter = model_promoter
        self._model_rollback = model_rollback
        self._clock = clock or (lambda: datetime.now(UTC))
        self._actor = actor

    @staticmethod
    def _verify_artifact(candidate: AdoptionCandidate, artifact: ResolvedCandidateArtifact) -> None:
        if (
            artifact.candidate_ref != candidate.content_checksum
            or artifact.artifact_ref != candidate.payload_ref
            or artifact.subject_kind is not candidate.subject_kind
        ):
            raise ValueError("resolved artifact is not bound to the supplied candidate")
        document = json.loads(artifact.document_json)
        if document.get("content_checksum") != candidate.payload_ref:
            raise ValueError("resolved artifact document changed after native validation")

    def _verify_native_qualification(
        self, candidate: AdoptionCandidate, artifact: ResolvedCandidateArtifact
    ) -> None:
        if (
            candidate.subject_kind is not CandidateSubjectKind.scoring_model
            or candidate.qualification is CandidateQualification.experimental
        ):
            return
        native = LearningCandidateVersion.model_validate_json(artifact.document_json)
        report_reader = getattr(self._store, "batch_assembly_report_for_batch", None)
        report = report_reader(native.training_batch_ref) if callable(report_reader) else None
        if report is None:
            raise EvidenceUnavailable(
                f"training batch {native.training_batch_ref} has no assembly report"
            )
        verified_report = BatchAssemblyReport.model_validate(report.model_dump(mode="json"))
        verify_scoring_candidate_qualification(candidate, native=native, report=verified_report)

    def _resolve_artifact(self, candidate: AdoptionCandidate) -> ResolvedCandidateArtifact:
        artifact = self._artifact_resolver.resolve(candidate)
        self._verify_artifact(candidate, artifact)
        return artifact

    def _resolve(self, candidate: AdoptionCandidate) -> ResolvedCandidateArtifact:
        artifact = self._resolve_artifact(candidate)
        self._verify_native_qualification(candidate, artifact)
        return artifact

    def submit(self, candidate: AdoptionCandidate) -> AdoptionCandidate:
        """Persist only a candidate whose native immutable payload actually resolves."""
        AdoptionCandidate.model_validate(candidate.model_dump(mode="json"))
        self._resolve(candidate)
        return self._store.put_adoption_candidate(candidate)

    def preregister(self, record: PreRegistration) -> PreRegistration:
        candidate = self._store.adoption_candidate_by_ref(record.candidate_ref)
        if candidate is None:
            raise ValueError("pre-registration names an unknown candidate")
        verified = verify_preregistration(record, candidate=candidate)
        self._resolve(candidate)
        return self._store.put_preregistration(verified)

    def _run_checks(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
    ) -> tuple[RequiredCheckReceipt, ...]:
        receipts: list[RequiredCheckReceipt] = []
        for check in sorted(
            REQUIRED_CHECKS_BY_RELEASE_CLASS[preregistration.release_class],
            key=lambda row: row.value,
        ):
            version = REQUIRED_CHECK_VERSION_BY_KIND[check]
            try:
                result = self._check_executor.execute(
                    check=check,
                    check_version=version,
                    candidate=candidate,
                    artifact=artifact,
                    preregistration=preregistration,
                )
            except EvidenceUnavailable:
                continue
            except SemanticCheckFailed as exc:
                result = exc.artifacts
                status = RequiredCheckStatus.failed
            else:
                status = RequiredCheckStatus.passed
            expected = (
                check,
                version,
                candidate.content_checksum,
                candidate.payload_ref,
            )
            actual = (
                result.check,
                result.check_version,
                result.candidate_ref,
                result.artifact_ref,
            )
            if actual != expected:
                raise ValueError("semantic check artifacts are not bound to the frozen candidate")
            self._verify_artifact(candidate, artifact)
            receipts.append(
                RequiredCheckReceipt(
                    check=check,
                    check_version=version,
                    candidate_ref=candidate.content_checksum,
                    candidate_artifact_ref=candidate.payload_ref,
                    run_ref=result.run_ref,
                    result_ref=result.result_ref,
                    status=status,
                    started_at=result.started_at,
                    completed_at=result.completed_at,
                )
            )
        return tuple(receipts)

    def evaluate(self, preregistration_id: str) -> AcceptanceDecision:
        """Execute and persist integrity, checks, measurements, evidence, then decision."""
        preregistration = self._store.preregistration(preregistration_id)
        if preregistration is None:
            raise ValueError("evaluation names an unknown pre-registration")
        candidate = self._store.adoption_candidate_by_ref(preregistration.candidate_ref)
        if candidate is None:
            raise ValueError("pre-registration candidate is missing")
        preregistration = verify_preregistration(preregistration, candidate=candidate)
        artifact = self._resolve(candidate)
        try:
            integrity = self._integrity_runner.run(
                INTEGRITY_FLOOR_SUITE,
                candidate=candidate,
                subject_kind=candidate.subject_kind,
            )
        except EvidenceUnavailable as exc:
            integrity = build_integrity_floor_result(
                suite=INTEGRITY_FLOOR_SUITE,
                candidate=candidate,
                subject_kind=candidate.subject_kind,
                case_results=tuple(
                    IntegrityCaseResult(
                        case_id=case.case_id,
                        kind=case.kind,
                        candidate_ref=candidate.content_checksum,
                        passed=False,
                        observed=INTEGRITY_EXECUTION_UNAVAILABLE_OBSERVED,
                        detail=str(exc),
                    )
                    for case in INTEGRITY_FLOOR_SUITE.cases
                    if candidate.subject_kind in case.subject_kinds
                ),
                ran_at=self._clock(),
            )
        self._verify_artifact(candidate, artifact)
        receipts = self._run_checks(
            candidate=candidate,
            artifact=artifact,
            preregistration=preregistration,
        )
        self._store.put_integrity_floor_result(integrity)
        evaluation, evidence = self._evidence_producer.produce(
            candidate=candidate,
            artifact=artifact,
            preregistration=preregistration,
            integrity_result=integrity,
            check_receipts=receipts,
        )
        self._verify_artifact(candidate, artifact)
        if (
            evaluation.preregistration_ref != preregistration.content_checksum
            or evaluation.candidate_ref != candidate.content_checksum
            or evaluation.release_class is not preregistration.release_class
            or evaluation.integrity_result_ref != integrity.content_checksum
            or evidence.preregistration_ref != preregistration.content_checksum
            or evidence.evaluation_ref != evaluation.content_checksum
            or evidence.integrity_result_ref != integrity.content_checksum
            or evidence.required_checks != receipts
            or evidence.candidate != candidate
        ):
            raise ValueError("acceptance producer changed candidate or required-check evidence")
        decision = self._evaluator(preregistration, evaluation, integrity, evidence)
        if (
            decision.evaluation_ref != evaluation.content_checksum
            or decision.preregistration_ref != preregistration.content_checksum
            or decision.candidate_ref != candidate.content_checksum
        ):
            raise ValueError("acceptance evaluator returned a decision for another evidence chain")
        self._store.put_evaluation(evaluation)
        self._store.put_acceptance_evidence(evidence)
        self._store.put_acceptance_decision(decision)
        return decision

    def _decision_chain(
        self, decision_id: str, *, resolve_artifact: bool = True
    ) -> tuple[AcceptanceDecision, PreRegistration, AdoptionCandidate, Any, Any, Any]:
        decision = self._store.acceptance_decision(decision_id)
        if decision is None:
            raise ModelPromotionRefused("adoption requires a persisted decision")
        preregistration = self._store.preregistration(
            f"preregistration-{decision.preregistration_ref}"
        )
        evaluation = self._store.evaluation(f"evaluation-{decision.evaluation_ref}")
        evidence = self._store.acceptance_evidence_for_evaluation(decision.evaluation_ref)
        candidate = self._store.adoption_candidate_by_ref(decision.candidate_ref)
        if preregistration is None or evaluation is None or evidence is None or candidate is None:
            raise ModelPromotionRefused("the persisted decision chain is incomplete")
        integrity = self._store.integrity_floor_result(
            f"integrity-result-{evaluation.integrity_result_ref}"
        )
        if integrity is None:
            raise ModelPromotionRefused("the persisted integrity result is missing")
        recomputed = self._evaluator(preregistration, evaluation, integrity, evidence)
        if recomputed != decision:
            raise ModelPromotionRefused("the persisted decision does not match its evidence")
        if resolve_artifact:
            self._resolve(candidate)
        return decision, preregistration, candidate, evaluation, integrity, evidence

    @staticmethod
    def _declared_feature(candidate: AdoptionCandidate) -> CandidateFeature | None:
        """Resolve only #618 registry subjects; other feature-set owners stay generic."""
        if candidate.subject_kind is not CandidateSubjectKind.feature_set:
            return None
        feature_key = candidate.subject_key.rsplit("/", 1)[-1]
        matches = tuple(
            row
            for row in CANDIDATE_FEATURE_REGISTRY
            if (row.measurement_key or row.key) == feature_key and row.builder_id is not None
        )
        if not matches:
            return None
        if len(matches) != 1:
            raise ModelPromotionRefused("feature-set subject is not one registry feature")
        declaration = matches[0]
        if "/" in candidate.subject_key:
            dimension, _separator, _key = candidate.subject_key.rpartition("/")
            if dimension != declaration.target_dimension:
                raise ModelPromotionRefused(
                    "feature-set subject dimension disagrees with the registry"
                )
        return declaration

    @staticmethod
    def _feature_event(
        *,
        latest: FeatureAdmissionEvent,
        declaration: CandidateFeature,
        state: AdmissionState,
        source: FeatureAdmissionDecisionSource,
        decision: AcceptanceDecision,
        evaluation_ref: str,
        recorded_at: datetime,
        rollback_to_version: int | None = None,
    ) -> FeatureAdmissionEvent:
        if state is AdmissionState.rolled_back and rollback_to_version is None:
            rollback_to_version = latest.feature_version
        elif state is not AdmissionState.rolled_back:
            rollback_to_version = None
        identity = {
            "feature_key": latest.feature_key,
            "from_state": latest.to_state.value,
            "to_state": state.value,
            "feature_version": declaration.version,
            "rollback_to_version": rollback_to_version,
            "decision_source": source.value,
            "decision_ref": decision.content_checksum,
            "evaluation_ref": evaluation_ref,
            "recorded_at": recorded_at.isoformat(),
        }
        checksum = adoption_checksum(identity)
        return FeatureAdmissionEvent(
            event_id=f"automatic-feature-{checksum}",
            sequence=latest.sequence + 1,
            feature_key=latest.feature_key,
            from_state=latest.to_state,
            to_state=state,
            feature_version=declaration.version,
            rollback_to_version=rollback_to_version,
            decision_source=source,
            decision_ref=decision.content_checksum,
            evaluation_ref=evaluation_ref,
            recorded_at=recorded_at,
            content_checksum=checksum,
        )

    def _record_feature_authority(
        self,
        *,
        declaration: CandidateFeature,
        decision: AcceptanceDecision,
        evaluation_ref: str,
        state: AdmissionState,
        source: FeatureAdmissionDecisionSource,
        recorded_at: datetime,
    ) -> FeatureAdmissionEvent:
        """Mirror one #622 transition into #618's authoritative CAS ledger."""
        feature_key = declaration.measurement_key or declaration.key
        history = self._store.feature_admission_events(feature_key)
        replay = next(
            (
                row
                for row in history
                if row.decision_ref == decision.content_checksum
                and row.to_state is state
                and row.decision_source is source
            ),
            None,
        )
        if replay is not None:
            return replay
        if not history:
            raise ModelPromotionRefused(
                "feature admission requires the registry declaration to be synchronized"
            )
        latest = history[-1]
        prior_authority = history[-2] if len(history) > 1 else None
        if state is AdmissionState.admitted and not (
            latest.to_state is AdmissionState.trial
            and latest.decision_ref == decision.content_checksum
        ):
            raise ModelPromotionRefused("only this decision's live feature trial may be admitted")
        if state is AdmissionState.rolled_back and latest.decision_ref != decision.content_checksum:
            raise ModelPromotionRefused(
                "only this decision's live feature trial may be rolled back"
            )
        event = self._feature_event(
            latest=latest,
            declaration=declaration,
            state=state,
            source=source,
            decision=decision,
            evaluation_ref=evaluation_ref,
            recorded_at=recorded_at,
            rollback_to_version=(
                prior_authority.feature_version
                if state is AdmissionState.rolled_back and prior_authority is not None
                else None
            ),
        )
        recorded = self._store.record_feature_admission(event, expected_sequence=latest.sequence)
        # A failed replacement restores the exact authority that preceded its trial. The
        # rollback event remains immutable history for this decision, while the following
        # event makes the #618 live view agree with #622's restored incumbent checksum.
        # First-time trials (whose predecessor was not admitted) correctly stay rolled back.
        if (
            state is AdmissionState.rolled_back
            and prior_authority is not None
            and prior_authority.to_state is AdmissionState.admitted
        ):
            identity = {
                "feature_key": recorded.feature_key,
                "from_state": recorded.to_state.value,
                "to_state": AdmissionState.admitted.value,
                "feature_version": prior_authority.feature_version,
                "rollback_to_version": None,
                "decision_source": prior_authority.decision_source.value,
                "decision_ref": prior_authority.decision_ref,
                "evaluation_ref": prior_authority.evaluation_ref,
                "recorded_at": recorded_at.isoformat(),
            }
            checksum = adoption_checksum(identity)
            restored = FeatureAdmissionEvent(
                event_id=f"automatic-feature-{checksum}",
                sequence=recorded.sequence + 1,
                feature_key=recorded.feature_key,
                from_state=recorded.to_state,
                to_state=AdmissionState.admitted,
                feature_version=prior_authority.feature_version,
                rollback_to_version=None,
                decision_source=prior_authority.decision_source,
                decision_ref=prior_authority.decision_ref,
                evaluation_ref=prior_authority.evaluation_ref,
                recorded_at=recorded_at,
                content_checksum=checksum,
            )
            self._store.record_feature_admission(restored, expected_sequence=recorded.sequence)
        return recorded

    def apply_decision(self, decision_id: str) -> ModelPromotionEvent | AdoptionEvent:
        decision, preregistration, candidate, evaluation, _integrity, _evidence = (
            self._decision_chain(decision_id)
        )
        if decision.outcome is not AcceptanceOutcome.promote:
            raise ModelPromotionRefused("only a promote decision may change an active version")
        related = tuple(
            row
            for row in self._store.adoption_decisions_for_candidate(candidate.content_checksum)
            if row.preregistration_ref == decision.preregistration_ref
        )
        if related and related[-1].content_checksum != decision.content_checksum:
            raise ModelPromotionRefused("a newer decision superseded this promotion")
        if candidate.subject_kind is CandidateSubjectKind.scoring_model:
            native = getattr(self._store, "learning_candidate_by_ref", lambda _ref: None)(
                candidate.payload_ref
            )
            if native is None:
                raise ModelPromotionRefused("the scoring candidate artifact is unavailable")
            events = self._store.model_promotion_events()
            confirmation = f"decision:{decision.content_checksum}"
            if (
                events
                and events[-1].confirmation == confirmation
                and events[-1].candidate_ref == candidate.payload_ref
            ):
                return events[-1]
            return self._model_promoter(
                self._store,
                candidate=native,
                decision=decision,
                expected_current=preregistration.incumbent_ref,
                backtest_before_ref=preregistration.incumbent_ref,
                backtest_after_ref=evaluation.content_checksum,
                actor=self._actor,
                now=self._clock(),
            )
        existing = [
            row
            for row in self._store.adoption_events(candidate.subject_key)
            if row.subject_kind is candidate.subject_kind
        ]
        replay = next(
            (row for row in existing if row.decision_ref == decision.content_checksum), None
        )
        declaration = self._declared_feature(candidate)
        if replay is not None and existing[-1].event_id != replay.event_id:
            return replay
        if replay is not None:
            recorded_at = replay.recorded_at
            event = replay
        else:
            if existing:
                current = existing[-1].new_version_checksum
            else:
                # The first adoption cannot manufacture its own incumbent authority.  The
                # subject-owned reader must resolve the exact frozen native artifact first.
                self._artifact_resolver.resolve_reference(
                    candidate.subject_kind, preregistration.incumbent_ref
                )
                current = preregistration.incumbent_ref
            if current != preregistration.incumbent_ref:
                raise ModelPromotionRefused("the pre-registered incumbent is no longer live")
            recorded_at = self._clock()
            event = build_adoption_event(
                sequence=len(existing) + 1,
                subject_kind=candidate.subject_kind,
                subject_key=candidate.subject_key,
                kind=AdoptionEventKind.promotion,
                decision_ref=decision.content_checksum,
                prior_version_checksum=current,
                new_version_checksum=candidate.payload_ref,
                new_payload_ref=candidate.payload_ref,
                trigger=None,
                reverts_event_id=None,
                caller_context="service.adoption.promote",
                recorded_at=recorded_at,
            )
        if declaration is None:
            if replay is not None:
                return replay
            return self._store.append_adoption_event(
                event, expected_current=preregistration.incumbent_ref
            )
        transaction = getattr(self._store, "transaction", None)
        if not callable(transaction):
            raise TypeError("feature adoption requires a transactional feature store")
        with transaction():
            stored = replay or self._store.append_adoption_event(
                event, expected_current=preregistration.incumbent_ref
            )
            self._record_feature_authority(
                declaration=declaration,
                decision=decision,
                evaluation_ref=evaluation.content_checksum,
                state=AdmissionState.trial,
                source=FeatureAdmissionDecisionSource.automatic_evaluation,
                recorded_at=recorded_at,
            )
        return stored

    def promote_candidate(self, candidate_ref: str) -> ModelPromotionEvent | AdoptionEvent:
        """Convenience entrypoint: apply the latest persisted promote decision."""
        decisions = self._store.adoption_decisions_for_candidate(candidate_ref)
        decision = decisions[-1] if decisions else None
        if decision is None:
            raise ModelPromotionRefused("candidate has no persisted adoption decision")
        if decision.outcome is not AcceptanceOutcome.promote:
            unmet = ", ".join(row.value for row in decision.unmet) or "none"
            detail = f" ({unmet})"
            raise ModelPromotionRefused(
                f"latest adoption decision is {decision.outcome.value}; unmet criteria{detail}"
            )
        return self.apply_decision(decision.decision_id)

    def rollback_subject(
        self,
        subject_key: str,
        *,
        subject_kind: CandidateSubjectKind | str | None = None,
        affected_version_checksum: str | None = None,
        evidence_ref: str | None = None,
    ) -> ModelPromotionEvent | AdoptionEvent | None:
        """Assess one live subject and roll back only its exact adopted candidate.

        ``subject_kind``, ``affected_version_checksum`` and ``evidence_ref`` are optional
        caller assertions for read-back tools. When supplied, each must match the persisted
        live adoption chain before the canary service is invoked; the service still performs
        its own decision, evidence, liveness, and compare-and-set checks.
        """
        if isinstance(subject_kind, str):
            subject_kind = CandidateSubjectKind(subject_kind)
        matches = [
            row
            for row in self._store.adoption_status(subject_kind)
            if row.subject_key == subject_key
        ]
        if len(matches) != 1:
            raise ModelPromotionRefused("subject does not identify one active adoption ledger")
        status = matches[0]
        if (
            affected_version_checksum is not None
            and status.version_checksum != affected_version_checksum
        ):
            raise ModelPromotionRefused("the affected subject version is no longer live")
        if status.subject_kind is CandidateSubjectKind.scoring_model:
            model_events = self._store.model_promotion_events()
            if not model_events or model_events[-1].kind is not ModelPromotionKind.promotion:
                raise ModelPromotionRefused("subject is not currently on a promoted candidate")
            latest_model = model_events[-1]
            if (
                latest_model.event_id != status.adopted_by_event_id
                or latest_model.sequence != status.sequence
                or latest_model.new_version_checksum != status.version_checksum
            ):
                raise ModelPromotionRefused("the affected subject changed during rollback read")
            confirmation = latest_model.confirmation
            if not confirmation.startswith("decision:"):
                raise ModelPromotionRefused("active scoring subject lacks an adoption decision")
            decision = self._store.acceptance_decision_by_ref(
                confirmation.removeprefix("decision:")
            )
            if decision is None:
                raise ModelPromotionRefused("active subject lost its promotion decision")
            if evidence_ref is not None:
                evidence = self._store.acceptance_evidence_for_evaluation(decision.evaluation_ref)
                if evidence is None or evidence.content_checksum != evidence_ref:
                    raise ModelPromotionRefused("the affected subject evidence does not match")
            window = self._store.canary_window_for_decision(decision.content_checksum)
            if window is None:
                raise EvidenceUnavailable("active subject has no canary window yet")
            return self.check_and_rollback(decision.decision_id, window_id=window.window_id)
        events = [
            row
            for row in self._store.adoption_events(subject_key)
            if row.subject_kind is status.subject_kind
        ]
        if not events or events[-1].kind is not AdoptionEventKind.promotion:
            raise ModelPromotionRefused("subject is not currently on a promoted candidate")
        latest = events[-1]
        if (
            latest.event_id != status.adopted_by_event_id
            or latest.sequence != status.sequence
            or latest.new_version_checksum != status.version_checksum
        ):
            raise ModelPromotionRefused("the affected subject changed during rollback read")
        decision = self._store.acceptance_decision_by_ref(latest.decision_ref)
        if decision is None:
            raise ModelPromotionRefused("active subject lost its promotion decision")
        if evidence_ref is not None:
            evidence = self._store.acceptance_evidence_for_evaluation(decision.evaluation_ref)
            if evidence is None or evidence.content_checksum != evidence_ref:
                raise ModelPromotionRefused("the affected subject evidence does not match")
        window = self._store.canary_window_for_decision(decision.content_checksum)
        if window is None:
            raise EvidenceUnavailable("active subject has no canary window yet")
        return self.check_and_rollback(decision.decision_id, window_id=window.window_id)

    def open_canary(
        self,
        decision_id: str,
        *,
        household_refs: Sequence[str],
        closes_at: datetime,
    ) -> tuple[Any, tuple[str, ...], tuple[Any, ...]]:
        decision, _prereg, candidate, _evaluation, _integrity, _evidence = self._decision_chain(
            decision_id
        )
        if decision.outcome is not AcceptanceOutcome.promote:
            raise ModelPromotionRefused("canary requires a promote decision")
        stored = self._store.canary_window_for_decision(decision.content_checksum)
        if stored is None:
            selected = select_canary_households(decision.content_checksum, household_refs)
            if not selected:
                raise EvidenceUnavailable("canary requires at least one eligible household")
            opens_at = self._clock()
            stored = self._store.put_canary_window(
                build_canary_window(
                    decision_ref=decision.content_checksum,
                    candidate_ref=candidate.content_checksum,
                    subject_key=candidate.subject_key,
                    share=min(CANARY_MAX_SHARE, len(selected) / len(set(household_refs))),
                    max_units=len(selected),
                    opens_at=opens_at,
                    closes_at=closes_at,
                    unit_refs=selected,
                    shadow_cohort_ref=adoption_checksum(selected),
                )
            )
        selected = stored.unit_refs
        receipt = self._store.canary_execution_receipt_for_window(stored.content_checksum)
        if receipt is not None:
            return stored, selected, receipt.output_refs
        artifact = self._resolve(candidate)
        rows = self._canary_executor.execute(
            candidate=candidate,
            artifact=artifact,
            preregistration=_prereg,
            window=stored,
            unit_refs=selected,
        )
        if not rows or len(rows) != len(selected):
            raise EvidenceUnavailable(
                "canary execution must return one actual output per selected unit"
            )
        self._store.put_canary_execution_receipt(
            build_canary_execution_receipt(
                window_ref=stored.content_checksum,
                decision_ref=decision.content_checksum,
                candidate_ref=candidate.content_checksum,
                unit_refs=selected,
                output_refs=tuple(adoption_checksum(row) for row in rows),
                executed_at=self._clock(),
            )
        )
        return stored, selected, rows

    def check_and_rollback(
        self, decision_id: str, *, window_id: str
    ) -> ModelPromotionEvent | AdoptionEvent | None:
        decision, _prereg, candidate, _evaluation, _old_integrity, _evidence = self._decision_chain(
            decision_id, resolve_artifact=False
        )
        window = self._store.canary_window(window_id)
        if window is None or window.decision_ref != decision.content_checksum:
            raise ValueError("rollback check requires the decision's canary window")
        observed_at = self._clock()
        if observed_at < window.closes_at:
            raise EvidenceUnavailable("canary window has not closed")
        execution_receipt = self._store.canary_execution_receipt_for_window(window.content_checksum)
        prior_assessment = self._store.canary_assessment_for_window(window.content_checksum)
        live = False
        if candidate.subject_kind is CandidateSubjectKind.scoring_model:
            events = self._store.model_promotion_events()
            live = bool(
                events
                and events[-1].kind is ModelPromotionKind.promotion
                and events[-1].confirmation == f"decision:{decision.content_checksum}"
                and events[-1].candidate_ref == candidate.payload_ref
            )
        else:
            events = [
                row
                for row in self._store.adoption_events(candidate.subject_key)
                if row.subject_kind is candidate.subject_kind
            ]
            live = bool(
                events
                and events[-1].kind is AdoptionEventKind.promotion
                and events[-1].decision_ref == decision.content_checksum
            )
        if not live:
            if prior_assessment is None:
                self._store.put_canary_assessment(
                    build_canary_assessment(
                        window_ref=window.content_checksum,
                        candidate_ref=candidate.content_checksum,
                        integrity_result_ref=_old_integrity.content_checksum,
                        signal_values={},
                        trigger=RollbackTrigger.superseded,
                        observed_at=observed_at,
                    )
                )
            return None
        if prior_assessment is None:
            try:
                self._resolve_artifact(candidate)
            except (EvidenceUnavailable, ValueError) as exc:
                case_results = tuple(
                    IntegrityCaseResult(
                        case_id=case.case_id,
                        kind=case.kind,
                        candidate_ref=candidate.content_checksum,
                        passed=False,
                        observed="candidate artifact unavailable or corrupt during canary",
                        detail=str(exc),
                    )
                    for case in INTEGRITY_FLOOR_SUITE.cases
                    if candidate.subject_kind in case.subject_kinds
                )
                integrity = build_integrity_floor_result(
                    suite=INTEGRITY_FLOOR_SUITE,
                    candidate=candidate,
                    subject_kind=candidate.subject_kind,
                    case_results=case_results,
                    ran_at=observed_at,
                )
            else:
                try:
                    integrity = self._integrity_runner.run(
                        INTEGRITY_FLOOR_SUITE,
                        candidate=candidate,
                        subject_kind=candidate.subject_kind,
                    )
                except EvidenceUnavailable:
                    raise
                except ValueError as exc:
                    integrity = build_integrity_floor_result(
                        suite=INTEGRITY_FLOOR_SUITE,
                        candidate=candidate,
                        subject_kind=candidate.subject_kind,
                        case_results=tuple(
                            IntegrityCaseResult(
                                case_id=case.case_id,
                                kind=case.kind,
                                candidate_ref=candidate.content_checksum,
                                passed=False,
                                observed="candidate fixture execution corrupt during canary",
                                detail=str(exc),
                            )
                            for case in INTEGRITY_FLOOR_SUITE.cases
                            if candidate.subject_kind in case.subject_kinds
                        ),
                        ran_at=observed_at,
                    )
        else:
            integrity = self._store.integrity_floor_result(
                f"integrity-result-{prior_assessment.integrity_result_ref}"
            )
            if integrity is None:
                raise ValueError("persisted canary assessment lost its integrity result")
        trigger = RollbackTrigger.integrity_violation if integrity.failures else None
        self._store.put_integrity_floor_result(integrity)
        if prior_assessment is None and trigger is None and execution_receipt is None:
            raise EvidenceUnavailable("canary execution has not completed")
        signals: Mapping[ServiceRegressionSignal, float]
        if prior_assessment is not None:
            signals = prior_assessment.signal_values
            trigger = prior_assessment.trigger
        elif trigger is not None:
            signals = {}
        else:
            signals = self._regression_monitor.observe(candidate=candidate, window=window)
        limits = {
            ServiceRegressionSignal.review_pass_rate: SERVICE_REGRESSION_BOUNDS.max_review_pass_rate_drop,
            ServiceRegressionSignal.measured_cost: SERVICE_REGRESSION_BOUNDS.max_cost_ratio,
            ServiceRegressionSignal.latency_p95: SERVICE_REGRESSION_BOUNDS.max_latency_p95_ratio,
            ServiceRegressionSignal.error_rate: SERVICE_REGRESSION_BOUNDS.max_error_rate_increase,
        }
        if trigger is None and set(signals) != set(limits):
            missing = ", ".join(sorted(signal.value for signal in set(limits) - set(signals)))
            raise EvidenceUnavailable(f"canary service observations remain unknown: {missing}")
        if any(not math.isfinite(value) or value < 0 for value in signals.values()):
            raise ValueError("canary service observations must be finite non-negative values")
        if trigger is None and any(
            signal in limits and value > limits[signal] for signal, value in signals.items()
        ):
            trigger = RollbackTrigger.service_regression
        if prior_assessment is None:
            prior_assessment = self._store.put_canary_assessment(
                build_canary_assessment(
                    window_ref=window.content_checksum,
                    candidate_ref=candidate.content_checksum,
                    integrity_result_ref=integrity.content_checksum,
                    signal_values=signals,
                    trigger=trigger,
                    observed_at=observed_at,
                )
            )
        if trigger is None:
            declaration = self._declared_feature(candidate)
            if declaration is not None:
                transaction = getattr(self._store, "transaction", None)
                if not callable(transaction):
                    raise TypeError("feature adoption requires a transactional feature store")
                with transaction():
                    self._record_feature_authority(
                        declaration=declaration,
                        decision=decision,
                        evaluation_ref=_evaluation.content_checksum,
                        state=AdmissionState.admitted,
                        source=FeatureAdmissionDecisionSource.automatic_evaluation,
                        recorded_at=prior_assessment.observed_at,
                    )
            return None
        if candidate.subject_kind is CandidateSubjectKind.scoring_model:
            events = self._store.model_promotion_events()
            expected_confirmation = f"decision:{decision.content_checksum}"
            if (
                not events
                or events[-1].confirmation != expected_confirmation
                or events[-1].candidate_ref != candidate.payload_ref
            ):
                raise ModelPromotionRefused("the affected scoring candidate is no longer live")
            current = self._store.active_model_version()
            return self._model_rollback(
                self._store,
                decision=decision,
                expected_current=current.version_checksum,
                actor=self._actor,
                now=self._clock(),
            )
        subject_events = [
            row
            for row in self._store.adoption_events(candidate.subject_key)
            if row.subject_kind is candidate.subject_kind
        ]
        if not subject_events:
            raise ModelPromotionRefused("affected candidate is no longer live")
        latest = subject_events[-1]
        if latest.decision_ref != decision.content_checksum:
            raise ModelPromotionRefused("affected candidate is no longer live")
        event = build_adoption_event(
            sequence=latest.sequence + 1,
            subject_kind=candidate.subject_kind,
            subject_key=candidate.subject_key,
            kind=AdoptionEventKind.rollback,
            decision_ref=decision.content_checksum,
            prior_version_checksum=latest.new_version_checksum,
            new_version_checksum=latest.prior_version_checksum,
            new_payload_ref=latest.prior_version_checksum,
            trigger=trigger,
            reverts_event_id=latest.event_id,
            caller_context="service.adoption.rollback",
            recorded_at=self._clock(),
        )
        declaration = self._declared_feature(candidate)
        if declaration is None:
            return self._store.append_adoption_event(
                event, expected_current=latest.new_version_checksum
            )
        transaction = getattr(self._store, "transaction", None)
        if not callable(transaction):
            raise TypeError("feature adoption requires a transactional feature store")
        with transaction():
            stored = self._store.append_adoption_event(
                event, expected_current=latest.new_version_checksum
            )
            self._record_feature_authority(
                declaration=declaration,
                decision=decision,
                evaluation_ref=_evaluation.content_checksum,
                state=AdmissionState.rolled_back,
                source=FeatureAdmissionDecisionSource.automatic_rollback,
                recorded_at=event.recorded_at,
            )
        return stored

    def run_cadence(self, *, as_of: datetime | None = None) -> AdoptionCadenceReport:
        """Retry due evidence and assess closed canaries without stalling sibling work."""
        now = as_of or self._clock()
        decisions = self._store.pending_reevaluations(as_of=now)
        retried = 0
        unavailable = 0
        for retry_decision in decisions:
            try:
                self.evaluate(f"preregistration-{retry_decision.preregistration_ref}")
            except EvidenceUnavailable:
                unavailable += 1
            else:
                retried += 1
        for pending in self._store.pending_promotions():
            try:
                _decision, preregistration, candidate, *_rest = self._decision_chain(
                    pending.decision_id
                )
                artifact = self._resolve(candidate)
                units = self._canary_unit_provider.units(
                    candidate=candidate,
                    artifact=artifact,
                    preregistration=preregistration,
                )
                if not units:
                    raise EvidenceUnavailable("canary population is empty")
                self.apply_decision(pending.decision_id)
                self.open_canary(
                    pending.decision_id,
                    household_refs=units,
                    closes_at=now + timedelta(days=1),
                )
            except (EvidenceUnavailable, ModelPromotionRefused):
                unavailable += 1
        assessed = 0
        rolled_back = 0
        for window in self._store.canary_windows_due(as_of=now):
            canary_decision = self._store.acceptance_decision_by_ref(window.decision_ref)
            if canary_decision is None:
                raise ValueError("canary lost its persisted decision")
            try:
                event = self.check_and_rollback(
                    canary_decision.decision_id, window_id=window.window_id
                )
            except EvidenceUnavailable:
                unavailable += 1
                continue
            assessed += 1
            rolled_back += event is not None
        return AdoptionCadenceReport(
            reevaluations_retried=retried,
            canaries_assessed=assessed,
            rollbacks=rolled_back,
            evidence_unavailable=unavailable,
        )


@dataclass(frozen=True)
class AdoptionCadenceReport:
    reevaluations_retried: int
    canaries_assessed: int
    rollbacks: int
    evidence_unavailable: int


__all__ = [
    "AdoptionCadenceReport",
    "AdoptionService",
    "EvidenceUnavailable",
    "MissingServiceRegressionMonitor",
    "RegisteredCandidateIntegrityPipeline",
    "ScoringFunctionalEvidenceProducer",
    "ScoringFunctionalReplay",
    "ScoringModelCanaryExecutor",
    "SemanticCheckFailed",
    "StoreAcceptanceEvidenceProducer",
    "StoreCanaryUnitProvider",
    "StoreCandidateArtifactResolver",
    "StoredCandidateIntegrityExecutor",
    "StoredCandidateSemanticCheckExecutor",
    "StoredScoringCandidateRuntime",
    "select_canary_households",
]
