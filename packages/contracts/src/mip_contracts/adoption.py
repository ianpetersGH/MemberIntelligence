"""Immutable contracts for autonomous candidate evaluation and adoption.

This module is deliberately contracts-only.  It records what was frozen, measured, and
decided; later slices provide the integrity runner, evaluator, persistence, and writer.
References ending in ``_ref`` are content checksums unless their annotation says otherwise.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    Mapping,
    Protocol,
    TypeAlias,
    runtime_checkable,
)

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic_core import to_jsonable_python

from .backtest import MetricValue
from .first_party import OriginClass
from .outcomes import (
    BehaviorTransition,
    OutcomeAppearance,
    OutcomeAttributionState,
    RateDecision,
    RateDecisionState,
)
from .prediction import PrimaryMetric
from .source_chassis import EvidenceScope, canonical_json
from .timeutil import require_aware

if TYPE_CHECKING:
    from .learning import (
        LearningCandidateVersion,
        OutcomeBatchSpec,
        TrainingBatch,
        TrainingExample,
        TrainingRefusal,
    )

Checksum = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
IssueRef = Annotated[str, StringConstraints(pattern=r"^#[1-9][0-9]*$")]
AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
PositiveFiniteFloat = Annotated[float, Field(gt=0.0, allow_inf_nan=False)]
UnitInterval = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]

ADOPTION_POLICY_VERSION = "adoption-policy-1.0.0"
INTEGRITY_FLOOR_SUITE_VERSION = "integrity-floor-1.0.0"
INTEGRITY_SUITE_VERSION_BY_POLICY: Mapping[str, str] = MappingProxyType(
    {ADOPTION_POLICY_VERSION: INTEGRITY_FLOOR_SUITE_VERSION}
)
MIN_RELATIVE_IMPROVEMENT = 0.05
PRECISION_NON_INFERIORITY_BOUND = -0.01
MIN_USEFUL_FACT_GAIN = 0.05
MIN_COST_LATENCY_GAIN = 0.10
DEFAULT_RESAMPLES = 2000
INTERVAL_LOW_QUANTILE = 0.025
INTERVAL_HIGH_QUANTILE = 0.975
CANARY_MAX_SHARE = 0.20
CANARY_MAX_UNITS = 25
INTEGRITY_EXECUTION_UNAVAILABLE_OBSERVED = "candidate-enabled fixture execution unavailable"


def adoption_checksum(document: object) -> str:
    """Return the canonical-JSON SHA-256 used by adoption records."""
    return hashlib.sha256(canonical_json(to_jsonable_python(document)).encode()).hexdigest()


def _without(document: Mapping[str, object], *keys: str) -> dict[str, object]:
    return {key: value for key, value in document.items() if key not in keys}


def _normalized_fields(
    model: type[BaseModel], values: Mapping[str, object], *excluded: str
) -> dict[str, object]:
    payload = dict(values)
    unknown = set(payload) - set(model.model_fields)
    if unknown:
        raise ValueError(f"unexpected fields for {model.__name__}: {', '.join(sorted(unknown))}")
    normalized: dict[str, object] = {}
    for name, field in model.model_fields.items():
        if name in excluded:
            continue
        if name in payload:
            annotation = (
                Annotated[field.annotation, *field.metadata] if field.metadata else field.annotation
            )
            normalized[name] = TypeAdapter(annotation).validate_python(payload[name])
        elif not field.is_required():
            normalized[name] = field.get_default(call_default_factory=True)
    return normalized


def _identity(model: BaseModel, id_field: str, prefix: str) -> None:
    document = model.model_dump(mode="json")
    expected = adoption_checksum(_without(document, id_field, "content_checksum"))
    if document["content_checksum"] != expected:
        raise ValueError(f"{prefix.rstrip('-')} content checksum mismatch")
    if document[id_field] != f"{prefix}{expected}":
        raise ValueError(f"{prefix.rstrip('-')} ID mismatch")


def _build(
    model: type[BaseModel], id_field: str, prefix: str, values: Mapping[str, object]
) -> BaseModel:
    payload = dict(values)
    payload.pop(id_field, None)
    payload.pop("content_checksum", None)
    normalized = _normalized_fields(model, payload, id_field, "content_checksum")
    checksum = adoption_checksum(to_jsonable_python(normalized))
    payload = normalized
    payload["content_checksum"] = checksum
    payload[id_field] = f"{prefix}{checksum}"
    return model.model_validate(payload)


class ReleaseClass(StrEnum):
    functional_measurement = "functional_measurement"
    learned_predictive = "learned_predictive"
    research_review_route = "research_review_route"


class CandidateSubjectKind(StrEnum):
    scoring_model = "scoring_model"
    feature_set = "feature_set"
    engine_version = "engine_version"
    research_route = "research_route"
    retrieval_route = "retrieval_route"
    review_policy = "review_policy"


class CandidateQualification(StrEnum):
    experimental = "experimental"
    qualified = "qualified"


class RowExclusionReason(StrEnum):
    """Closed vocabulary for why one batch input was not admitted."""

    no_appearance = "no_appearance"
    appearance_lineage_incomplete = "appearance_lineage_incomplete"
    label_outside_window = "label_outside_window"
    label_class_not_admitted = "label_class_not_admitted"
    duplicate_household = "duplicate_household"
    label_time_missing = "label_time_missing"
    subject_unresolvable = "subject_unresolvable"


class BatchInput(BaseModel):
    """One stable occurrence in the exact population presented to assembly."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_ref: Checksum
    transition_ref: NonBlank


class AdmittedBatchRow(BatchInput):
    """The input occurrence and exact terminal example it produced."""

    appearance_ref: NonBlank
    rate_decision_ref: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    attribution_eligible: bool


class RowExclusion(BatchInput):
    """One input occurrence excluded once for one closed reason."""

    reason: RowExclusionReason
    detail: NonBlank


class BatchAssemblyReport(BaseModel):
    """Immutable accounting for one actual batch or refusal assembly attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    report_id: NonBlank
    spec_ref: Checksum
    batch_ref: Checksum | None
    refusal_ref: Checksum | None
    qualification: CandidateQualification
    inputs: tuple[BatchInput, ...]
    admitted: tuple[AdmittedBatchRow, ...]
    admitted_count: int = Field(ge=0)
    excluded: tuple[RowExclusion, ...]
    counts_by_reason: dict[RowExclusionReason, int]
    assembled_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _complete_partition_and_identity(self) -> BatchAssemblyReport:
        if (self.batch_ref is None) == (self.refusal_ref is None):
            raise ValueError("an assembly report names exactly one batch or refusal")
        input_refs = [row.input_ref for row in self.inputs]
        if len(input_refs) != len(set(input_refs)):
            raise ValueError("batch input occurrence references must be unique")
        admitted_refs = [row.input_ref for row in self.admitted]
        excluded_refs = [row.input_ref for row in self.excluded]
        if len(admitted_refs) != len(set(admitted_refs)):
            raise ValueError("an input occurrence can be admitted only once")
        for field, label in (
            ("transition_ref", "transition"),
            ("appearance_ref", "appearance"),
            ("rate_decision_ref", "Rate decision"),
        ):
            refs = [getattr(row, field) for row in self.admitted]
            if len(refs) != len(set(refs)):
                raise ValueError(f"an admitted {label} can identify only one example")
        if len(excluded_refs) != len(set(excluded_refs)):
            raise ValueError("an input occurrence can be excluded only once")
        if set(admitted_refs).intersection(excluded_refs) or set(
            admitted_refs + excluded_refs
        ) != set(input_refs):
            raise ValueError("admitted and excluded rows must partition the ordered input")
        transition_by_input = {row.input_ref: row.transition_ref for row in self.inputs}
        if any(
            row.transition_ref != transition_by_input.get(row.input_ref)
            for row in (*self.admitted, *self.excluded)
        ):
            raise ValueError("partition rows must preserve their input transition identity")
        if self.admitted_count != len(self.admitted):
            raise ValueError("admitted_count is derived from admitted rows")
        if self.qualification is CandidateQualification.qualified and any(
            row.evidence_scope is not EvidenceScope.production
            or row.origin_class is not OriginClass.live
            or not row.attribution_eligible
            for row in self.admitted
        ):
            raise ValueError("qualified batch rows require attributable production/live lineage")
        expected_counts = {
            reason: sum(row.reason is reason for row in self.excluded)
            for reason in RowExclusionReason
        }
        if self.counts_by_reason != expected_counts:
            raise ValueError("exclusion counts are derived for every closed reason")
        _identity(self, "report_id", "batch-assembly-report-")
        return self


def batch_qualification(spec: OutcomeBatchSpec) -> CandidateQualification:
    """Classify provenance eligibility; statistical adequacy is evaluated downstream."""
    if spec.evidence_scope is EvidenceScope.production and spec.origin_class is OriginClass.live:
        return CandidateQualification.qualified
    return CandidateQualification.experimental


def batch_lineage_error(
    *,
    spec: OutcomeBatchSpec,
    transition: BehaviorTransition,
    appearance: OutcomeAppearance | None,
    rate_decision: RateDecision | None,
) -> str | None:
    """Return the exact joined-lineage defect, or ``None`` for an admissible row."""
    if appearance is None:
        return "appearance is missing"
    if rate_decision is None:
        return "Rate decision is missing"
    if transition.attribution_state is not OutcomeAttributionState.attributed:
        return "transition is not attributed"
    if transition.behavior_class not in spec.label_classes:
        return "transition label class is outside the batch specification"
    if not spec.window_start <= transition.source_event_at < spec.window_end:
        return "transition label time is outside the batch specification window"
    if transition.appearance_id != appearance.appearance_id:
        return "transition and appearance IDs differ"
    if appearance.rate_decision_id != rate_decision.decision_id:
        return "appearance and Rate decision IDs differ"
    if appearance.household_id != transition.product_household_id:
        return "appearance and transition households differ"
    if not (appearance.lead_event_id == transition.lead_event_id == rate_decision.lead_event_id):
        return "appearance, transition, and Rate lead events differ"
    if not (
        appearance.lead_revision_id == transition.lead_revision_id == rate_decision.lead_revision_id
    ):
        return "appearance, transition, and Rate lead revisions differ"
    if rate_decision.source_id != transition.source_id:
        return "Rate and transition sources differ"
    if rate_decision.subject_node_id != transition.subject_node_id:
        return "Rate and transition subjects differ"
    if rate_decision.assignment_id != transition.assignment_id:
        return "Rate and transition assignments differ"
    if rate_decision.product_household_id != transition.product_household_id:
        return "Rate and transition product households differ"
    if rate_decision.product_person_id != transition.product_person_id:
        return "Rate and transition product people differ"
    lineage = (
        (transition.evidence_scope, transition.origin_class),
        (appearance.evidence_scope, appearance.origin_class),
        (rate_decision.evidence_scope, rate_decision.origin_class),
    )
    if any(pair != (spec.evidence_scope, spec.origin_class) for pair in lineage):
        return "specification, transition, appearance, and Rate scope/origin differ"
    if rate_decision.state is not RateDecisionState.surfaced:
        return "Rate decision did not surface the row"
    if not rate_decision.decided_at <= appearance.appeared_at <= transition.source_event_at:
        return "Rate, appearance, and label chronology is invalid"
    if spec.evidence_scope is EvidenceScope.production:
        if spec.origin_class is not OriginClass.live or not appearance.attribution_eligible:
            return "real training requires an attributable production/live appearance"
    elif not (
        spec.evidence_scope is EvidenceScope.fixture
        and spec.origin_class in {OriginClass.synthetic, OriginClass.recorded_fixture}
        and not appearance.attribution_eligible
    ):
        return "experimental training requires exact fixture lineage"
    return None


def batch_example_lineage_error(
    *, example: TrainingExample, transition: BehaviorTransition
) -> str | None:
    """Return a defect when a terminal example rewrites its persisted transition label."""
    if example.transition_ref != transition.transition_id:
        return "training example and transition references differ"
    if example.household_ref != str(transition.product_household_id):
        return "training example and transition households differ"
    if example.label is not transition.behavior_class:
        return "training example and transition labels differ"
    if example.label_time != transition.source_event_at:
        return "training example and transition label times differ"
    return None


def verify_scoring_candidate_qualification(
    candidate: AdoptionCandidate,
    *,
    native: LearningCandidateVersion | None,
    report: BatchAssemblyReport | None,
) -> AdoptionCandidate:
    """Bind a qualified scoring wrapper to its native batch's qualified report.

    Experimental wrappers remain recordable. Pre-registration separately requires a
    qualified wrapper, so no experimental record can cross this eligibility boundary.
    """
    if (
        candidate.subject_kind is not CandidateSubjectKind.scoring_model
        or candidate.qualification is CandidateQualification.experimental
    ):
        return candidate
    if native is None:
        raise ValueError("qualified scoring candidate requires its persisted native artifact")
    if native.content_checksum != candidate.payload_ref:
        raise ValueError("qualified scoring candidate payload differs from its native artifact")
    if report is None:
        raise ValueError("qualified scoring candidate requires its batch assembly report")
    verified_report = BatchAssemblyReport.model_validate(report.model_dump(mode="json"))
    if verified_report.batch_ref != native.training_batch_ref:
        raise ValueError("qualified scoring candidate and report name different training batches")
    if verified_report.qualification is not CandidateQualification.qualified:
        raise ValueError("candidate qualification disagrees with its assembly report")
    return candidate


def build_batch_assembly_report(
    *,
    spec: OutcomeBatchSpec,
    terminal: TrainingBatch | TrainingRefusal,
    inputs: tuple[BatchInput, ...],
    admitted: tuple[AdmittedBatchRow, ...],
    excluded: tuple[RowExclusion, ...],
) -> BatchAssemblyReport:
    """Build a report bound to the exact terminal document and example lineage."""
    from .learning import TrainingBatch

    if terminal.spec_ref != spec.content_checksum:
        raise ValueError("assembly terminal does not name the supplied specification")
    terminal_rows = (
        tuple((row.transition_ref, row.appearance_ref) for row in terminal.examples)
        if isinstance(terminal, TrainingBatch)
        else ()
    )
    admitted_rows = tuple((row.transition_ref, row.appearance_ref) for row in admitted)
    if isinstance(terminal, TrainingBatch) and admitted_rows != terminal_rows:
        raise ValueError("assembly report admitted rows do not identify the stored batch examples")
    if not isinstance(terminal, TrainingBatch) and len(admitted) != terminal.sample_size:
        raise ValueError("assembly report admitted rows do not match the refusal sample size")
    payload: dict[str, object] = {
        "spec_ref": spec.content_checksum,
        "batch_ref": terminal.content_checksum if isinstance(terminal, TrainingBatch) else None,
        "refusal_ref": None if isinstance(terminal, TrainingBatch) else terminal.content_checksum,
        "qualification": batch_qualification(spec),
        "inputs": inputs,
        "admitted": admitted,
        "admitted_count": len(admitted),
        "excluded": excluded,
        "counts_by_reason": {
            reason: sum(row.reason is reason for row in excluded) for reason in RowExclusionReason
        },
        "assembled_at": terminal.assembled_at
        if isinstance(terminal, TrainingBatch)
        else terminal.refused_at,
    }
    report = BatchAssemblyReport.model_validate(
        _build(BatchAssemblyReport, "report_id", "batch-assembly-report-", payload)
    )
    return verify_batch_assembly_report(report, spec=spec, terminal=terminal)


def verify_batch_assembly_report(
    report: BatchAssemblyReport,
    *,
    spec: OutcomeBatchSpec,
    terminal: TrainingBatch | TrainingRefusal,
) -> BatchAssemblyReport:
    """Verify a stored report against its actual spec and terminal record."""
    from .learning import TrainingBatch, TrainingRefusal

    verified = BatchAssemblyReport.model_validate(report.model_dump(mode="json"))
    if verified.spec_ref != spec.content_checksum or terminal.spec_ref != spec.content_checksum:
        raise ValueError("assembly report, specification, and terminal lineage differ")
    if verified.qualification is not batch_qualification(spec):
        raise ValueError("assembly qualification disagrees with the batch provenance")
    if any(
        row.evidence_scope is not spec.evidence_scope or row.origin_class is not spec.origin_class
        for row in verified.admitted
    ):
        raise ValueError("assembly admitted rows disagree with the batch provenance")
    if isinstance(terminal, TrainingBatch):
        if verified.batch_ref != terminal.content_checksum or verified.refusal_ref is not None:
            raise ValueError("assembly report does not identify the supplied training batch")
        if verified.assembled_at != terminal.assembled_at:
            raise ValueError("assembly report chronology differs from its terminal record")
        terminal_rows = tuple((row.transition_ref, row.appearance_ref) for row in terminal.examples)
        report_rows = tuple((row.transition_ref, row.appearance_ref) for row in verified.admitted)
        if report_rows != terminal_rows:
            raise ValueError("assembly report admitted rows differ from the training batch")
    else:
        assert isinstance(terminal, TrainingRefusal)
        if verified.refusal_ref != terminal.content_checksum or verified.batch_ref is not None:
            raise ValueError("assembly report does not identify the supplied training refusal")
        if verified.assembled_at != terminal.refused_at:
            raise ValueError("assembly report chronology differs from its terminal record")
        if verified.admitted_count != terminal.sample_size:
            raise ValueError("assembly report admitted rows differ from the refusal sample size")
    return verified


class AdoptionMetric(StrEnum):
    """Closed metrics accepted by adoption pre-registration across all release classes."""

    useful_top_k_yield = "useful_top_k_yield"
    converted_top_k_yield = "converted_top_k_yield"
    readiness_separation = "readiness_separation"
    material_fact_precision = "material_fact_precision"
    replay_correction = "replay_correction"
    unavailable_input_exposure = "unavailable_input_exposure"
    correctly_accepted_unique_useful_facts = "correctly_accepted_unique_useful_facts"
    measured_cost_per_unit = "measured_cost_per_unit"
    latency_p95 = "latency_p95"


PREDICTION_METRIC_MAP: Mapping[PrimaryMetric, AdoptionMetric] = MappingProxyType(
    {
        PrimaryMetric.useful_top_k_yield: AdoptionMetric.useful_top_k_yield,
        PrimaryMetric.converted_top_k_yield: AdoptionMetric.converted_top_k_yield,
        PrimaryMetric.readiness_separation: AdoptionMetric.readiness_separation,
        PrimaryMetric.material_fact_precision: AdoptionMetric.material_fact_precision,
    }
)

_METRICS_BY_RELEASE_CLASS: Mapping[ReleaseClass, frozenset[AdoptionMetric]] = MappingProxyType(
    {
        ReleaseClass.functional_measurement: frozenset(
            {AdoptionMetric.replay_correction, AdoptionMetric.unavailable_input_exposure}
        ),
        ReleaseClass.learned_predictive: frozenset(PREDICTION_METRIC_MAP.values()),
        ReleaseClass.research_review_route: frozenset(
            {
                AdoptionMetric.material_fact_precision,
                AdoptionMetric.correctly_accepted_unique_useful_facts,
                AdoptionMetric.measured_cost_per_unit,
                AdoptionMetric.latency_p95,
            }
        ),
    }
)


class AdoptionCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: NonBlank
    subject_kind: CandidateSubjectKind
    subject_key: NonBlank
    release_class: ReleaseClass
    qualification: CandidateQualification
    payload_ref: Checksum
    submitted_by: IssueRef
    supersedes: Checksum | None
    created_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _validate_identity(self) -> AdoptionCandidate:
        if self.supersedes == self.payload_ref:
            raise ValueError("a candidate cannot supersede its own payload")
        _identity(self, "candidate_id", "adoption-candidate-")
        return self


def build_adoption_candidate(**values: object) -> AdoptionCandidate:
    return AdoptionCandidate.model_validate(
        _build(AdoptionCandidate, "candidate_id", "adoption-candidate-", values)
    )


MetricParameterValue: TypeAlias = str | int | float | bool


class MetricParameter(BaseModel):
    """One scalar parameter bound to one declared metric before results exist."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: AdoptionMetric
    name: NonBlank
    value: MetricParameterValue

    @model_validator(mode="after")
    def _finite(self) -> MetricParameter:
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("metric parameter numbers must be finite")
        return self


class PreRegistration(BaseModel):
    """A content-addressed declaration frozen before any evaluation result exists.

    ``materiality`` is an absolute change in the primary metric's own units.  It is
    intentionally separate from the dimensionless ``min_relative_improvement``.
    ``target_spec_ref`` is required for learned prediction and absent for other releases.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    preregistration_id: NonBlank
    candidate_ref: Checksum
    release_class: ReleaseClass
    incumbent_ref: Checksum
    baseline_ref: Checksum | None
    target_spec_ref: Checksum | None
    cohort_ref: Checksum
    primary_metric: AdoptionMetric
    secondary_metrics: tuple[AdoptionMetric, ...]
    metric_parameters: tuple[MetricParameter, ...]
    top_k: int = Field(ge=1)
    materiality: PositiveFiniteFloat
    non_inferiority_bound: Annotated[
        float, Field(ge=PRECISION_NON_INFERIORITY_BOUND, allow_inf_nan=False)
    ]
    min_relative_improvement: Annotated[
        float, Field(ge=MIN_RELATIVE_IMPROVEMENT, le=1.0, allow_inf_nan=False)
    ]
    resampling_unit: Literal["household"]
    resamples: int = Field(ge=1)
    seed: NonBlank
    policy_version: Literal["adoption-policy-1.0.0"]
    frozen_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _frozen_shape_and_identity(self) -> PreRegistration:
        if (
            self.release_class is not ReleaseClass.functional_measurement
            and self.baseline_ref is None
        ):
            raise ValueError("non-functional releases require an immutable baseline reference")
        if self.release_class is ReleaseClass.learned_predictive and self.target_spec_ref is None:
            raise ValueError("learned-predictive releases require a prediction target reference")
        if (
            self.release_class is not ReleaseClass.learned_predictive
            and self.target_spec_ref is not None
        ):
            raise ValueError("only learned-predictive releases carry a prediction target reference")
        if self.candidate_ref == self.incumbent_ref or self.candidate_ref == self.baseline_ref:
            raise ValueError("a candidate reference must differ from its comparators")
        allowed_metrics = _METRICS_BY_RELEASE_CLASS[self.release_class]
        if self.primary_metric not in allowed_metrics or any(
            metric not in allowed_metrics for metric in self.secondary_metrics
        ):
            raise ValueError("declared metrics are not valid for the release class")
        if len(self.secondary_metrics) != len(set(self.secondary_metrics)):
            raise ValueError("secondary metric names must be unique")
        if self.primary_metric in self.secondary_metrics:
            raise ValueError("the primary metric cannot also be secondary")
        metric_names = {self.primary_metric, *self.secondary_metrics}
        parameters = [(row.metric, row.name) for row in self.metric_parameters]
        if len(parameters) != len(set(parameters)):
            raise ValueError("each metric parameter is frozen exactly once")
        if any(row.metric not in metric_names for row in self.metric_parameters):
            raise ValueError("metric parameters must name a declared metric")
        if parameters != sorted(parameters):
            raise ValueError("metric parameters must be sorted by metric and name")
        _identity(self, "preregistration_id", "preregistration-")
        return self


class PreRegistrationTampered(ValueError):
    """A stored pre-registration no longer matches its content address or candidate."""


def build_preregistration(**values: object) -> PreRegistration:
    return PreRegistration.model_validate(
        _build(PreRegistration, "preregistration_id", "preregistration-", values)
    )


def verify_preregistration(
    document: PreRegistration | Mapping[str, object],
    *,
    candidate: AdoptionCandidate | None = None,
) -> PreRegistration:
    """Revalidate a stored document and, when supplied, its candidate binding."""
    try:
        raw = (
            document.model_dump(mode="json") if isinstance(document, PreRegistration) else document
        )
        preregistration = PreRegistration.model_validate(raw)
    except ValidationError as exc:
        fields = sorted({str(error["loc"][0]) for error in exc.errors() if error["loc"]})
        suffix = f" ({', '.join(fields)})" if fields else ""
        raise PreRegistrationTampered(f"pre-registration verification failed{suffix}") from exc
    if candidate is not None:
        if candidate.qualification is not CandidateQualification.qualified:
            raise PreRegistrationTampered("experimental candidates cannot be pre-registered")
        if preregistration.candidate_ref != candidate.content_checksum:
            raise PreRegistrationTampered("candidate_ref does not identify the supplied candidate")
        if preregistration.release_class is not candidate.release_class:
            raise PreRegistrationTampered("release_class does not match the supplied candidate")
        if preregistration.frozen_at < candidate.created_at:
            raise PreRegistrationTampered("frozen_at cannot precede candidate creation")
    return preregistration


class DataOrigin(StrEnum):
    real_first_party = "real_first_party"
    reference_fixture = "reference_fixture"
    synthetic = "synthetic"
    unavailable = "unavailable"


class IntegrityFailureKind(StrEnum):
    wrong_person = "wrong_person"
    wrong_owner = "wrong_owner"
    unsupported_material_claim = "unsupported_material_claim"
    cross_profile = "cross_profile"
    duplicate_event_credit = "duplicate_event_credit"
    future_data_leakage = "future_data_leakage"


class IntegrityCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: NonBlank
    kind: IntegrityFailureKind
    subject_kinds: tuple[CandidateSubjectKind, ...]
    fixture_ref: Checksum
    expected: Literal["refused"]
    added_in_version: NonBlank

    @model_validator(mode="after")
    def _closed_scope(self) -> IntegrityCase:
        if not self.subject_kinds:
            raise ValueError("an integrity case must name at least one candidate subject kind")
        if len(self.subject_kinds) != len(set(self.subject_kinds)):
            raise ValueError("integrity case subject kinds must be unique")
        if list(self.subject_kinds) != sorted(self.subject_kinds, key=lambda row: row.value):
            raise ValueError("integrity case subject kinds must be sorted")
        return self


class IntegrityFloorSuite(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    suite_version: NonBlank
    cases: tuple[IntegrityCase, ...]
    content_checksum: Checksum

    @model_validator(mode="after")
    def _complete_and_checksummed(self) -> IntegrityFloorSuite:
        ids = [row.case_id for row in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError("integrity suite case IDs must be unique")
        if ids != sorted(ids):
            raise ValueError("integrity suite cases must be sorted by case ID")
        for subject_kind in CandidateSubjectKind:
            covered = {row.kind for row in self.cases if subject_kind in row.subject_kinds}
            missing = set(IntegrityFailureKind) - covered
            if missing:
                names = ", ".join(sorted(row.value for row in missing))
                raise ValueError(f"integrity suite lacks {subject_kind.value} cases: {names}")
        expected = adoption_checksum(_without(self.model_dump(mode="json"), "content_checksum"))
        if self.content_checksum != expected:
            raise ValueError("integrity floor suite content checksum mismatch")
        return self


def build_integrity_floor_suite(**values: object) -> IntegrityFloorSuite:
    payload = _normalized_fields(IntegrityFloorSuite, values, "content_checksum")
    payload["content_checksum"] = adoption_checksum(to_jsonable_python(payload))
    return IntegrityFloorSuite.model_validate(payload)


class IntegrityCaseResult(BaseModel):
    """One required case result, explicitly tied to the evaluated candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: NonBlank
    kind: IntegrityFailureKind
    candidate_ref: Checksum
    passed: bool
    observed: NonBlank
    detail: str

    @model_validator(mode="after")
    def _failure_explained(self) -> IntegrityCaseResult:
        if not self.passed and not self.detail:
            raise ValueError("a failed integrity case must explain the failure")
        return self


class IntegrityFloorResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    result_id: NonBlank
    suite_ref: Checksum
    candidate_ref: Checksum
    subject_kind: CandidateSubjectKind
    required_case_ids: tuple[NonBlank, ...]
    case_results: tuple[IntegrityCaseResult, ...]
    failures: tuple[NonBlank, ...]
    ran_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _complete_derived_and_checksummed(self) -> IntegrityFloorResult:
        result_ids = [row.case_id for row in self.case_results]
        if list(self.required_case_ids) != sorted(set(self.required_case_ids)):
            raise ValueError("required integrity case IDs must be sorted and unique")
        if result_ids != list(self.required_case_ids):
            raise ValueError("integrity results must cover every required case exactly once")
        if any(row.candidate_ref != self.candidate_ref for row in self.case_results):
            raise ValueError("every integrity case result must name the evaluated candidate")
        covered = {row.kind for row in self.case_results}
        if covered != set(IntegrityFailureKind):
            raise ValueError("integrity results must cover every integrity failure kind")
        failed = tuple(sorted(row.case_id for row in self.case_results if not row.passed))
        if self.failures != failed:
            raise ValueError("integrity failures are derived from failed case results")
        _identity(self, "result_id", "integrity-result-")
        return self


def build_integrity_floor_result(
    *,
    suite: IntegrityFloorSuite,
    candidate: AdoptionCandidate,
    subject_kind: CandidateSubjectKind,
    case_results: tuple[IntegrityCaseResult, ...],
    ran_at: datetime | str,
) -> IntegrityFloorResult:
    if subject_kind is not candidate.subject_kind:
        raise ValueError("integrity result subject kind must match its candidate")
    required_cases = tuple(
        sorted(
            (case for case in suite.cases if subject_kind in case.subject_kinds),
            key=lambda row: row.case_id,
        )
    )
    rows = tuple(sorted(case_results, key=lambda row: row.case_id))
    if tuple(row.case_id for row in rows) != tuple(case.case_id for case in required_cases):
        raise ValueError("integrity results must cover the suite-derived required cases")
    expected_kind = {case.case_id: case.kind for case in required_cases}
    if any(row.kind is not expected_kind[row.case_id] for row in rows):
        raise ValueError("integrity result case kinds must match the suite")
    payload: dict[str, object] = {
        "suite_ref": suite.content_checksum,
        "candidate_ref": candidate.content_checksum,
        "subject_kind": subject_kind,
        "required_case_ids": tuple(case.case_id for case in required_cases),
        "case_results": rows,
        "failures": tuple(sorted(row.case_id for row in rows if not row.passed)),
        "ran_at": ran_at,
    }
    return IntegrityFloorResult.model_validate(
        _build(IntegrityFloorResult, "result_id", "integrity-result-", payload)
    )


def verify_integrity_floor_result(
    result: IntegrityFloorResult,
    *,
    suite: IntegrityFloorSuite,
    candidate: AdoptionCandidate,
) -> IntegrityFloorResult:
    """Rebuild a result from its referenced suite and candidate and require exact equality."""
    verified = IntegrityFloorResult.model_validate(result.model_dump(mode="json"))
    rebuilt = build_integrity_floor_result(
        suite=suite,
        candidate=candidate,
        subject_kind=verified.subject_kind,
        case_results=verified.case_results,
        ran_at=verified.ran_at,
    )
    if rebuilt != verified:
        raise ValueError("integrity result does not match its suite or candidate")
    return verified


class IntegrityFloorRunner(Protocol):
    def run(
        self,
        suite: IntegrityFloorSuite,
        *,
        candidate: AdoptionCandidate,
        subject_kind: CandidateSubjectKind,
    ) -> IntegrityFloorResult: ...


class PairedInterval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    point: FiniteFloat
    low: FiniteFloat
    high: FiniteFloat
    resamples: int = Field(ge=1)
    seed: NonBlank
    unit: Literal["household"]

    @model_validator(mode="after")
    def _ordered(self) -> PairedInterval:
        if self.high < self.low:
            raise ValueError("a paired interval cannot end below where it starts")
        return self


class ComparisonRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    comparison_id: NonBlank
    preregistration_ref: Checksum
    candidate_ref: Checksum
    arm: Literal["vs_incumbent", "vs_baseline"]
    primary: PairedInterval
    relative_point_estimate: FiniteFloat
    precision_delta: PairedInterval
    supporting: tuple[MetricValue, ...]
    content_checksum: Checksum

    @model_validator(mode="after")
    def _shape_and_identity(self) -> ComparisonRecord:
        if (self.primary.resamples, self.primary.seed) != (
            self.precision_delta.resamples,
            self.precision_delta.seed,
        ):
            raise ValueError("primary and precision intervals must share resamples and seed")
        names = [row.name for row in self.supporting]
        if len(names) != len(set(names)):
            raise ValueError("a comparison reports each supporting metric once")
        for metric in self.supporting:
            numbers = [metric.value]
            if metric.interval is not None:
                numbers.extend([metric.interval.low, metric.interval.high])
            if any(number is not None and not math.isfinite(number) for number in numbers):
                raise ValueError("supporting metric numbers must be finite")
        _identity(self, "comparison_id", "comparison-")
        return self


def build_comparison_record(**values: object) -> ComparisonRecord:
    return ComparisonRecord.model_validate(
        _build(ComparisonRecord, "comparison_id", "comparison-", values)
    )


class EvaluationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evaluation_id: NonBlank
    preregistration_ref: Checksum
    candidate_ref: Checksum
    release_class: ReleaseClass
    data_origin: DataOrigin
    comparisons: tuple[ComparisonRecord, ...]
    integrity_result_ref: Checksum
    replay_before_ref: Checksum | None
    replay_after_ref: Checksum | None
    unavailable_inputs: tuple[NonBlank, ...]
    sample_size: int = Field(ge=0)
    household_count: int = Field(ge=0)
    excluded_row_counts: Mapping[NonBlank, int]
    holdout_touch_count: int = Field(ge=0)
    computed_at: AwareDatetime
    content_checksum: Checksum

    @field_validator("excluded_row_counts", mode="after")
    @classmethod
    def _freeze_counts(cls, value: Mapping[str, int]) -> Mapping[str, int]:
        if any(count < 0 for count in value.values()):
            raise ValueError("excluded row counts cannot be negative")
        return MappingProxyType(dict(value))

    @field_serializer("excluded_row_counts")
    def _serialize_counts(self, value: Mapping[str, int]) -> dict[str, int]:
        return dict(value)

    @model_validator(mode="after")
    def _lineage_and_identity(self) -> EvaluationRecord:
        arms = [row.arm for row in self.comparisons]
        if len(arms) != len(set(arms)):
            raise ValueError("an evaluation records each comparison arm once")
        if any(row.preregistration_ref != self.preregistration_ref for row in self.comparisons):
            raise ValueError("comparison rows must name the evaluation pre-registration")
        if any(row.candidate_ref != self.candidate_ref for row in self.comparisons):
            raise ValueError("comparison rows must name the evaluated candidate")
        replay_refs = (self.replay_before_ref, self.replay_after_ref)
        if self.release_class is ReleaseClass.functional_measurement:
            if any(ref is None for ref in replay_refs):
                raise ValueError(
                    "functional measurement requires before and after replay references"
                )
        elif any(ref is not None for ref in replay_refs):
            raise ValueError("only functional measurement carries replay references")
        if list(self.unavailable_inputs) != sorted(set(self.unavailable_inputs)):
            raise ValueError("unavailable inputs must be sorted and unique")
        if self.household_count > self.sample_size:
            raise ValueError("household count cannot exceed sample size")
        _identity(self, "evaluation_id", "evaluation-")
        return self


def build_evaluation_record(**values: object) -> EvaluationRecord:
    return EvaluationRecord.model_validate(
        _build(EvaluationRecord, "evaluation_id", "evaluation-", values)
    )


class RequiredCheck(StrEnum):
    """Executable checks required by the frozen adoption policy."""

    candidate_artifact_validation = "candidate_artifact_validation"
    runtime_compatibility = "runtime_compatibility"
    functional_replay = "functional_replay"
    predictive_backtest_replay = "predictive_backtest_replay"
    prediction_leakage_rails = "prediction_leakage_rails"
    comparison_replay = "comparison_replay"


REQUIRED_CHECK_VERSION_BY_KIND: Mapping[RequiredCheck, str] = MappingProxyType(
    {check: f"{ADOPTION_POLICY_VERSION}/{check.value}-1" for check in RequiredCheck}
)

_COMMON_REQUIRED_CHECKS = frozenset(
    {RequiredCheck.candidate_artifact_validation, RequiredCheck.runtime_compatibility}
)
REQUIRED_CHECKS_BY_RELEASE_CLASS: Mapping[ReleaseClass, frozenset[RequiredCheck]] = (
    MappingProxyType(
        {
            ReleaseClass.functional_measurement: _COMMON_REQUIRED_CHECKS
            | {RequiredCheck.functional_replay},
            ReleaseClass.learned_predictive: _COMMON_REQUIRED_CHECKS
            | {
                RequiredCheck.predictive_backtest_replay,
                RequiredCheck.prediction_leakage_rails,
            },
            ReleaseClass.research_review_route: _COMMON_REQUIRED_CHECKS
            | {RequiredCheck.comparison_replay},
        }
    )
)


class RequiredCheckStatus(StrEnum):
    passed = "passed"
    failed = "failed"


class RequiredCheckReceipt(BaseModel):
    """One actual check run bound to the immutable candidate artifact."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    check: RequiredCheck
    check_version: NonBlank
    candidate_ref: Checksum
    candidate_artifact_ref: Checksum
    run_ref: Checksum
    result_ref: Checksum
    status: RequiredCheckStatus
    started_at: AwareDatetime
    completed_at: AwareDatetime

    @model_validator(mode="after")
    def _ordered_times(self) -> RequiredCheckReceipt:
        if self.completed_at < self.started_at:
            raise ValueError("required check cannot complete before it starts")
        return self


class ReplayCorrectionObservation(BaseModel):
    """Observed replay result; artifact references alone never prove a correction."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    before_ref: Checksum
    after_ref: Checksum
    result_ref: Checksum
    correction_observed: bool | None
    observed_at: AwareDatetime


class UnavailableInputInventory(BaseModel):
    """Cohort-derived inventory used to check honest unavailable-input exposure."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    inventory_ref: Checksum
    result_ref: Checksum
    unavailable_inputs: tuple[NonBlank, ...]
    observed_at: AwareDatetime

    @model_validator(mode="after")
    def _sorted_unique(self) -> UnavailableInputInventory:
        if list(self.unavailable_inputs) != sorted(set(self.unavailable_inputs)):
            raise ValueError("unavailable-input inventory must be sorted and unique")
        return self


class SplitObservation(BaseModel):
    """Results emitted by the #493 household/time split rails."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_split_ref: Checksum
    time_split_ref: Checksum
    result_ref: Checksum
    household_separated: bool | None
    time_separated: bool | None
    observed_at: AwareDatetime


class PrimaryMetricObservation(BaseModel):
    """Metric-run facts absent from the historical EvaluationRecord wire."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_ref: Checksum
    supportable: bool | None
    evaluated_top_k: int | None = Field(default=None, ge=1)
    observed_at: AwareDatetime


class AcceptanceEvidence(BaseModel):
    """Immutable observed evidence consumed by the pure acceptance evaluator.

    This record is separate from :class:`EvaluationRecord` so adding observations needed
    by S6 does not change the wire format or checksums of S1 records. S7 persists this
    document and resolves ``candidate`` from the candidate store before evaluation. Its
    producers are the candidate decoder/runtime compatibility replay, the functional
    replay service, the #493 backtest and split rails, and the route/review comparison
    runner; none is a human attestation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    acceptance_evidence_id: NonBlank
    preregistration_ref: Checksum
    evaluation_ref: Checksum
    integrity_result_ref: Checksum
    candidate: AdoptionCandidate
    required_checks: tuple[RequiredCheckReceipt, ...]
    replay_correction: ReplayCorrectionObservation | None
    unavailable_input_inventory: UnavailableInputInventory | None
    split_observation: SplitObservation | None
    primary_metric_observation: PrimaryMetricObservation | None
    observed_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _shape_and_identity(self) -> AcceptanceEvidence:
        checks = [row.check for row in self.required_checks]
        if checks != sorted(set(checks), key=lambda row: row.value):
            raise ValueError("required check receipts must be sorted and unique by check")
        timestamps = [row.completed_at for row in self.required_checks]
        timestamps.extend(
            row.observed_at
            for row in (
                self.replay_correction,
                self.unavailable_input_inventory,
                self.split_observation,
                self.primary_metric_observation,
            )
            if row is not None
        )
        if any(timestamp > self.observed_at for timestamp in timestamps):
            raise ValueError("acceptance evidence cannot predate an included observation")
        _identity(self, "acceptance_evidence_id", "acceptance-evidence-")
        return self


def build_acceptance_evidence(**values: object) -> AcceptanceEvidence:
    return AcceptanceEvidence.model_validate(
        _build(AcceptanceEvidence, "acceptance_evidence_id", "acceptance-evidence-", values)
    )


class AcceptanceCriterion(StrEnum):
    integrity_floor = "integrity_floor"
    required_checks_pass = "required_checks_pass"
    replay_proves_correction = "replay_proves_correction"
    unavailable_inputs_exposed = "unavailable_inputs_exposed"
    data_origin_supports_claim = "data_origin_supports_claim"
    household_separation = "household_separation"
    time_separation = "time_separation"
    baseline_present = "baseline_present"
    top_k_frozen = "top_k_frozen"
    primary_lower_bound_positive = "primary_lower_bound_positive"
    primary_relative_point_estimate = "primary_relative_point_estimate"
    precision_non_inferiority = "precision_non_inferiority"
    resampling_unit_household = "resampling_unit_household"
    sample_adequacy = "sample_adequacy"
    holdout_not_retuned = "holdout_not_retuned"
    useful_fact_yield_or_cost_latency = "useful_fact_yield_or_cost_latency"


_ALWAYS_APPLICABLE = frozenset(
    {
        AcceptanceCriterion.integrity_floor,
        AcceptanceCriterion.required_checks_pass,
        AcceptanceCriterion.data_origin_supports_claim,
    }
)
APPLICABLE_CRITERIA_BY_RELEASE_CLASS: Mapping[ReleaseClass, frozenset[AcceptanceCriterion]] = (
    MappingProxyType(
        {
            ReleaseClass.functional_measurement: _ALWAYS_APPLICABLE
            | {
                AcceptanceCriterion.replay_proves_correction,
                AcceptanceCriterion.unavailable_inputs_exposed,
            },
            ReleaseClass.learned_predictive: _ALWAYS_APPLICABLE
            | {
                AcceptanceCriterion.household_separation,
                AcceptanceCriterion.time_separation,
                AcceptanceCriterion.baseline_present,
                AcceptanceCriterion.top_k_frozen,
                AcceptanceCriterion.primary_lower_bound_positive,
                AcceptanceCriterion.primary_relative_point_estimate,
                AcceptanceCriterion.precision_non_inferiority,
                AcceptanceCriterion.resampling_unit_household,
                AcceptanceCriterion.sample_adequacy,
                AcceptanceCriterion.holdout_not_retuned,
            },
            ReleaseClass.research_review_route: _ALWAYS_APPLICABLE
            | {
                AcceptanceCriterion.precision_non_inferiority,
                AcceptanceCriterion.useful_fact_yield_or_cost_latency,
            },
        }
    )
)


class CriterionEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    criterion: AcceptanceCriterion
    policy_version: Literal["adoption-policy-1.0.0"]
    satisfied: bool
    applicable: bool
    observed: NonBlank
    required: NonBlank
    detail: str

    @model_validator(mode="after")
    def _honest_shape(self) -> CriterionEvaluation:
        if not self.applicable and self.satisfied:
            raise ValueError("an inapplicable criterion cannot be marked satisfied")
        if self.applicable and not self.satisfied and not self.detail:
            raise ValueError("a failed applicable criterion must say what failed")
        return self


class AcceptanceOutcome(StrEnum):
    promote = "promote"
    keep_incumbent = "keep_incumbent"
    insufficient_evidence = "insufficient_evidence"
    rejected_integrity = "rejected_integrity"


class ReevaluationTriggerKind(StrEnum):
    new_labels = "new_labels"
    new_cohort_rows = "new_cohort_rows"
    elapsed = "elapsed"


class ReevaluationTrigger(BaseModel):
    """A durable retry trigger; elapsed thresholds are whole seconds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ReevaluationTriggerKind
    threshold: int = Field(ge=1)
    earliest_at: AwareDatetime


class AcceptanceDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: NonBlank
    evaluation_ref: Checksum
    preregistration_ref: Checksum
    candidate_ref: Checksum
    release_class: ReleaseClass
    outcome: AcceptanceOutcome
    criteria: tuple[CriterionEvaluation, ...]
    unmet: tuple[AcceptanceCriterion, ...]
    reevaluate_when: ReevaluationTrigger | None
    decided_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _truthful_outcome_and_identity(self) -> AcceptanceDecision:
        names = [row.criterion for row in self.criteria]
        expected_names = sorted(AcceptanceCriterion, key=lambda row: row.value)
        if names != expected_names:
            raise ValueError("a decision must evaluate every acceptance criterion exactly once")
        expected_applicable = APPLICABLE_CRITERIA_BY_RELEASE_CLASS[self.release_class]
        actual_applicable = {row.criterion for row in self.criteria if row.applicable}
        if actual_applicable != expected_applicable:
            raise ValueError("criterion applicability must match the release-class policy")
        unmet = tuple(
            row.criterion for row in self.criteria if row.applicable and not row.satisfied
        )
        if self.unmet != unmet:
            raise ValueError("unmet criteria are derived from applicable failed criteria")
        all_applicable_satisfied = not unmet
        if (self.outcome is AcceptanceOutcome.promote) != all_applicable_satisfied:
            raise ValueError("promote is equivalent to every applicable criterion being satisfied")
        integrity_row = next(
            row for row in self.criteria if row.criterion is AcceptanceCriterion.integrity_floor
        )
        integrity_unmet = AcceptanceCriterion.integrity_floor in unmet
        integrity_unavailable = (
            integrity_unmet and "availability=unavailable" in integrity_row.observed
        )
        if (self.outcome is AcceptanceOutcome.rejected_integrity) != (
            integrity_unmet and not integrity_unavailable
        ):
            raise ValueError("rejected_integrity is equivalent to an observed integrity violation")
        if (self.outcome is AcceptanceOutcome.insufficient_evidence) != (
            self.reevaluate_when is not None
        ):
            raise ValueError("only insufficient evidence carries a re-evaluation trigger")
        _identity(self, "decision_id", "acceptance-decision-")
        return self


def build_acceptance_decision(**values: object) -> AcceptanceDecision:
    payload = dict(values)
    supplied = TypeAdapter(tuple[CriterionEvaluation, ...]).validate_python(
        payload.get("criteria", ())
    )
    rows = tuple(sorted(supplied, key=lambda row: row.criterion.value))
    payload["criteria"] = rows
    payload["unmet"] = tuple(row.criterion for row in rows if row.applicable and not row.satisfied)
    return AcceptanceDecision.model_validate(
        _build(AcceptanceDecision, "decision_id", "acceptance-decision-", payload)
    )


class AdoptionEventKind(StrEnum):
    promotion = "promotion"
    rollback = "rollback"
    disable = "disable"


class RollbackTrigger(StrEnum):
    integrity_violation = "integrity_violation"
    service_regression = "service_regression"
    canary_failed = "canary_failed"
    superseded = "superseded"


class AdoptionEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: NonBlank
    sequence: int = Field(ge=1)
    subject_kind: CandidateSubjectKind
    subject_key: NonBlank
    kind: AdoptionEventKind
    decision_ref: Checksum
    prior_version_checksum: Checksum
    new_version_checksum: Checksum
    new_payload_ref: Checksum
    trigger: RollbackTrigger | None
    reverts_event_id: NonBlank | None
    caller_context: Literal[
        "service.adoption.promote",
        "service.adoption.rollback",
        "service.adoption.disable",
    ]
    recorded_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _event_shape_and_identity(self) -> AdoptionEvent:
        context_by_kind = {
            AdoptionEventKind.promotion: "service.adoption.promote",
            AdoptionEventKind.rollback: "service.adoption.rollback",
            AdoptionEventKind.disable: "service.adoption.disable",
        }
        if self.caller_context != context_by_kind[self.kind]:
            raise ValueError("adoption event kind and caller context disagree")
        is_rollback = self.kind is AdoptionEventKind.rollback
        if is_rollback and (self.trigger is None or self.reverts_event_id is None):
            raise ValueError("only rollback events carry a trigger and reverted event ID")
        if not is_rollback and (self.trigger is not None or self.reverts_event_id is not None):
            raise ValueError("only rollback events carry a trigger and reverted event ID")
        if self.prior_version_checksum == self.new_version_checksum:
            raise ValueError("an adoption event must change the active version")
        _identity(self, "event_id", "adoption-event-")
        return self


def build_adoption_event(**values: object) -> AdoptionEvent:
    return AdoptionEvent.model_validate(
        _build(AdoptionEvent, "event_id", "adoption-event-", values)
    )


class CanaryWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    window_id: NonBlank
    decision_ref: Checksum
    candidate_ref: Checksum
    subject_key: NonBlank
    share: Annotated[float, Field(gt=0.0, le=CANARY_MAX_SHARE, allow_inf_nan=False)]
    max_units: int = Field(ge=1, le=CANARY_MAX_UNITS)
    opens_at: AwareDatetime
    closes_at: AwareDatetime
    unit_refs: tuple[NonBlank, ...]
    shadow_cohort_ref: Checksum
    content_checksum: Checksum

    @model_validator(mode="after")
    def _bounded_and_checksummed(self) -> CanaryWindow:
        if self.closes_at <= self.opens_at:
            raise ValueError("a canary window must close after it opens")
        if not self.unit_refs or len(self.unit_refs) != len(set(self.unit_refs)):
            raise ValueError("a canary window names unique selected units")
        if len(self.unit_refs) > self.max_units:
            raise ValueError("a canary window cannot select more than max_units")
        if self.shadow_cohort_ref != adoption_checksum(self.unit_refs):
            raise ValueError("a canary window checksum binds the exact selected units")
        _identity(self, "window_id", "canary-window-")
        return self


def build_canary_window(**values: object) -> CanaryWindow:
    return CanaryWindow.model_validate(_build(CanaryWindow, "window_id", "canary-window-", values))


class CanaryExecutionReceipt(BaseModel):
    """Durable proof that a persisted canary window completed actual execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    execution_id: NonBlank
    window_ref: Checksum
    decision_ref: Checksum
    candidate_ref: Checksum
    unit_refs: tuple[NonBlank, ...]
    output_refs: tuple[Checksum, ...]
    executed_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _identity_and_units(self) -> CanaryExecutionReceipt:
        if not self.unit_refs or len(self.unit_refs) != len(set(self.unit_refs)):
            raise ValueError("canary execution binds unique selected units")
        if not self.output_refs or len(self.output_refs) != len(self.unit_refs):
            raise ValueError("canary execution records one actual output per selected unit")
        _identity(self, "execution_id", "canary-execution-")
        return self


def build_canary_execution_receipt(**values: object) -> CanaryExecutionReceipt:
    return CanaryExecutionReceipt.model_validate(
        _build(CanaryExecutionReceipt, "execution_id", "canary-execution-", values)
    )


class ServiceRegressionSignal(StrEnum):
    integrity_failure = "integrity_failure"
    review_pass_rate = "review_pass_rate"
    measured_cost = "measured_cost"
    latency_p95 = "latency_p95"
    error_rate = "error_rate"


class ServiceRegressionBounds(BaseModel):
    """Initial automatic rollback bounds; rate changes are absolute proportions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_integrity_failures: Literal[0] = 0
    max_review_pass_rate_drop: UnitInterval = 0.02
    max_cost_ratio: PositiveFiniteFloat = 1.25
    max_latency_p95_ratio: PositiveFiniteFloat = 1.50
    max_error_rate_increase: UnitInterval = 0.02


SERVICE_REGRESSION_BOUNDS = ServiceRegressionBounds()


class ResolvedCandidateArtifact(BaseModel):
    """A native artifact decoded from the store and bound to its adoption candidate.

    ``document`` is the source component's immutable wire document.  The adoption service
    deliberately does not accept this record from callers: it obtains it through
    :class:`CandidateArtifactResolver` and verifies the three references again before any
    check or evaluation runs.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_ref: Checksum
    artifact_ref: Checksum
    subject_kind: CandidateSubjectKind
    document_json: NonBlank
    resolved_at: AwareDatetime

    @model_validator(mode="after")
    def _canonical_immutable_document(self) -> ResolvedCandidateArtifact:
        try:
            document = json.loads(self.document_json)
        except (TypeError, ValueError) as exc:
            raise ValueError("resolved candidate artifact is not JSON") from exc
        if not isinstance(document, dict):
            raise ValueError("resolved candidate artifact must be a JSON object")
        if canonical_json(document) != self.document_json:
            raise ValueError("resolved candidate artifact must use canonical JSON")
        if document.get("content_checksum") != self.artifact_ref:
            raise ValueError("resolved candidate artifact checksum does not match its document")
        return self


class ExecutedCheckArtifacts(BaseModel):
    """Immutable artifacts emitted by one executable semantic check.

    Success is represented by returning this value.  A failed check raises from the
    executor; the adoption service records the failure receipt itself, so a supplied
    boolean can never turn a failed or unrelated run into authorization.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_ref: Checksum
    result_ref: Checksum
    candidate_ref: Checksum
    artifact_ref: Checksum
    check: RequiredCheck
    check_version: NonBlank
    started_at: AwareDatetime
    completed_at: AwareDatetime

    @model_validator(mode="after")
    def _ordered_times(self) -> ExecutedCheckArtifacts:
        if self.completed_at < self.started_at:
            raise ValueError("semantic check cannot complete before it starts")
        return self


@runtime_checkable
class CandidateArtifactResolver(Protocol):
    def resolve(self, candidate: AdoptionCandidate) -> ResolvedCandidateArtifact: ...
    def resolve_reference(self, subject_kind: CandidateSubjectKind, artifact_ref: str) -> str: ...


@runtime_checkable
class CandidateSemanticCheckExecutor(Protocol):
    def execute(
        self,
        *,
        check: RequiredCheck,
        check_version: str,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration | None,
    ) -> ExecutedCheckArtifacts: ...


@runtime_checkable
class AcceptanceEvidenceProducer(Protocol):
    """Run a frozen comparison and return its observed immutable records."""

    def produce(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
        integrity_result: IntegrityFloorResult,
        check_receipts: tuple[RequiredCheckReceipt, ...],
    ) -> tuple[EvaluationRecord, AcceptanceEvidence]: ...


@runtime_checkable
class CandidateIntegrityExecutor(Protocol):
    """Production candidate execution seam used by the versioned integrity runner.

    ``fixture`` and the return type remain ``Any`` here to keep the public production
    contract independent of the testing fixture module that owns those concrete records.
    The runner validates the returned execution's full lineage before accepting it.
    """

    def execute(
        self,
        *,
        candidate: AdoptionCandidate,
        subject_kind: CandidateSubjectKind,
        fixture: Any,
    ) -> Any: ...


@runtime_checkable
class ServiceRegressionMonitor(Protocol):
    """Measure the affected canary; values are drops, ratios, or increases by signal."""

    def observe(
        self,
        *,
        candidate: AdoptionCandidate,
        window: CanaryWindow,
    ) -> Mapping[ServiceRegressionSignal, float]: ...


class CanaryAssessment(BaseModel):
    """One durable, terminal assessment of a closed canary window."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    assessment_id: NonBlank
    window_ref: Checksum
    candidate_ref: Checksum
    integrity_result_ref: Checksum
    signal_values: Mapping[ServiceRegressionSignal, FiniteFloat]
    trigger: RollbackTrigger | None
    observed_at: AwareDatetime
    content_checksum: Checksum

    @field_validator("signal_values", mode="after")
    @classmethod
    def _freeze_signals(
        cls, value: Mapping[ServiceRegressionSignal, float]
    ) -> Mapping[ServiceRegressionSignal, float]:
        return MappingProxyType(dict(value))

    @field_serializer("signal_values")
    def _serialize_signals(
        self, value: Mapping[ServiceRegressionSignal, float]
    ) -> dict[str, float]:
        return {key.value: number for key, number in value.items()}

    @model_validator(mode="after")
    def _identity(self) -> CanaryAssessment:
        _identity(self, "assessment_id", "canary-assessment-")
        return self


def build_canary_assessment(**values: object) -> CanaryAssessment:
    return CanaryAssessment.model_validate(
        _build(CanaryAssessment, "assessment_id", "canary-assessment-", values)
    )


@runtime_checkable
class CandidateCanaryExecutor(Protocol):
    """Execute immutable candidate behavior and return one output per selected unit.

    Implementations use ``window.content_checksum`` plus each unit reference as their
    idempotency identity because the service retries after a crash before its receipt write.
    """

    def execute(
        self,
        *,
        candidate: AdoptionCandidate,
        artifact: ResolvedCandidateArtifact,
        preregistration: PreRegistration,
        window: CanaryWindow,
        unit_refs: tuple[str, ...],
    ) -> tuple[Any, ...]: ...


class AdoptedVersion(BaseModel):
    """The latest ledger projection for one subject, including a disabled version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_kind: CandidateSubjectKind
    subject_key: NonBlank
    version_checksum: Checksum
    payload_ref: Checksum
    adopted_by_event_id: NonBlank
    sequence: int = Field(ge=1)
    disabled: bool


class AdoptionQualificationSnapshot(BaseModel):
    """One coherent read proving that a decision's exact candidate is live."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate: AdoptionCandidate
    decision: AcceptanceDecision
    active: AdoptedVersion
    event: AdoptionEvent

    @model_validator(mode="after")
    def _one_live_chain(self) -> AdoptionQualificationSnapshot:
        if (
            self.decision.outcome is not AcceptanceOutcome.promote
            or self.decision.candidate_ref != self.candidate.content_checksum
            or self.event.kind is not AdoptionEventKind.promotion
            or self.event.decision_ref != self.decision.content_checksum
            or self.event.subject_kind is not self.candidate.subject_kind
            or self.event.subject_key != self.candidate.subject_key
            or self.event.new_version_checksum != self.candidate.payload_ref
            or self.event.new_payload_ref != self.candidate.payload_ref
            or self.active.subject_kind is not self.event.subject_kind
            or self.active.subject_key != self.event.subject_key
            or self.active.adopted_by_event_id != self.event.event_id
            or self.active.version_checksum != self.event.new_version_checksum
            or self.active.payload_ref != self.candidate.payload_ref
            or self.active.disabled
        ):
            raise ValueError("adoption qualification snapshot does not identify one live candidate")
        return self


@runtime_checkable
class PromotionLedger(Protocol):
    def append_adoption_event(
        self, event: AdoptionEvent, *, expected_current: str
    ) -> AdoptionEvent: ...
    def adoption_events(self, subject_key: str) -> tuple[AdoptionEvent, ...]: ...
    def active_adopted_version(
        self, subject_kind: CandidateSubjectKind, subject_key: str
    ) -> AdoptedVersion: ...


class AdoptionStore(Protocol):
    """Persistence seam staged for S7; existing stores do not claim it yet."""

    def put_batch_assembly_report(self, report: BatchAssemblyReport) -> BatchAssemblyReport: ...
    def batch_assembly_report(self, report_id: str) -> BatchAssemblyReport | None: ...
    def batch_assembly_report_for_batch(self, batch_ref: str) -> BatchAssemblyReport | None: ...

    def put_adoption_candidate(self, candidate: AdoptionCandidate) -> AdoptionCandidate: ...
    def adoption_candidate(self, candidate_id: str) -> AdoptionCandidate | None: ...
    def adoption_candidate_by_ref(self, candidate_ref: str) -> AdoptionCandidate | None: ...
    def put_preregistration(self, record: PreRegistration) -> PreRegistration: ...
    def preregistration(self, preregistration_id: str) -> PreRegistration | None: ...
    def put_integrity_floor_result(self, result: IntegrityFloorResult) -> IntegrityFloorResult: ...
    def integrity_floor_result(self, result_id: str) -> IntegrityFloorResult | None: ...
    def put_evaluation(self, record: EvaluationRecord) -> EvaluationRecord: ...
    def evaluation(self, evaluation_id: str) -> EvaluationRecord | None: ...
    def put_acceptance_evidence(self, evidence: AcceptanceEvidence) -> AcceptanceEvidence: ...
    def acceptance_evidence(self, evidence_id: str) -> AcceptanceEvidence | None: ...
    def acceptance_evidence_for_evaluation(
        self, evaluation_ref: str
    ) -> AcceptanceEvidence | None: ...
    def put_acceptance_decision(self, decision: AcceptanceDecision) -> AcceptanceDecision: ...
    def acceptance_decision(self, decision_id: str) -> AcceptanceDecision | None: ...
    def acceptance_decision_by_ref(self, decision_ref: str) -> AcceptanceDecision | None: ...
    def adoption_decisions_for_candidate(
        self, candidate_ref: str
    ) -> tuple[AcceptanceDecision, ...]: ...
    def pending_reevaluations(self, *, as_of: datetime) -> tuple[AcceptanceDecision, ...]: ...
    def pending_promotions(self) -> tuple[AcceptanceDecision, ...]: ...
    def put_canary_window(self, window: CanaryWindow) -> CanaryWindow: ...
    def canary_window(self, window_id: str) -> CanaryWindow | None: ...
    def canary_window_for_decision(self, decision_ref: str) -> CanaryWindow | None: ...
    def canary_windows_due(self, *, as_of: datetime) -> tuple[CanaryWindow, ...]: ...
    def put_canary_execution_receipt(
        self, receipt: CanaryExecutionReceipt
    ) -> CanaryExecutionReceipt: ...
    def canary_execution_receipt_for_window(
        self, window_ref: str
    ) -> CanaryExecutionReceipt | None: ...
    def put_canary_assessment(self, assessment: CanaryAssessment) -> CanaryAssessment: ...
    def canary_assessment_for_window(self, window_ref: str) -> CanaryAssessment | None: ...
    def active_adoption_qualification(
        self, *, candidate_ref: str, decision_ref: str
    ) -> AdoptionQualificationSnapshot | None: ...
    def adoption_status(
        self, subject_kind: CandidateSubjectKind | None = None
    ) -> tuple[AdoptedVersion, ...]: ...


__all__ = [
    "ADOPTION_POLICY_VERSION",
    "APPLICABLE_CRITERIA_BY_RELEASE_CLASS",
    "CANARY_MAX_SHARE",
    "CANARY_MAX_UNITS",
    "DEFAULT_RESAMPLES",
    "INTEGRITY_FLOOR_SUITE_VERSION",
    "INTEGRITY_EXECUTION_UNAVAILABLE_OBSERVED",
    "INTEGRITY_SUITE_VERSION_BY_POLICY",
    "INTERVAL_HIGH_QUANTILE",
    "INTERVAL_LOW_QUANTILE",
    "MIN_COST_LATENCY_GAIN",
    "MIN_RELATIVE_IMPROVEMENT",
    "MIN_USEFUL_FACT_GAIN",
    "PRECISION_NON_INFERIORITY_BOUND",
    "PREDICTION_METRIC_MAP",
    "REQUIRED_CHECKS_BY_RELEASE_CLASS",
    "REQUIRED_CHECK_VERSION_BY_KIND",
    "SERVICE_REGRESSION_BOUNDS",
    "AcceptanceCriterion",
    "AcceptanceDecision",
    "AcceptanceEvidenceProducer",
    "AcceptanceEvidence",
    "AcceptanceOutcome",
    "AdoptedVersion",
    "AdoptionCandidate",
    "AdoptionEvent",
    "AdoptionEventKind",
    "AdoptionMetric",
    "AdoptionQualificationSnapshot",
    "AdoptionStore",
    "AdmittedBatchRow",
    "BatchAssemblyReport",
    "BatchInput",
    "CandidateQualification",
    "CandidateArtifactResolver",
    "CandidateCanaryExecutor",
    "CanaryExecutionReceipt",
    "CandidateIntegrityExecutor",
    "CandidateSemanticCheckExecutor",
    "CandidateSubjectKind",
    "CanaryWindow",
    "CanaryAssessment",
    "ComparisonRecord",
    "CriterionEvaluation",
    "DataOrigin",
    "EvaluationRecord",
    "ExecutedCheckArtifacts",
    "IntegrityCase",
    "IntegrityCaseResult",
    "IntegrityFailureKind",
    "IntegrityFloorResult",
    "IntegrityFloorRunner",
    "IntegrityFloorSuite",
    "MetricParameter",
    "PairedInterval",
    "PreRegistration",
    "PreRegistrationTampered",
    "PrimaryMetricObservation",
    "PromotionLedger",
    "ReplayCorrectionObservation",
    "RequiredCheck",
    "RequiredCheckReceipt",
    "RequiredCheckStatus",
    "ReevaluationTrigger",
    "ReevaluationTriggerKind",
    "ReleaseClass",
    "ResolvedCandidateArtifact",
    "RowExclusion",
    "RowExclusionReason",
    "RollbackTrigger",
    "ServiceRegressionBounds",
    "ServiceRegressionMonitor",
    "ServiceRegressionSignal",
    "SplitObservation",
    "UnavailableInputInventory",
    "adoption_checksum",
    "batch_qualification",
    "batch_example_lineage_error",
    "batch_lineage_error",
    "build_acceptance_decision",
    "build_acceptance_evidence",
    "build_adoption_candidate",
    "build_adoption_event",
    "build_batch_assembly_report",
    "build_canary_window",
    "build_canary_assessment",
    "build_canary_execution_receipt",
    "build_comparison_record",
    "build_evaluation_record",
    "build_integrity_floor_result",
    "build_integrity_floor_suite",
    "build_preregistration",
    "verify_batch_assembly_report",
    "verify_preregistration",
    "verify_scoring_candidate_qualification",
    "verify_integrity_floor_result",
]
