"""Shared note-store behavioral conformance for memory and PostgreSQL (#598 S2)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from mip_contracts.ids import ClaimId, EvidenceRecordId, HouseholdId, RunId
from mip_contracts.note_ingest import (
    NoteImportCheckpoint,
    NoteImportChunk,
    NoteImportEntry,
    NoteImportErrorCode,
    NoteImportOutcome,
    NoteImportReceipt,
    note_import_receipt_id,
)
from mip_contracts.notes import (
    AttributedNote,
    NoteContextKind,
    NoteLifecycle,
    NoteLineageResolution,
    NoteSource,
    NoteSourceKind,
    NoteSourceTime,
    NoteSubject,
    NoteSubjectKind,
    NoteSupportState,
)
from mip_contracts.roles import DatePrecision

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
HH = HouseholdId("household-note-conformance")
SUBJECT = NoteSubject(
    kind=NoteSubjectKind.household,
    household_id=HH,
    effective_owner_version=1,
)


def note_pair(
    marker: str,
    *,
    source_revision: str,
    recorded_at: datetime = NOW,
    predecessor: AttributedNote | None = None,
    statement: str = "Guest prefers a quiet table near the window.",
) -> tuple[AttributedNote, EvidenceRecord]:
    note_id = f"note-{marker * 64}"
    evidence_id = EvidenceRecordId(f"evidence-{marker * 64}")
    correction = predecessor is not None
    source = NoteSource(
        tenant_id="example-club",
        kind=NoteSourceKind.csv_import,
        namespace="staff-notes",
        source_record_id="staff-row-7",
        source_revision=source_revision,
        author_state="known",
        author_ref="staff-12",
        author_display="A. Rivera",
        raw_statement_ref=f"vault://staff-notes/row-7/{source_revision}",
        raw_statement_checksum=marker * 64,
    )
    note = AttributedNote(
        note_id=note_id,
        revision=1 if predecessor is None else predecessor.revision + 1,
        subject=SUBJECT,
        source=source,
        asserted_time=NoteSourceTime(value="2026-09-01", precision=DatePrecision.day),
        recorded_at=recorded_at,
        context_kind=(NoteContextKind.correction if correction else NoteContextKind.preference),
        support_state=NoteSupportState.attributed,
        lifecycle=NoteLifecycle.active,
        statement=statement,
        primary_evidence_id=evidence_id,
        evidence_ids=(evidence_id,),
        underlying_event_key=f"staff-note-event-{marker}",
        extraction_version="note-ingest.v1",
        predecessor_note_id=predecessor.note_id if predecessor else None,
        correction_reason="Source corrected the preference" if predecessor else None,
    )
    evidence = EvidenceRecord(
        record_id=evidence_id,
        household_id=HH,
        category=ClaimCategory.sourced_staff_note,
        run_id=RunId(f"run-note-{marker}"),
        claim_id=ClaimId(f"claim-note-{marker}"),
        claim=statement,
        source_url=source.raw_statement_ref,
        source_date=date(2026, 9, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.medium,
        record_kind=(EvidenceRecordKind.correction if correction else EvidenceRecordKind.assertion),
        temporal_status=EvidenceTemporalStatus.current,
        subject_attribution=EvidenceSubjectAttribution.household,
        scoring_eligibility=EvidenceScoringEligibility.non_scoring,
        attachment_reason="sourced_staff_note_context",
        underlying_event_key=note.underlying_event_key,
        supersedes_record_id=(predecessor.primary_evidence_id if predecessor else None),
        recorded_at=recorded_at,
    )
    return note, evidence


def import_entry(
    note: AttributedNote, evidence: EvidenceRecord, *, replay_id: str, row_ordinal: int = 0
) -> NoteImportEntry:
    receipt_id = note_import_receipt_id(
        replay_id=replay_id,
        source_id="source-staff",
        source_record_id=note.source.source_record_id,
        source_revision=note.source.source_revision,
        row_ordinal=row_ordinal,
    )
    return NoteImportEntry(
        replay_id=replay_id,
        source_id="source-staff",
        row_ordinal=row_ordinal,
        receipt_id=receipt_id,
        note=note,
        evidence=evidence,
    )


def checkpoint(generation: int, replay_id: str, *, row_ordinal: int = 0):
    return NoteImportCheckpoint(
        source_id="source-staff",
        namespace="staff-notes",
        generation=generation,
        replay_id=replay_id,
        artifact_checksum="a" * 64,
        through_row_ordinal=row_ordinal,
        advanced_at=NOW + timedelta(minutes=generation),
    )


def check_note_store_history(store) -> None:
    root, root_evidence = note_pair("1", source_revision="1")
    store.append_evidence_record(root_evidence)
    assert store.append_note(root) == root
    assert store.append_note(root) == root

    correction, correction_evidence = note_pair(
        "2", source_revision="2", recorded_at=NOW + timedelta(minutes=1), predecessor=root
    )
    store.append_evidence_record(correction_evidence)
    assert store.append_note_revision(correction, expected_current_id=root.note_id) == correction
    assert store.note_history(SUBJECT).revisions == (root, correction)
    assert (
        store.effective_note_context(SUBJECT, as_of=NOW + timedelta(minutes=2)).notes[0].note
        == correction
    )
    newer_owner = SUBJECT.model_copy(update={"effective_owner_version": 2})
    assert store.effective_note_context(newer_owner, as_of=NOW + timedelta(minutes=2)).notes == ()

    stale, stale_evidence = note_pair(
        "3", source_revision="3", recorded_at=NOW + timedelta(minutes=2), predecessor=root
    )
    store.append_evidence_record(stale_evidence)
    try:
        store.append_note_revision(stale, expected_current_id=root.note_id)
    except ValueError as exc:
        assert "stale" in str(exc)
    else:  # pragma: no cover - assertion branch
        raise AssertionError("stale expected-current revision was accepted")
    assert store.note_history(SUBJECT).revisions == (root, correction)


def check_note_import_atomicity(store) -> None:
    root, evidence = note_pair("4", source_revision="1")
    first = import_entry(root, evidence, replay_id="replay-note-1")
    first_checkpoint = checkpoint(1, "replay-note-1")
    accepted = store.commit_note_import_chunk(
        NoteImportChunk(
            source_id="source-staff",
            namespace="staff-notes",
            replay_id="replay-note-1",
            artifact_checksum="a" * 64,
            expected_checkpoint_generation=0,
            entries=(first,),
            checkpoint=first_checkpoint,
        )
    )
    assert [row.outcome for row in accepted.receipts] == [NoteImportOutcome.accepted]
    assert store.note_import_checkpoint("source-staff", "staff-notes") == first_checkpoint

    duplicate_entry = import_entry(root, evidence, replay_id="replay-note-2")
    duplicate = store.commit_note_import_chunk(
        NoteImportChunk(
            source_id="source-staff",
            namespace="staff-notes",
            replay_id="replay-note-2",
            artifact_checksum="a" * 64,
            expected_checkpoint_generation=1,
            entries=(duplicate_entry,),
            checkpoint=checkpoint(2, "replay-note-2"),
        )
    )
    assert [row.outcome for row in duplicate.receipts] == [NoteImportOutcome.duplicate]

    changed, changed_evidence = note_pair(
        "5", source_revision="2", recorded_at=NOW + timedelta(minutes=3)
    )
    changed_entry = import_entry(changed, changed_evidence, replay_id="replay-note-3")
    rejected = store.commit_note_import_chunk(
        NoteImportChunk(
            source_id="source-staff",
            namespace="staff-notes",
            replay_id="replay-note-3",
            artifact_checksum="a" * 64,
            expected_checkpoint_generation=2,
            entries=(changed_entry,),
            checkpoint=checkpoint(3, "replay-note-3"),
        )
    )
    assert [row.outcome for row in rejected.receipts] == [NoteImportOutcome.rejected]
    assert changed_evidence not in store.evidence_records_for(HH)

    rejection = NoteImportReceipt(
        receipt_id=note_import_receipt_id(
            replay_id="replay-note-4",
            source_id="source-staff",
            source_record_id="missing-row",
            source_revision="1",
            row_ordinal=0,
        ),
        replay_id="replay-note-4",
        source_id="source-staff",
        source_record_id="missing-row",
        source_revision="1",
        row_ordinal=0,
        outcome=NoteImportOutcome.rejected,
        error_code=NoteImportErrorCode.missing_note,
        error_detail="row has no nonblank note field",
        recorded_at=NOW + timedelta(minutes=4),
    )
    refused = store.commit_note_import_chunk(
        NoteImportChunk(
            source_id="source-staff",
            namespace="staff-notes",
            replay_id="replay-note-4",
            artifact_checksum="a" * 64,
            expected_checkpoint_generation=3,
            rejected_receipts=(rejection,),
            checkpoint=checkpoint(4, "replay-note-4"),
        )
    )
    assert refused.receipts == (rejection,)
    assert store.note_import_receipts("replay-note-4") == (rejection,)


def _resolution_evidence(marker: str, root: AttributedNote, recorded_at: datetime):
    return EvidenceRecord(
        record_id=EvidenceRecordId(f"evidence-{marker * 64}"),
        household_id=HH,
        category=ClaimCategory.sourced_staff_note,
        run_id=RunId(f"run-resolution-{marker}"),
        claim_id=ClaimId(f"claim-resolution-{marker}"),
        claim="Staff source confirmed the selected correction branch.",
        source_url=f"vault://staff-notes/resolution-{marker}",
        source_date=recorded_at.date(),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.medium,
        record_kind=EvidenceRecordKind.correction,
        temporal_status=EvidenceTemporalStatus.current,
        subject_attribution=EvidenceSubjectAttribution.household,
        scoring_eligibility=EvidenceScoringEligibility.non_scoring,
        attachment_reason="sourced_staff_note_context",
        underlying_event_key=root.underlying_event_key,
        supersedes_record_id=root.primary_evidence_id,
        recorded_at=recorded_at,
    )


def check_plural_resolution_history(store, inject_fork) -> None:
    root, root_evidence = note_pair("6", source_revision="1")
    first, first_evidence = note_pair(
        "7", source_revision="2", recorded_at=NOW + timedelta(minutes=1), predecessor=root
    )
    second, second_evidence = note_pair(
        "8",
        source_revision="3",
        recorded_at=NOW + timedelta(minutes=1),
        predecessor=root,
        statement="Guest now prefers a lively table near the bar.",
    )
    for evidence in (root_evidence, first_evidence, second_evidence):
        store.append_evidence_record(evidence)
    store.append_note(root)
    store.append_note_revision(first, expected_current_id=root.note_id)
    inject_fork(store, second)

    resolution_time = NOW + timedelta(minutes=2)
    first_resolution_evidence = _resolution_evidence("9", root, resolution_time)
    second_resolution_evidence = _resolution_evidence("a", root, resolution_time)
    final_resolution_evidence = _resolution_evidence(
        "b", root, resolution_time + timedelta(minutes=1)
    )
    for evidence in (
        first_resolution_evidence,
        second_resolution_evidence,
        final_resolution_evidence,
    ):
        store.append_evidence_record(evidence)
    first_resolution = NoteLineageResolution(
        resolution_id=f"note-resolution-{'1' * 64}",
        subject=SUBJECT,
        conflict_root_note_id=root.note_id,
        selected_successor_note_id=first.note_id,
        rejected_successor_note_ids=(second.note_id,),
        resolution_evidence_id=first_resolution_evidence.record_id,
        recorded_at=resolution_time,
        reason="First reviewer selected the quiet-table correction.",
    )
    second_resolution = NoteLineageResolution(
        resolution_id=f"note-resolution-{'2' * 64}",
        subject=SUBJECT,
        conflict_root_note_id=root.note_id,
        selected_successor_note_id=second.note_id,
        rejected_successor_note_ids=(first.note_id,),
        resolution_evidence_id=second_resolution_evidence.record_id,
        recorded_at=resolution_time,
        reason="Concurrent reviewer selected the lively-table correction.",
    )
    store.append_note_resolution(first_resolution)
    store.append_note_resolution(second_resolution)
    unresolved = store.effective_note_context(SUBJECT, as_of=resolution_time).notes
    assert len(unresolved) == 2
    assert all(row.effective_lifecycle is NoteLifecycle.disputed for row in unresolved)

    final_resolution = NoteLineageResolution(
        resolution_id=f"note-resolution-{'3' * 64}",
        subject=SUBJECT,
        conflict_root_note_id=root.note_id,
        selected_successor_note_id=first.note_id,
        rejected_successor_note_ids=(second.note_id,),
        resolution_evidence_id=final_resolution_evidence.record_id,
        recorded_at=resolution_time + timedelta(minutes=1),
        reason="Lead review reconciled both concurrent dispositions.",
        supersedes_resolution_ids=(
            first_resolution.resolution_id,
            second_resolution.resolution_id,
        ),
    )
    store.append_note_resolution(final_resolution)
    history = store.note_history(SUBJECT)
    assert history.resolutions[-1].supersedes_resolution_ids == (
        first_resolution.resolution_id,
        second_resolution.resolution_id,
    )
    [effective] = store.effective_note_context(SUBJECT, as_of=final_resolution.recorded_at).notes
    assert effective.note == first
    assert effective.effective_lifecycle is NoteLifecycle.active


__all__ = [
    "HH",
    "NOW",
    "SUBJECT",
    "check_note_import_atomicity",
    "check_plural_resolution_history",
    "check_note_store_history",
    "checkpoint",
    "import_entry",
    "note_pair",
]
