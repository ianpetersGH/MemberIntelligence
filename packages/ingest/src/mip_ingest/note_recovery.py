"""Resumable, source-neutral recovery of explicitly associated legacy notes (#598 S5)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Protocol

from mip_contracts.evidence import EvidenceRecord
from mip_contracts.ids import HouseholdId
from mip_contracts.note_ingest import (
    NOTE_IMPORT_ERROR_DETAILS,
    NoteImportCheckpoint,
    NoteImportChunk,
    NoteImportEntry,
    NoteImportErrorCode,
    NoteImportOutcome,
    NoteImportReceipt,
    NoteIngestStore,
    note_import_receipt_id,
)
from mip_contracts.note_recovery import (
    LegacyNoteRecoveryManifest,
    LegacyNoteRecoveryReceipt,
    LegacyNoteRecoveryRow,
    LegacyRawNoteReader,
    build_legacy_note_recovery_receipt,
)

from .notes import build_note_import_entry
from .seed import parse_document
from .vault import Vault, VaultKeyError, VaultPlaintextError


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _digest(*parts: str) -> str:
    canonical = "".join(f"{len(part.encode('utf-8'))}:{part};" for part in parts)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class LegacyNoteRecoveryStore(NoteIngestStore, Protocol):
    def transaction(self) -> AbstractContextManager[None]: ...

    def evidence_records_for(self, household: HouseholdId) -> tuple[EvidenceRecord, ...]: ...


class _DryRunRollback(RuntimeError):
    def __init__(self, receipt: LegacyNoteRecoveryReceipt) -> None:
        self.receipt = receipt


class ManualSeedLegacyRawNoteReader:
    """Read the exact ``notes`` value from an explicitly inventoried manual-seed artifact.

    The manifest, rather than this reader, supplies owner and source identity.  This reader
    does no directory scan and never derives identity from the vault filename.
    """

    def __init__(self, vault: Vault) -> None:
        self.vault = vault

    def read_note(self, row: LegacyNoteRecoveryRow) -> str | None:
        if row.source_kind.value != "operator" or row.raw_statement_ref is None:
            return None
        try:
            document = parse_document(
                self.vault.read(row.raw_statement_ref), filename="legacy-manual-seed.yaml"
            )
        except (OSError, UnicodeError, ValueError, VaultKeyError, VaultPlaintextError):
            return None
        note = document.get("notes")
        return note if isinstance(note, str) and note.strip() else None


class LegacyNoteRecoveryService:
    """Recover a frozen manifest through the ordinary atomic note-import boundary."""

    def __init__(
        self,
        store: LegacyNoteRecoveryStore,
        reader: LegacyRawNoteReader,
        *,
        chunk_size: int = 100,
        now: Callable[[], datetime] = _now,
    ) -> None:
        if chunk_size < 1:
            raise ValueError("legacy note recovery chunk_size must be positive")
        self.store = store
        self.reader = reader
        self.chunk_size = chunk_size
        self._now = now

    def recover(
        self,
        manifest: LegacyNoteRecoveryManifest,
        *,
        dry_run: bool = False,
    ) -> LegacyNoteRecoveryReceipt:
        """Reconcile every row; a dry run executes the same store logic then rolls back."""

        manifest = LegacyNoteRecoveryManifest.model_validate(manifest.model_dump(mode="json"))
        if not manifest.rows:
            return self._aggregate(manifest, (), dry_run=dry_run, recorded_at=self._now())
        if not dry_run:
            return self._apply(manifest, dry_run=False)
        try:
            with self.store.transaction():
                raise _DryRunRollback(self._apply(manifest, dry_run=True))
        except _DryRunRollback as rollback:
            return rollback.receipt

    def _apply(
        self,
        manifest: LegacyNoteRecoveryManifest,
        *,
        dry_run: bool,
    ) -> LegacyNoteRecoveryReceipt:
        replay_id = f"legacy-note-recovery-{manifest.content_checksum}"
        checkpoint_namespace = manifest.namespace
        checkpoint = self.store.note_import_checkpoint(manifest.source_id, checkpoint_namespace)
        final_row = len(manifest.rows) - 1
        prior_receipts = self.store.note_import_receipts(replay_id)
        if tuple(row.row_ordinal for row in prior_receipts) == tuple(range(len(manifest.rows))):
            self._validate_complete(prior_receipts, manifest)
            recorded_at = max((row.recorded_at for row in prior_receipts), default=self._now())
            return self._aggregate(
                manifest,
                prior_receipts,
                dry_run=dry_run,
                recorded_at=recorded_at,
                accepted_this_attempt=0,
            )
        if (
            checkpoint is not None
            and checkpoint.replay_id == replay_id
            and checkpoint.artifact_checksum == manifest.content_checksum
            and checkpoint.through_row_ordinal == final_row
        ):
            receipts = self.store.note_import_receipts(replay_id)
            self._validate_complete(receipts, manifest)
            return self._aggregate(
                manifest,
                receipts,
                dry_run=dry_run,
                recorded_at=checkpoint.advanced_at,
                accepted_this_attempt=0,
            )

        same_replay = (
            checkpoint is not None
            and checkpoint.replay_id == replay_id
            and checkpoint.artifact_checksum == manifest.content_checksum
        )
        start = checkpoint.through_row_ordinal + 1 if same_replay else 0
        receipts_by_id = {row.receipt_id: row for row in prior_receipts}
        receipt_ids_before = set(receipts_by_id)
        for offset in range(start, len(manifest.rows), self.chunk_size):
            rows = manifest.rows[offset : offset + self.chunk_size]
            recorded_at = self._now()
            entries = []
            rejected = []
            for row in rows:
                source_record_id, source_revision = self._source_identity(manifest, row)
                expected_receipt_id = note_import_receipt_id(
                    replay_id=replay_id,
                    source_id=manifest.source_id,
                    source_record_id=source_record_id,
                    source_revision=source_revision,
                    row_ordinal=row.row_ordinal,
                )
                prior = receipts_by_id.get(expected_receipt_id)
                built = (
                    self._replay_prior(row, prior)
                    if prior is not None
                    else self._build_row(
                        manifest,
                        row,
                        replay_id=replay_id,
                        at=recorded_at,
                    )
                )
                if isinstance(built, NoteImportReceipt):
                    rejected.append(built)
                else:
                    entries.append(built)
            generation = 1 if checkpoint is None else checkpoint.generation + 1
            next_checkpoint = NoteImportCheckpoint(
                source_id=manifest.source_id,
                namespace=checkpoint_namespace,
                generation=generation,
                replay_id=replay_id,
                artifact_checksum=manifest.content_checksum,
                through_row_ordinal=rows[-1].row_ordinal,
                advanced_at=recorded_at,
            )
            committed = self.store.commit_note_import_chunk(
                NoteImportChunk(
                    source_id=manifest.source_id,
                    namespace=checkpoint_namespace,
                    replay_id=replay_id,
                    artifact_checksum=manifest.content_checksum,
                    expected_checkpoint_generation=generation - 1,
                    entries=tuple(entries),
                    rejected_receipts=tuple(rejected),
                    checkpoint=next_checkpoint,
                )
            )
            receipts_by_id.update((row.receipt_id, row) for row in committed.receipts)
            checkpoint = committed.checkpoint
        receipts = tuple(sorted(receipts_by_id.values(), key=lambda row: row.row_ordinal))
        self._validate_complete(receipts, manifest)
        assert checkpoint is not None
        return self._aggregate(
            manifest,
            receipts,
            dry_run=dry_run,
            recorded_at=checkpoint.advanced_at,
            accepted_this_attempt=sum(
                row.receipt_id not in receipt_ids_before
                and row.outcome is NoteImportOutcome.accepted
                for row in receipts
            ),
        )

    def _build_row(
        self,
        manifest: LegacyNoteRecoveryManifest,
        row: LegacyNoteRecoveryRow,
        *,
        replay_id: str,
        at: datetime,
    ):
        source_record_id, source_revision = self._source_identity(manifest, row)

        def reject(code: NoteImportErrorCode) -> NoteImportReceipt:
            return NoteImportReceipt(
                receipt_id=note_import_receipt_id(
                    replay_id=replay_id,
                    source_id=manifest.source_id,
                    source_record_id=source_record_id,
                    source_revision=source_revision,
                    row_ordinal=row.row_ordinal,
                ),
                replay_id=replay_id,
                source_id=manifest.source_id,
                source_record_id=source_record_id,
                source_revision=source_revision,
                row_ordinal=row.row_ordinal,
                outcome=NoteImportOutcome.rejected,
                error_code=code,
                error_detail=NOTE_IMPORT_ERROR_DETAILS[code],
                recorded_at=at,
            )

        if row.subject is None:
            return reject(NoteImportErrorCode.invalid_owner)
        if row.raw_statement_ref is None or row.raw_statement_checksum is None:
            return reject(NoteImportErrorCode.missing_note)
        raw_note = self.reader.read_note(row)
        if (
            raw_note is None
            or not raw_note.strip()
            or hashlib.sha256(raw_note.encode("utf-8")).hexdigest() != row.raw_statement_checksum
        ):
            return reject(NoteImportErrorCode.missing_note)
        try:
            return build_note_import_entry(
                replay_id=replay_id,
                source_id=manifest.source_id,
                row_ordinal=row.row_ordinal,
                tenant_id=manifest.tenant_id,
                namespace=manifest.namespace,
                source_record_id=source_record_id,
                source_revision=source_revision,
                raw_statement=raw_note,
                raw_statement_ref=row.raw_statement_ref,
                subject=row.subject,
                recorded_at=at,
                source_kind=row.source_kind,
                author_ref=row.author_ref,
                author_display=row.author_display,
                asserted_time=row.asserted_time,
                observed_time=row.observed_time,
                context_kind=row.context_kind,
                support_state=row.support_state,
                lifecycle=row.lifecycle,
                promise_status=row.promise_status,
                revision=row.revision,
                predecessor_note_id=row.predecessor_note_id,
                correction_reason=row.correction_reason,
                predecessor_primary_evidence_id=row.predecessor_primary_evidence_id,
            )
        except ValueError:
            return reject(NoteImportErrorCode.invalid_owner)

    def _replay_prior(
        self,
        row: LegacyNoteRecoveryRow,
        receipt: NoteImportReceipt,
    ) -> NoteImportEntry | NoteImportReceipt:
        """Recommit an immutable prefix without reopening its raw source."""

        if receipt.outcome is NoteImportOutcome.rejected:
            return receipt
        if row.subject is None or receipt.note_id is None:
            raise ValueError("successful legacy recovery receipt has no recoverable note identity")
        note = next(
            (
                note
                for note in self.store.note_history(row.subject).revisions
                if note.note_id == receipt.note_id
            ),
            None,
        )
        if note is None:
            raise ValueError("successful legacy recovery receipt names a missing note")
        evidence = next(
            (
                record
                for record in self.store.evidence_records_for(row.subject.household_id)
                if record.record_id == note.primary_evidence_id
            ),
            None,
        )
        if evidence is None:
            raise ValueError("successful legacy recovery receipt names missing primary evidence")
        return NoteImportEntry(
            replay_id=receipt.replay_id,
            source_id=receipt.source_id,
            row_ordinal=receipt.row_ordinal,
            receipt_id=receipt.receipt_id,
            note=note,
            evidence=evidence,
        )

    @staticmethod
    def _source_identity(
        manifest: LegacyNoteRecoveryManifest,
        row: LegacyNoteRecoveryRow,
    ) -> tuple[str, str]:
        source_record_id = (
            row.source_record_id
            or LegacyNoteRecoveryService._derived_source_record_id(manifest, row)
        )
        source_revision = (
            row.source_revision
            or row.raw_statement_checksum
            or _digest(manifest.namespace, row.stable_row_id, "unavailable")
        )
        return source_record_id, source_revision

    @staticmethod
    def _derived_source_record_id(
        manifest: LegacyNoteRecoveryManifest,
        row: LegacyNoteRecoveryRow,
    ) -> str:
        subject_key = "unresolved" if row.subject is None else repr(row.subject.owner_key())
        checksum = row.raw_statement_checksum or "unavailable"
        return f"legacy-row-{_digest(manifest.namespace, row.stable_row_id, subject_key, checksum)}"

    @staticmethod
    def _validate_complete(
        receipts: tuple[NoteImportReceipt, ...],
        manifest: LegacyNoteRecoveryManifest,
    ) -> None:
        if tuple(row.row_ordinal for row in receipts) != tuple(range(len(manifest.rows))):
            raise ValueError("legacy recovery receipts do not reconcile the frozen manifest")

    @staticmethod
    def _aggregate(
        manifest: LegacyNoteRecoveryManifest,
        receipts: tuple[NoteImportReceipt, ...],
        *,
        dry_run: bool,
        recorded_at: datetime,
        accepted_this_attempt: int = 0,
    ) -> LegacyNoteRecoveryReceipt:
        errors = {row.error_code for row in receipts if row.error_code is not None}
        allowed = {
            NoteImportErrorCode.invalid_owner,
            NoteImportErrorCode.missing_note,
            NoteImportErrorCode.immutable_source_revision,
        }
        if errors - allowed:
            raise ValueError("legacy recovery returned an unexpected import rejection")
        successful = sum(
            row.outcome in {NoteImportOutcome.accepted, NoteImportOutcome.duplicate}
            for row in receipts
        )
        writes_this_run = 0 if dry_run else accepted_this_attempt
        present_before = successful - accepted_this_attempt
        return build_legacy_note_recovery_receipt(
            manifest_ref=manifest.content_checksum,
            replay_id=f"legacy-note-recovery-{manifest.content_checksum}",
            dry_run=dry_run,
            input_rows=len(manifest.rows),
            recovered=sum(row.outcome is NoteImportOutcome.accepted for row in receipts),
            unchanged=sum(row.outcome is NoteImportOutcome.duplicate for row in receipts),
            unresolvable=sum(
                row.error_code
                in {
                    NoteImportErrorCode.invalid_owner,
                    NoteImportErrorCode.immutable_source_revision,
                }
                for row in receipts
            ),
            unavailable=sum(row.error_code is NoteImportErrorCode.missing_note for row in receipts),
            present_before=present_before,
            would_write=accepted_this_attempt,
            writes_this_run=writes_this_run,
            present_after=present_before + writes_this_run,
            completed_through_row=None if not manifest.rows else len(manifest.rows) - 1,
            recorded_at=recorded_at,
        )


__all__ = [
    "LegacyNoteRecoveryService",
    "LegacyNoteRecoveryStore",
    "ManualSeedLegacyRawNoteReader",
]
