"""Validated descriptive-note handoff to future #618 production builders (#598 S3).

This is the exact source-note-to-measurement rail.  A future predictive feature or model
may consume independently admitted measurements through #618's aggregate path; it does
not reuse this source receipt as its predictive adoption decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from mip_contracts.adoption import (
    AcceptanceDecision,
    AcceptanceOutcome,
    AdoptedVersion,
    AdoptionCandidate,
    AdoptionEvent,
    AdoptionEventKind,
    CandidateQualification,
    CandidateSubjectKind,
    ReleaseClass,
)
from mip_contracts.notes import (
    NoteContext,
    NoteContextSet,
    NoteLifecycle,
    NoteMeasurementCandidate,
    NoteMeasurementQualifier,
    NoteMeasurementReceipt,
    NoteMeasurementReceiptReader,
    NoteQualification,
    NoteQualificationReason,
    NoteQualificationState,
    NoteSupportState,
)


class NoteMeasurementHandoffReason(StrEnum):
    producer_unavailable = "producer_unavailable"
    proposition_unsupported = "proposition_unsupported"
    hearsay_not_supported = "hearsay_not_supported"
    inactive_revision = "inactive_revision"
    disputed_lineage = "disputed_lineage"
    omitted_assertion = "omitted_assertion"
    measurement_receipt_unavailable = "measurement_receipt_unavailable"
    adoption_not_active = "adoption_not_active"
    measurement_rejected = "measurement_rejected"
    qualified = "qualified"


class NoteMeasurementProposal(BaseModel):
    """References emitted by an injected #618 builder, resolved again by this consumer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate: NoteMeasurementCandidate
    measurement_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    adoption_candidate_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    acceptance_decision_ref: str = Field(pattern=r"^[0-9a-f]{64}$")


@runtime_checkable
class NoteMeasurementProducer(Protocol):
    def propose(self, context: NoteContext) -> NoteMeasurementProposal | None: ...


@runtime_checkable
class AdoptionQualificationSnapshotLike(Protocol):
    candidate: AdoptionCandidate
    decision: AcceptanceDecision
    active: AdoptedVersion
    event: AdoptionEvent


@runtime_checkable
class ActiveAdoptionQualificationReader(Protocol):
    def active_adoption_qualification(
        self, *, candidate_ref: str, decision_ref: str
    ) -> AdoptionQualificationSnapshotLike | None: ...


@dataclass(frozen=True)
class NoteMeasurementHandoff:
    context: NoteContext
    candidate: NoteMeasurementCandidate | None
    qualification: NoteQualification
    reason: NoteMeasurementHandoffReason
    measurement_receipt: NoteMeasurementReceipt | None = None


@dataclass(frozen=True)
class VerifiedNoteContextProjector:
    """Public assembler collaborator backed only by the S3 qualification verifier.

    The returned context changes qualification fields and nothing else.  Callers must
    re-run this projector for a current render; a historical projection is not durable
    authorization after an adoption rollback.
    """

    producer: NoteMeasurementProducer | None = None
    receipt_reader: NoteMeasurementReceiptReader | None = None
    adoption_reader: ActiveAdoptionQualificationReader | None = None
    qualifier: NoteMeasurementQualifier | None = None

    def qualify_note_context(self, context: NoteContextSet) -> NoteContextSet:
        handoffs = qualify_note_measurements(
            context,
            producer=self.producer,
            receipt_reader=self.receipt_reader,
            adoption_reader=self.adoption_reader,
            qualifier=self.qualifier,
        )
        return context.model_copy(
            update={
                "notes": tuple(
                    handoff.context.model_copy(update={"qualification": handoff.qualification})
                    for handoff in handoffs
                )
            }
        )


def _context_only(
    context: NoteContext,
    reason: NoteMeasurementHandoffReason,
    qualification_reason: NoteQualificationReason,
) -> NoteMeasurementHandoff:
    return NoteMeasurementHandoff(
        context=context,
        candidate=None,
        qualification=NoteQualification(
            state=NoteQualificationState.context_only,
            reason=qualification_reason,
        ),
        reason=reason,
    )


def _validate_candidate(context: NoteContext, candidate: NoteMeasurementCandidate) -> None:
    note = context.note
    if candidate.note_id != note.note_id or candidate.subject != note.subject:
        raise ValueError("note candidate changed the exact note owner")
    if candidate.evidence_ids != note.evidence_ids:
        raise ValueError("note candidate changed the exact evidence sequence")
    if candidate.underlying_event_key != note.underlying_event_key:
        raise ValueError("note candidate changed the underlying event identity")


def _validate_receipt(
    context: NoteContext,
    candidate: NoteMeasurementCandidate,
    receipt: NoteMeasurementReceipt,
    *,
    expected_ref: str,
) -> None:
    note = context.note
    if receipt.content_checksum != expected_ref:
        raise ValueError("measurement reader returned another receipt checksum")
    if receipt.candidate != candidate:
        raise ValueError("measurement receipt does not contain the exact note candidate")
    if (
        receipt.note_source_ref != note.source.raw_statement_ref
        or receipt.note_source_checksum != note.source.raw_statement_checksum
    ):
        raise ValueError("measurement receipt does not bind the exact note source object")


def _validate_adoption(
    snapshot: AdoptionQualificationSnapshotLike,
    proposal: NoteMeasurementProposal,
    receipt: NoteMeasurementReceipt,
) -> None:
    candidate = snapshot.candidate
    decision = snapshot.decision
    if candidate.content_checksum != proposal.adoption_candidate_ref:
        raise ValueError("adoption snapshot returned another candidate checksum")
    if decision.content_checksum != proposal.acceptance_decision_ref:
        raise ValueError("adoption snapshot returned another decision checksum")
    if decision.candidate_ref != candidate.content_checksum:
        raise ValueError("adoption decision does not bind the resolved candidate")
    if decision.release_class is not candidate.release_class:
        raise ValueError("adoption decision release class changed from the candidate")
    if candidate.qualification is not CandidateQualification.qualified:
        raise ValueError("experimental adoption candidate cannot qualify a note")
    if candidate.release_class is not ReleaseClass.functional_measurement:
        raise ValueError("note measurement requires the functional measurement release class")
    if candidate.subject_kind is not CandidateSubjectKind.feature_set:
        raise ValueError("note measurement must be adopted as a feature set")
    if candidate.subject_key != proposal.candidate.feature_key:
        raise ValueError("adoption subject key does not match the note feature key")
    if candidate.payload_ref != receipt.feature_artifact_ref:
        raise ValueError("adoption payload does not identify the receipt's feature artifact")
    if decision.outcome is not AcceptanceOutcome.promote:
        raise ValueError("only a promoted acceptance decision can qualify a note")
    event = snapshot.event
    if (
        event.kind is not AdoptionEventKind.promotion
        or event.decision_ref != decision.content_checksum
        or event.subject_kind is not candidate.subject_kind
        or event.subject_key != candidate.subject_key
        or event.new_payload_ref != candidate.payload_ref
    ):
        raise ValueError("adoption event does not promote the exact resolved candidate")
    active = snapshot.active
    if (
        active.disabled
        or active.subject_kind is not event.subject_kind
        or active.subject_key != event.subject_key
        or active.version_checksum != event.new_version_checksum
        or active.payload_ref != event.new_payload_ref
        or active.adopted_by_event_id != event.event_id
        or active.sequence != event.sequence
    ):
        raise ValueError("active adoption does not match the exact promotion event")


def qualify_note_measurements(
    context: NoteContextSet,
    *,
    producer: NoteMeasurementProducer | None = None,
    receipt_reader: NoteMeasurementReceiptReader | None = None,
    adoption_reader: ActiveAdoptionQualificationReader | None = None,
    qualifier: NoteMeasurementQualifier | None = None,
) -> tuple[NoteMeasurementHandoff, ...]:
    """Resolve exact receipts and active adoption before any note becomes qualified."""

    outcomes: list[NoteMeasurementHandoff] = []
    for row in context.notes:
        note = row.note
        if row.effective_lifecycle is NoteLifecycle.disputed:
            outcomes.append(
                _context_only(
                    row,
                    NoteMeasurementHandoffReason.disputed_lineage,
                    NoteQualificationReason.disputed_lineage,
                )
            )
            continue
        if row.effective_lifecycle is not NoteLifecycle.active:
            outcomes.append(
                _context_only(
                    row,
                    NoteMeasurementHandoffReason.inactive_revision,
                    NoteQualificationReason.inactive_revision,
                )
            )
            continue
        if note.statement is None:
            outcomes.append(
                _context_only(
                    row,
                    NoteMeasurementHandoffReason.omitted_assertion,
                    NoteQualificationReason.context_kind_not_measurable,
                )
            )
            continue
        if note.support_state is NoteSupportState.hearsay:
            outcomes.append(
                _context_only(
                    row,
                    NoteMeasurementHandoffReason.hearsay_not_supported,
                    NoteQualificationReason.hearsay_not_supported,
                )
            )
            continue
        if producer is None:
            outcomes.append(
                _context_only(
                    row,
                    NoteMeasurementHandoffReason.producer_unavailable,
                    NoteQualificationReason.not_evaluated,
                )
            )
            continue
        proposal = producer.propose(row)
        if proposal is None:
            outcomes.append(
                _context_only(
                    row,
                    NoteMeasurementHandoffReason.proposition_unsupported,
                    NoteQualificationReason.context_kind_not_measurable,
                )
            )
            continue
        candidate = proposal.candidate
        _validate_candidate(row, candidate)
        receipt = (
            receipt_reader.note_measurement_receipt_by_ref(proposal.measurement_ref)
            if receipt_reader is not None
            else None
        )
        if receipt is None:
            outcomes.append(
                NoteMeasurementHandoff(
                    context=row,
                    candidate=candidate,
                    qualification=NoteQualification(
                        state=NoteQualificationState.candidate,
                        reason=NoteQualificationReason.awaiting_measurement_qualification,
                    ),
                    reason=NoteMeasurementHandoffReason.measurement_receipt_unavailable,
                )
            )
            continue
        _validate_receipt(
            row,
            candidate,
            receipt,
            expected_ref=proposal.measurement_ref,
        )
        snapshot = (
            adoption_reader.active_adoption_qualification(
                candidate_ref=proposal.adoption_candidate_ref,
                decision_ref=proposal.acceptance_decision_ref,
            )
            if adoption_reader is not None
            else None
        )
        if snapshot is None or qualifier is None:
            outcomes.append(
                NoteMeasurementHandoff(
                    context=row,
                    candidate=candidate,
                    measurement_receipt=receipt,
                    qualification=NoteQualification(
                        state=NoteQualificationState.candidate,
                        reason=NoteQualificationReason.awaiting_measurement_qualification,
                    ),
                    reason=NoteMeasurementHandoffReason.adoption_not_active,
                )
            )
            continue
        _validate_adoption(snapshot, proposal, receipt)
        qualification = qualifier.qualify(
            candidate,
            measurement_receipt=receipt,
            adoption_candidate=snapshot.candidate,
            accepted_decision=snapshot.decision,
        )
        if qualification.state is NoteQualificationState.qualified:
            if (
                qualification.measurement_ref != receipt.content_checksum
                or qualification.acceptance_decision_ref != snapshot.decision.content_checksum
            ):
                raise ValueError("note qualification references do not match resolved records")
            reason = NoteMeasurementHandoffReason.qualified
        else:
            reason = NoteMeasurementHandoffReason.measurement_rejected
        outcomes.append(
            NoteMeasurementHandoff(
                context=row,
                candidate=candidate,
                measurement_receipt=receipt,
                qualification=qualification,
                reason=reason,
            )
        )
    return tuple(outcomes)


__all__ = [
    "ActiveAdoptionQualificationReader",
    "AdoptionQualificationSnapshotLike",
    "NoteMeasurementHandoff",
    "NoteMeasurementHandoffReason",
    "NoteMeasurementProducer",
    "NoteMeasurementProposal",
    "VerifiedNoteContextProjector",
    "qualify_note_measurements",
]
