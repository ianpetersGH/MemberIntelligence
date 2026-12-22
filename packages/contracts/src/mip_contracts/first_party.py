"""Canonical first-party events and detector contracts (Phase 8.3).

The models in this module are deliberately source neutral.  A source adapter may populate a
Phase-8.2 ``CanonicalObservation``; only an approved binding can turn that observation into one
of these closed event bodies.  Unknown vendor fields therefore cannot leak into durable semantic
history.
"""

from __future__ import annotations

import hashlib
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, TypeAlias, runtime_checkable

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from .activation import CapabilityKey
from .entry import CandidateEvent
from .source_chassis import EvidenceScope, canonical_json
from .timeutil import require_aware

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Checksum = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]


class SupersessionKind(StrEnum):
    """Why a record stopped being current at source."""

    source_deletion = "source_deletion"
    source_merge = "source_merge"


class SupersessionSignalStyle(StrEnum):
    """How the captured batch said so.

    Both styles are proven because real sources use both and we do not yet know which each
    of ours uses — Phase 9.1/9.2 discovery settles that per source (spec §10).
    """

    #: The batch carries an explicit row marking the record deleted or merged.
    tombstone_row = "tombstone_row"
    #: The batch is a declared full snapshot and the record is simply not in it.
    absent_from_snapshot = "absent_from_snapshot"


class OriginClass(StrEnum):
    synthetic = "synthetic"
    recorded_fixture = "recorded_fixture"
    live = "live"


class FirstPartySourceClass(StrEnum):
    crm = "crm"
    pos = "pos"
    pms = "pms"
    scan = "scan"


class CanonicalEventKind(StrEnum):
    crm_lead = "crm_lead"
    crm_pipeline = "crm_pipeline"
    crm_roster = "crm_roster"
    pos_customer = "pos_customer"
    pos_transaction = "pos_transaction"
    pos_line_item = "pos_line_item"
    pos_reversal = "pos_reversal"
    stay = "stay"
    booking_party = "booking_party"
    scan_observation = "scan_observation"
    family_relationship = "family_relationship"
    #: Phase 8.16. Not a business event — the record that an earlier one stopped being
    #: current at source. It rides the ordinary revision machinery on purpose: an as-of
    #: reader before the supersession still sees the original (ADR-0018 §4).
    supersession = "supersession"


class AgeEligibility(StrEnum):
    adult = "adult"
    minor = "minor"
    unknown = "unknown"


class LifeStatus(StrEnum):
    living = "living"
    deceased = "deceased"
    unknown = "unknown"


class RosterClass(StrEnum):
    member = "member"
    staff = "staff"
    prospect = "prospect"
    other = "other"


class RosterStatus(StrEnum):
    active = "active"
    inactive = "inactive"


class PipelineClass(StrEnum):
    new_inquiry = "new_inquiry"
    active = "active"
    lapsed = "lapsed"
    contacted = "contacted"
    tour_scheduled = "tour_scheduled"
    tour_completed = "tour_completed"
    toured = "toured"
    converted = "converted"
    declined = "declined"
    reopened = "reopened"
    closed_other = "closed_other"


class TransactionState(StrEnum):
    pending = "pending"
    settled = "settled"
    partially_refunded = "partially_refunded"
    refunded = "refunded"
    voided = "voided"


class ProductClass(StrEnum):
    premium_ticket = "premium_ticket"
    season_pass = "season_pass"
    day_ticket = "day_ticket"
    lodging = "lodging"
    family_ticket = "family_ticket"
    youth_program = "youth_program"
    lesson = "lesson"
    camp = "camp"
    junior_membership = "junior_membership"
    other = "other"


class ReversalKind(StrEnum):
    refund = "refund"
    void = "void"
    chargeback = "chargeback"


class StayState(StrEnum):
    booked = "booked"
    completed = "completed"
    cancelled = "cancelled"
    no_show = "no_show"
    refunded = "refunded"


class RoomClass(StrEnum):
    standard = "standard"
    premium = "premium"
    suite = "suite"
    other = "other"


class PartyRole(StrEnum):
    booker = "booker"
    payer = "payer"
    guest = "guest"


class InquiryClass(StrEnum):
    general = "general"
    membership = "membership"
    event = "event"
    lodging = "lodging"
    other = "other"


class FamilyRelationshipClass(StrEnum):
    parent_of = "parent_of"
    guardian_of = "guardian_of"
    dependent_of = "dependent_of"


class FamilyDeclaredBasis(StrEnum):
    source_household = "source_household"
    source_dependent_record = "source_dependent_record"
    source_booking_party = "source_booking_party"
    source_explicit_link = "source_explicit_link"


class FamilyShape(StrEnum):
    children_present = "children_present"
    children_age_bands = "children_age_bands"
    family_activity_level = "family_activity_level"
    multi_generation_tie = "multi_generation_tie"


FAMILY_SLOT_NAMES: tuple[str, ...] = tuple(value.value for value in FamilyShape)


class _CanonicalBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    logical_source_event_key: NonBlank
    effective_at: AwareDatetime


class CanonicalCRMLead(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.crm_lead] = CanonicalEventKind.crm_lead
    subject_node_id: NonBlank
    lead_key: NonBlank
    received_at: AwareDatetime
    inquiry_class: InquiryClass | None = None


class CanonicalCRMPipelineEvent(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.crm_pipeline] = CanonicalEventKind.crm_pipeline
    subject_node_id: NonBlank
    lead_event_id: NonBlank
    pipeline_class: PipelineClass
    occurred_at: AwareDatetime
    # An adapter may carry an exact internal appearance token that the source returned on a
    # later read.  Absence stays unattributed; outcomes never guesses from household/time.
    appearance_id: NonBlank | None = None
    appearance_checksum: Checksum | None = None

    @model_validator(mode="after")
    def _paired_appearance(self) -> CanonicalCRMPipelineEvent:
        if (self.appearance_id is None) != (self.appearance_checksum is None):
            raise ValueError("appearance ID and checksum must be supplied together")
        return self


class CanonicalRosterEvent(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.crm_roster] = CanonicalEventKind.crm_roster
    subject_node_id: NonBlank
    roster_class: RosterClass
    roster_status: RosterStatus
    age_eligibility: AgeEligibility
    life_status: LifeStatus
    member_since: AwareDatetime | None = None
    age_band: NonBlank | None = None


class CanonicalPOSCustomer(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.pos_customer] = CanonicalEventKind.pos_customer
    subject_node_id: NonBlank
    customer_key: NonBlank
    age_eligibility: AgeEligibility


class CanonicalPOSTransaction(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.pos_transaction] = CanonicalEventKind.pos_transaction
    purchaser_subject_node_id: NonBlank
    transaction_key: NonBlank
    transaction_state: TransactionState
    occurred_at: AwareDatetime
    currency: Currency
    gross_minor_units: int = Field(ge=0)
    party_size: int | None = Field(default=None, ge=1)


class CanonicalPOSLineItem(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.pos_line_item] = CanonicalEventKind.pos_line_item
    transaction_event_id: NonBlank
    line_item_key: NonBlank
    beneficiary_subject_node_id: NonBlank | None = None
    product_class: ProductClass
    quantity: int = Field(gt=0)
    net_minor_units: int = Field(ge=0)
    currency: Currency


class CanonicalPOSReversal(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.pos_reversal] = CanonicalEventKind.pos_reversal
    reversal_key: NonBlank
    target_transaction_event_id: NonBlank | None = None
    target_line_item_event_id: NonBlank | None = None
    reversal_kind: ReversalKind
    reversed_minor_units: int = Field(gt=0)
    currency: Currency
    occurred_at: AwareDatetime

    @model_validator(mode="after")
    def _one_target(self) -> CanonicalPOSReversal:
        if (self.target_transaction_event_id is None) == (self.target_line_item_event_id is None):
            raise ValueError("a reversal requires exactly one target")
        return self


class CanonicalStay(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.stay] = CanonicalEventKind.stay
    stay_key: NonBlank
    booker_subject_node_id: NonBlank | None = None
    stay_state: StayState
    check_in_at: AwareDatetime
    check_out_at: AwareDatetime
    party_size: int | None = Field(default=None, ge=1)
    room_class: RoomClass
    net_minor_units: int | None = Field(default=None, ge=0)
    currency: Currency | None = None

    @model_validator(mode="after")
    def _valid_stay(self) -> CanonicalStay:
        if self.check_out_at <= self.check_in_at:
            raise ValueError("check_out_at must follow check_in_at")
        if (self.net_minor_units is None) != (self.currency is None):
            raise ValueError("stay money requires both amount and currency")
        return self


class CanonicalBookingPartyObservation(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.booking_party] = CanonicalEventKind.booking_party
    booking_key: NonBlank
    stay_event_id: NonBlank | None = None
    transaction_event_id: NonBlank | None = None
    subject_node_id: NonBlank
    party_role: PartyRole
    party_member_key: NonBlank

    @model_validator(mode="after")
    def _one_parent(self) -> CanonicalBookingPartyObservation:
        if (self.stay_event_id is None) == (self.transaction_event_id is None):
            raise ValueError("booking party requires exactly one stay or transaction")
        return self


class CanonicalScanObservation(_CanonicalBody):
    event_kind: Literal[CanonicalEventKind.scan_observation] = CanonicalEventKind.scan_observation
    scan_key: NonBlank
    media_key: NonBlank
    subject_node_id: NonBlank | None = None
    location_key: NonBlank
    occurred_at: AwareDatetime


class CanonicalFamilyRelationshipObservation(_CanonicalBody):
    """One source-declared family relationship; it never infers kinship."""

    event_kind: Literal[CanonicalEventKind.family_relationship] = (
        CanonicalEventKind.family_relationship
    )
    relationship_key: NonBlank
    subject_node_id: NonBlank
    related_subject_node_id: NonBlank
    relationship_class: FamilyRelationshipClass
    related_age_eligibility: AgeEligibility
    declared_basis: FamilyDeclaredBasis

    @model_validator(mode="after")
    def _different_subjects(self) -> CanonicalFamilyRelationshipObservation:
        if self.subject_node_id == self.related_subject_node_id:
            raise ValueError("a family relationship requires two distinct subject nodes")
        return self


class CanonicalSupersession(_CanonicalBody):
    """A source-side deletion or merge, recorded as a revision rather than an edit.

    ADR-0018 §4: source-side deletions and merges *supersede*, they do not erase. The
    superseded row stays exactly where it was, every provenance chain into it stays
    resolvable, and point-in-time readers older than ``effective_at`` still see it. What
    changes is that current readers stop treating it as current.

    ``superseded_event_kind`` is carried rather than looked up so the projection layer can
    retire the right slot without a second read, and so a manifest of what a supersession
    did is legible without joining back to the event it names.

    A merge records the survivor and nothing more. **Source-side merge authority is not
    product-side merge authority** (spec §3.4): no product identity is merged here, and any
    cross-node consequence goes through Phase 8.15's hold machinery.

    ``signal_artifact_checksum`` and ``signal_replay_id`` name the batch that carried the
    signal. They are on the body rather than left to provenance alone because an
    absent-from-snapshot supersession has no row of its own — its evidence is that a batch
    *declared complete* did not contain the record — and "which batch" is then the whole
    claim. Provenance for that style names the batch's lowest-ordinal observation as the
    carrier; the body is what says the derivation was absence, not that row.
    """

    event_kind: Literal[CanonicalEventKind.supersession] = CanonicalEventKind.supersession
    supersession_key: NonBlank
    superseded_event_id: NonBlank
    superseded_event_kind: CanonicalEventKind
    subject_node_id: NonBlank
    supersession_kind: SupersessionKind
    signal_style: SupersessionSignalStyle
    signal_artifact_checksum: Checksum
    signal_replay_id: NonBlank
    survivor_event_id: NonBlank | None = None
    survivor_subject_node_id: NonBlank | None = None

    @model_validator(mode="after")
    def _merge_names_a_survivor_and_deletion_names_none(self) -> CanonicalSupersession:
        merge = self.supersession_kind is SupersessionKind.source_merge
        survivor = self.survivor_event_id is not None or self.survivor_subject_node_id is not None
        if merge and not survivor:
            raise ValueError("a source merge must record the survivor it merged into")
        if not merge and survivor:
            raise ValueError("a source deletion has no survivor to record")
        if self.superseded_event_kind is CanonicalEventKind.supersession:
            raise ValueError("a supersession cannot supersede another supersession")
        if self.survivor_event_id == self.superseded_event_id:
            raise ValueError("a record cannot be merged into itself")
        return self


CanonicalEventBody: TypeAlias = Annotated[
    CanonicalCRMLead
    | CanonicalCRMPipelineEvent
    | CanonicalRosterEvent
    | CanonicalPOSCustomer
    | CanonicalPOSTransaction
    | CanonicalPOSLineItem
    | CanonicalPOSReversal
    | CanonicalStay
    | CanonicalBookingPartyObservation
    | CanonicalScanObservation
    | CanonicalFamilyRelationshipObservation
    | CanonicalSupersession,
    Field(discriminator="event_kind"),
]

CANONICAL_MODEL_BY_KIND: dict[CanonicalEventKind, type[_CanonicalBody]] = {
    CanonicalEventKind.crm_lead: CanonicalCRMLead,
    CanonicalEventKind.crm_pipeline: CanonicalCRMPipelineEvent,
    CanonicalEventKind.crm_roster: CanonicalRosterEvent,
    CanonicalEventKind.pos_customer: CanonicalPOSCustomer,
    CanonicalEventKind.pos_transaction: CanonicalPOSTransaction,
    CanonicalEventKind.pos_line_item: CanonicalPOSLineItem,
    CanonicalEventKind.pos_reversal: CanonicalPOSReversal,
    CanonicalEventKind.stay: CanonicalStay,
    CanonicalEventKind.booking_party: CanonicalBookingPartyObservation,
    CanonicalEventKind.scan_observation: CanonicalScanObservation,
    CanonicalEventKind.family_relationship: CanonicalFamilyRelationshipObservation,
    CanonicalEventKind.supersession: CanonicalSupersession,
}


class FirstPartyProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    replay_id: NonBlank
    observation_id: NonBlank
    artifact_checksum: Checksum
    row_ordinal: int = Field(ge=0)
    source_record_id: NonBlank
    mapping_id: NonBlank
    mapping_version: NonBlank
    approved_mapping_checksum: Checksum
    binding_id: NonBlank
    binding_version: NonBlank
    binding_checksum: Checksum
    canonical_schema_version: NonBlank
    history_complete: bool
    mapping_approved_at: AwareDatetime
    binding_approved_at: AwareDatetime
    observed_at: AwareDatetime | None = None
    effective_at: AwareDatetime
    applied_at: AwareDatetime
    content_checksum: Checksum

    @model_validator(mode="after")
    def _scope_origin_matrix(self) -> FirstPartyProvenance:
        if self.origin_class in {OriginClass.synthetic, OriginClass.recorded_fixture}:
            if self.evidence_scope is not EvidenceScope.fixture:
                raise ValueError("synthetic and recorded_fixture origins require fixture scope")
        elif self.evidence_scope not in {EvidenceScope.shadow, EvidenceScope.production}:
            raise ValueError("live origin requires shadow or production scope")
        return self


class FirstPartySourceRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    source_class: FirstPartySourceClass
    capability: CapabilityKey
    registered_at: AwareDatetime

    @model_validator(mode="after")
    def _matrix(self) -> FirstPartySourceRegistration:
        # Reuse the canonical provenance validator as the single matrix definition.
        if self.origin_class in {OriginClass.synthetic, OriginClass.recorded_fixture}:
            if self.evidence_scope is not EvidenceScope.fixture:
                raise ValueError("synthetic and recorded_fixture origins require fixture scope")
        elif self.evidence_scope not in {EvidenceScope.shadow, EvidenceScope.production}:
            raise ValueError("live origin requires shadow or production scope")
        return self


class SupersessionSignalDeclaration(BaseModel):
    """How *this* source says a record stopped being current (spec §3).

    Mapping-declared rather than inferred, because the two styles are mutually destructive
    if guessed wrong: reading a partial batch as a full snapshot supersedes every record
    the batch happened not to carry. A binding that declares nothing supersedes nothing,
    which is the only safe default for a source whose real signals Phase 9.1/9.2 discovery
    has not established yet (spec §10).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    style: SupersessionSignalStyle
    #: ``tombstone_row``: the raw field whose truthy value marks the record deleted.
    deletion_flag_field: NonBlank | None = None
    #: ``tombstone_row``: the raw field naming the surviving *logical key* of a merge. A
    #: tombstone carrying it is a merge; one without it is a deletion.
    merge_survivor_key_field: NonBlank | None = None

    @model_validator(mode="after")
    def _style_names_what_it_needs(self) -> SupersessionSignalDeclaration:
        if self.style is SupersessionSignalStyle.tombstone_row:
            if self.deletion_flag_field is None:
                raise ValueError("a tombstone-row signal must name the field that marks deletion")
            return self
        if self.deletion_flag_field is not None or self.merge_survivor_key_field is not None:
            raise ValueError(
                "an absent-from-snapshot signal reads absence, not fields: declaring a "
                "tombstone field here would put two disagreeing signals in one binding"
            )
        return self


class CanonicalMappingBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    binding_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    version: NonBlank
    binding_checksum: Checksum
    mapping_id: NonBlank
    approved_mapping_checksum: Checksum
    event_kind: CanonicalEventKind
    canonical_schema_version: NonBlank
    logical_event_key_field: NonBlank
    subject_key_field: NonBlank | None = None
    subject_target_field: NonBlank | None = None
    related_subject_key_field: NonBlank | None = None
    related_subject_target_field: NonBlank | None = None
    field_map: dict[str, NonBlank]
    state_map: dict[str, str] = Field(default_factory=dict)
    product_map: dict[str, str] = Field(default_factory=dict)
    history_complete: bool = False
    #: Phase 8.16. Absent means this source has no declared deletion/merge signal, so no
    #: batch of it can supersede anything.
    supersession_signal: SupersessionSignalDeclaration | None = None
    proposed_at: AwareDatetime

    @field_validator("field_map")
    @classmethod
    def _nonempty_map(cls, value: dict[str, str]) -> dict[str, str]:
        if not value:
            raise ValueError("binding field_map cannot be empty")
        return value

    @model_validator(mode="after")
    def _closed_targets(self) -> CanonicalMappingBinding:
        model = CANONICAL_MODEL_BY_KIND[self.event_kind]
        allowed = set(model.model_fields) - {"event_kind"}
        unknown = set(self.field_map) - allowed
        if unknown:
            raise ValueError("unknown canonical binding targets: " + ", ".join(sorted(unknown)))
        if (self.subject_key_field is None) != (self.subject_target_field is None):
            raise ValueError("subject key and target fields must be declared together")
        if self.subject_target_field is not None and self.subject_target_field not in allowed:
            raise ValueError("subject target is not a field on the selected canonical model")
        if (self.related_subject_key_field is None) != (self.related_subject_target_field is None):
            raise ValueError("related subject key and target fields must be declared together")
        if (
            self.related_subject_target_field is not None
            and self.related_subject_target_field not in allowed
        ):
            raise ValueError(
                "related subject target is not a field on the selected canonical model"
            )
        if self.event_kind is CanonicalEventKind.supersession:
            raise ValueError(
                "a supersession is never bound directly from a source field map: it is "
                "derived from the bound event's own declared deletion signal (spec §3.1)"
            )
        if self.supersession_signal is not None and self.subject_target_field is None:
            raise ValueError(
                "a supersession signal needs the bound event's subject, because the "
                "revision it appends retires that subject's slot"
            )
        if self.event_kind is CanonicalEventKind.family_relationship and (
            self.subject_target_field != "subject_node_id"
            or self.related_subject_target_field != "related_subject_node_id"
        ):
            raise ValueError(
                "family relationship bindings require primary and related source subject keys"
            )
        return self


def canonical_binding_checksum(binding: CanonicalMappingBinding) -> str:
    document = binding.model_dump(mode="json", exclude={"binding_checksum"})
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


class CanonicalBindingApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    approval_id: NonBlank
    binding_id: NonBlank
    expected_binding_checksum: Checksum
    actor: NonBlank
    decision_ref: NonBlank
    approved_at: AwareDatetime


class FirstPartySubjectNode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    subject_node_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    source_subject_key: NonBlank
    provisional_person_id: NonBlank
    provisional_household_id: NonBlank
    created_at: AwareDatetime


class FirstPartySubjectAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    assignment_id: NonBlank
    subject_node_id: NonBlank
    assignment_method: Literal[
        "source_local_provisional",
        "approved_exact_shared_id",
        "authenticated_operator",
        "fixture_manifest",
    ]
    product_person_id: NonBlank
    product_household_id: NonBlank
    evidence_scope: EvidenceScope
    evidence_ref: NonBlank
    assigned_at: AwareDatetime


class FirstPartyFactProjection(BaseModel):
    """Immutable semantic fact; current slots are a repairable cache over these rows."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    scoped_fact_id: NonBlank
    revision_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    subject_node_id: NonBlank | None = None
    fact_name: NonBlank
    fact_value: dict[str, object]
    valid_from: AwareDatetime


class FamilyRelationshipFact(BaseModel):
    """Append-only, source-backed relationship derived inside canonical apply."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    relationship_fact_id: NonBlank
    revision_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    subject_node_id: NonBlank
    related_subject_node_id: NonBlank
    relationship_class: FamilyRelationshipClass
    related_age_eligibility: AgeEligibility
    declared_basis: FamilyDeclaredBasis
    effective_at: AwareDatetime


class FamilyRelationshipHoldReason(StrEnum):
    unknown_age = "unknown_age"
    conflicting_declaration = "conflicting_declaration"
    cross_source_link_required = "cross_source_link_required"
    subject_missing = "subject_missing"


class FamilyRelationshipHold(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    hold_id: NonBlank
    relationship_fact_id: NonBlank
    reason: FamilyRelationshipHoldReason
    subject_node_id: NonBlank
    related_subject_node_id: NonBlank
    evidence_refs: tuple[NonBlank, ...]
    created_at: AwareDatetime


class FirstPartySlotProjection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    subject_node_id: NonBlank
    slot_name: NonBlank
    evidence_scope: EvidenceScope
    state: Literal["CONFIRMED", "ABSENT", "UNKNOWN", "CONTRADICTED"]
    slot_value: dict[str, object] | None = None
    supporting_revision_id: NonBlank | None = None
    computed_at: AwareDatetime

    @model_validator(mode="after")
    def _unknown_has_no_invented_value(self) -> FirstPartySlotProjection:
        if self.state == "UNKNOWN" and self.slot_value is not None:
            raise ValueError("UNKNOWN slots cannot carry a value")
        if self.state != "UNKNOWN" and self.supporting_revision_id is None:
            raise ValueError("resolved first-party slots require a supporting revision")
        return self


class CanonicalLogicalEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    event_id: NonBlank
    source_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    event_kind: CanonicalEventKind
    logical_source_event_key: NonBlank
    created_at: AwareDatetime


class CanonicalEventRevision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision_id: NonBlank
    event_id: NonBlank
    body: CanonicalEventBody
    provenance: FirstPartyProvenance
    effective_at: AwareDatetime
    observed_at: AwareDatetime | None = None
    applied_at: AwareDatetime
    content_checksum: Checksum


class CanonicalRevisionObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision_id: NonBlank
    observation_id: NonBlank
    replay_id: NonBlank
    linked_at: AwareDatetime


class CanonicalApplyState(StrEnum):
    running = "running"
    complete = "complete"
    failed = "failed"


class CanonicalApplyKey(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    replay_id: NonBlank
    binding_id: NonBlank
    binding_checksum: Checksum
    canonical_schema_version: NonBlank
    effective_cutoff: AwareDatetime
    origin_class: OriginClass


class CanonicalApplyReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    apply_id: NonBlank
    key: CanonicalApplyKey
    state: CanonicalApplyState
    claim_token: Checksum | None = Field(default=None, exclude=True, repr=False)
    attempt: int = Field(ge=1)
    lease_expires_at: AwareDatetime | None = None
    event_count: int = Field(ge=0)
    revision_count: int = Field(ge=0)
    quarantine_count: int = Field(ge=0)
    subject_count: int = Field(default=0, ge=0)
    observation_link_count: int = Field(default=0, ge=0)
    assignment_count: int = Field(default=0, ge=0)
    fact_count: int = Field(default=0, ge=0)
    slot_count: int = Field(default=0, ge=0)
    decision_count: int = Field(default=0, ge=0)
    admission_count: int = Field(default=0, ge=0)
    child_manifest_checksum: Checksum | None = None
    content_checksum: Checksum | None = None
    started_at: AwareDatetime
    completed_at: AwareDatetime | None = None


class CanonicalApplyQuarantine(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    apply_id: NonBlank
    observation_id: NonBlank
    reason: Literal[
        "missing_identity_key",
        "unknown_mapping_version",
        "invalid_canonical_body",
        "reversal_inconsistency",
        # Phase 8.16: a deletion or merge signal naming a record this source never sent
        # us, or one already superseded. Quarantined rather than fatal — a source's own
        # housekeeping must not be able to stop its ingest (spec §3).
        "supersession_target_absent",
    ]
    recorded_at: AwareDatetime


class DetectorKind(StrEnum):
    inbound_lead = "inbound_lead"
    tied_passholder = "tied_passholder"
    premium_ticket = "premium_ticket"
    season_pass = "season_pass"
    lodging = "lodging"
    lapsed_reactivated = "lapsed_reactivated"
    succession = "succession"


class DetectorDecisionState(StrEnum):
    eligible = "eligible"
    held = "held"
    withdrawn = "withdrawn"
    inert = "inert"


class DetectorRule(BaseModel):
    """One explicit detector policy; semantic and monetary defaults are forbidden."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    detector: DetectorKind
    required_event_kinds: tuple[CanonicalEventKind, ...]
    approved_binding_ids: tuple[NonBlank, ...]
    history_window_days: int = Field(gt=0)
    complete_history_required: bool
    entry_strength: float = Field(gt=0, le=1)
    cooldown_seconds: int = Field(ge=0)
    admitted_product_classes: tuple[ProductClass, ...] = ()
    admitted_pipeline_classes: tuple[PipelineClass, ...] = ()
    threshold_minor_units: int | None = Field(default=None, ge=0)
    premium_mix_minimum: float | None = Field(default=None, ge=0, le=1)
    minimum_cadence_days: int | None = Field(default=None, ge=0)
    lapse_interval_days: int | None = Field(default=None, gt=0)
    currency: Currency | None = None
    minimum_count: int = Field(ge=1)
    normalization_rule: Literal["none", "per_person", "premium_mix"]
    eligibility_age_bands: tuple[NonBlank, ...] = ()
    eligibility_product_classes: tuple[ProductClass, ...] = ()
    eligibility_mapping_ref: NonBlank | None = None

    @model_validator(mode="after")
    def _complete_detector_semantics(self) -> DetectorRule:
        if not self.required_event_kinds or not self.approved_binding_ids:
            raise ValueError("detector rules require event kinds and approved bindings")
        if (
            self.detector
            in {
                DetectorKind.tied_passholder,
                DetectorKind.premium_ticket,
                DetectorKind.season_pass,
            }
            and not self.admitted_product_classes
        ):
            raise ValueError("POS detectors require admitted product classes")
        required_by_detector = {
            DetectorKind.tied_passholder: {
                CanonicalEventKind.pos_customer,
                CanonicalEventKind.pos_transaction,
                CanonicalEventKind.pos_line_item,
                CanonicalEventKind.pos_reversal,
                CanonicalEventKind.booking_party,
                CanonicalEventKind.crm_roster,
            },
            DetectorKind.premium_ticket: {
                CanonicalEventKind.pos_transaction,
                CanonicalEventKind.pos_line_item,
                CanonicalEventKind.pos_reversal,
            },
            DetectorKind.season_pass: {
                CanonicalEventKind.pos_transaction,
                CanonicalEventKind.pos_line_item,
                CanonicalEventKind.pos_reversal,
            },
            DetectorKind.lodging: {
                CanonicalEventKind.stay,
                CanonicalEventKind.booking_party,
            },
            DetectorKind.lapsed_reactivated: {
                CanonicalEventKind.crm_pipeline,
                CanonicalEventKind.pos_transaction,
                CanonicalEventKind.pos_line_item,
                CanonicalEventKind.pos_reversal,
                CanonicalEventKind.stay,
            },
            DetectorKind.succession: {
                CanonicalEventKind.family_relationship,
                CanonicalEventKind.crm_roster,
            },
        }
        missing = required_by_detector.get(self.detector, set()) - set(self.required_event_kinds)
        if missing:
            raise ValueError(
                "detector rule omits required canonical event kinds: "
                + ", ".join(sorted(kind.value for kind in missing))
            )
        if self.detector is DetectorKind.premium_ticket:
            if self.normalization_rule == "per_person" and self.threshold_minor_units is None:
                raise ValueError("per-person premium rules require a monetary threshold")
            if self.normalization_rule == "premium_mix" and self.premium_mix_minimum is None:
                raise ValueError("premium-mix rules require an explicit mix threshold")
        if self.detector is DetectorKind.season_pass and self.minimum_cadence_days is None:
            raise ValueError("season-pass rules require an explicit cadence")
        if self.detector is DetectorKind.lapsed_reactivated and (
            not self.admitted_pipeline_classes or self.lapse_interval_days is None
        ):
            raise ValueError("lapsed-reactivated rules require pipeline classes and interval")
        if self.detector is not DetectorKind.succession and (
            self.eligibility_age_bands
            or self.eligibility_product_classes
            or self.eligibility_mapping_ref is not None
        ):
            raise ValueError("succession eligibility mapping fields belong only to succession")
        if self.threshold_minor_units is not None and self.currency is None:
            raise ValueError("monetary thresholds require an explicit currency")
        return self


class DetectorPolicyVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: NonBlank
    policy_checksum: Checksum
    applied_config_checksum: Checksum
    rules: tuple[DetectorRule, ...]
    stronger_entry_order: tuple[DetectorKind, ...]
    created_at: AwareDatetime

    @model_validator(mode="after")
    def _one_rule_and_complete_order(self) -> DetectorPolicyVersion:
        detectors = tuple(rule.detector for rule in self.rules)
        if len(set(detectors)) != len(detectors):
            raise ValueError("policy has duplicate detector rules")
        if set(detectors) != set(self.stronger_entry_order):
            raise ValueError(
                "stronger_entry_order must name every configured detector exactly once"
            )
        return self


def detector_policy_checksum(policy: DetectorPolicyVersion) -> str:
    document = policy.model_dump(mode="json", exclude={"policy_checksum"})
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


class FirstPartyPrincipalPosture(BaseModel):
    """Non-secret verdict for the isolated semantic-writer database login."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    principal: NonBlank
    first_party_authority_allowed: bool
    runtime_authority_allowed: bool


class DetectorReasonInputs(BaseModel):
    """Closed, reconstructible evidence common to every detector decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    detector: DetectorKind
    revision_ids: tuple[NonBlank, ...]
    subject_node_id: NonBlank
    net_minor_units: int | None = None
    net_quantity: int | None = None
    party_size: int | None = None
    count: int | None = None
    premium_minor_units: int | None = None
    total_minor_units: int | None = None
    premium_mix: float | None = Field(default=None, ge=0, le=1)
    cadence_days: int | None = Field(default=None, ge=0)
    history_window_days: int
    lapse_interval_days: int | None = Field(default=None, gt=0)
    first_at: AwareDatetime | None = None
    last_at: AwareDatetime | None = None
    history_complete: bool
    threshold_minor_units: int | None = None
    currency: Currency | None = None
    parent_subject_node_id: NonBlank | None = None
    relationship_revision_id: NonBlank | None = None
    eligibility_mapping_ref: NonBlank | None = None


class DetectorDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    decision_id: NonBlank
    detector: DetectorKind
    state: DetectorDecisionState
    subject_node_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    policy_version: NonBlank
    policy_checksum: Checksum
    applied_config_checksum: Checksum
    reason_inputs: DetectorReasonInputs
    reason_input_checksum: Checksum
    mapping_checksums: tuple[Checksum, ...]
    cutoff: AwareDatetime
    strength: float = Field(ge=0, le=1)
    prior_decision_id: NonBlank | None = None
    invalidating_revision_id: NonBlank | None = None
    decided_at: AwareDatetime


class CandidateAdmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    effect_id: NonBlank
    decision_id: NonBlank
    subject_node_id: NonBlank
    provisional_household_id: NonBlank
    evidence_scope: EvidenceScope
    origin_class: OriginClass
    applied_config_checksum: Checksum
    capability_fingerprint: Checksum | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    candidate_event: CandidateEvent
    state: Literal["eligible", "withdrawn"]
    withdraws_effect_id: NonBlank | None = None
    admitted_at: AwareDatetime
    withdrawn_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _candidate_projection_matches(self) -> CandidateAdmission:
        if str(self.candidate_event.household) != self.provisional_household_id:
            raise ValueError("candidate event household must be the provisional household")
        if str(self.candidate_event.evidence_ref) != self.effect_id:
            raise ValueError("candidate event evidence_ref must equal effect_id")
        if self.state == "eligible" and self.withdraws_effect_id is not None:
            raise ValueError("eligible admissions cannot withdraw another effect")
        if self.state == "withdrawn" and self.withdraws_effect_id is None:
            raise ValueError("withdrawn admissions must name the prior effect")
        if (self.state == "eligible") != (self.withdrawn_at is None):
            raise ValueError("withdrawn_at must be present exactly for withdrawals")
        return self


def first_party_event_id(
    source_id: str,
    scope: EvidenceScope,
    origin: OriginClass,
    event_kind: CanonicalEventKind,
    logical_source_event_key: str,
) -> str:
    value = [source_id, scope.value, origin.value, event_kind.value, logical_source_event_key]
    return "first-party-event-" + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def first_party_revision_id(
    event_id: str,
    canonical_schema_version: str,
    binding_id: str,
    binding_checksum: str,
    approved_mapping_checksum: str,
    effective_at: datetime,
    body: CanonicalEventBody,
) -> str:
    def normalized(value: object) -> object:
        if isinstance(value, datetime):
            return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if isinstance(value, dict):
            return {key: normalized(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [normalized(item) for item in value]
        return value

    value = [
        event_id,
        canonical_schema_version,
        binding_id,
        binding_checksum,
        approved_mapping_checksum,
        normalized(effective_at),
        normalized(body.model_dump(mode="python")),
    ]
    return "first-party-revision-" + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def family_relationship_id(prefix: str, value: object) -> str:
    return f"family-{prefix}-" + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def project_family_relationships(
    revisions: tuple[CanonicalEventRevision, ...],
    subjects: dict[str, FirstPartySubjectNode],
) -> tuple[tuple[FamilyRelationshipFact, ...], tuple[FamilyRelationshipHold, ...]]:
    """Project declared relationships and conservative holds from one current snapshot."""
    current_by_event: dict[str, CanonicalEventRevision] = {}
    for row in revisions:
        if not isinstance(row.body, CanonicalFamilyRelationshipObservation):
            continue
        old = current_by_event.get(row.event_id)
        order = (
            row.effective_at,
            row.observed_at or row.effective_at,
            row.applied_at,
            row.revision_id,
        )
        if old is None or order > (
            old.effective_at,
            old.observed_at or old.effective_at,
            old.applied_at,
            old.revision_id,
        ):
            current_by_event[row.event_id] = row
    relationship_rows = tuple(current_by_event.values())
    facts: list[FamilyRelationshipFact] = []
    holds: list[FamilyRelationshipHold] = []
    by_pair: dict[tuple[str, str], set[tuple[FamilyRelationshipClass, AgeEligibility]]] = {}
    for row in relationship_rows:
        body = row.body
        assert isinstance(body, CanonicalFamilyRelationshipObservation)
        pair = (body.subject_node_id, body.related_subject_node_id)
        by_pair.setdefault(pair, set()).add((body.relationship_class, body.related_age_eligibility))
        fact_id = family_relationship_id("relationship", row.revision_id)
        fact = FamilyRelationshipFact(
            relationship_fact_id=fact_id,
            revision_id=row.revision_id,
            source_id=row.provenance.source_id,
            evidence_scope=row.provenance.evidence_scope,
            origin_class=row.provenance.origin_class,
            subject_node_id=body.subject_node_id,
            related_subject_node_id=body.related_subject_node_id,
            relationship_class=body.relationship_class,
            related_age_eligibility=body.related_age_eligibility,
            declared_basis=body.declared_basis,
            effective_at=body.effective_at,
        )
        facts.append(fact)
        parent = subjects.get(body.subject_node_id)
        related = subjects.get(body.related_subject_node_id)
        reason: FamilyRelationshipHoldReason | None = None
        evidence_refs: tuple[str, ...] = (row.revision_id,)
        if parent is None or related is None:
            reason = FamilyRelationshipHoldReason.subject_missing
        elif parent.source_id != related.source_id:
            reason = FamilyRelationshipHoldReason.cross_source_link_required
            evidence_refs = (
                row.revision_id,
                "identity-link:household_composition",
                "identity-link:booking_party_overlap",
            )
        elif body.related_age_eligibility is AgeEligibility.unknown:
            reason = FamilyRelationshipHoldReason.unknown_age
        if reason is not None:
            holds.append(
                FamilyRelationshipHold(
                    hold_id=family_relationship_id(
                        "hold", [fact_id, reason.value, list(evidence_refs)]
                    ),
                    relationship_fact_id=fact_id,
                    reason=reason,
                    subject_node_id=body.subject_node_id,
                    related_subject_node_id=body.related_subject_node_id,
                    evidence_refs=evidence_refs,
                    created_at=row.applied_at,
                )
            )
    conflicted_pairs: set[tuple[str, str]] = set()
    for fact in facts:
        pair = (fact.subject_node_id, fact.related_subject_node_id)
        if len(by_pair[pair]) <= 1 or pair in conflicted_pairs:
            continue
        conflicted_pairs.add(pair)
        evidence_refs = tuple(
            sorted(
                row.revision_id
                for row in relationship_rows
                if isinstance(row.body, CanonicalFamilyRelationshipObservation)
                if (row.body.subject_node_id, row.body.related_subject_node_id) == pair
            )
        )
        holds.append(
            FamilyRelationshipHold(
                hold_id=family_relationship_id("hold", [pair, "conflict", evidence_refs]),
                relationship_fact_id=fact.relationship_fact_id,
                reason=FamilyRelationshipHoldReason.conflicting_declaration,
                subject_node_id=fact.subject_node_id,
                related_subject_node_id=fact.related_subject_node_id,
                evidence_refs=evidence_refs,
                created_at=max(
                    row.applied_at
                    for row in relationship_rows
                    if isinstance(row.body, CanonicalFamilyRelationshipObservation)
                    if (row.body.subject_node_id, row.body.related_subject_node_id) == pair
                ),
            )
        )
    return tuple(facts), tuple({row.hold_id: row for row in holds}.values())


def project_family_composition(
    revisions: tuple[CanonicalEventRevision, ...],
    subjects: dict[str, FirstPartySubjectNode],
    *,
    computed_at: datetime,
) -> tuple[tuple[FirstPartyFactProjection, ...], tuple[FirstPartySlotProjection, ...]]:
    """Build minimized family facts and UNKNOWN-by-default family slots."""
    current: dict[str, CanonicalEventRevision] = {}
    for row in revisions:
        old = current.get(row.event_id)
        order = (
            row.effective_at,
            row.observed_at or row.effective_at,
            row.applied_at,
            row.revision_id,
        )
        if old is None or order > (
            old.effective_at,
            old.observed_at or old.effective_at,
            old.applied_at,
            old.revision_id,
        ):
            current[row.event_id] = row
    rows = tuple(current.values())
    relationships: list[tuple[CanonicalEventRevision, CanonicalFamilyRelationshipObservation]] = []
    roster_by_subject: dict[str, CanonicalRosterEvent] = {}
    activities: list[tuple[str, CanonicalPOSLineItem]] = []
    for row in rows:
        body = row.body
        if isinstance(body, CanonicalFamilyRelationshipObservation):
            relationships.append((row, body))
        elif isinstance(body, CanonicalRosterEvent):
            roster_by_subject[body.subject_node_id] = body
        elif isinstance(body, CanonicalPOSLineItem) and body.product_class in {
            ProductClass.family_ticket,
            ProductClass.youth_program,
            ProductClass.lesson,
            ProductClass.camp,
        }:
            activities.append((row.event_id, body))
    facts: list[FirstPartyFactProjection] = []
    slots: dict[tuple[str, str, EvidenceScope], FirstPartySlotProjection] = {}
    for subject in subjects.values():
        for slot_name in FAMILY_SLOT_NAMES:
            slots[(subject.subject_node_id, slot_name, subject.evidence_scope)] = (
                FirstPartySlotProjection(
                    subject_node_id=subject.subject_node_id,
                    slot_name=slot_name,
                    evidence_scope=subject.evidence_scope,
                    state="UNKNOWN",
                    computed_at=computed_at,
                )
            )
    by_parent: dict[
        str, list[tuple[CanonicalEventRevision, CanonicalFamilyRelationshipObservation]]
    ] = {}
    for row, body in relationships:
        by_parent.setdefault(body.subject_node_id, []).append((row, body))
    for parent_id, relation_rows in by_parent.items():
        parent = subjects.get(parent_id)
        if parent is None:
            continue
        relation_rows.sort(key=lambda item: (item[0].effective_at, item[0].revision_id))
        support, _support_body = relation_rows[-1]
        related_ids = tuple(
            dict.fromkeys(body.related_subject_node_id for _row, body in relation_rows)
        )
        bands = tuple(
            sorted(
                {
                    roster.age_band
                    for related_id in related_ids
                    if (roster := roster_by_subject.get(related_id)) is not None
                    and roster.age_band is not None
                }
            )
        )
        adult_ids = tuple(
            sorted(
                {
                    body.related_subject_node_id
                    for _row, body in relation_rows
                    if body.related_age_eligibility is AgeEligibility.adult
                }
            )
        )
        activity_count = len(
            {
                event_id
                for event_id, body in activities
                if body.beneficiary_subject_node_id in related_ids
            }
        )
        value = {
            "children_count": len(related_ids),
            "children_age_bands": list(bands),
            "adult_child_count": len(adult_ids),
            "family_activity_event_count": activity_count,
        }
        facts.append(
            FirstPartyFactProjection(
                scoped_fact_id=family_relationship_id(
                    "composition-fact", [parent_id, support.revision_id, value]
                ),
                revision_id=support.revision_id,
                source_id=support.provenance.source_id,
                evidence_scope=support.provenance.evidence_scope,
                origin_class=support.provenance.origin_class,
                subject_node_id=parent_id,
                fact_name="family_composition",
                fact_value=value,
                valid_from=support.effective_at,
            )
        )

        confirmed_values: list[tuple[FamilyShape, dict[str, object]]] = [
            (FamilyShape.children_present, {"count": len(related_ids)})
        ]
        if bands:
            confirmed_values.append((FamilyShape.children_age_bands, {"bands": list(bands)}))
        if activity_count:
            confirmed_values.append(
                (FamilyShape.family_activity_level, {"event_count": activity_count})
            )
        if adult_ids:
            confirmed_values.append(
                (
                    FamilyShape.multi_generation_tie,
                    {"adult_child_subject_node_ids": list(adult_ids)},
                )
            )
        for slot_name, slot_value in confirmed_values:
            slots[(parent_id, slot_name.value, parent.evidence_scope)] = FirstPartySlotProjection(
                subject_node_id=parent_id,
                slot_name=slot_name.value,
                evidence_scope=parent.evidence_scope,
                state="CONFIRMED",
                slot_value=slot_value,
                supporting_revision_id=support.revision_id,
                computed_at=computed_at,
            )
    return tuple(facts), tuple(slots.values())


@runtime_checkable
class CanonicalMappingStore(Protocol):
    def register_first_party_source(
        self, registration: FirstPartySourceRegistration
    ) -> FirstPartySourceRegistration: ...
    def first_party_source(
        self, source_id: str, scope: EvidenceScope
    ) -> FirstPartySourceRegistration | None: ...
    def propose_canonical_binding(
        self, binding: CanonicalMappingBinding
    ) -> CanonicalMappingBinding: ...
    def approve_canonical_binding(
        self, approval: CanonicalBindingApproval
    ) -> CanonicalBindingApproval: ...
    def canonical_binding(self, binding_id: str) -> CanonicalMappingBinding | None: ...
    def canonical_binding_approval(self, binding_id: str) -> CanonicalBindingApproval | None: ...


@runtime_checkable
class CanonicalEventStore(Protocol):
    def claim_canonical_apply(
        self, receipt: CanonicalApplyReceipt
    ) -> CanonicalApplyReceipt | None: ...
    def complete_canonical_apply(
        self,
        receipt: CanonicalApplyReceipt,
        subjects: tuple[FirstPartySubjectNode, ...],
        events: tuple[CanonicalLogicalEvent, ...],
        revisions: tuple[CanonicalEventRevision, ...],
        links: tuple[CanonicalRevisionObservation, ...],
        quarantines: tuple[CanonicalApplyQuarantine, ...],
        assignments: tuple[FirstPartySubjectAssignment, ...] = (),
        facts: tuple[FirstPartyFactProjection, ...] = (),
        slots: tuple[FirstPartySlotProjection, ...] = (),
        decisions: tuple[DetectorDecision, ...] = (),
        admissions: tuple[CandidateAdmission, ...] = (),
    ) -> CanonicalApplyReceipt: ...
    def canonical_apply(self, key: CanonicalApplyKey) -> CanonicalApplyReceipt | None: ...
    def canonical_event(self, event_id: str) -> CanonicalLogicalEvent | None: ...
    def canonical_revision(self, revision_id: str) -> CanonicalEventRevision | None: ...
    def canonical_revisions_as_of(
        self, source_id: str, scope: EvidenceScope, cutoff: datetime
    ) -> tuple[CanonicalEventRevision, ...]: ...

    # Phase 8.6 needs every source's ``booking_party`` and ``scan_observation`` current
    # revisions, not one source's. Additive and read-only: same as-of semantics as
    # ``canonical_revisions_as_of``, widened across sources and narrowed to one kind.
    def canonical_revisions_by_kind(
        self, event_kind: CanonicalEventKind, scope: EvidenceScope, cutoff: datetime
    ) -> tuple[CanonicalEventRevision, ...]: ...

    def first_party_subject(self, subject_node_id: str) -> FirstPartySubjectNode | None: ...
    def first_party_assignment(
        self, subject_node_id: str
    ) -> FirstPartySubjectAssignment | None: ...
    def first_party_facts(self, subject_node_id: str) -> tuple[FirstPartyFactProjection, ...]: ...
    def first_party_slots(self, subject_node_id: str) -> tuple[FirstPartySlotProjection, ...]: ...
    def family_relationships(self, subject_node_id: str) -> tuple[FamilyRelationshipFact, ...]: ...
    def family_relationship_holds(
        self, subject_node_id: str
    ) -> tuple[FamilyRelationshipHold, ...]: ...


@runtime_checkable
class DetectorDecisionStore(Protocol):
    def persist_detector_policy(self, policy: DetectorPolicyVersion) -> DetectorPolicyVersion: ...
    def detector_policy(self, version: str) -> DetectorPolicyVersion | None: ...
    def append_detector_decisions(
        self, decisions: tuple[DetectorDecision, ...]
    ) -> tuple[DetectorDecision, ...]: ...
    def detector_decisions_for(self, subject_node_id: str) -> tuple[DetectorDecision, ...]: ...


@runtime_checkable
class CandidateExecutionStore(Protocol):
    """Exact-effect authorization held across spend-capable execution."""

    def validate_candidate_execution(self, household_id: str, effect_id: str | None) -> bool: ...

    def candidate_execution(
        self, household_id: str, effect_id: str | None = None
    ) -> AbstractContextManager[str | None]: ...


@runtime_checkable
class CandidateAdmissionStore(CandidateExecutionStore, Protocol):
    def apply_candidate_admissions(
        self, admissions: tuple[CandidateAdmission, ...]
    ) -> tuple[CandidateAdmission, ...]: ...
    def current_candidate_admissions(self) -> tuple[CandidateAdmission, ...]: ...

    def candidate_admission_allowed(self, effect_id: str) -> bool: ...

    def candidate_effect_for_execution(
        self, household_id: str, effect_id: str | None = None
    ) -> str | None: ...


@runtime_checkable
class FirstPartyStore(
    CanonicalMappingStore,
    CanonicalEventStore,
    DetectorDecisionStore,
    CandidateAdmissionStore,
    Protocol,
):
    pass


__all__ = [name for name in globals() if not name.startswith("_")]
