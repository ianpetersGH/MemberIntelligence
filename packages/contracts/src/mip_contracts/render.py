"""Render documents and delivery (Architecture C.14).

Prose travels as structured sentences with slot refs, **not** opaque HTML — that is what
lets ``gates`` validate grounding with zero knowledge of templates (Tech §6 layer 2).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    field_validator,
    model_validator,
)

from .assessment import (
    ASSESSED_STATES,
    AssessmentDimension,
    AssessmentState,
    AvailabilityState,
    Lane,
    MeasurementKind,
    ReadinessState,
)
from .birth_date import VerifiedBirthDate
from .contact import ContactKind, normalize_contact
from .enums import Quadrant, RenderKind, SentenceKind, SignalFamily, SlotState, SourceKind
from .evidence import EvidenceSubjectAttribution
from .ids import (
    ChannelRef,
    EvaluationRunId,
    EventId,
    FactId,
    HouseholdId,
    PersonId,
    RenderId,
)

FACTUAL_FALLBACK_NOTICE = "Checked against sources; narrative review unavailable for this run."


class ReviewStatus(BaseModel):
    """Reader-visible review depth without overstating a restricted fallback."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["full", "alternate", "factual_fallback"]
    notice: str | None = None
    reviewer_class: Literal["remote_model", "local_model", "deterministic"]


#: The first explicit version of the persisted render document.  The reading-model
#: specification defines the required bump whenever a field is added.
RENDER_SCHEMA_VERSION = "render-v2"


class RenderPeriod(RootModel[str]):
    """The immutable identity of a weekly digest: ``YYYY-Www`` in ISO week notation.

    A root model deliberately serializes as the string itself rather than as an object in
    a stored ``RenderDoc``.  That keeps the database key transparent while preventing a
    free-form title from quietly becoming the idempotency key again.
    """

    model_config = ConfigDict(frozen=True)

    @field_validator("root")
    @classmethod
    def _is_iso_year_week(cls, value: str) -> str:
        import re

        if not re.fullmatch(r"\d{4}-W(?:0[1-9]|[1-4]\d|5[0-3])", value):
            raise ValueError("render period must use the frozen ISO week format YYYY-Www")
        year, week = int(value[:4]), int(value[-2:])
        try:
            date.fromisocalendar(year, week, 1)
        except ValueError as exc:
            raise ValueError("render period names an ISO week that does not exist") from exc
        return value

    @classmethod
    def from_date(cls, value: date) -> RenderPeriod:
        iso_year, iso_week, _ = value.isocalendar()
        return cls.model_validate(f"{iso_year:04d}-W{iso_week:02d}")

    def __str__(self) -> str:
        return self.root


class SlotRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    household: HouseholdId
    slot: str


class GroundedSentence(BaseModel):
    """A declarative sentence must cite at least one slot. The gate re-checks the values."""

    model_config = ConfigDict(extra="forbid")

    text: str
    kind: SentenceKind
    slot_refs: list[SlotRef] = Field(default_factory=list)
    #: Set when the sentence is a quotation attributed to a research run (F3.17 permits
    #: quarantined narrative to be quoted *with attribution*, never as evidence).
    attributed_to: str | None = None

    @model_validator(mode="after")
    def _claims_are_grounded(self) -> GroundedSentence:
        if self.kind is SentenceKind.claim and not self.slot_refs:
            raise ValueError(
                "a claim sentence must cite at least one slot (Tech §6 grounding layer 1)"
            )
        return self


class RenderLine(BaseModel):
    """One evidence line: state glyph + claim + source + date + provenance (Functional §7)."""

    model_config = ConfigDict(extra="forbid")

    slot: str
    state_glyph: str
    text: str
    source_url: str | None = None
    #: Optional source-supplied display title. The URL remains the citation identity and
    #: Markdown audit value; client HTML/PDF may use this title as its visible label.
    source_title: str | None = None
    source_date: str | None = None
    #: Identity of the underlying source event. Rows group only when this value agrees;
    #: citation marker, date, and method are provenance and are never event identity.
    source_event_id: str | None = None
    #: Deterministic vs. research-derived, rendered quietly as a glyph (F7.10).
    provenance: str | None = None
    #: Phase 8.17 structural marker. When true, the render gate requires club-internal
    #: provenance; prose heuristics are not trusted to decide whether a line concerns a minor.
    contains_minor_detail: bool = False
    corroborating_models: int = 0
    #: ADR-0021 structural marker. When true, ``slot`` does **not** name a canonical slot and
    #: this line is a repeatable :class:`~mip_contracts.evidence.EvidenceRecord` rendered as
    #: display-only supporting evidence: it resolves nothing, scores nothing, and the
    #: grounding walk must classify it as its own line kind rather than as a slot judgment
    #: (see :func:`mip_assembler.grounding.check_grounding`). A marker rather than a
    #: heuristic, for the same reason ``contains_minor_detail`` is one.
    non_scoring_evidence: bool = False
    #: Named-connection evidence is a separately keyed graph/read projection rather than a
    #: canonical scoring slot.  It remains source-and-date grounded, but must never be
    #: mistaken for evidence that resolves a household slot (#450 S6).
    connection_evidence: bool = False
    #: Issue #818 typed staff-note fields. Carried separately so client HTML/PDF does not
    #: parse joined prose or let statement text fake attribution or support state.
    note_author: str | None = None
    note_text: str | None = None
    note_support: str | None = None
    note_owner: str | None = None
    note_source: str | None = None
    note_timing: str | None = None
    note_states: tuple[str, ...] = ()


class FamilyContextLine(BaseModel):
    """A sourced family line supplied to dossier/digest assembly (Phase 8.17)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot: str
    text: str
    source_kind: SourceKind
    source_ref: str
    source_date: str
    contains_minor_detail: bool = False


class CoverageSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slot: str
    label: str
    family: SignalFamily
    state: SlotState
    value_weight: float


class CoveragePanel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_research: bool = True
    #: Whether a score was attached when this panel was projected. Carried on the persisted
    #: panel because the summary wording depends on it ("weighted completeness" versus
    #: "current coverage") and the alternative — sniffing the rendered title for ``" · C "``
    #: — makes a display string load-bearing. Defaults ``True`` so panels persisted before
    #: this field read back unchanged.
    scored: bool = True
    segments: list[CoverageSegment] = Field(default_factory=list)


class RenderHeader(BaseModel):
    """Structured dossier header values (Issue #519 S2)."""

    model_config = ConfigDict(extra="forbid")

    title: str = ""
    tier: str | None = None
    evidence_strength: float | None = None
    completeness: float | None = None
    quadrant: Quadrant | None = None


class RenderSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    rows: list[RenderLine] = Field(default_factory=list)
    sentences: list[GroundedSentence] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    coverage: CoveragePanel | None = None
    header: RenderHeader | None = None


class RenderContact(BaseModel):
    """One typed contact point prepared for the labelled client block.

    Source and date stay optional so historical or incomplete producer rows remain readable;
    renderers must omit those rows rather than presenting an unsourced contact point.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ContactKind
    value: str = Field(min_length=1)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    attribution: EvidenceSubjectAttribution
    source_title: str | None = Field(default=None, min_length=1, max_length=300)
    source_date: date | None = None
    person_display: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _value_matches_kind(self) -> RenderContact:
        normalize_contact(self.kind, self.value)
        return self


class RenderDimension(BaseModel):
    """One grounded, display-ready assessment dimension.

    This is deliberately a render projection, rather than an alias for the scoring
    model: it carries reader-facing wording while retaining only the assessment values
    a template needs to explain the result.
    """

    model_config = ConfigDict(extra="forbid")

    dimension: str
    title: str
    state: str
    value: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    unavailable_reason: str | None = None
    statement: str = Field(min_length=1)
    contributing_event_keys: tuple[str, ...] = ()

    @field_validator("dimension")
    @classmethod
    def _known_dimension(cls, value: str) -> str:
        if value not in AssessmentDimension:
            raise ValueError("dimension must be an AssessmentDimension value")
        return value

    @field_validator("state")
    @classmethod
    def _known_availability_state(cls, value: str) -> str:
        if value not in AvailabilityState:
            raise ValueError("state must be an AvailabilityState value")
        return value

    @model_validator(mode="after")
    def _value_matches_availability(self) -> RenderDimension:
        assessed = AvailabilityState(self.state) in ASSESSED_STATES
        if (self.value is not None) != assessed:
            raise ValueError("value must be present exactly for assessed availability states")
        return self


class RenderAssessment(BaseModel):
    """The six-dimension assessment projection carried by a :class:`RenderDoc`."""

    model_config = ConfigDict(extra="forbid")

    weights_version: str = Field(min_length=1)
    kind: str
    opportunity_point: float | None = Field(default=None, ge=0.0, le=100.0, allow_inf_nan=False)
    ranking_opportunity_point: float | None = Field(
        default=None, ge=0.0, le=100.0, allow_inf_nan=False
    )
    readiness_state: str
    readiness_point: float | None = Field(default=None, ge=0.0, le=100.0, allow_inf_nan=False)
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    completeness: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    unavailable_share: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    assessment_state: str
    lane: str
    dimensions: tuple[RenderDimension, ...]
    caps_applied: tuple[str, ...] = ()
    as_of: str | None = None

    @field_validator("kind")
    @classmethod
    def _known_measurement_kind(cls, value: str) -> str:
        if value not in MeasurementKind:
            raise ValueError("kind must be a MeasurementKind value")
        return value

    @field_validator("readiness_state")
    @classmethod
    def _known_readiness_state(cls, value: str) -> str:
        if value not in ReadinessState:
            raise ValueError("readiness_state must be a ReadinessState value")
        return value

    @field_validator("assessment_state")
    @classmethod
    def _known_assessment_state(cls, value: str) -> str:
        if value not in AssessmentState:
            raise ValueError("assessment_state must be an AssessmentState value")
        return value

    @field_validator("lane")
    @classmethod
    def _known_lane(cls, value: str) -> str:
        if value not in Lane:
            raise ValueError("lane must be a Lane value")
        return value

    @model_validator(mode="after")
    def _validate_display_rollup(self) -> RenderAssessment:
        expected_dimensions = tuple(dimension.value for dimension in AssessmentDimension)
        actual_dimensions = tuple(dimension.dimension for dimension in self.dimensions)
        if actual_dimensions != expected_dimensions:
            raise ValueError("dimensions must contain every dimension in declaration order")
        unassessed = self.assessment_state == AssessmentState.unassessed.value
        if (self.opportunity_point is None) != unassessed:
            raise ValueError("opportunity_point is None exactly when assessment is unassessed")
        if self.ranking_opportunity_point is not None:
            if self.opportunity_point is None:
                raise ValueError("ranking opportunity point requires an opportunity point")
            if self.ranking_opportunity_point > self.opportunity_point:
                raise ValueError("ranking opportunity point cannot exceed opportunity point")
        return self


class RenderDoc(BaseModel):
    """A render document.

    Like :class:`~mip_contracts.domain.ScoreRow`, this model has **no** recommended-action
    field and no section the sales move could occupy — the md template (MVP §5.4) has no
    slot for it either (F7.5).
    """

    model_config = ConfigDict(extra="forbid")

    render_id: RenderId | None = None
    #: Evaluation ownership is optional so production renders are not reclassified.
    evaluation_run_id: EvaluationRunId | None = None
    kind: RenderKind
    household: HouseholdId | None = None
    #: Fastlane alert drafts retain their public-event and subject links after restart.
    event_id: EventId | None = None
    person_id: PersonId | None = None
    title: str = ""
    #: Optional for pre-Phase-5 rows.  New digests set this typed value and delivery keys
    #: idempotency from it; old title-keyed history remains readable (Phase 5.0).
    period: RenderPeriod | None = None
    sections: list[RenderSection] = Field(default_factory=list)
    #: Deterministic vs. research source marking (F7.10).
    provenance_glyphs: bool = True
    #: Additive assessment projection. ``None`` preserves every document persisted before
    #: the six-dimension reading model was introduced.
    assessment: RenderAssessment | None = None
    #: This value must change with every future ``RenderDoc`` field addition; legacy
    #: documents without it deserialize with the current schema version.
    render_schema_version: str = RENDER_SCHEMA_VERSION
    generated_at: datetime | None = None
    review_status: ReviewStatus | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Typed #616 contact points. Client renderers emit only source-and-date complete rows
    #: under the labelled contact block; audit Markdown retains the same provenance.
    contacts: tuple[RenderContact, ...] = ()
    #: Exact verified dates remain audit-only. Client HTML/PDF deliberately never consumes
    #: this field; their life-stage surface continues to use the derived age band.
    verified_birth_dates: tuple[VerifiedBirthDate, ...] = ()


class DeliveryReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    render_id: RenderId
    channel: str
    delivered_at: datetime
    attempt: int = 1
    #: Fast-lane receipts measure feed-publication → push latency.  Ordinary deliveries
    #: leave it ``None`` because they have no incident publication timestamp.
    latency_seconds: float | None = Field(default=None, ge=0)
    delivery_key: str = ""
    event_id: EventId | None = None
    transport_message_id: str | None = None
    #: Durable final paths for file delivery.  Email receipts leave this empty.
    artifact_paths: tuple[str, ...] = ()


class DeliveryManifestEntry(BaseModel):
    """One exact file expected at the end of a claimed file delivery."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    format: str = ""


class DeliveryManifest(BaseModel):
    """The durable publish contract for a file delivery claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    delivery_key: str
    render_id: RenderId
    # SMTP claims have no filesystem artifacts; file claims always populate this with
    # the complete expected path/checksum set before publishing.
    entries: tuple[DeliveryManifestEntry, ...] = ()
    households: tuple[HouseholdId, ...] = ()


class DeliveryClaim(BaseModel):
    """Durable delivery ownership, with a lease across the SMTP crash window."""

    model_config = ConfigDict(extra="forbid")

    delivery_key: str
    render_id: RenderId
    channel: str
    event_id: EventId | None = None
    state: str
    claim_token: str | None = None
    lease_until: datetime | None = None
    attempt: int = 0
    claimed_at: datetime | None = None
    finished_at: datetime | None = None
    retryable: bool | None = None
    failure: str = ""
    receipt: DeliveryReceipt | None = None
    manifest: DeliveryManifest | None = None
    #: Set immediately after the transport accepts a message, before the final receipt
    #: transition.  Recovery can then finish the receipt without sending twice.
    transport_message_id: str | None = None
    accepted_at: datetime | None = None


class RenderGateProof(BaseModel):
    """The durable deterministic proof that permits an alert to bypass human review."""

    model_config = ConfigDict(extra="forbid")

    render_id: RenderId
    evaluation_run_id: EvaluationRunId | None = None
    gate_kind: str
    gate_version: str
    passed: bool
    checked_at: datetime


class FactRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fact_id: FactId
    summary: str = ""


class AlertEvidenceRef(BaseModel):
    """A public source carried from the incident event into its alert transport payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: EventId
    source_url: str = Field(min_length=1)
    source_date: str = Field(min_length=1)


class AlertPayload(BaseModel):
    """Banner text is fixed in the template: ``UNVERIFIED — confirm before contact`` (F6.4).

    There is no field for a drafted message: the system surfaces, the human writes.
    """

    model_config = ConfigDict(extra="forbid")

    event_id: EventId
    person: PersonId
    #: ASSUMPTION(Phase 5.0): the pre-existing payload had no reference to the alert
    #: render that delivery must transition.  Carrying the opaque render id is the narrow
    #: additive link; content remains owned by fastlane and is read from the render store.
    render_id: RenderId | None = None
    #: The sole configured operator recipient. It is checked against the delivery
    #: allowlist before a transport is touched; it can never be a subject address.
    recipient: str = ""
    published_at: datetime | None = None
    evidence_chain: list[AlertEvidenceRef] = Field(default_factory=list)


@runtime_checkable
class DeliveryService(Protocol):
    def deliver(self, render_id: RenderId, channel: ChannelRef) -> DeliveryReceipt: ...

    def push_alert(self, alert: AlertPayload) -> DeliveryReceipt:
        """No-LLM path; seconds, not minutes (Tech §8)."""
        ...


#: The banner every Priority Member Follower Signal carries, fixed in the template (F6.4).
ALERT_BANNER = "UNVERIFIED — confirm before contact"

__all__ = [
    "ALERT_BANNER",
    "FACTUAL_FALLBACK_NOTICE",
    "AlertEvidenceRef",
    "AlertPayload",
    "CoveragePanel",
    "CoverageSegment",
    "DeliveryManifest",
    "DeliveryManifestEntry",
    "DeliveryReceipt",
    "DeliveryClaim",
    "DeliveryService",
    "FactRef",
    "FamilyContextLine",
    "GroundedSentence",
    "RenderDoc",
    "RenderAssessment",
    "RenderContact",
    "RenderDimension",
    "RenderGateProof",
    "RenderHeader",
    "RenderPeriod",
    "RenderLine",
    "RenderSection",
    "RENDER_SCHEMA_VERSION",
    "ReviewStatus",
    "SlotRef",
]
