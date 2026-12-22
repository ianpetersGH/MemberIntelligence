"""Current-input staff notes are complete, restartable, and source-bound (#598 S2)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from mip_contracts.enums import ClaimCategory
from mip_contracts.ids import HouseholdId
from mip_contracts.note_ingest import NoteImportErrorCode, NoteImportOutcome
from mip_contracts.notes import (
    NoteAuthorState,
    NoteContextKind,
    NoteSourceKind,
    NoteSourceTime,
    NoteSubject,
    NoteSubjectKind,
)
from mip_contracts.roles import DatePrecision
from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    CaptureFormat,
    EvidenceScope,
    mapping_proposal_checksum,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_ingest.notes import NoteImportService, build_note_import_entry
from mip_ingest.seed import ManualSeedAdapter
from mip_ingest.source_chassis import CaptureService, ReplayService, approve_mapping
from mip_ingest.source_mapping import propose_mapping
from mip_ingest.vault import Vault

NOW = datetime(2026, 9, 8, 15, tzinfo=UTC)
CHECKSUM = "a" * 64
SOURCE_ID = "staff-note-drop"
REPLAY_ID = "staff-note-replay-1"


def _artifact(format_: CaptureFormat) -> CapturedArtifact:
    return CapturedArtifact(
        receipt_id="staff-note-artifact-1",
        source_id=SOURCE_ID,
        evidence_scope=EvidenceScope.fixture,
        capture_format=format_,
        artifact_checksum=CHECKSUM,
        byte_count=93,
        vault_path="vault://staff-notes/private-2026-09-08",
        completeness="unestablished",
        received_at=NOW,
    )


def _observation(
    row: int,
    household: HouseholdId,
    *,
    note: object = "Préférence: quiet table; contact is member@example.test.",
) -> CanonicalObservation:
    return CanonicalObservation(
        observation_id=f"staff-note-observation-{row}",
        replay_id=REPLAY_ID,
        source_id=SOURCE_ID,
        source_record_id=f"member@example.test/{row}",
        artifact_checksum=CHECKSUM,
        row_ordinal=row,
        mapping_version="staff-note-map.v1",
        evidence_scope=EvidenceScope.fixture,
        canonical_fields={
            "note": note,
            "subject_kind": "household",
            "household_id": household,
            "effective_owner_version": 1,
            "source_revision": f"revision-{row}",
            "author_ref": "staff-17",
            "author_display": "A. Rivera",
            "asserted_time": "2026-09-01",
            "asserted_precision": "day",
        },
        observed_at=NOW,
    )


def _store(*households: HouseholdId) -> InMemoryStore:
    store = InMemoryStore()
    for household in households:
        store.create_household(household, f"{household} label")
    return store


@pytest.mark.parametrize("format_", [CaptureFormat.csv, CaptureFormat.json])
def test_csv_and_json_source_replays_get_row_complete_note_receipts_and_history(
    format_: CaptureFormat, tmp_path: Path
) -> None:
    first = HouseholdId("note-household-1")
    second = HouseholdId("note-household-2")
    store = _store(first, second)
    rows = [
        {
            "row_id": "note-row-0",
            "note": "Préférence: quiet table; contact is member@example.test.",
            "subject_kind": "household",
            "household_id": str(first),
            "effective_owner_version": 1,
            "source_revision": "revision-0",
            "author_ref": "staff-17",
            "author_display": "A. Rivera",
            "asserted_time": "2026-09-01",
            "asserted_precision": "day",
        },
        {
            "row_id": "",
            "note": "This row cannot pass the approved identity mapping.",
            "subject_kind": "household",
            "household_id": str(first),
            "effective_owner_version": 1,
            "source_revision": "revision-1",
            "author_ref": "staff-17",
            "author_display": "A. Rivera",
            "asserted_time": "2026-09-01",
            "asserted_precision": "day",
        },
        {
            "row_id": "note-row-2",
            "note": "Follow up after the winter program.",
            "subject_kind": "household",
            "household_id": str(second),
            "effective_owner_version": 1,
            "source_revision": "revision-2",
            "author_ref": "staff-17",
            "author_display": "A. Rivera",
            "asserted_time": "2026-09-02",
            "asserted_precision": "day",
        },
    ]
    if format_ is CaptureFormat.csv:
        payload = (
            "row_id,note,subject_kind,household_id,effective_owner_version,source_revision,"
            "author_ref,author_display,asserted_time,asserted_precision\n"
            + "\n".join(",".join(str(row[key]) for key in row) for row in rows)
            + "\n"
        ).encode()
    else:
        payload = json.dumps(rows, ensure_ascii=False).encode()
    capture = CaptureService(
        vault=Vault(tmp_path / f"{format_.value}-vault", key=Fernet.generate_key()),
        store=store,
    )
    artifact = capture.capture(
        payload,
        source_id=f"staff-note-{format_.value}",
        filename=f"staff-notes.{format_.value}",
        format_=format_,
        evidence_scope=EvidenceScope.fixture,
        completeness="complete",
        received_at=NOW,
    )
    profile = capture.profile(artifact)
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="staff-note-map.v1",
        now=NOW,
    )
    fields = {path: (path if path != "row_id" else "source_row_key") for path in proposal.fields}
    proposal = proposal.model_copy(
        update={
            "fields": fields,
            "identity_paths": ("row_id",),
            "time_paths": (),
            "state_paths": (),
            "product_paths": (),
            "prohibited_paths": (),
        }
    )
    proposal = proposal.model_copy(
        update={"proposal_checksum": mapping_proposal_checksum(proposal)}
    )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref=f"decision:staff-note-{format_.value}",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    replay = ReplayService(capture=capture, store=store).replay(
        artifact,
        mapping=proposal,
        effective_cutoff=NOW,
        watermark="file:complete",
    )
    assert [row.row_ordinal for row in store.observations_for_replay(replay.replay_id)] == [
        0,
        2,
    ]
    assert [row.row_ordinal for row in store.source_quarantines_for_replay(replay.replay_id)] == [1]
    service = NoteImportService(
        store,
        tenant_id="example-club",
        namespace="current-staff-input",
        chunk_size=2,
        now=lambda: NOW,
    )

    result = service.import_replay(
        artifact,
        replay_id=replay.replay_id,
        scope=EvidenceScope.fixture,
    )

    assert [row.outcome for row in result.receipts] == [
        NoteImportOutcome.accepted,
        NoteImportOutcome.rejected,
        NoteImportOutcome.accepted,
    ]
    assert result.checkpoint is not None and result.checkpoint.through_row_ordinal == 2
    assert result.receipts[1].error_code is NoteImportErrorCode.source_row_quarantined
    subject = NoteSubject(
        kind=NoteSubjectKind.household,
        household_id=first,
        effective_owner_version=1,
    )
    [note] = store.note_history(subject).revisions
    assert note.statement == "Préférence: quiet table; contact is member@example.test."
    assert note.source.author_state is NoteAuthorState.known
    assert note.source.raw_statement_ref == f"{artifact.vault_path}#row=0"
    [evidence] = store.evidence_records_for(first)
    assert evidence.category is ClaimCategory.sourced_staff_note
    assert evidence.candidate_slot is None
    assert evidence.scoring_eligibility.value == "non_scoring"
    assert (
        service.import_replay(
            artifact,
            replay_id=replay.replay_id,
            scope=EvidenceScope.fixture,
        )
        == result
    )


def test_partial_failure_restarts_after_atomic_checkpoint_without_replaying_rows() -> None:
    household = HouseholdId("note-crash-household")
    store = _store(household)
    calls = 0

    class CrashStore:
        def __getattr__(self, name):
            return getattr(store, name)

        def commit_note_import_chunk(self, chunk):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("simulated process termination")
            return store.commit_note_import_chunk(chunk)

    crash_store = CrashStore()
    service = NoteImportService(
        crash_store,  # type: ignore[arg-type] - deliberate crash-injection facade
        tenant_id="example-club",
        namespace="current-staff-input",
        chunk_size=2,
        now=lambda: NOW + timedelta(seconds=calls),
    )
    artifact = _artifact(CaptureFormat.csv)
    observations = tuple(
        _observation(row, household, note=f"Private note {row}") for row in range(3)
    )

    with pytest.raises(RuntimeError, match="simulated process termination"):
        service.import_observations(artifact, observations, replay_id=REPLAY_ID)
    checkpoint = store.note_import_checkpoint(SOURCE_ID, "current-staff-input")
    assert checkpoint is not None and checkpoint.through_row_ordinal == 1
    assert [row.row_ordinal for row in store.note_import_receipts(REPLAY_ID)] == [0, 1]

    resumed = NoteImportService(
        store,
        tenant_id="example-club",
        namespace="current-staff-input",
        chunk_size=2,
        now=lambda: NOW + timedelta(seconds=calls),
    ).import_observations(artifact, observations, replay_id=REPLAY_ID)
    assert [row.row_ordinal for row in resumed.receipts] == [0, 1, 2]
    assert resumed.checkpoint is not None and resumed.checkpoint.through_row_ordinal == 2

    exact_replay = NoteImportService(
        store,
        tenant_id="example-club",
        namespace="current-staff-input",
        chunk_size=2,
        now=lambda: NOW + timedelta(seconds=calls),
    ).import_observations(artifact, observations, replay_id=REPLAY_ID)
    assert exact_replay == resumed
    subject = NoteSubject(
        kind=NoteSubjectKind.household,
        household_id=household,
        effective_owner_version=1,
    )
    assert len(store.note_history(subject).revisions) == 3


def test_completed_replay_refuses_changed_immutable_note_metadata() -> None:
    household = HouseholdId("note-replay-integrity-household")
    store = _store(household)
    service = NoteImportService(
        store,
        tenant_id="example-club",
        namespace="current-staff-input",
        now=lambda: NOW,
    )
    artifact = _artifact(CaptureFormat.json)
    original = _observation(0, household)
    first = service.import_observations(artifact, (original,), replay_id=REPLAY_ID)
    changed = original.model_copy(
        update={
            "canonical_fields": {
                **original.canonical_fields,
                "author_display": "A different staff author",
            }
        }
    )

    with pytest.raises(ValueError, match="disagrees with immutable note history"):
        service.import_observations(artifact, (changed,), replay_id=REPLAY_ID)

    assert store.note_import_receipts(REPLAY_ID) == first.receipts
    subject = NoteSubject(
        kind=NoteSubjectKind.household,
        household_id=household,
        effective_owner_version=1,
    )
    [persisted] = store.note_history(subject).revisions
    assert persisted.source.author_display == "A. Rivera"


def test_new_replay_reports_same_note_id_with_changed_metadata_as_rejected() -> None:
    household = HouseholdId("note-source-revision-integrity-household")
    store = _store(household)
    service = NoteImportService(
        store,
        tenant_id="example-club",
        namespace="current-staff-input",
        now=lambda: NOW,
    )
    original_artifact = _artifact(CaptureFormat.csv)
    original = _observation(0, household)
    accepted = service.import_observations(original_artifact, (original,), replay_id=REPLAY_ID)
    changed_checksum = "b" * 64
    changed_replay = "staff-note-replay-2"
    changed_artifact = original_artifact.model_copy(update={"artifact_checksum": changed_checksum})
    changed = original.model_copy(
        update={
            "replay_id": changed_replay,
            "artifact_checksum": changed_checksum,
            "canonical_fields": {
                **original.canonical_fields,
                "author_display": "A different staff author",
            },
        }
    )

    result = service.import_observations(changed_artifact, (changed,), replay_id=changed_replay)

    [receipt] = result.receipts
    assert receipt.outcome is NoteImportOutcome.rejected
    assert receipt.error_code is NoteImportErrorCode.immutable_source_revision
    assert receipt.note_id is None
    assert store.note_import_receipts(REPLAY_ID) == accepted.receipts
    subject = NoteSubject(
        kind=NoteSubjectKind.household,
        household_id=household,
        effective_owner_version=1,
    )
    [persisted] = store.note_history(subject).revisions
    assert persisted.source.author_display == "A. Rivera"


def test_correction_can_name_a_predecessor_earlier_in_the_same_chunk() -> None:
    household = HouseholdId("note-same-chunk-correction-household")
    store = _store(household)
    artifact = _artifact(CaptureFormat.json)
    subject = NoteSubject(
        kind=NoteSubjectKind.household,
        household_id=household,
        effective_owner_version=1,
    )
    root_statement = "Initial preference was a quiet table."
    source_record_id = "member@example.test/shared-note"
    root = build_note_import_entry(
        replay_id=REPLAY_ID,
        source_id=SOURCE_ID,
        row_ordinal=0,
        tenant_id="example-club",
        namespace="current-staff-input",
        source_record_id=source_record_id,
        source_revision="revision-1",
        raw_statement=root_statement,
        raw_statement_ref=f"{artifact.vault_path}#row=0",
        subject=subject,
        recorded_at=NOW,
        source_kind=NoteSourceKind.json_import,
        author_ref="staff-17",
        author_display="A. Rivera",
        asserted_time=NoteSourceTime(value="2026-09-01", precision=DatePrecision.day),
        observed_time=NoteSourceTime(value="2026-09-08", precision=DatePrecision.day),
    )
    first = _observation(0, household, note=root_statement)
    first = first.model_copy(
        update={
            "source_record_id": source_record_id,
            "canonical_fields": {
                **first.canonical_fields,
                "source_revision": "revision-1",
            },
        }
    )
    second = _observation(1, household, note="Correction: the member prefers the terrace.")
    second = second.model_copy(
        update={
            "source_record_id": source_record_id,
            "canonical_fields": {
                **second.canonical_fields,
                "source_revision": "revision-2",
                "revision": 2,
                "context_kind": NoteContextKind.correction.value,
                "predecessor_note_id": root.note.note_id,
                "correction_reason": "Staff corrected the original entry.",
            },
        }
    )

    result = NoteImportService(
        store,
        tenant_id="example-club",
        namespace="current-staff-input",
        chunk_size=2,
        now=lambda: NOW,
    ).import_observations(artifact, (first, second), replay_id=REPLAY_ID)

    assert [row.outcome for row in result.receipts] == [
        NoteImportOutcome.accepted,
        NoteImportOutcome.accepted,
    ]
    history = store.note_history(subject)
    assert len(history.revisions) == 2
    correction = next(row for row in history.revisions if row.predecessor_note_id is not None)
    assert correction.predecessor_note_id == root.note.note_id
    [effective] = store.effective_note_context(subject, as_of=NOW).notes
    assert effective.note.note_id == correction.note_id


def test_manual_seed_note_is_private_household_context_with_a_durable_receipt(
    tmp_path: Path,
) -> None:
    seed_path = tmp_path / "member.yaml"
    seed_path.write_text(
        """person:
  name: Casey Notes
  municipality: Alderbrook, NY
  age_band: unknown
kind: candidate
notes: "Préférence privée; email member@example.test"
"""
    )
    store = InMemoryStore()
    adapter = ManualSeedAdapter(
        paths=[seed_path],
        vault=Vault(tmp_path / "vault"),
        tenant_id="example-club",
        now=lambda: NOW,
    )

    first = adapter.seed_into(store).receipts[0]
    [note_receipt] = first.note_receipts
    assert note_receipt.outcome is NoteImportOutcome.accepted
    subject = NoteSubject(
        kind=NoteSubjectKind.household,
        household_id=first.household,
        effective_owner_version=1,
    )
    [note] = store.note_history(subject).revisions
    assert note.source.author_state is NoteAuthorState.unknown
    assert note.asserted_time.value is None
    assert note.statement == "Préférence privée; email member@example.test"
    assert Path(note.source.raw_statement_ref).is_file()

    exact = adapter.seed_into(store).receipts[0]
    assert exact.note_receipts == first.note_receipts
    assert len(store.note_history(subject).revisions) == 1
