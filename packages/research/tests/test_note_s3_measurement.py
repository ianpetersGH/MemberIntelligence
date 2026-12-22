"""Exact descriptive note measurement and adoption handoff for #598 S3."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    APPLICABLE_CRITERIA_BY_RELEASE_CLASS,
    AcceptanceCriterion,
    AcceptanceDecision,
    AcceptanceOutcome,
    AdoptedVersion,
    AdoptionCandidate,
    AdoptionEvent,
    CandidateQualification,
    CandidateSubjectKind,
    CriterionEvaluation,
    ReleaseClass,
    build_acceptance_decision,
    build_adoption_candidate,
    build_adoption_event,
)
from mip_contracts.assessment import (
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    MeasurementKind,
)
from mip_contracts.notes import (
    AttributedNote,
    NoteContext,
    NoteContextSet,
    NoteLifecycle,
    NoteMeasurementCandidate,
    NoteQualification,
    NoteQualificationReason,
    NoteQualificationState,
    NoteSupportState,
    build_note_measurement_receipt,
)
from mip_research.note_measurement import (
    NoteMeasurementHandoffReason,
    NoteMeasurementProposal,
    qualify_note_measurements,
)

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
FIXTURE = (
    Path(__file__).parents[2] / "contracts" / "tests" / "fixtures" / "attributed_notes_v1.json"
)
ARTIFACT_REF = "9" * 64


def _note(*, digit: str = "1", support: NoteSupportState = NoteSupportState.attributed):
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))["history"]["revisions"][0]
    return AttributedNote.model_validate(
        {
            **payload,
            "note_id": f"note-{digit * 64}",
            "support_state": support,
            "source": {
                **payload["source"],
                "source_record_id": f"fixture-{digit}",
                "raw_statement_ref": f"vault://notes/{digit}",
                "raw_statement_checksum": digit * 64,
            },
            "primary_evidence_id": f"evidence-{digit * 64}",
            "evidence_ids": [f"evidence-{digit * 64}"],
            "underlying_event_key": f"staff-note-event-{digit}",
        }
    )


def _context(note: AttributedNote, *, lifecycle: NoteLifecycle = NoteLifecycle.active):
    return NoteContext(note=note, effective_lifecycle=lifecycle, projected_at=NOW)


def _candidate(note: AttributedNote) -> NoteMeasurementCandidate:
    return NoteMeasurementCandidate(
        note_id=note.note_id,
        subject=note.subject,
        proposition="The directly attributed preference is current.",
        target_dimension=AssessmentDimension.use_case_fit,
        evidence_ids=note.evidence_ids,
        underlying_event_key=note.underlying_event_key,
        feature_key="staff_note.preference.quiet_table",
    )


def _measurement(note: AttributedNote, *, value: float = 0.7) -> DimensionMeasurement:
    return DimensionMeasurement(
        dimension=AssessmentDimension.use_case_fit,
        person_id=note.subject.person_id,
        household_id=note.subject.household_id,
        state=AvailabilityState.observed,
        value=value,
        units="normalized preference support",
        denominator="one directly attributed proposition",
        confidence=0.7,
        attribution=Attribution.personal,
        kind=MeasurementKind.descriptive,
        producer="fixture-note-builder",
        producer_version="fixture-v1",
        contributing_event_keys=(note.underlying_event_key,),
    )


def _criteria() -> tuple[CriterionEvaluation, ...]:
    applicable = APPLICABLE_CRITERIA_BY_RELEASE_CLASS[ReleaseClass.functional_measurement]
    return tuple(
        CriterionEvaluation(
            criterion=criterion,
            policy_version=ADOPTION_POLICY_VERSION,
            satisfied=criterion in applicable,
            applicable=criterion in applicable,
            observed="passing observation" if criterion in applicable else "not applicable",
            required="declared policy threshold",
            detail="",
        )
        for criterion in sorted(AcceptanceCriterion, key=lambda row: row.value)
    )


@dataclass(frozen=True)
class _Snapshot:
    candidate: AdoptionCandidate
    decision: AcceptanceDecision
    active: AdoptedVersion
    event: AdoptionEvent


def _adoption(feature_key: str, *, artifact_ref: str = ARTIFACT_REF) -> _Snapshot:
    candidate = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.feature_set,
        subject_key=feature_key,
        release_class=ReleaseClass.functional_measurement,
        qualification=CandidateQualification.qualified,
        payload_ref=artifact_ref,
        submitted_by="#598",
        supersedes=None,
        created_at=NOW,
    )
    decision = build_acceptance_decision(
        evaluation_ref="a" * 64,
        preregistration_ref="b" * 64,
        candidate_ref=candidate.content_checksum,
        release_class=ReleaseClass.functional_measurement,
        outcome=AcceptanceOutcome.promote,
        criteria=_criteria(),
        reevaluate_when=None,
        decided_at=NOW,
    )
    event = build_adoption_event(
        sequence=1,
        subject_kind=candidate.subject_kind,
        subject_key=candidate.subject_key,
        kind="promotion",
        decision_ref=decision.content_checksum,
        prior_version_checksum="c" * 64,
        new_version_checksum="d" * 64,
        new_payload_ref=candidate.payload_ref,
        trigger=None,
        reverts_event_id=None,
        caller_context="service.adoption.promote",
        recorded_at=NOW,
    )
    active = AdoptedVersion(
        subject_kind=candidate.subject_kind,
        subject_key=candidate.subject_key,
        version_checksum=event.new_version_checksum,
        payload_ref=candidate.payload_ref,
        adopted_by_event_id=event.event_id,
        sequence=event.sequence,
        disabled=False,
    )
    return _Snapshot(candidate=candidate, decision=decision, active=active, event=event)


class _Producer:
    def __init__(self, proposals: dict[str, NoteMeasurementProposal | None]):
        self.proposals = proposals
        self.calls: list[str] = []

    def propose(self, context: NoteContext):
        self.calls.append(context.note.note_id)
        return self.proposals[context.note.note_id]


class _ReceiptReader:
    def __init__(self, receipts):
        self.receipts = receipts

    def note_measurement_receipt_by_ref(self, content_checksum: str):
        return self.receipts.get(content_checksum)


class _AdoptionReader:
    def __init__(self, snapshot: _Snapshot | None):
        self.snapshot = snapshot

    def active_adoption_qualification(self, *, candidate_ref: str, decision_ref: str):
        if self.snapshot is None:
            return None
        assert candidate_ref == self.snapshot.candidate.content_checksum
        assert decision_ref == self.snapshot.decision.content_checksum
        return self.snapshot


class _Qualifier:
    def qualify(
        self,
        candidate,
        *,
        measurement_receipt,
        adoption_candidate,
        accepted_decision,
    ):
        assert candidate == measurement_receipt.candidate
        assert adoption_candidate.payload_ref == measurement_receipt.feature_artifact_ref
        return NoteQualification(
            state=NoteQualificationState.qualified,
            reason=NoteQualificationReason.qualified_measurement,
            measurement_ref=measurement_receipt.content_checksum,
            acceptance_decision_ref=accepted_decision.content_checksum,
        )


def _fixture(*notes: AttributedNote):
    contexts = tuple(_context(note) for note in notes)
    candidates = tuple(_candidate(note) for note in notes)
    receipts = tuple(
        build_note_measurement_receipt(
            context,
            candidate,
            _measurement(note, value=0.6 + index / 10),
            feature_artifact_ref=ARTIFACT_REF,
            recorded_at=NOW,
        )
        for index, (note, context, candidate) in enumerate(
            zip(notes, contexts, candidates, strict=True)
        )
    )
    snapshot = _adoption(candidates[0].feature_key)
    proposals = {
        note.note_id: NoteMeasurementProposal(
            candidate=candidate,
            measurement_ref=receipt.content_checksum,
            adoption_candidate_ref=snapshot.candidate.content_checksum,
            acceptance_decision_ref=snapshot.decision.content_checksum,
        )
        for note, candidate, receipt in zip(notes, candidates, receipts, strict=True)
    }
    context_set = NoteContextSet(subject=notes[0].subject, as_of=NOW, notes=contexts)
    return context_set, proposals, receipts, snapshot


def test_two_note_measurements_share_one_adopted_builder_reference() -> None:
    context, proposals, receipts, snapshot = _fixture(_note(digit="1"), _note(digit="2"))

    outcomes = qualify_note_measurements(
        context,
        producer=_Producer(proposals),
        receipt_reader=_ReceiptReader({row.content_checksum: row for row in receipts}),
        adoption_reader=_AdoptionReader(snapshot),
        qualifier=_Qualifier(),
    )

    assert [row.reason for row in outcomes] == [
        NoteMeasurementHandoffReason.qualified,
        NoteMeasurementHandoffReason.qualified,
    ]
    assert receipts[0].content_checksum != receipts[1].content_checksum
    assert {row.feature_artifact_ref for row in receipts} == {snapshot.candidate.payload_ref}


def test_rollback_or_missing_active_adoption_keeps_every_receipt_nonqualified() -> None:
    context, proposals, receipts, _snapshot = _fixture(_note(digit="1"), _note(digit="2"))

    outcomes = qualify_note_measurements(
        context,
        producer=_Producer(proposals),
        receipt_reader=_ReceiptReader({row.content_checksum: row for row in receipts}),
        adoption_reader=_AdoptionReader(None),
        qualifier=_Qualifier(),
    )

    assert {row.reason for row in outcomes} == {NoteMeasurementHandoffReason.adoption_not_active}
    assert {row.qualification.state for row in outcomes} == {NoteQualificationState.candidate}


def test_exact_receipt_lookup_and_adopted_builder_are_both_required() -> None:
    note = _note()
    context, proposals, (receipt,), snapshot = _fixture(note)
    another = build_note_measurement_receipt(
        _context(note),
        _candidate(note),
        _measurement(note, value=0.2),
        feature_artifact_ref=ARTIFACT_REF,
        recorded_at=NOW,
    )
    with pytest.raises(ValueError, match="another receipt checksum"):
        qualify_note_measurements(
            context,
            producer=_Producer(proposals),
            receipt_reader=_ReceiptReader({receipt.content_checksum: another}),
            adoption_reader=_AdoptionReader(snapshot),
            qualifier=_Qualifier(),
        )

    wrong_builder = receipt.model_copy(update={"feature_artifact_ref": "8" * 64})
    with pytest.raises(ValueError, match="feature artifact"):
        qualify_note_measurements(
            context,
            producer=_Producer(proposals),
            receipt_reader=_ReceiptReader({receipt.content_checksum: wrong_builder}),
            adoption_reader=_AdoptionReader(snapshot),
            qualifier=_Qualifier(),
        )

    stale_active = _Snapshot(
        candidate=snapshot.candidate,
        decision=snapshot.decision,
        event=snapshot.event,
        active=snapshot.active.model_copy(update={"disabled": True}),
    )
    with pytest.raises(ValueError, match="active adoption"):
        qualify_note_measurements(
            context,
            producer=_Producer(proposals),
            receipt_reader=_ReceiptReader({receipt.content_checksum: receipt}),
            adoption_reader=_AdoptionReader(stale_active),
            qualifier=_Qualifier(),
        )


def test_unsupported_hearsay_disputed_and_nonadopted_notes_preserve_reasons() -> None:
    direct = _note(digit="1")
    hearsay = _note(digit="2", support=NoteSupportState.hearsay)
    disputed = _note(digit="3")
    context = NoteContextSet(
        subject=direct.subject,
        as_of=NOW,
        notes=(
            _context(direct),
            _context(hearsay),
            _context(disputed, lifecycle=NoteLifecycle.disputed),
        ),
    )
    producer = _Producer({direct.note_id: None})

    outcomes = qualify_note_measurements(
        context,
        producer=producer,
    )

    assert [row.reason for row in outcomes] == [
        NoteMeasurementHandoffReason.proposition_unsupported,
        NoteMeasurementHandoffReason.hearsay_not_supported,
        NoteMeasurementHandoffReason.disputed_lineage,
    ]
    assert producer.calls == [direct.note_id]
