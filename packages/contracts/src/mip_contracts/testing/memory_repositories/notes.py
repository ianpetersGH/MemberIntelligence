"""In-memory attributed-note history and atomic import receipts (#598 S2)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING

from mip_contracts.note_ingest import (
    NOTE_IMPORT_ERROR_DETAILS,
    NoteImportCheckpoint,
    NoteImportChunk,
    NoteImportChunkReceipt,
    NoteImportErrorCode,
    NoteImportOutcome,
    NoteImportReceipt,
)
from mip_contracts.notes import (
    AttributedNote,
    NoteEvidenceBundle,
    NoteHistory,
    NoteLineageResolution,
    NoteSubject,
    project_note_history,
)

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


class NotesRepo(_InMemoryBase):
    """Append-only notes; the facade transaction owns rollback and atomicity."""

    _note_revisions: dict[str, AttributedNote]
    _note_lock: RLock
    _note_resolutions: dict[str, NoteLineageResolution]
    _note_import_receipt_rows: dict[str, NoteImportReceipt]
    _note_import_checkpoints: dict[tuple[str, str], NoteImportCheckpoint]

    def _note_state(self) -> None:
        if not hasattr(self, "_note_revisions"):
            self._note_lock = RLock()
            self._note_revisions = {}
            self._note_resolutions = {}
            self._note_import_receipt_rows = {}
            self._note_import_checkpoints = {}

    def _history_for(self, subject: NoteSubject) -> NoteHistory:
        owner_key = subject.owner_key()
        return NoteHistory(
            subject=subject,
            revisions=tuple(
                sorted(
                    (
                        note
                        for note in self._note_revisions.values()
                        if note.subject.owner_key() == owner_key
                    ),
                    key=lambda note: (note.recorded_at, note.note_id),
                )
            ),
            resolutions=tuple(
                sorted(
                    (
                        row
                        for row in self._note_resolutions.values()
                        if row.subject.owner_key() == owner_key
                    ),
                    key=lambda row: (row.recorded_at, row.resolution_id),
                )
            ),
        )

    def _validated_bundle(self, history: NoteHistory) -> NoteEvidenceBundle:
        self._evidence_state()
        evidence_ids = {
            evidence_id for note in history.revisions for evidence_id in note.evidence_ids
        }
        evidence_ids.update(row.resolution_evidence_id for row in history.resolutions)
        records = tuple(
            self._evidence_records[evidence_id]
            for evidence_id in sorted(evidence_ids)
            if evidence_id in self._evidence_records
        )
        return NoteEvidenceBundle(history=history, evidence_records=records)

    def _validate_subject_exists(self, subject: NoteSubject) -> None:
        household = self.households.get(subject.household_id)
        if household is None:
            raise ValueError("note owner household is not persisted")
        if subject.person_id is None:
            return
        person = self.people.get(subject.person_id)
        if person is None or person.household_id != subject.household_id:
            raise ValueError("note owner person does not belong to the household")
        profile = self.profile(subject.effective_profile_id)
        if (
            profile is None
            or profile.household_id != subject.household_id
            or profile.person_id != subject.person_id
        ):
            raise ValueError("note effective profile does not own the person and household")

    def append_note(self, note: AttributedNote) -> AttributedNote:
        self._note_state()
        self._retention_state()  # type: ignore[attr-defined]
        with self._retention_lock, self._note_lock:  # type: ignore[attr-defined]
            self._validate_subject_exists(note.subject)
            existing = self._note_revisions.get(note.note_id)
            if existing is not None:
                if existing != note:
                    raise ValueError("note identity is immutable; append a revision instead")
                return existing
            if note.predecessor_note_id is not None or note.revision != 1:
                raise ValueError("append_note accepts only a root revision")
            if Path(note.source.raw_statement_ref).is_absolute() and Path(
                note.source.raw_statement_ref
            ).resolve() in {Path(path).resolve() for path in self.vault_retention_tombstone_paths}:
                raise RuntimeError("vault path is retention-tombstoned")
            current = self._history_for(note.subject)
            source_identity = (
                note.source.tenant_id,
                note.source.namespace,
                note.source.source_record_id,
            )
            if any(
                row.predecessor_note_id is None
                and (
                    row.source.tenant_id,
                    row.source.namespace,
                    row.source.source_record_id,
                )
                == source_identity
                for row in current.revisions
            ):
                raise ValueError("changed source wording requires an explicit predecessor revision")
            history = current.model_copy(update={"revisions": (*current.revisions, note)})
            self._validated_bundle(history)
            self._note_revisions[note.note_id] = note
            return note

    def append_note_revision(
        self, note: AttributedNote, *, expected_current_id: str
    ) -> AttributedNote:
        self._note_state()
        self._retention_state()  # type: ignore[attr-defined]
        with self._retention_lock, self._note_lock:  # type: ignore[attr-defined]
            self._validate_subject_exists(note.subject)
            existing = self._note_revisions.get(note.note_id)
            if existing is not None:
                if existing != note:
                    raise ValueError("note identity is immutable; append a revision instead")
                return existing
            if note.predecessor_note_id != expected_current_id:
                raise ValueError("note revision must name the expected current revision")
            if Path(note.source.raw_statement_ref).is_absolute() and Path(
                note.source.raw_statement_ref
            ).resolve() in {Path(path).resolve() for path in self.vault_retention_tombstone_paths}:
                raise RuntimeError("vault path is retention-tombstoned")
            history = self._history_for(note.subject)
            by_id = {row.note_id: row for row in history.revisions}
            if expected_current_id not in by_id:
                raise ValueError("expected current note is absent or belongs to another owner")
            if any(row.predecessor_note_id == expected_current_id for row in history.revisions):
                raise ValueError("expected current note is stale")
            prospective = history.model_copy(update={"revisions": (*history.revisions, note)})
            self._validated_bundle(prospective)
            self._note_revisions[note.note_id] = note
            return note

    def append_note_resolution(self, resolution: NoteLineageResolution) -> NoteLineageResolution:
        self._note_state()
        with self._note_lock:
            self._validate_subject_exists(resolution.subject)
            existing = self._note_resolutions.get(resolution.resolution_id)
            if existing is not None:
                if existing != resolution:
                    raise ValueError("note resolution identity is immutable")
                return existing
            history = self._history_for(resolution.subject)
            prospective = history.model_copy(
                update={"resolutions": (*history.resolutions, resolution)}
            )
            self._validated_bundle(prospective)
            self._note_resolutions[resolution.resolution_id] = resolution
            return resolution

    def note_history(self, subject: NoteSubject) -> NoteHistory:
        self._note_state()
        return self._history_for(subject)

    def effective_note_context(self, subject: NoteSubject, *, as_of: datetime | None = None):
        self._note_state()
        projected_at = as_of or datetime.now(tz=UTC)
        history = self._history_for(subject)
        effective_history = NoteHistory(
            subject=subject,
            revisions=tuple(row for row in history.revisions if row.subject == subject),
            resolutions=tuple(row for row in history.resolutions if row.subject == subject),
        )
        return project_note_history(self._validated_bundle(effective_history), as_of=projected_at)

    def commit_note_import_chunk(self, chunk: NoteImportChunk) -> NoteImportChunkReceipt:
        self._note_state()
        with self._note_lock, self.transaction():
            key = (chunk.source_id, chunk.namespace)
            current = self._note_import_checkpoints.get(key)
            current_generation = 0 if current is None else current.generation
            if current_generation != chunk.expected_checkpoint_generation:
                raise ValueError("note import checkpoint generation is stale")
            first_row = min(
                [entry.row_ordinal for entry in chunk.entries]
                + [receipt.row_ordinal for receipt in chunk.rejected_receipts]
            )
            if current is None:
                if first_row != 0:
                    raise ValueError("a new note import checkpoint must begin at row zero")
            elif (
                current.replay_id == chunk.replay_id
                and current.artifact_checksum != chunk.artifact_checksum
            ):
                raise ValueError("a note replay id cannot change artifact checksum")
            elif (
                current.replay_id == chunk.replay_id
                and current.artifact_checksum == chunk.artifact_checksum
            ):
                if first_row != current.through_row_ordinal + 1:
                    raise ValueError("note import chunks must continue after the durable row")
            elif first_row != 0:
                raise ValueError("a new note replay must begin at row zero")
            receipts = [
                self._persist_note_import_receipt(rejected) for rejected in chunk.rejected_receipts
            ]
            for entry in chunk.entries:
                existing_receipt = self._note_import_receipt_rows.get(entry.receipt_id)
                if existing_receipt is not None:
                    existing_note = (
                        None
                        if existing_receipt.note_id is None
                        else self._note_revisions.get(existing_receipt.note_id)
                    )
                    if existing_note != entry.note:
                        raise ValueError(
                            "replayed note receipt disagrees with immutable source content"
                        )
                    receipts.append(existing_receipt)
                    continue
                existing_note = self._note_revisions.get(entry.note.note_id)
                try:
                    with self.transaction():
                        if existing_note is None:
                            self.append_evidence_record(entry.evidence)
                            if entry.note.predecessor_note_id is None:
                                self.append_note(entry.note)
                            else:
                                self.append_note_revision(
                                    entry.note,
                                    expected_current_id=entry.note.predecessor_note_id,
                                )
                            outcome = NoteImportOutcome.accepted
                        elif existing_note == entry.note:
                            outcome = NoteImportOutcome.duplicate
                        else:
                            raise ValueError(
                                "source revision identifies different immutable content"
                            )
                    receipt = NoteImportReceipt(
                        receipt_id=entry.receipt_id,
                        replay_id=entry.replay_id,
                        source_id=entry.source_id,
                        source_record_id=entry.note.source.source_record_id,
                        source_revision=entry.note.source.source_revision,
                        row_ordinal=entry.row_ordinal,
                        outcome=outcome,
                        note_id=entry.note.note_id,
                        recorded_at=chunk.checkpoint.advanced_at,
                    )
                except ValueError:
                    receipt = NoteImportReceipt(
                        receipt_id=entry.receipt_id,
                        replay_id=entry.replay_id,
                        source_id=entry.source_id,
                        source_record_id=entry.note.source.source_record_id,
                        source_revision=entry.note.source.source_revision,
                        row_ordinal=entry.row_ordinal,
                        outcome=NoteImportOutcome.rejected,
                        error_code=NoteImportErrorCode.immutable_source_revision,
                        error_detail=NOTE_IMPORT_ERROR_DETAILS[
                            NoteImportErrorCode.immutable_source_revision
                        ],
                        recorded_at=chunk.checkpoint.advanced_at,
                    )
                receipts.append(self._persist_note_import_receipt(receipt))
            self._note_import_checkpoints[key] = chunk.checkpoint
            return NoteImportChunkReceipt(
                receipts=tuple(sorted(receipts, key=lambda row: row.row_ordinal)),
                checkpoint=chunk.checkpoint,
            )

    def _persist_note_import_receipt(self, receipt: NoteImportReceipt) -> NoteImportReceipt:
        existing = self._note_import_receipt_rows.get(receipt.receipt_id)
        if existing is not None:
            if existing != receipt:
                raise ValueError("note import receipt identity is immutable")
            return existing
        self._note_import_receipt_rows[receipt.receipt_id] = receipt
        return receipt

    def note_import_receipts(self, replay_id: str) -> tuple[NoteImportReceipt, ...]:
        self._note_state()
        return tuple(
            sorted(
                (
                    row
                    for row in self._note_import_receipt_rows.values()
                    if row.replay_id == replay_id
                ),
                key=lambda row: row.row_ordinal,
            )
        )

    def note_import_checkpoint(self, source_id: str, namespace: str) -> NoteImportCheckpoint | None:
        self._note_state()
        return self._note_import_checkpoints.get((source_id, namespace))


__all__ = ["NotesRepo"]
