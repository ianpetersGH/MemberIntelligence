"""PostgreSQL attributed-note history and atomic import receipts (#598 S2)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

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
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _model(model_type: type[Any], document: object):
    return model_type.model_validate_json(json.dumps(document, default=str))


class NotesRepo(_PostgresBase):
    """Store note metadata beside, and transactionally bound to, evidence history."""

    def _history_for(self, subject: NoteSubject) -> NoteHistory:
        note_rows = self._fetchall(
            """SELECT document FROM attributed_note
                WHERE household_id=%s AND subject_kind=%s
                  AND person_id IS NOT DISTINCT FROM %s
                ORDER BY recorded_at, note_id""",
            (subject.household_id, subject.kind.value, subject.person_id),
        )
        resolution_rows = self._fetchall(
            """SELECT document FROM note_lineage_resolution
                WHERE household_id=%s AND subject_kind=%s
                  AND person_id IS NOT DISTINCT FROM %s
                ORDER BY recorded_at, resolution_id""",
            (subject.household_id, subject.kind.value, subject.person_id),
        )
        return NoteHistory(
            subject=subject,
            revisions=tuple(_model(AttributedNote, row["document"]) for row in note_rows),
            resolutions=tuple(
                _model(NoteLineageResolution, row["document"]) for row in resolution_rows
            ),
        )

    def _validated_bundle(self, history: NoteHistory) -> NoteEvidenceBundle:
        evidence_ids = {
            evidence_id for note in history.revisions for evidence_id in note.evidence_ids
        }
        evidence_ids.update(row.resolution_evidence_id for row in history.resolutions)
        if not evidence_ids:
            return NoteEvidenceBundle(history=history, evidence_records=())
        rows = self._fetchall(
            "SELECT document FROM research_evidence_record WHERE record_id = ANY(%s)",
            (list(evidence_ids),),
        )
        from mip_contracts.evidence import EvidenceRecord

        return NoteEvidenceBundle(
            history=history,
            evidence_records=tuple(_model(EvidenceRecord, row["document"]) for row in rows),
        )

    def _insert_note(self, note: AttributedNote) -> None:
        if Path(note.source.raw_statement_ref).is_absolute():
            self._lock_vault_provenance(note.source.raw_statement_ref)
            if self._fetchone(
                "SELECT 1 AS found FROM vault_retention_tombstone WHERE vault_path=%s",
                (str(Path(note.source.raw_statement_ref).resolve()),),
            ):
                raise RuntimeError("vault path is retention-tombstoned")
        self._conn.execute(
            """INSERT INTO attributed_note (
                   note_id, household_id, person_id, effective_profile_id, subject_kind,
                   effective_owner_version, tenant_id, namespace, source_record_id,
                   source_revision, revision, predecessor_note_id, qualifies_note_id,
                   primary_evidence_id, underlying_event_key, recorded_at, document
               ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                note.note_id,
                note.subject.household_id,
                note.subject.person_id,
                note.subject.effective_profile_id,
                note.subject.kind.value,
                note.subject.effective_owner_version,
                note.source.tenant_id,
                note.source.namespace,
                note.source.source_record_id,
                note.source.source_revision,
                note.revision,
                note.predecessor_note_id,
                note.qualifies_note_id,
                note.primary_evidence_id,
                note.underlying_event_key,
                note.recorded_at,
                Jsonb(note.model_dump(mode="json")),
            ),
        )
        for evidence_id in note.evidence_ids:
            self._conn.execute(
                """INSERT INTO attributed_note_evidence (note_id, evidence_id, is_primary)
                   VALUES (%s,%s,%s)""",
                (note.note_id, evidence_id, evidence_id == note.primary_evidence_id),
            )

    def append_note(self, note: AttributedNote) -> AttributedNote:
        row = self._fetchone(
            "SELECT document FROM attributed_note WHERE note_id=%s", (note.note_id,)
        )
        if row is not None:
            existing = _model(AttributedNote, row["document"])
            if existing != note:
                raise ValueError("note identity is immutable; append a revision instead")
            return existing
        if note.predecessor_note_id is not None or note.revision != 1:
            raise ValueError("append_note accepts only a root revision")
        history = self._history_for(note.subject)
        source_identity = (
            note.source.tenant_id,
            note.source.namespace,
            note.source.source_record_id,
        )
        if any(
            existing.predecessor_note_id is None
            and (
                existing.source.tenant_id,
                existing.source.namespace,
                existing.source.source_record_id,
            )
            == source_identity
            for existing in history.revisions
        ):
            raise ValueError("changed source wording requires an explicit predecessor revision")
        self._validated_bundle(history.model_copy(update={"revisions": (*history.revisions, note)}))
        with self._write("ingest"):
            self._insert_note(note)
        return note

    def append_note_revision(
        self, note: AttributedNote, *, expected_current_id: str
    ) -> AttributedNote:
        row = self._fetchone(
            "SELECT document FROM attributed_note WHERE note_id=%s", (note.note_id,)
        )
        if row is not None:
            existing = _model(AttributedNote, row["document"])
            if existing != note:
                raise ValueError("note identity is immutable; append a revision instead")
            return existing
        if note.predecessor_note_id != expected_current_id:
            raise ValueError("note revision must name the expected current revision")
        with self._write("ingest"):
            predecessor = self._fetchone(
                """SELECT note_id FROM attributed_note
                    WHERE note_id=%s AND household_id=%s AND subject_kind=%s
                      AND person_id IS NOT DISTINCT FROM %s FOR UPDATE""",
                (
                    expected_current_id,
                    note.subject.household_id,
                    note.subject.kind.value,
                    note.subject.person_id,
                ),
            )
            if predecessor is None:
                raise ValueError("expected current note is absent or belongs to another owner")
            child = self._fetchone(
                "SELECT note_id FROM attributed_note WHERE predecessor_note_id=%s LIMIT 1",
                (expected_current_id,),
            )
            if child is not None:
                raise ValueError("expected current note is stale")
            history = self._history_for(note.subject)
            self._validated_bundle(
                history.model_copy(update={"revisions": (*history.revisions, note)})
            )
            self._insert_note(note)
        return note

    def append_note_resolution(self, resolution: NoteLineageResolution) -> NoteLineageResolution:
        row = self._fetchone(
            "SELECT document FROM note_lineage_resolution WHERE resolution_id=%s",
            (resolution.resolution_id,),
        )
        if row is not None:
            existing = _model(NoteLineageResolution, row["document"])
            if existing != resolution:
                raise ValueError("note resolution identity is immutable")
            return existing
        history = self._history_for(resolution.subject)
        self._validated_bundle(
            history.model_copy(update={"resolutions": (*history.resolutions, resolution)})
        )
        with self._write("ingest"):
            self._conn.execute(
                """INSERT INTO note_lineage_resolution (
                       resolution_id, household_id, person_id, subject_kind,
                       conflict_root_note_id, selected_successor_note_id,
                       resolution_evidence_id, recorded_at, document
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    resolution.resolution_id,
                    resolution.subject.household_id,
                    resolution.subject.person_id,
                    resolution.subject.kind.value,
                    resolution.conflict_root_note_id,
                    resolution.selected_successor_note_id,
                    resolution.resolution_evidence_id,
                    resolution.recorded_at,
                    Jsonb(resolution.model_dump(mode="json")),
                ),
            )
            for parent_id in resolution.supersedes_resolution_ids:
                self._conn.execute(
                    """INSERT INTO note_lineage_resolution_parent
                       (resolution_id, parent_resolution_id) VALUES (%s,%s)""",
                    (resolution.resolution_id, parent_id),
                )
        return resolution

    def note_history(self, subject: NoteSubject) -> NoteHistory:
        return self._history_for(subject)

    def effective_note_context(self, subject: NoteSubject, *, as_of: datetime | None = None):
        projected_at = as_of or datetime.now(tz=UTC)
        history = self._history_for(subject)
        effective_history = NoteHistory(
            subject=subject,
            revisions=tuple(row for row in history.revisions if row.subject == subject),
            resolutions=tuple(row for row in history.resolutions if row.subject == subject),
        )
        return project_note_history(self._validated_bundle(effective_history), as_of=projected_at)

    def _receipt(self, document: object) -> NoteImportReceipt:
        return _model(NoteImportReceipt, document)

    def _persist_receipt(self, receipt: NoteImportReceipt) -> NoteImportReceipt:
        row = self._fetchone(
            "SELECT document FROM note_import_receipt WHERE receipt_id=%s",
            (receipt.receipt_id,),
        )
        if row is not None:
            existing = self._receipt(row["document"])
            if existing != receipt:
                raise ValueError("note import receipt identity is immutable")
            return existing
        self._conn.execute(
            """INSERT INTO note_import_receipt
               (receipt_id,replay_id,source_id,source_record_id,source_revision,
                row_ordinal,outcome,note_id,recorded_at,document)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                receipt.receipt_id,
                receipt.replay_id,
                receipt.source_id,
                receipt.source_record_id,
                receipt.source_revision,
                receipt.row_ordinal,
                receipt.outcome.value,
                receipt.note_id,
                receipt.recorded_at,
                Jsonb(receipt.model_dump(mode="json")),
            ),
        )
        return receipt

    def commit_note_import_chunk(self, chunk: NoteImportChunk) -> NoteImportChunkReceipt:
        with self._write("ingest"):
            current = self._fetchone(
                """SELECT document FROM note_import_checkpoint
                    WHERE source_id=%s AND namespace=%s
                    ORDER BY generation DESC LIMIT 1 FOR UPDATE""",
                (chunk.source_id, chunk.namespace),
            )
            current_checkpoint = (
                None if current is None else _model(NoteImportCheckpoint, current["document"])
            )
            current_generation = 0 if current_checkpoint is None else current_checkpoint.generation
            if current_generation != chunk.expected_checkpoint_generation:
                raise ValueError("note import checkpoint generation is stale")
            first_row = min(
                [entry.row_ordinal for entry in chunk.entries]
                + [receipt.row_ordinal for receipt in chunk.rejected_receipts]
            )
            if current_checkpoint is None:
                if first_row != 0:
                    raise ValueError("a new note import checkpoint must begin at row zero")
            elif (
                current_checkpoint.replay_id == chunk.replay_id
                and current_checkpoint.artifact_checksum != chunk.artifact_checksum
            ):
                raise ValueError("a note replay id cannot change artifact checksum")
            elif (
                current_checkpoint.replay_id == chunk.replay_id
                and current_checkpoint.artifact_checksum == chunk.artifact_checksum
            ):
                if first_row != current_checkpoint.through_row_ordinal + 1:
                    raise ValueError("note import chunks must continue after the durable row")
            elif first_row != 0:
                raise ValueError("a new note replay must begin at row zero")
            receipts = [self._persist_receipt(row) for row in chunk.rejected_receipts]
            for entry in chunk.entries:
                persisted = self._fetchone(
                    "SELECT document FROM note_import_receipt WHERE receipt_id=%s",
                    (entry.receipt_id,),
                )
                if persisted is not None:
                    existing_receipt = self._receipt(persisted["document"])
                    existing_note_row = (
                        None
                        if existing_receipt.note_id is None
                        else self._fetchone(
                            "SELECT document FROM attributed_note WHERE note_id=%s",
                            (existing_receipt.note_id,),
                        )
                    )
                    existing_note = (
                        None
                        if existing_note_row is None
                        else _model(AttributedNote, existing_note_row["document"])
                    )
                    if existing_note != entry.note:
                        raise ValueError(
                            "replayed note receipt disagrees with immutable source content"
                        )
                    receipts.append(existing_receipt)
                    continue
                try:
                    with self._conn.transaction():
                        note_row = self._fetchone(
                            "SELECT document FROM attributed_note WHERE note_id=%s",
                            (entry.note.note_id,),
                        )
                        if note_row is None:
                            self.append_evidence_record(entry.evidence)  # type: ignore[attr-defined]
                            if entry.note.predecessor_note_id is None:
                                self.append_note(entry.note)
                            else:
                                self.append_note_revision(
                                    entry.note,
                                    expected_current_id=entry.note.predecessor_note_id,
                                )
                            outcome = NoteImportOutcome.accepted
                        elif _model(AttributedNote, note_row["document"]) == entry.note:
                            outcome = NoteImportOutcome.duplicate
                        else:
                            raise ValueError(
                                "source revision identifies different immutable content"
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
                else:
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
                receipts.append(self._persist_receipt(receipt))
            self._conn.execute(
                """INSERT INTO note_import_checkpoint
                   (source_id,namespace,generation,replay_id,artifact_checksum,
                    through_row_ordinal,advanced_at,document)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    chunk.checkpoint.source_id,
                    chunk.checkpoint.namespace,
                    chunk.checkpoint.generation,
                    chunk.checkpoint.replay_id,
                    chunk.checkpoint.artifact_checksum,
                    chunk.checkpoint.through_row_ordinal,
                    chunk.checkpoint.advanced_at,
                    Jsonb(chunk.checkpoint.model_dump(mode="json")),
                ),
            )
            return NoteImportChunkReceipt(
                receipts=tuple(sorted(receipts, key=lambda row: row.row_ordinal)),
                checkpoint=chunk.checkpoint,
            )

    def note_import_receipts(self, replay_id: str) -> tuple[NoteImportReceipt, ...]:
        rows = self._fetchall(
            """SELECT document FROM note_import_receipt
                WHERE replay_id=%s ORDER BY row_ordinal""",
            (replay_id,),
        )
        return tuple(self._receipt(row["document"]) for row in rows)

    def note_import_checkpoint(self, source_id: str, namespace: str) -> NoteImportCheckpoint | None:
        row = self._fetchone(
            """SELECT document FROM note_import_checkpoint
                WHERE source_id=%s AND namespace=%s
                ORDER BY generation DESC LIMIT 1""",
            (source_id, namespace),
        )
        return None if row is None else _model(NoteImportCheckpoint, row["document"])


__all__ = ["NotesRepo"]
