"""Durable, row-complete ingestion receipts for attributed notes (#598 S2)."""

from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .evidence import EvidenceRecord
from .notes import AttributedNote, NoteStore


class NoteImportOutcome(StrEnum):
    """The durable result for one input row."""

    accepted = "accepted"
    duplicate = "duplicate"
    rejected = "rejected"


class NoteImportErrorCode(StrEnum):
    """Closed, non-sensitive rejection reasons safe to persist in receipts."""

    missing_note = "missing_note"
    invalid_owner = "invalid_owner"
    invalid_source_time = "invalid_source_time"
    invalid_note_shape = "invalid_note_shape"
    immutable_source_revision = "immutable_source_revision"
    source_row_quarantined = "source_row_quarantined"


NOTE_IMPORT_ERROR_DETAILS: dict[NoteImportErrorCode, str] = {
    NoteImportErrorCode.missing_note: "row has no nonblank note field",
    NoteImportErrorCode.invalid_owner: (
        "row does not identify one valid household/person profile owner"
    ),
    NoteImportErrorCode.invalid_source_time: (
        "row source time does not match its declared precision"
    ),
    NoteImportErrorCode.invalid_note_shape: ("row note metadata or immutable lineage is invalid"),
    NoteImportErrorCode.immutable_source_revision: (
        "source revision conflicts with immutable note history"
    ),
    NoteImportErrorCode.source_row_quarantined: (
        "source chassis quarantined row before note materialization"
    ),
}


def note_import_receipt_id(
    *,
    replay_id: str,
    source_id: str,
    source_record_id: str,
    source_revision: str,
    row_ordinal: int,
) -> str:
    """Return the stable identity of one replay row without including note text."""

    parts = (replay_id, source_id, source_record_id, source_revision, str(row_ordinal))
    canonical = "".join(f"{len(part.encode('utf-8'))}:{part};" for part in parts)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"note-receipt-{digest}"


class NoteImportEntry(BaseModel):
    """One validated note/evidence pair waiting for the store's atomic decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    replay_id: str = Field(min_length=1, max_length=240)
    source_id: str = Field(min_length=1, max_length=120)
    row_ordinal: int = Field(ge=0)
    receipt_id: str = Field(pattern=r"^note-receipt-[0-9a-f]{64}$")
    note: AttributedNote
    evidence: EvidenceRecord

    @model_validator(mode="after")
    def _identity_and_primary_evidence_agree(self) -> NoteImportEntry:
        expected = note_import_receipt_id(
            replay_id=self.replay_id,
            source_id=self.source_id,
            source_record_id=self.note.source.source_record_id,
            source_revision=self.note.source.source_revision,
            row_ordinal=self.row_ordinal,
        )
        if self.receipt_id != expected:
            raise ValueError("note import receipt identity does not match its source row")
        if self.note.primary_evidence_id != self.evidence.record_id:
            raise ValueError("note import entry must carry its primary evidence record")
        if self.note.evidence_ids != (self.evidence.record_id,):
            raise ValueError(
                "current-input ingestion carries one primary record; independent verification "
                "is an explicit later evidence operation"
            )
        return self


class NoteImportReceipt(BaseModel):
    """Durable, PII-minimal reconciliation for exactly one input row."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["note-import-receipt.v1"] = "note-import-receipt.v1"
    receipt_id: str = Field(pattern=r"^note-receipt-[0-9a-f]{64}$")
    replay_id: str = Field(min_length=1, max_length=240)
    source_id: str = Field(min_length=1, max_length=120)
    source_record_id: str = Field(min_length=1, max_length=240)
    source_revision: str = Field(min_length=1, max_length=120)
    row_ordinal: int = Field(ge=0)
    outcome: NoteImportOutcome
    note_id: str | None = Field(default=None, pattern=r"^note-[0-9a-f]{64}$")
    error_code: NoteImportErrorCode | None = None
    error_detail: str | None = Field(default=None, min_length=1, max_length=280)
    recorded_at: AwareDatetime

    @model_validator(mode="after")
    def _outcome_has_the_right_detail(self) -> NoteImportReceipt:
        expected = note_import_receipt_id(
            replay_id=self.replay_id,
            source_id=self.source_id,
            source_record_id=self.source_record_id,
            source_revision=self.source_revision,
            row_ordinal=self.row_ordinal,
        )
        if self.receipt_id != expected:
            raise ValueError("note import receipt identity does not match its source row")
        rejected = self.outcome is NoteImportOutcome.rejected
        if rejected != (self.error_code is not None):
            raise ValueError("rejected note rows require an error code; other rows forbid one")
        if rejected != (self.error_detail is not None):
            raise ValueError("rejected note rows require error detail; other rows forbid it")
        if (
            self.error_code is not None
            and self.error_detail != NOTE_IMPORT_ERROR_DETAILS[self.error_code]
        ):
            raise ValueError("note import error detail must use the closed non-sensitive text")
        if rejected == (self.note_id is not None):
            raise ValueError("accepted/duplicate rows name a note; rejected rows do not")
        return self


class NoteImportCheckpoint(BaseModel):
    """The last contiguous row committed with its notes and receipts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["note-import-checkpoint.v1"] = "note-import-checkpoint.v1"
    source_id: str = Field(min_length=1, max_length=120)
    namespace: str = Field(min_length=1, max_length=120)
    generation: int = Field(ge=1)
    replay_id: str = Field(min_length=1, max_length=240)
    artifact_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    through_row_ordinal: int = Field(ge=0)
    advanced_at: AwareDatetime


class NoteImportChunk(BaseModel):
    """One contiguous chunk committed through a single store mutation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str = Field(min_length=1, max_length=120)
    namespace: str = Field(min_length=1, max_length=120)
    replay_id: str = Field(min_length=1, max_length=240)
    artifact_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_checkpoint_generation: int = Field(ge=0)
    entries: tuple[NoteImportEntry, ...] = ()
    rejected_receipts: tuple[NoteImportReceipt, ...] = ()
    checkpoint: NoteImportCheckpoint

    @model_validator(mode="after")
    def _chunk_reconciles_each_row_once(self) -> NoteImportChunk:
        if self.checkpoint.source_id != self.source_id:
            raise ValueError("note import checkpoint source does not match its chunk")
        if self.checkpoint.namespace != self.namespace:
            raise ValueError("note import checkpoint namespace does not match its chunk")
        if self.checkpoint.replay_id != self.replay_id:
            raise ValueError("note import checkpoint replay does not match its chunk")
        if self.checkpoint.artifact_checksum != self.artifact_checksum:
            raise ValueError("note import checkpoint artifact does not match its chunk")
        if self.checkpoint.generation != self.expected_checkpoint_generation + 1:
            raise ValueError("note import checkpoint generation must advance exactly once")
        rows = [entry.row_ordinal for entry in self.entries]
        rows.extend(receipt.row_ordinal for receipt in self.rejected_receipts)
        if not rows or len(rows) != len(set(rows)):
            raise ValueError("note import chunk must reconcile at least one unique row")
        ordered = sorted(rows)
        if ordered != list(range(ordered[0], ordered[-1] + 1)):
            raise ValueError("note import chunk rows must be exactly contiguous")
        if max(rows) != self.checkpoint.through_row_ordinal:
            raise ValueError("note import checkpoint must end at the chunk's last row")
        if any(entry.source_id != self.source_id for entry in self.entries):
            raise ValueError("note import entries must share the chunk source")
        if any(entry.replay_id != self.replay_id for entry in self.entries):
            raise ValueError("note import entries must share the chunk replay")
        if any(
            receipt.source_id != self.source_id or receipt.replay_id != self.replay_id
            for receipt in self.rejected_receipts
        ):
            raise ValueError("rejected note receipts must share the chunk source and replay")
        if any(
            receipt.outcome is not NoteImportOutcome.rejected for receipt in self.rejected_receipts
        ):
            raise ValueError("prebuilt chunk receipts may contain only rejected rows")
        return self


class NoteImportChunkReceipt(BaseModel):
    """Result of the atomic note/receipt/checkpoint mutation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipts: tuple[NoteImportReceipt, ...]
    checkpoint: NoteImportCheckpoint


@runtime_checkable
class NoteIngestStore(NoteStore, Protocol):
    def commit_note_import_chunk(self, chunk: NoteImportChunk) -> NoteImportChunkReceipt: ...

    def note_import_receipts(self, replay_id: str) -> tuple[NoteImportReceipt, ...]: ...

    def note_import_checkpoint(
        self, source_id: str, namespace: str
    ) -> NoteImportCheckpoint | None: ...


__all__ = [
    "NoteImportCheckpoint",
    "NoteImportChunk",
    "NoteImportChunkReceipt",
    "NoteImportEntry",
    "NoteImportErrorCode",
    "NoteImportOutcome",
    "NoteImportReceipt",
    "NoteIngestStore",
    "NOTE_IMPORT_ERROR_DETAILS",
    "note_import_receipt_id",
]
