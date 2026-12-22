"""Rate, immutable CRM interpretations, folios, corrections, and dials.

The Phase 8.5 contracts deliberately contain no CRM mutation surface.  Canonical CRM revisions
are read through :class:`CanonicalCRMReadSource`; every durable outcome is an immutable
interpretation whose current state is reconstructed by source order.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
    model_validator,
)

from .enums import Disposition, OutcomeKind
from .first_party import (
    CanonicalEventRevision,
    OriginClass,
    PipelineClass,
)
from .ids import ClaimId, HouseholdId, RenderId
from .source_chassis import EvidenceScope, canonical_json
from .timeutil import require_aware

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Checksum = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class BehaviorClass(StrEnum):
    """Closed source-neutral interpretation of canonical CRM pipeline movement."""

    new_lead = "new_lead"
    contacted = "contacted"
    tour_scheduled = "tour_scheduled"
    tour_completed = "tour_completed"
    converted = "converted"
    declined = "declined"
    reopened = "reopened"


class BehaviorMappingVersion(BaseModel):
    """Immutable policy from Phase 8.3 pipeline classes to internal behavior classes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: NonBlank
    mapping_checksum: Checksum
    admitted_binding_ids: tuple[NonBlank, ...]
    pipeline_map: dict[PipelineClass, BehaviorClass]
    omitted_pipeline_classes: tuple[PipelineClass, ...]
    created_at: datetime

    @model_validator(mode="after")
    def _complete(self) -> BehaviorMappingVersion:
        require_aware(self.created_at)
        if not self.admitted_binding_ids:
            raise ValueError("behavior mapping requires at least one admitted canonical binding")
        if len(set(self.admitted_binding_ids)) != len(self.admitted_binding_ids):
            raise ValueError("behavior mapping binding IDs must be unique")
        mapped = set(self.pipeline_map)
        omitted = set(self.omitted_pipeline_classes)
        if mapped & omitted or mapped | omitted != set(PipelineClass):
            raise ValueError("mapped and explicitly omitted pipeline classes must partition enum")
        if len(omitted) != len(self.omitted_pipeline_classes):
            raise ValueError("omitted pipeline classes must be unique")
        return self


def behavior_mapping_checksum(mapping: BehaviorMappingVersion) -> str:
    document = mapping.model_dump(mode="json", exclude={"mapping_checksum"})
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


class RateDecisionState(StrEnum):
    surfaced = "surfaced"
    held = "held"
    failed = "failed"


class OutcomeAttributionState(StrEnum):
    attributed = "attributed"
    unattributed = "unattributed"


class PreTourRequestState(StrEnum):
    requested = "requested"
    internal_only = "internal_only"
    held = "held"
    rendered = "rendered"


class FolioStatus(StrEnum):
    active = "active"
    declined = "declined"
    converted = "converted"


class CoverageState(StrEnum):
    established = "established"
    unestablished = "unestablished"


class CurrentSafetySnapshot(BaseModel):
    """Exact second-read identity and source-effect proof used before an effect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_node_id: NonBlank
    assignment_id: NonBlank | None = None
    product_household_id: HouseholdId | None = None
    product_person_id: NonBlank | None = None
    lead_revision_id: NonBlank | None = None
    identity_known: bool
    source_effect_authorized: bool
    gate_checksum: Checksum
    evaluated_at: datetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _aware_and_exact(self) -> CurrentSafetySnapshot:
        require_aware(self.evaluated_at)
        if self.identity_known and (
            self.assignment_id is None
            or self.product_household_id is None
            or self.product_person_id is None
        ):
            raise ValueError("known safety identity requires exact product assignment")
        return self


def safety_snapshot_checksum(snapshot: CurrentSafetySnapshot) -> str:
    # Evaluation time is audit metadata, not safety identity. Revision IDs and the gate
    # checksum make every material change produce a new checksum without breaking retry
    # idempotency merely because a second read happened later.
    document = snapshot.model_dump(mode="json", exclude={"content_checksum", "evaluated_at"})
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


class RateProcessResult(BaseModel):
    """Deterministic result returned by the injected existing enrichment/scoring path."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    score_id: NonBlank
    model_version: NonBlank
    reason_input_checksum: Checksum


class RateDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    subject_node_id: NonBlank
    assignment_id: NonBlank | None = None
    product_household_id: HouseholdId | None = None
    product_person_id: NonBlank | None = None
    lead_event_id: NonBlank
    lead_revision_id: NonBlank
    policy_version: NonBlank
    policy_checksum: Checksum
    provenance_checksum: Checksum
    source_effective_at: datetime
    source_observed_at: datetime
    canonical_applied_at: datetime
    safety_checksum: Checksum
    capability_fingerprint: Checksum | None = None
    state: RateDecisionState
    score_id: NonBlank | None = None
    model_version: NonBlank | None = None
    reason_input_checksum: Checksum | None = None
    production_effect: bool = False
    decided_at: datetime
    content_checksum: Checksum
    reason: str = ""

    @model_serializer(mode="wrap")
    def _omit_absent_capability_fingerprint(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        """Keep historical Phase-8.5 decision wire bytes unchanged."""

        document = handler(self)
        if self.capability_fingerprint is None:
            document.pop("capability_fingerprint", None)
        return document

    @model_validator(mode="after")
    def _valid_effect(self) -> RateDecision:
        for value in (
            self.source_effective_at,
            self.source_observed_at,
            self.canonical_applied_at,
            self.decided_at,
        ):
            require_aware(value)
        result_fields = (self.score_id, self.model_version, self.reason_input_checksum)
        if self.state is RateDecisionState.surfaced and any(
            value is None for value in result_fields
        ):
            raise ValueError("surfaced Rate decision requires score/model/reason provenance")
        if self.state is not RateDecisionState.surfaced and any(
            value is not None for value in result_fields
        ):
            raise ValueError("non-surfaced Rate decision cannot carry a score result")
        if self.production_effect and not (
            self.evidence_scope is EvidenceScope.production
            and self.origin_class is OriginClass.live
            and self.state is RateDecisionState.surfaced
            and self.capability_fingerprint is not None
        ):
            raise ValueError(
                "only a surfaced live production Rate decision with an exact capability "
                "fingerprint may have an effect"
            )
        return self


class OutcomeAppearance(BaseModel):
    """One exact delivered digest row; the only admissible attribution target."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    appearance_id: NonBlank
    household_id: HouseholdId
    render_id: RenderId
    render_checksum: Checksum
    section: NonBlank
    row_ordinal: int = Field(ge=0)
    row_checksum: Checksum
    delivery_key: NonBlank
    rate_decision_id: NonBlank | None = None
    lead_event_id: NonBlank | None = None
    lead_revision_id: NonBlank | None = None
    evidence_scope: EvidenceScope | None = None
    origin_class: OriginClass | None = None
    attribution_eligible: bool = False
    appeared_at: datetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _valid_attribution_class(self) -> OutcomeAppearance:
        require_aware(self.appeared_at)
        if self.attribution_eligible and not (
            self.evidence_scope is EvidenceScope.production
            and self.origin_class is OriginClass.live
            and self.rate_decision_id
            and self.lead_event_id
            and self.lead_revision_id
        ):
            raise ValueError("attributable appearance requires exact live production Rate lineage")
        return self


class BehaviorTransition(BaseModel):
    """Immutable interpretation; current pipeline state is a source-ordered projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    transition_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    subject_node_id: NonBlank
    assignment_id: NonBlank
    product_household_id: HouseholdId
    product_person_id: NonBlank
    canonical_event_id: NonBlank
    canonical_revision_id: NonBlank
    lead_event_id: NonBlank
    lead_revision_id: NonBlank
    source_pipeline_class: PipelineClass
    behavior_class: BehaviorClass
    source_event_at: datetime
    observed_at: datetime
    canonical_revision_effective_at: datetime
    canonical_revision_observed_at: datetime
    canonical_revision_applied_at: datetime
    mapping_version: NonBlank
    mapping_checksum: Checksum
    provenance_checksum: Checksum
    appearance_id: NonBlank | None = None
    attribution_state: OutcomeAttributionState
    unattributed_reason: str = ""
    interpreted_at: datetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _valid_times_and_attribution(self) -> BehaviorTransition:
        for value in (
            self.source_event_at,
            self.observed_at,
            self.canonical_revision_effective_at,
            self.canonical_revision_observed_at,
            self.canonical_revision_applied_at,
            self.interpreted_at,
        ):
            require_aware(value)
        if self.attribution_state is OutcomeAttributionState.attributed:
            if self.appearance_id is None or self.unattributed_reason:
                raise ValueError("attributed outcome requires only an exact appearance ID")
        elif self.appearance_id is not None or not self.unattributed_reason:
            raise ValueError("unattributed outcome requires a reason and no appearance link")
        return self


class OutcomeQuarantine(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    quarantine_id: NonBlank
    canonical_event_id: NonBlank
    canonical_revision_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    subject_node_id: NonBlank
    assignment_id: NonBlank | None = None
    product_household_id: HouseholdId | None = None
    product_person_id: NonBlank | None = None
    lead_event_id: NonBlank
    source_pipeline_class: PipelineClass
    mapping_version: NonBlank
    mapping_checksum: Checksum
    provenance_checksum: Checksum
    source_event_at: datetime
    canonical_revision_effective_at: datetime
    canonical_revision_observed_at: datetime
    canonical_revision_applied_at: datetime
    reason: str
    recorded_at: datetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _aware(self) -> OutcomeQuarantine:
        for value in (
            self.source_event_at,
            self.canonical_revision_effective_at,
            self.canonical_revision_observed_at,
            self.canonical_revision_applied_at,
            self.recorded_at,
        ):
            require_aware(value)
        return self


class FolioEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entry_id: NonBlank
    household_id: HouseholdId
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    subject_node_id: NonBlank
    assignment_id: NonBlank
    product_person_id: NonBlank
    transition_id: NonBlank
    canonical_event_id: NonBlank
    canonical_revision_id: NonBlank
    behavior_class: BehaviorClass
    mapping_version: NonBlank
    mapping_checksum: Checksum
    provenance_checksum: Checksum
    source_event_at: datetime
    recorded_at: datetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _aware(self) -> FolioEntry:
        require_aware(self.source_event_at)
        require_aware(self.recorded_at)
        return self


class FolioProjection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    mapping_version: NonBlank
    opened_by_transition_id: NonBlank
    opened_at: datetime
    status: FolioStatus
    current_behavior: BehaviorClass
    entry_ids: tuple[NonBlank, ...]


class PreTourRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: NonBlank
    household_id: HouseholdId
    subject_node_id: NonBlank
    assignment_id: NonBlank
    product_person_id: NonBlank
    trigger_kind: Literal["automatic", "manual"]
    triggering_transition_id: NonBlank | None = None
    triggering_canonical_event_id: NonBlank | None = None
    triggering_canonical_revision_id: NonBlank | None = None
    source_id: NonBlank | None = None
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    safety_checksum: Checksum
    gate_checksum: Checksum
    delivery_capability_fingerprint: Checksum | None = None
    mapping_version: NonBlank
    mapping_checksum: Checksum
    provenance_checksum: Checksum
    source_event_at: datetime
    canonical_revision_observed_at: datetime
    canonical_revision_applied_at: datetime
    state: PreTourRequestState
    actor: NonBlank
    reason: str
    requested_at: datetime
    evidence_cutoff: datetime
    render_id: RenderId | None = None
    delivery_allowed: bool = False
    content_checksum: Checksum

    @model_serializer(mode="wrap")
    def _omit_absent_delivery_fingerprint(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        """Keep historical Phase-8.5 request wire bytes unchanged."""

        document = handler(self)
        if self.delivery_capability_fingerprint is None:
            document.pop("delivery_capability_fingerprint", None)
        return document

    @model_validator(mode="after")
    def _valid_request(self) -> PreTourRequest:
        for value in (
            self.source_event_at,
            self.canonical_revision_observed_at,
            self.canonical_revision_applied_at,
            self.requested_at,
            self.evidence_cutoff,
        ):
            require_aware(value)
        if self.trigger_kind == "automatic" and not (
            self.triggering_transition_id
            and self.triggering_canonical_event_id
            and self.triggering_canonical_revision_id
        ):
            raise ValueError("automatic pre-tour requires the exact triggering canonical revision")
        if self.delivery_allowed and not (
            self.evidence_scope is EvidenceScope.production
            and self.origin_class is OriginClass.live
            and self.state in {PreTourRequestState.requested, PreTourRequestState.rendered}
            and self.delivery_capability_fingerprint is not None
        ):
            raise ValueError(
                "only an allowed live production pre-tour request with separate delivery "
                "authority may be deliverable"
            )
        if self.state is PreTourRequestState.internal_only and self.delivery_allowed:
            raise ValueError("internal-only pre-tour request cannot be delivered")
        if self.state is PreTourRequestState.rendered and self.render_id is None:
            raise ValueError("rendered pre-tour request requires an exact render ID")
        return self


class CoverageMetric(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    state: CoverageState
    fraction: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def _zero_is_unknown(self) -> CoverageMetric:
        if self.denominator == 0:
            if self.state is not CoverageState.unestablished or self.fraction is not None:
                raise ValueError("zero-denominator coverage must be unestablished")
        elif self.state is not CoverageState.established or self.fraction is None:
            raise ValueError("nonzero coverage requires an established fraction")
        elif self.numerator > self.denominator:
            raise ValueError("coverage numerator cannot exceed denominator")
        return self


class RateOutcomeBaseline(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    mapping_version: NonBlank
    lead_count: int = Field(ge=0)
    rate_counts: dict[RateDecisionState, int]
    roster_event_count: int = Field(ge=0)
    latest_roster_source_at: datetime | None = None
    pipeline_event_count: int = Field(ge=0)
    mapped_transition_count: int = Field(ge=0)
    unrecognized_state_count: int = Field(ge=0)
    attributed_outcome_count: int = Field(ge=0)
    unattributed_outcome_count: int = Field(ge=0)
    folio_count: int = Field(ge=0)
    pretour_request_count: int = Field(ge=0)
    state_coverage: CoverageMetric
    attribution_coverage: CoverageMetric
    history_complete: bool


@runtime_checkable
class CanonicalCRMReadSource(Protocol):
    """Read-only by shape: no CRM mutation verb exists."""

    source_id: str
    evidence_scope: EvidenceScope
    origin_class: OriginClass

    def read_canonical_crm_revisions(
        self, *, cutoff: datetime
    ) -> tuple[CanonicalEventRevision, ...]: ...


@runtime_checkable
class RateProcessor(Protocol):
    def process_rate_lead(
        self, household: HouseholdId, *, lead_revision_id: str
    ) -> RateProcessResult: ...


class OutcomeEvent(BaseModel):
    """Read from the CRM, never written to it (F8.4). The system holds no sales state."""

    model_config = ConfigDict(extra="forbid")

    household: HouseholdId
    kind: OutcomeKind
    observed_at: datetime
    crm_ref: str


class Correction(BaseModel):
    """Per-claim controls from the weekly touch-base (F7.8)."""

    model_config = ConfigDict(extra="forbid")

    render_id: RenderId
    disposition: Disposition
    claim_ref: ClaimId | None = None
    note: str = ""


class OutreachLogEntry(BaseModel):
    """Append-only audit of an operator disposition or correction (F7.8)."""

    model_config = ConfigDict(extra="forbid")

    log_id: str
    render_id: RenderId
    disposition: Disposition
    claim_ref: ClaimId | None = None
    note: str = ""
    noted_at: datetime


class RejectionRecord(BaseModel):
    """One research- or render-gate refusal in the tuning backlog (F8.6)."""

    model_config = ConfigDict(extra="forbid")

    depth: str
    reason: str
    ref: str
    rejected_at: datetime | None = None


class RejectionGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str
    count: int
    refs: list[str]


@runtime_checkable
class OutcomesService(Protocol):
    def sync_outcomes(self) -> list[OutcomeEvent]: ...

    def apply_correction(self, correction: Correction) -> str: ...

    def check_thresholds(self) -> None: ...

    def trigger_pretour(self, household: HouseholdId) -> RenderId | None: ...


__all__ = [
    "BehaviorClass",
    "BehaviorMappingVersion",
    "BehaviorTransition",
    "CanonicalCRMReadSource",
    "Correction",
    "CoverageMetric",
    "CoverageState",
    "CurrentSafetySnapshot",
    "FolioEntry",
    "FolioProjection",
    "FolioStatus",
    "OutcomeEvent",
    "OutcomeAppearance",
    "OutcomeAttributionState",
    "OutcomeQuarantine",
    "OutcomesService",
    "OutreachLogEntry",
    "PreTourRequest",
    "PreTourRequestState",
    "RateDecision",
    "RateDecisionState",
    "RateOutcomeBaseline",
    "RateProcessResult",
    "RateProcessor",
    "RejectionGroup",
    "RejectionRecord",
    "behavior_mapping_checksum",
    "safety_snapshot_checksum",
]
