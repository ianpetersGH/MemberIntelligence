"""Frozen contracts for the Phase 8.4 historical backtest engine.

Everything here is closed: an unknown label is an exclusion with a named reason, never a
coerced negative; an automatic candidate model version is structurally unpromoted; and a
report's origin class is part of its identity, so a synthetic run cannot be relabelled into
club evidence after the fact.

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

from .first_party import OriginClass
from .source_chassis import EvidenceScope, canonical_json
from .timeutil import require_aware

Checksum = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
NonBlank = Annotated[str, Field(min_length=1)]

#: Stamped into every run identity. Bumping it invalidates recorded run receipts, which is
#: the point: a metric produced by different mechanics is a different number.
BACKTEST_ENGINE_VERSION = "backtest-engine-8.4.0"


class BacktestLabelClass(StrEnum):
    post_private_joiner = "post_private_joiner"
    pitched_and_declined = "pitched_and_declined"
    general_pool = "general_pool"


class LabelExclusionReason(StrEnum):
    unknown_label = "unknown_label"
    label_time_missing = "label_time_missing"
    label_source_incomplete = "label_source_incomplete"
    label_after_window = "label_after_window"
    subject_unresolvable = "subject_unresolvable"


class BacktestVariant(StrEnum):
    #: The only variant permitted to support an out-of-time claim.
    research_free = "research_free"
    #: Explicitly in-sample: the research corpus knows the post-cutoff years.
    research_inclusive = "research_inclusive"


class BacktestRunState(StrEnum):
    running = "running"
    complete = "complete"
    failed = "failed"


def backtest_checksum(document: object) -> str:
    """Canonical-JSON SHA-256 over a JSON-ready document."""
    return hashlib.sha256(canonical_json(to_jsonable_python(document)).encode()).hexdigest()


def _without(document: dict[str, object], *keys: str) -> dict[str, object]:
    return {key: value for key, value in document.items() if key not in keys}


def _scope_origin_valid(scope: EvidenceScope, origin: OriginClass) -> bool:
    """The Phase 8.3 class matrix, restated once and reused."""
    if origin in {OriginClass.synthetic, OriginClass.recorded_fixture}:
        return scope is EvidenceScope.fixture
    return scope in {EvidenceScope.shadow, EvidenceScope.production}


class SourceCompletenessDeclaration(BaseModel):
    """An exact statement about what a source is known to cover for one label class.

    Absence of a declaration is not "complete by default" — the label assembler refuses to
    read a label class it has no declaration for.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    declaration_ref: NonBlank
    source_id: NonBlank
    label_class: BacktestLabelClass
    window_start: AwareDatetime
    window_end: AwareDatetime
    complete: bool

    @model_validator(mode="after")
    def _ordered_window(self) -> SourceCompletenessDeclaration:
        if self.window_end <= self.window_start:
            raise ValueError("a completeness window must end after it starts")
        return self


class BacktestFeatureBinding(BaseModel):
    """Versioned canonical-event-kind to slot mapping used by snapshot materialization.

    An empty map is legal and means "no structured features": the engine then scores
    UNKNOWN-only snapshots rather than inventing a feature from a vendor field nobody
    approved. Outcome-bearing event kinds are refused here by name, so a label can never
    be bound as a feature.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    binding_version: NonBlank
    #: canonical event kind -> slot name, both closed vocabularies.
    slot_map: dict[NonBlank, NonBlank] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _closed_and_outcome_free(self) -> BacktestFeatureBinding:
        from .first_party import CanonicalEventKind
        from .slots import DEFAULT_SLOT_INVENTORY

        known_kinds = {kind.value for kind in CanonicalEventKind}
        known_slots = {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}
        unknown_kinds = set(self.slot_map) - known_kinds
        if unknown_kinds:
            raise ValueError("unknown canonical event kinds: " + ", ".join(sorted(unknown_kinds)))
        unknown_slots = set(self.slot_map.values()) - known_slots
        if unknown_slots:
            raise ValueError("unknown feature slot names: " + ", ".join(sorted(unknown_slots)))
        outcome_kinds = set(self.slot_map) & OUTCOME_EVENT_KINDS
        if outcome_kinds:
            raise ValueError(
                "outcome-bearing event kinds cannot be bound as features: "
                + ", ".join(sorted(outcome_kinds))
            )
        return self


#: Event kinds that carry outcome state. Feature assembly never reads these; label
#: assembly reads them and nothing else.
OUTCOME_EVENT_KINDS: frozenset[str] = frozenset({"crm_pipeline"})


class BacktestCohortSpec(BaseModel):
    """The immutable, checksummed definition of one backtest population."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    feature_source_ids: tuple[NonBlank, ...]
    label_source_ids: tuple[NonBlank, ...]
    cutoff_at: AwareDatetime
    label_window_start: AwareDatetime
    label_window_end: AwareDatetime
    label_classes: tuple[BacktestLabelClass, ...]
    #: canonical pipeline class -> admitted label class. Anything absent is unknown_label.
    label_state_map: dict[NonBlank, BacktestLabelClass]
    completeness: tuple[SourceCompletenessDeclaration, ...]
    feature_binding: BacktestFeatureBinding
    seed: NonBlank
    bootstrap_resamples: int = Field(ge=1, le=10_000)
    top_k: int = Field(ge=1, le=1_000)
    content_checksum: Checksum

    @model_validator(mode="after")
    def _frozen_shape(self) -> BacktestCohortSpec:
        if not _scope_origin_valid(self.evidence_scope, self.origin_class):
            raise ValueError("backtest cohort evidence scope/origin class is invalid")
        if not self.feature_source_ids or not self.label_source_ids:
            raise ValueError("a cohort needs at least one feature source and one label source")
        if self.label_window_start < self.cutoff_at:
            raise ValueError("the label window cannot open before the cutoff")
        if self.label_window_end <= self.label_window_start:
            raise ValueError("the label window must end after it opens")
        if BacktestLabelClass.general_pool not in self.label_classes:
            raise ValueError("every cohort admits the general pool as its comparison base")
        if len(set(self.label_classes)) != len(self.label_classes):
            raise ValueError("admitted label classes must be unique")
        declared = {(row.source_id, row.label_class) for row in self.completeness if row.source_id}
        for label_class in self.label_classes:
            if label_class is BacktestLabelClass.general_pool:
                continue
            if not any((source_id, label_class) in declared for source_id in self.label_source_ids):
                raise ValueError(
                    f"label class {label_class.value} has no source completeness declaration"
                )
        mapped = set(self.label_state_map.values())
        if not mapped <= set(self.label_classes):
            raise ValueError("label state map targets a class the cohort does not admit")
        expected = backtest_checksum(
            _without(self.model_dump(mode="json"), "cohort_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("backtest cohort content checksum mismatch")
        if self.cohort_id != f"backtest-cohort-{expected}":
            raise ValueError("backtest cohort ID mismatch")
        return self

    def declaration_for(
        self, source_id: str, label_class: BacktestLabelClass
    ) -> SourceCompletenessDeclaration | None:
        for row in self.completeness:
            if row.source_id == source_id and row.label_class is label_class:
                return row
        return None


class BacktestLabelRecord(BaseModel):
    """One subject's admitted label, with the exact source revision it rests on."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: NonBlank
    household_ref: NonBlank
    subject_node_id: NonBlank
    label_class: BacktestLabelClass
    label_time: AwareDatetime
    #: An exact source/canonical-revision reference, never free text.
    label_source_ref: NonBlank
    completeness_ref: NonBlank

    @model_validator(mode="after")
    def _exact_reference(self) -> BacktestLabelRecord:
        if not self.label_source_ref.startswith("first-party-revision-"):
            raise ValueError("a label must name an exact canonical revision")
        return self


class BacktestLabelExclusion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: NonBlank
    subject_ref: NonBlank
    reason: LabelExclusionReason
    detail: str = ""


class AsOfSnapshotManifest(BaseModel):
    """Exactly what the cutoff admitted, and exactly what it refused."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: NonBlank
    cutoff_at: AwareDatetime
    household_refs: tuple[NonBlank, ...]
    revision_ids: tuple[NonBlank, ...]
    fact_ids: tuple[NonBlank, ...]
    slot_ids: tuple[NonBlank, ...]
    mapping_approval_refs: tuple[NonBlank, ...]
    completeness_refs: tuple[NonBlank, ...]
    exclusion_counts: dict[NonBlank, int] = Field(default_factory=dict)
    content_checksum: Checksum

    @model_validator(mode="after")
    def _sorted_and_checksummed(self) -> AsOfSnapshotManifest:
        for name in (
            "household_refs",
            "revision_ids",
            "fact_ids",
            "slot_ids",
            "mapping_approval_refs",
            "completeness_refs",
        ):
            values = getattr(self, name)
            if list(values) != sorted(set(values)):
                raise ValueError(f"snapshot manifest {name} must be sorted and unique")
        if any(count < 0 for count in self.exclusion_counts.values()):
            raise ValueError("snapshot exclusion counts cannot be negative")
        expected = backtest_checksum(_without(self.model_dump(mode="json"), "content_checksum"))
        if self.content_checksum != expected:
            raise ValueError("snapshot manifest checksum mismatch")
        return self


class ConfidenceInterval(BaseModel):
    """A seeded, recorded bootstrap interval. Reruns are bit-reproducible."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    low: float
    high: float
    resamples: int = Field(ge=1)
    seed: NonBlank

    @model_validator(mode="after")
    def _ordered(self) -> ConfidenceInterval:
        if self.high < self.low:
            raise ValueError("a confidence interval cannot end below where it starts")
        return self


class MetricValue(BaseModel):
    """One reported metric. ``supportable`` false means the cohort could not support it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: NonBlank
    value: float | None = None
    interval: ConfidenceInterval | None = None
    supportable: bool = True
    note: str = ""

    @model_validator(mode="after")
    def _honest_shape(self) -> MetricValue:
        if self.name == "accuracy":
            raise ValueError("raw accuracy is never reported (Tech §7)")
        if not self.supportable:
            if self.value is not None or self.interval is not None:
                raise ValueError("an unsupportable metric carries no number")
            if not self.note:
                raise ValueError("an unsupportable metric must say why")
        return self


class BacktestMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    variant: BacktestVariant
    cohort_size: int = Field(ge=0)
    joiner_count: int = Field(ge=0)
    declined_count: int = Field(ge=0)
    general_pool_count: int = Field(ge=0)
    identity_hold_count: int = Field(ge=0)
    values: tuple[MetricValue, ...]
    per_source_fill_rate: dict[NonBlank, float] = Field(default_factory=dict)
    tier_calibration: dict[NonBlank, float] = Field(default_factory=dict)
    measured_cost_usd: float = Field(default=0.0, ge=0.0)

    @model_validator(mode="after")
    def _named_once(self) -> BacktestMetrics:
        names = [row.name for row in self.values]
        if len(names) != len(set(names)):
            raise ValueError("a metric name is reported at most once per variant")
        if not min(self.per_source_fill_rate.values(), default=0.0) >= 0.0:
            raise ValueError("fill rates are proportions")
        if max(self.per_source_fill_rate.values(), default=0.0) > 1.0:
            raise ValueError("fill rates are proportions")
        return self

    def value(self, name: str) -> MetricValue | None:
        for row in self.values:
            if row.name == name:
                return row
        return None


class BacktestVariantResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: NonBlank
    variant: BacktestVariant
    metrics: BacktestMetrics
    scored_household_count: int = Field(ge=0)
    excluded_slot_count: int = Field(ge=0)
    content_checksum: Checksum

    @model_validator(mode="after")
    def _checksum(self) -> BacktestVariantResult:
        if self.metrics.variant is not self.variant:
            raise ValueError("variant result and metrics disagree about the variant")
        expected = backtest_checksum(_without(self.model_dump(mode="json"), "content_checksum"))
        if self.content_checksum != expected:
            raise ValueError("backtest variant result checksum mismatch")
        return self


class CandidateArchetype(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    k: int = Field(ge=2, le=12)
    silhouette: float = Field(ge=-1.0, le=1.0)
    bootstrap_stability: float = Field(ge=0.0, le=1.0)
    centroids: tuple[tuple[float, ...], ...]


class CandidateModelVersion(BaseModel):
    """A tuned candidate. There is no promotion field, and no promotion API exists.

    Phase 8.7 owns the only operator promotion surface. The literal below is not a default
    an operator can flip: ``promoted`` can only ever be ``False``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_version_id: NonBlank
    run_id: NonBlank
    cohort_id: NonBlank
    cutoff_at: AwareDatetime
    variant: BacktestVariant
    engine_version: NonBlank
    tier_thresholds: dict[NonBlank, float]
    archetype: CandidateArchetype | None = None
    cross_validated_folds: int = Field(ge=0)
    promoted: Literal[False] = False
    content_checksum: Checksum

    @model_validator(mode="after")
    def _checksum_and_variant(self) -> CandidateModelVersion:
        if self.variant is not BacktestVariant.research_free:
            raise ValueError("only the research-free variant may tune an out-of-time candidate")
        expected = backtest_checksum(
            _without(self.model_dump(mode="json"), "candidate_version_id", "content_checksum")
        )
        if self.content_checksum != expected:
            raise ValueError("candidate model version checksum mismatch")
        if self.candidate_version_id != f"backtest-candidate-{expected}":
            raise ValueError("candidate model version ID mismatch")
        return self


class BacktestRunKey(BaseModel):
    """Run identity: cohort, snapshot, engine, variant set, and seed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_checksum: Checksum
    snapshot_checksum: Checksum
    engine_version: NonBlank
    variants: tuple[BacktestVariant, ...]
    seed: NonBlank

    @model_validator(mode="after")
    def _ordered_variants(self) -> BacktestRunKey:
        if not self.variants:
            raise ValueError("a backtest run needs at least one variant")
        if len(set(self.variants)) != len(self.variants):
            raise ValueError("a backtest run names each variant once")
        if list(self.variants) != sorted(self.variants, key=lambda row: row.value):
            raise ValueError("backtest run variants are recorded in canonical order")
        return self


def backtest_run_id(key: BacktestRunKey) -> str:
    return f"backtest-run-{backtest_checksum(key.model_dump(mode='json'))}"


class BacktestRunReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: NonBlank
    key: BacktestRunKey
    state: BacktestRunState
    claim_token: Checksum | None = None
    attempt: int = Field(default=1, ge=1)
    lease_expires_at: AwareDatetime | None = None
    started_at: AwareDatetime
    completed_at: AwareDatetime | None = None
    household_count: int = Field(default=0, ge=0)
    label_count: int = Field(default=0, ge=0)
    exclusion_count: int = Field(default=0, ge=0)
    variant_count: int = Field(default=0, ge=0)
    failure_reason: str = ""

    @model_validator(mode="after")
    def _state_shape(self) -> BacktestRunReceipt:
        if self.run_id != backtest_run_id(self.key):
            raise ValueError("backtest run ID mismatch")
        if self.state is BacktestRunState.running:
            if self.claim_token is None or self.lease_expires_at is None or self.completed_at:
                raise ValueError("a running backtest holds a live lease and is not complete")
            if self.failure_reason:
                raise ValueError("a running backtest carries no failure reason")
        elif self.state is BacktestRunState.complete:
            if self.claim_token is not None or self.completed_at is None:
                raise ValueError("a complete backtest releases its lease and records completion")
            if self.variant_count != len(self.key.variants):
                raise ValueError("a complete backtest persists every requested variant")
            if self.failure_reason:
                raise ValueError("a complete backtest carries no failure reason")
        elif self.claim_token is not None or not self.failure_reason:
            raise ValueError("a failed backtest releases its lease and records why")
        return self


class BacktestLabelGaps(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    exclusions_by_reason: dict[NonBlank, int] = Field(default_factory=dict)
    empty_label_classes: tuple[BacktestLabelClass, ...] = ()

    @model_validator(mode="after")
    def _nonnegative(self) -> BacktestLabelGaps:
        if any(count < 0 for count in self.exclusions_by_reason.values()):
            raise ValueError("exclusion counts cannot be negative")
        return self


@runtime_checkable
class BacktestCohortStore(Protocol):
    def put_backtest_cohort(self, spec: BacktestCohortSpec) -> BacktestCohortSpec: ...
    def backtest_cohort(self, cohort_id: str) -> BacktestCohortSpec | None: ...
    def put_backtest_labels(
        self,
        cohort_id: str,
        records: tuple[BacktestLabelRecord, ...],
        exclusions: tuple[BacktestLabelExclusion, ...],
    ) -> None: ...
    def backtest_labels(self, cohort_id: str) -> tuple[BacktestLabelRecord, ...]: ...
    def backtest_label_exclusions(self, cohort_id: str) -> tuple[BacktestLabelExclusion, ...]: ...
    def put_backtest_snapshot_manifest(
        self, manifest: AsOfSnapshotManifest
    ) -> AsOfSnapshotManifest: ...
    def backtest_snapshot_manifest(self, checksum: str) -> AsOfSnapshotManifest | None: ...


@runtime_checkable
class BacktestRunStore(Protocol):
    def claim_backtest_run(self, receipt: BacktestRunReceipt) -> BacktestRunReceipt | None: ...
    def backtest_run(self, run_id: str) -> BacktestRunReceipt | None: ...
    def complete_backtest_run(
        self,
        run_id: str,
        claim_token: str,
        results: tuple[BacktestVariantResult, ...],
        *,
        household_count: int,
        label_count: int,
        exclusion_count: int,
    ) -> BacktestRunReceipt: ...
    def fail_backtest_run(
        self, run_id: str, claim_token: str, reason: str
    ) -> BacktestRunReceipt: ...
    def backtest_results(self, run_id: str) -> tuple[BacktestVariantResult, ...]: ...


@runtime_checkable
class CandidateModelStore(Protocol):
    def put_candidate_model_version(
        self, candidate: CandidateModelVersion
    ) -> CandidateModelVersion: ...
    def candidate_model_version(self, version_id: str) -> CandidateModelVersion | None: ...
    def candidate_model_versions_for_run(
        self, run_id: str
    ) -> tuple[CandidateModelVersion, ...]: ...


@runtime_checkable
class BacktestStore(BacktestCohortStore, BacktestRunStore, CandidateModelStore, Protocol):
    pass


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


def build_backtest_cohort(**values: object) -> BacktestCohortSpec:
    payload = dict(values)
    checksum = backtest_checksum(
        _checksummable(BacktestCohortSpec, payload, "cohort_id", "content_checksum")
    )
    payload["content_checksum"] = checksum
    payload["cohort_id"] = f"backtest-cohort-{checksum}"
    return BacktestCohortSpec.model_validate(payload)


def build_snapshot_manifest(**values: object) -> AsOfSnapshotManifest:
    payload = dict(values)
    payload["content_checksum"] = backtest_checksum(
        _checksummable(AsOfSnapshotManifest, payload, "content_checksum")
    )
    return AsOfSnapshotManifest.model_validate(payload)


def build_variant_result(**values: object) -> BacktestVariantResult:
    payload = dict(values)
    payload["content_checksum"] = backtest_checksum(
        _checksummable(BacktestVariantResult, payload, "content_checksum")
    )
    return BacktestVariantResult.model_validate(payload)


def build_candidate_model_version(**values: object) -> CandidateModelVersion:
    payload = dict(values)
    payload["promoted"] = False
    checksum = backtest_checksum(
        _checksummable(CandidateModelVersion, payload, "candidate_version_id", "content_checksum")
    )
    payload["content_checksum"] = checksum
    payload["candidate_version_id"] = f"backtest-candidate-{checksum}"
    return CandidateModelVersion.model_validate(payload)


__all__ = [
    "BACKTEST_ENGINE_VERSION",
    "OUTCOME_EVENT_KINDS",
    "AsOfSnapshotManifest",
    "BacktestCohortSpec",
    "BacktestCohortStore",
    "BacktestFeatureBinding",
    "BacktestLabelClass",
    "BacktestLabelExclusion",
    "BacktestLabelGaps",
    "BacktestLabelRecord",
    "BacktestMetrics",
    "BacktestRunKey",
    "BacktestRunReceipt",
    "BacktestRunState",
    "BacktestRunStore",
    "BacktestStore",
    "BacktestVariant",
    "BacktestVariantResult",
    "CandidateArchetype",
    "CandidateModelStore",
    "CandidateModelVersion",
    "ConfidenceInterval",
    "LabelExclusionReason",
    "MetricValue",
    "SourceCompletenessDeclaration",
    "backtest_checksum",
    "backtest_run_id",
    "build_backtest_cohort",
    "build_candidate_model_version",
    "build_snapshot_manifest",
    "build_variant_result",
]
