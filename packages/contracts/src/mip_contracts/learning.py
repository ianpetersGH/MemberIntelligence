"""Frozen contracts for the Phase 8.7 exploration allocator and learning loop.

Three structural facts live here rather than in any implementation:

* an exploration cohort records its **denominator at selection time**. Uplift arithmetic
  that reconstructs a denominator afterwards is arithmetic about a population nobody
  recorded, so the pool, the draw and the labels are one checksummed document;
* a :class:`TrainingBatch` cannot exist unless every guard passed, and a
  :class:`TrainingRefusal` cannot exist unless it names every guard that failed. There is
  no flag, no default and no constructor argument that skips a guard;
* a candidate carries ``promoted: Literal[False]``. Promotion is an *event* naming two
  content checksums, never a field an operator flips, and the production model version is
  resolved from that event log rather than from configuration.

Checksums use the Phase 8.2 Amendment-A canonical JSON rules, so the same document hashes
identically in Python and in PostgreSQL.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from pydantic_core import to_jsonable_python

from .backtest import CandidateArchetype, MetricValue
from .first_party import OriginClass
from .outcomes import BehaviorClass
from .render import RenderDoc
from .source_chassis import EvidenceScope, canonical_json
from .timeutil import require_aware

Checksum = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
NonBlank = Annotated[str, Field(min_length=1)]

#: Stamped into cohorts and batches. Bumping it invalidates recorded documents, which is
#: the point: a cohort drawn by different mechanics is a different cohort.
LEARNING_ENGINE_VERSION = "learning-engine-8.7.0"

#: The production default. It is not a promotion product and has no candidate behind it;
#: it is what :func:`active_model_version` answers before any operator has promoted
#: anything, and the target the first rollback returns to.
PRODUCTION_HEURISTIC_VERSION = "production-heuristic-v1"


def learning_checksum(document: object) -> str:
    """Canonical-JSON SHA-256 over a JSON-ready document."""
    return hashlib.sha256(canonical_json(to_jsonable_python(document)).encode()).hexdigest()


def _without(document: dict[str, object], *keys: str) -> dict[str, object]:
    return {key: value for key, value in document.items() if key not in keys}


def _scope_origin_valid(scope: EvidenceScope, origin: OriginClass) -> bool:
    """The Phase 8.3 class matrix, restated here the way Phase 8.4 restates it."""
    if origin in {OriginClass.synthetic, OriginClass.recorded_fixture}:
        return scope is EvidenceScope.fixture
    return scope in {EvidenceScope.shadow, EvidenceScope.production}


def _checksummable(model: type[BaseModel], values: dict[str, object], *excluded: str) -> dict:
    """Fill a model's defaults before hashing.

    Without this, omitting an optional field would hash a document the validator then
    recomputes *with* that field's default present, and every builder call that left an
    optional out would fail its own checksum.
    """
    filled = dict(values)
    for name, field in model.model_fields.items():
        if name in excluded or name in filled:
            continue
        if not field.is_required():
            filled[name] = field.get_default(call_default_factory=True)
    return filled


# ---------------------------------------------------------------------------------------
# Exploration allocation
# ---------------------------------------------------------------------------------------


class DigestRowLabel(StrEnum):
    """F4.7's "labeled as such so it reads as intentional"."""

    ordinary_ranked = "ordinary_ranked"
    exploration = "exploration"


class ExplorationExclusionReason(StrEnum):
    """Why a scored record was not in the eligible pool. Closed, and recorded per row."""

    not_exploration_eligible = "not_exploration_eligible"
    archetype_match = "archetype_match"
    below_completeness_floor = "below_completeness_floor"
    already_ranked = "already_ranked"


class ExplorationSelectionReason(StrEnum):
    seeded_lottery = "seeded_lottery"
    #: The pool was no larger than the exploration capacity, so no draw was needed.
    whole_pool_admitted = "whole_pool_admitted"


class ExplorationExclusion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    household_ref: NonBlank
    reason: ExplorationExclusionReason


class ExplorationSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    household_ref: NonBlank
    ordinal: int = Field(ge=0)
    reason: ExplorationSelectionReason


class DigestRowLabelRow(BaseModel):
    """One rendered digest row and the label it was rendered under."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    section: NonBlank
    ordinal: int = Field(ge=0)
    household_ref: NonBlank
    label: DigestRowLabel


class ExplorationPlan(BaseModel):
    """What the allocator decided, before the digest has a render receipt.

    The plan is sealed into an :class:`ExplorationCohort` by the store, inside the same
    transaction that creates the digest draft — which is what stops a crashed digest run
    leaving an orphan cohort behind.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    period_ref: NonBlank
    engine_version: NonBlank = LEARNING_ENGINE_VERSION
    seed: NonBlank
    model_version: NonBlank
    exploration_share: float = Field(ge=0.0, le=1.0)
    total_slots: int = Field(ge=0)
    ordinary_capacity: int = Field(ge=0)
    exploration_capacity: int = Field(ge=0)
    pool: tuple[NonBlank, ...] = ()
    denominator: int = Field(ge=0)
    excluded: tuple[ExplorationExclusion, ...] = ()
    selected: tuple[ExplorationSelection, ...] = ()
    row_labels: tuple[DigestRowLabelRow, ...] = ()

    @model_validator(mode="after")
    def _bounded_and_attributable(self) -> ExplorationPlan:
        if self.ordinary_capacity + self.exploration_capacity != self.total_slots:
            raise ValueError("ordinary and exploration capacity must partition the digest")
        if list(self.pool) != sorted(set(self.pool)):
            raise ValueError("the eligible pool is recorded sorted and unique")
        if self.denominator != len(self.pool):
            raise ValueError("the exploration denominator is the size of the recorded pool")
        if len(self.selected) != min(self.exploration_capacity, self.denominator):
            raise ValueError("exploration selection fills the capacity the pool can support")
        chosen = [row.household_ref for row in self.selected]
        if len(set(chosen)) != len(chosen):
            raise ValueError("an exploration cohort names each household once")
        if not set(chosen) <= set(self.pool):
            raise ValueError("every selected household comes from the recorded pool")
        if [row.ordinal for row in self.selected] != list(range(len(self.selected))):
            raise ValueError("exploration selection ordinals are dense and ordered")
        excluded_refs = [row.household_ref for row in self.excluded]
        if len(set(excluded_refs)) != len(excluded_refs):
            raise ValueError("an excluded household is recorded once, with one reason")
        if set(excluded_refs) & set(self.pool):
            raise ValueError("a household cannot be both pooled and excluded")
        labelled = [(row.section, row.ordinal) for row in self.row_labels]
        if len(set(labelled)) != len(labelled):
            raise ValueError("each digest row carries exactly one label")
        exploration_rows = {
            row.household_ref for row in self.row_labels if row.label is DigestRowLabel.exploration
        }
        if exploration_rows != set(chosen):
            raise ValueError("exploration-labelled rows and the selected cohort must agree")
        return self


class ExplorationCohort(BaseModel):
    """The sealed, checksummed record of one digest's allocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: NonBlank
    render_ref: NonBlank
    plan: ExplorationPlan
    sealed_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _identity(self) -> ExplorationCohort:
        expected = learning_checksum(
            _without(self.model_dump(mode="json"), "cohort_id", "content_checksum", "sealed_at")
        )
        if self.content_checksum != expected:
            raise ValueError("exploration cohort content checksum mismatch")
        if self.cohort_id != f"exploration-cohort-{expected}":
            raise ValueError("exploration cohort ID mismatch")
        return self


class ExplorationAppearanceLink(BaseModel):
    """The delivered digest row an exploration selection actually became."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: NonBlank
    household_ref: NonBlank
    appearance_ref: NonBlank
    linked_at: AwareDatetime


class DigestSelectionReceipt(BaseModel):
    """What the store returns when a digest draft and its cohort commit together."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    render_ref: NonBlank
    cohort: ExplorationCohort


def build_exploration_cohort(**values: object) -> ExplorationCohort:
    payload = dict(values)
    # ``sealed_at`` is audit metadata, not identity: two digests selected from the same
    # pool by the same seed are the same cohort whichever second they were written in. It
    # is therefore excluded from the hash on *both* sides — here and in the validator —
    # and has to be removed rather than merely left unfilled, because the caller supplies
    # it.
    checksum = learning_checksum(
        _without(
            _checksummable(
                ExplorationCohort, payload, "cohort_id", "content_checksum", "sealed_at"
            ),
            "sealed_at",
        )
    )
    payload["content_checksum"] = checksum
    payload["cohort_id"] = f"exploration-cohort-{checksum}"
    return ExplorationCohort.model_validate(payload)


# ---------------------------------------------------------------------------------------
# Outcome batches, guards, and refusals
# ---------------------------------------------------------------------------------------


class TrainingGuard(StrEnum):
    """Every guard is evaluated on every attempt; none of them is optional."""

    minimum_sample_size = "minimum_sample_size"
    minimum_per_class = "minimum_per_class"
    class_balance = "class_balance"
    temporal_validity = "temporal_validity"
    label_completeness = "label_completeness"
    source_completeness = "source_completeness"


class GuardEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    guard: TrainingGuard
    satisfied: bool
    observed: NonBlank
    required: NonBlank
    detail: str = ""

    @model_validator(mode="after")
    def _failures_say_why(self) -> GuardEvaluation:
        if not self.satisfied and not self.detail:
            raise ValueError("a failed training guard must say what it saw")
        return self


class OutcomeBatchSpec(BaseModel):
    """Immutable, checksummed declaration of what a training batch may consume."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_spec_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    window_start: AwareDatetime
    window_end: AwareDatetime
    label_classes: tuple[BehaviorClass, ...]
    min_sample_size: int = Field(ge=1)
    min_per_class: int = Field(ge=1)
    class_balance_min: float = Field(ge=0.0, le=1.0)
    class_balance_max: float = Field(ge=0.0, le=1.0)
    #: Not switches. A batch that reads incomplete labels or unattributed sources is not a
    #: batch this system will train on, so there is nothing here to turn off.
    require_label_completeness: Literal[True] = True
    require_source_completeness: Literal[True] = True
    content_checksum: Checksum

    @model_validator(mode="after")
    def _frozen_shape(self) -> OutcomeBatchSpec:
        if not _scope_origin_valid(self.evidence_scope, self.origin_class):
            raise ValueError("outcome batch evidence scope/origin class is invalid")
        if self.window_end <= self.window_start:
            raise ValueError("an outcome window must end after it opens")
        if len(self.label_classes) < 2:
            raise ValueError("a training batch separates at least two label classes")
        if len(set(self.label_classes)) != len(self.label_classes):
            raise ValueError("admitted label classes must be unique")
        if self.class_balance_min > self.class_balance_max:
            raise ValueError("class balance bounds are ordered")
        expected = learning_checksum(
            _without(self.model_dump(mode="json"), "batch_spec_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("outcome batch spec content checksum mismatch")
        if self.batch_spec_id != f"outcome-batch-spec-{expected}":
            raise ValueError("outcome batch spec ID mismatch")
        return self


class TrainingFeature(BaseModel):
    """One feature value, carrying whether research contributed it (F3.13 discipline)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: NonBlank
    value: float
    research_contributed: bool


class TrainingExample(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    household_ref: NonBlank
    label: BehaviorClass
    label_time: AwareDatetime
    transition_ref: NonBlank
    appearance_ref: NonBlank
    features: tuple[TrainingFeature, ...] = ()

    @model_validator(mode="after")
    def _named_once(self) -> TrainingExample:
        names = [row.name for row in self.features]
        if len(names) != len(set(names)):
            raise ValueError("a training example names each feature once")
        return self


def _guard_coverage(guards: tuple[GuardEvaluation, ...]) -> None:
    seen = [row.guard for row in guards]
    if len(set(seen)) != len(seen):
        raise ValueError("each training guard is evaluated once")
    if set(seen) != set(TrainingGuard):
        raise ValueError("every training guard is evaluated on every attempt")


class TrainingBatch(BaseModel):
    """A batch exists only when every guard passed. There is no partial batch."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: NonBlank
    spec_ref: Checksum
    engine_version: NonBlank = LEARNING_ENGINE_VERSION
    assembled_at: AwareDatetime
    examples: tuple[TrainingExample, ...]
    guards: tuple[GuardEvaluation, ...]
    content_checksum: Checksum

    @model_validator(mode="after")
    def _all_guards_passed(self) -> TrainingBatch:
        _guard_coverage(self.guards)
        if any(not row.satisfied for row in self.guards):
            raise ValueError("a training batch cannot exist with a failed guard")
        households = [row.household_ref for row in self.examples]
        if len(set(households)) != len(households):
            raise ValueError("a training batch admits each household once")
        expected = learning_checksum(
            _without(self.model_dump(mode="json"), "batch_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("training batch content checksum mismatch")
        if self.batch_id != f"training-batch-{expected}":
            raise ValueError("training batch ID mismatch")
        return self

    def label_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self.examples:
            counts[row.label.value] = counts.get(row.label.value, 0) + 1
        return counts


class TrainingRefusal(BaseModel):
    """A refusal is a normal recorded outcome — durable, typed, and complete.

    ``failed_guards`` is derived from ``guards`` by the validator rather than supplied, so
    a refusal cannot under-report which rails it broke.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    refusal_id: NonBlank
    spec_ref: Checksum
    engine_version: NonBlank = LEARNING_ENGINE_VERSION
    refused_at: AwareDatetime
    guards: tuple[GuardEvaluation, ...]
    failed_guards: tuple[TrainingGuard, ...]
    sample_size: int = Field(default=0, ge=0)
    content_checksum: Checksum

    @model_validator(mode="after")
    def _names_every_failure(self) -> TrainingRefusal:
        _guard_coverage(self.guards)
        failed = tuple(
            sorted(
                (row.guard for row in self.guards if not row.satisfied),
                key=lambda guard: guard.value,
            )
        )
        if not failed:
            raise ValueError("a refusal names at least one failed guard")
        if self.failed_guards != failed:
            raise ValueError("a refusal must name every failed guard, and only those")
        expected = learning_checksum(
            _without(self.model_dump(mode="json"), "refusal_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("training refusal content checksum mismatch")
        if self.refusal_id != f"training-refusal-{expected}":
            raise ValueError("training refusal ID mismatch")
        return self


class TrainingLease(BaseModel):
    """One training attempt per spec at a time; both terminal states are durable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    spec_ref: Checksum
    claim_token: Checksum
    owner: NonBlank
    claimed_at: AwareDatetime
    expires_at: AwareDatetime
    attempt: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _ordered(self) -> TrainingLease:
        if self.expires_at <= self.claimed_at:
            raise ValueError("a training lease expires after it is claimed")
        return self


def build_outcome_batch_spec(**values: object) -> OutcomeBatchSpec:
    payload = dict(values)
    checksum = learning_checksum(
        _checksummable(OutcomeBatchSpec, payload, "batch_spec_id", "content_checksum")
    )
    payload["content_checksum"] = checksum
    payload["batch_spec_id"] = f"outcome-batch-spec-{checksum}"
    return OutcomeBatchSpec.model_validate(payload)


def build_training_batch(**values: object) -> TrainingBatch:
    payload = dict(values)
    checksum = learning_checksum(
        _checksummable(TrainingBatch, payload, "batch_id", "content_checksum")
    )
    payload["content_checksum"] = checksum
    payload["batch_id"] = f"training-batch-{checksum}"
    return TrainingBatch.model_validate(payload)


def build_training_refusal(**values: object) -> TrainingRefusal:
    payload = dict(values)
    guards: tuple[GuardEvaluation, ...] = tuple(payload.get("guards", ()))  # type: ignore[arg-type]
    payload["failed_guards"] = tuple(
        sorted((row.guard for row in guards if not row.satisfied), key=lambda guard: guard.value)
    )
    checksum = learning_checksum(
        _checksummable(TrainingRefusal, payload, "refusal_id", "content_checksum")
    )
    payload["content_checksum"] = checksum
    payload["refusal_id"] = f"training-refusal-{checksum}"
    return TrainingRefusal.model_validate(payload)


# ---------------------------------------------------------------------------------------
# Candidates, shadow comparison, and the model version ledger
# ---------------------------------------------------------------------------------------


class LearningCandidateKind(StrEnum):
    heuristic_weights = "heuristic_weights"
    archetype = "archetype"
    #: F4.7's answer to an unstable clustering: blend toward the scorecard, do not force
    #: an archetype the data would not support.
    scorecard_blend = "scorecard_blend"
    regularized_linear = "regularized_linear"
    rank_baseline = "rank_baseline"
    discrete_time_hazard = "discrete_time_hazard"


class ClusterStability(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    k: int = Field(ge=2, le=12)
    silhouette: float = Field(ge=-1.0, le=1.0)
    bootstrap_stability: float = Field(ge=0.0, le=1.0)
    stable: bool


class MissingFeatureProjection(StrEnum):
    """Recorded interpretation of an absent feature at scoring time."""

    training_mean = "training_mean"
    observed_rank_renormalized = "observed_rank_renormalized"


class ModelFeatureParameter(BaseModel):
    """One fitted feature's executable transform and provenance class."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    name: NonBlank
    center: float
    scale: float = Field(gt=0.0)
    rank_reference_values: tuple[float, ...] = ()
    research_contributed: bool

    @model_validator(mode="after")
    def _ordered_reference_values(self) -> ModelFeatureParameter:
        if tuple(sorted(self.rank_reference_values)) != self.rank_reference_values:
            raise ValueError("rank reference values must be ordered")
        return self


class ModelFamilyParameters(BaseModel):
    """Typed executable parameters for fitted model families.

    The enclosing payload omits this block when it is absent. Historical payload JSON and
    checksums therefore remain byte-identical, while a new fitted family cannot be confused
    with the legacy weighted scorecard.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    schema_version: Literal["learning-family-v1"] = "learning-family-v1"
    kind: Literal[
        LearningCandidateKind.regularized_linear,
        LearningCandidateKind.rank_baseline,
    ]
    missing_feature_projection: MissingFeatureProjection
    intercept: float
    fallback_score: float = Field(ge=0.0, le=1.0)
    features: tuple[ModelFeatureParameter, ...]

    @model_validator(mode="after")
    def _family_shape(self) -> ModelFamilyParameters:
        names = tuple(row.name for row in self.features)
        if names != tuple(sorted(names)) or len(names) != len(set(names)):
            raise ValueError("model feature parameters must be unique and ordered")
        has_ranks = any(row.rank_reference_values for row in self.features)
        if self.kind is LearningCandidateKind.regularized_linear:
            if self.missing_feature_projection is not MissingFeatureProjection.training_mean:
                raise ValueError(
                    "regularized linear models project missing features to training means"
                )
            if has_ranks:
                raise ValueError("regularized linear models do not carry rank references")
        else:
            if (
                self.missing_feature_projection
                is not MissingFeatureProjection.observed_rank_renormalized
            ):
                raise ValueError("rank baselines renormalize over observed feature ranks")
            if any(not row.rank_reference_values for row in self.features):
                raise ValueError("rank baseline features carry their empirical reference values")
        return self


class ModelPayload(BaseModel):
    """The exact numbers production scoring runs on.

    Content-addressed and immutable, which is what makes rollback bit-for-bit: restoring a
    version restores this document, not a re-derivation of it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    label: NonBlank
    weights: dict[NonBlank, float] = Field(default_factory=dict)
    tier_thresholds: dict[NonBlank, float] = Field(default_factory=dict)
    archetype: CandidateArchetype | None = None
    blend_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    parameters: ModelFamilyParameters | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _unambiguous_family(self) -> ModelPayload:
        if self.parameters is not None and (
            self.archetype is not None or self.blend_weight is not None
        ):
            raise ValueError("fitted-family parameters cannot carry archetype or blend fields")
        return self


def model_payload_checksum(payload: ModelPayload) -> str:
    return learning_checksum(payload.model_dump(mode="json"))


#: The heuristic the system ships with. Nothing promotes it and nothing trains it; it is
#: the answer before the first promotion and the target of the last rollback.
PRODUCTION_HEURISTIC_PAYLOAD = ModelPayload(label=PRODUCTION_HEURISTIC_VERSION)
PRODUCTION_HEURISTIC_CHECKSUM = model_payload_checksum(PRODUCTION_HEURISTIC_PAYLOAD)


class LearningCandidateVersion(BaseModel):
    """A trained candidate. ``promoted`` is a literal, not a default to be flipped.

    Phase 8.4's :class:`~mip_contracts.backtest.CandidateModelVersion` is the same idea for
    a backtest-tuned candidate; this is its training-batch sibling, and the two share
    :class:`~mip_contracts.backtest.CandidateArchetype`, ``MetricValue`` and the canonical
    checksum rules. They are separate models because their identities differ: a backtest
    candidate is identified by (run, cohort, variant), a learning candidate by its training
    batch and its payload.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_version_id: NonBlank
    training_batch_ref: Checksum
    kind: LearningCandidateKind
    engine_version: NonBlank = LEARNING_ENGINE_VERSION
    payload: ModelPayload
    payload_checksum: Checksum
    metrics: tuple[MetricValue, ...] = ()
    stability: ClusterStability | None = None
    #: Research-derived features stay separable in every candidate: the flag rides on each
    #: feature, and a candidate that lost the distinction is refused here.
    research_separable: Literal[True] = True
    promoted: Literal[False] = False
    created_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _identity_and_shape(self) -> LearningCandidateVersion:
        if self.payload_checksum != model_payload_checksum(self.payload):
            raise ValueError("candidate payload checksum mismatch")
        if self.kind is LearningCandidateKind.archetype and self.payload.archetype is None:
            raise ValueError("an archetype candidate carries its archetype")
        if self.kind is LearningCandidateKind.scorecard_blend and self.payload.blend_weight is None:
            raise ValueError("a scorecard-blend candidate carries its blend weight")
        if self.kind is LearningCandidateKind.archetype and (
            self.stability is None or not self.stability.stable
        ):
            raise ValueError("an unstable clustering cannot become an archetype candidate")
        fitted_kinds = {
            LearningCandidateKind.regularized_linear,
            LearningCandidateKind.rank_baseline,
        }
        if self.kind in fitted_kinds:
            if self.payload.parameters is None or self.payload.parameters.kind is not self.kind:
                raise ValueError("a fitted candidate carries matching executable parameters")
            parameter_names = {row.name for row in self.payload.parameters.features}
            if set(self.payload.weights) != parameter_names:
                raise ValueError(
                    "fitted candidate weights must match its ordered feature parameters"
                )
        elif self.payload.parameters is not None:
            raise ValueError("legacy candidate kinds cannot carry fitted-family parameters")
        if self.kind is LearningCandidateKind.discrete_time_hazard:
            raise ValueError(
                "discrete_time_hazard is unavailable until executable exposure and censoring "
                "parameters are supplied"
            )
        names = [row.name for row in self.metrics]
        if len(names) != len(set(names)):
            raise ValueError("a candidate reports each metric once")
        expected = learning_checksum(
            _without(self.model_dump(mode="json"), "candidate_version_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("learning candidate content checksum mismatch")
        if self.candidate_version_id != f"learning-candidate-{expected}":
            raise ValueError("learning candidate version ID mismatch")
        return self


def build_learning_candidate(**values: object) -> LearningCandidateVersion:
    payload = dict(values)
    payload["promoted"] = False
    model = payload.get("payload")
    if isinstance(model, ModelPayload):
        payload["payload_checksum"] = model_payload_checksum(model)
    checksum = learning_checksum(
        _checksummable(
            LearningCandidateVersion, payload, "candidate_version_id", "content_checksum"
        )
    )
    payload["content_checksum"] = checksum
    payload["candidate_version_id"] = f"learning-candidate-{checksum}"
    return LearningCandidateVersion.model_validate(payload)


class ShadowComparisonRow(BaseModel):
    """A candidate scoring a shadow copy. No production reader consumes these rows."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_ref: Checksum
    cohort_ref: NonBlank
    household_ref: NonBlank
    production_version: NonBlank
    candidate_version: NonBlank
    production_score: float
    candidate_score: float
    delta: float
    production_rank: int = Field(ge=1)
    candidate_rank: int = Field(ge=1)
    rank_churn: int = Field(ge=0)
    production_tier: NonBlank
    candidate_tier: NonBlank
    tier_migrated: bool
    computed_at: AwareDatetime

    @model_validator(mode="after")
    def _derived_fields_agree(self) -> ShadowComparisonRow:
        if round(self.delta, 9) != round(self.candidate_score - self.production_score, 9):
            raise ValueError("shadow delta must equal candidate minus production")
        if self.rank_churn != abs(self.candidate_rank - self.production_rank):
            raise ValueError("shadow rank churn must equal the absolute rank movement")
        if self.tier_migrated != (self.production_tier != self.candidate_tier):
            raise ValueError("shadow tier migration must agree with the tiers recorded")
        return self


class ModelPromotionKind(StrEnum):
    promotion = "promotion"
    rollback = "rollback"


class ModelPromotionEvent(BaseModel):
    """The only way the production model version changes.

    The event carries the full payload it installs, so a rollback restores the exact prior
    document rather than re-deriving it from a training batch that may no longer be
    reproducible.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: NonBlank
    sequence: int = Field(ge=1)
    kind: ModelPromotionKind
    actor: NonBlank
    confirmation: NonBlank
    prior_version_checksum: Checksum
    new_version_checksum: Checksum
    new_payload: ModelPayload
    candidate_ref: Checksum | None = None
    backtest_before_ref: NonBlank | None = None
    backtest_after_ref: NonBlank | None = None
    shadow_ref: NonBlank | None = None
    reverts_event_id: NonBlank | None = None
    #: S7 retires the attended-only path while preserving historical CLI documents.
    caller_context: Literal[
        "cli.model.promote",
        "cli.model.rollback",
        "service.adoption.promote",
        "service.adoption.rollback",
    ]
    recorded_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _evidence_and_identity(self) -> ModelPromotionEvent:
        if self.prior_version_checksum == self.new_version_checksum:
            raise ValueError("a promotion event must change the production version")
        if self.new_version_checksum != model_payload_checksum(self.new_payload):
            raise ValueError("a promotion event must carry the payload it installs")
        if self.kind is ModelPromotionKind.promotion:
            if self.caller_context not in {"cli.model.promote", "service.adoption.promote"}:
                raise ValueError("promotion requires a promotion caller context")
            if not (self.candidate_ref and self.backtest_before_ref and self.backtest_after_ref):
                raise ValueError(
                    "promotion requires a candidate checksum and both backtest references"
                )
            if self.reverts_event_id is not None:
                raise ValueError("a promotion does not revert an event")
        else:
            if self.caller_context not in {"cli.model.rollback", "service.adoption.rollback"}:
                raise ValueError("rollback requires a rollback caller context")
            if self.reverts_event_id is None:
                raise ValueError("a rollback names the event it reverses")
            if self.candidate_ref is not None:
                raise ValueError("a rollback restores a version rather than promoting one")
        expected = learning_checksum(
            _without(self.model_dump(mode="json"), "event_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("model promotion event content checksum mismatch")
        if self.event_id != f"model-promotion-{expected}":
            raise ValueError("model promotion event ID mismatch")
        return self


def build_model_promotion_event(**values: object) -> ModelPromotionEvent:
    payload = dict(values)
    model = payload.get("new_payload")
    if isinstance(model, ModelPayload):
        payload["new_version_checksum"] = model_payload_checksum(model)
    checksum = learning_checksum(
        _checksummable(ModelPromotionEvent, payload, "event_id", "content_checksum")
    )
    payload["content_checksum"] = checksum
    payload["event_id"] = f"model-promotion-{checksum}"
    return ModelPromotionEvent.model_validate(payload)


class ActiveModelVersion(BaseModel):
    """What production scoring resolves to. Configuration alone cannot produce this."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version_checksum: Checksum
    payload: ModelPayload
    promoted_by_event_id: NonBlank | None = None
    sequence: int = Field(default=0, ge=0)


def active_model_version(events: tuple[ModelPromotionEvent, ...]) -> ActiveModelVersion:
    """Resolve the live version from the event log — one version, atomically.

    There is no state in which two versions are live: the answer is the highest recorded
    sequence, and the store refuses a gap or a duplicate.
    """
    if not events:
        return ActiveModelVersion(
            version_checksum=PRODUCTION_HEURISTIC_CHECKSUM,
            payload=PRODUCTION_HEURISTIC_PAYLOAD,
        )
    latest = max(events, key=lambda row: row.sequence)
    return ActiveModelVersion(
        version_checksum=latest.new_version_checksum,
        payload=latest.new_payload,
        promoted_by_event_id=latest.event_id,
        sequence=latest.sequence,
    )


class ModelPromotionRefused(Exception):
    """Compare-and-set loss, missing evidence, or a caller that is not the attended CLI."""


# ---------------------------------------------------------------------------------------
# Store seams
# ---------------------------------------------------------------------------------------


@runtime_checkable
class ExplorationStore(Protocol):
    def create_digest_draft(
        self, doc: RenderDoc, plan: ExplorationPlan, *, actor: str = "assembler"
    ) -> DigestSelectionReceipt: ...
    def exploration_cohort(self, cohort_id: str) -> ExplorationCohort | None: ...
    def exploration_cohort_for_render(self, render_ref: str) -> ExplorationCohort | None: ...
    def record_exploration_appearances(
        self, cohort_id: str, links: tuple[ExplorationAppearanceLink, ...]
    ) -> None: ...
    def exploration_appearances(self, cohort_id: str) -> tuple[ExplorationAppearanceLink, ...]: ...


@runtime_checkable
class TrainingStore(Protocol):
    def put_outcome_batch_spec(self, spec: OutcomeBatchSpec) -> OutcomeBatchSpec: ...
    def outcome_batch_spec(self, batch_spec_id: str) -> OutcomeBatchSpec | None: ...
    def claim_training_run(self, lease: TrainingLease) -> TrainingLease | None: ...
    def complete_training_batch(self, batch: TrainingBatch, claim_token: str) -> TrainingBatch: ...
    def record_training_refusal(
        self, refusal: TrainingRefusal, claim_token: str
    ) -> TrainingRefusal: ...
    def training_batch(self, batch_id: str) -> TrainingBatch | None: ...
    def training_batch_by_ref(self, batch_ref: str) -> TrainingBatch | None: ...
    def training_refusals(self, spec_ref: str) -> tuple[TrainingRefusal, ...]: ...
    def put_learning_candidate(
        self, candidate: LearningCandidateVersion
    ) -> LearningCandidateVersion: ...
    def learning_candidate(self, version_id: str) -> LearningCandidateVersion | None: ...
    def learning_candidates_for_batch(
        self, batch_id: str
    ) -> tuple[LearningCandidateVersion, ...]: ...
    def record_shadow_comparison(self, rows: tuple[ShadowComparisonRow, ...]) -> None: ...
    def shadow_comparisons(self, candidate_ref: str) -> tuple[ShadowComparisonRow, ...]: ...


@runtime_checkable
class ModelVersionStore(Protocol):
    def append_model_promotion(
        self, event: ModelPromotionEvent, *, expected_current: str
    ) -> ModelPromotionEvent: ...
    def model_promotion_events(self) -> tuple[ModelPromotionEvent, ...]: ...
    def active_model_version(self) -> ActiveModelVersion: ...


@runtime_checkable
class LearningStore(ExplorationStore, TrainingStore, ModelVersionStore, Protocol):
    pass


__all__ = [
    "LEARNING_ENGINE_VERSION",
    "PRODUCTION_HEURISTIC_CHECKSUM",
    "PRODUCTION_HEURISTIC_PAYLOAD",
    "PRODUCTION_HEURISTIC_VERSION",
    "ActiveModelVersion",
    "ClusterStability",
    "DigestRowLabel",
    "DigestRowLabelRow",
    "DigestSelectionReceipt",
    "ExplorationAppearanceLink",
    "ExplorationCohort",
    "ExplorationExclusion",
    "ExplorationExclusionReason",
    "ExplorationPlan",
    "ExplorationSelection",
    "ExplorationSelectionReason",
    "ExplorationStore",
    "GuardEvaluation",
    "LearningCandidateKind",
    "LearningCandidateVersion",
    "LearningStore",
    "MissingFeatureProjection",
    "ModelFamilyParameters",
    "ModelFeatureParameter",
    "ModelPayload",
    "ModelPromotionEvent",
    "ModelPromotionKind",
    "ModelPromotionRefused",
    "ModelVersionStore",
    "OutcomeBatchSpec",
    "ShadowComparisonRow",
    "TrainingBatch",
    "TrainingExample",
    "TrainingFeature",
    "TrainingGuard",
    "TrainingLease",
    "TrainingRefusal",
    "TrainingStore",
    "active_model_version",
    "build_exploration_cohort",
    "build_learning_candidate",
    "build_model_promotion_event",
    "build_outcome_batch_spec",
    "build_training_batch",
    "build_training_refusal",
    "learning_checksum",
    "model_payload_checksum",
]
