"""Public, source-neutral legacy staff-note recovery contract for #598 S5.

The manifest is an inventory of raw rows whose identities were established by the
source adapter.  Recovery never searches by filename or guesses an owner, author,
event time, or correction relationship.  A future #446 adapter can emit this same
manifest after #87 discovers the actual upstream fields.
"""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .ids import EvidenceRecordId
from .notes import (
    NoteContextKind,
    NoteLifecycle,
    NoteSourceKind,
    NoteSourceTime,
    NoteSubject,
    NoteSupportState,
    PromiseStatus,
)


def _checksum(document: object) -> str:
    payload = json.dumps(
        document,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LegacyNoteRecoveryOutcome(StrEnum):
    recovered = "recovered"
    unchanged = "unchanged"
    unresolvable = "unresolvable"
    unavailable = "unavailable"


class LegacyNoteRecoveryRow(BaseModel):
    """One inventory row; raw note text is deliberately absent from the contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    row_ordinal: int = Field(ge=0)
    stable_row_id: str = Field(min_length=1, max_length=240)
    subject: NoteSubject | None = None
    source_record_id: str | None = Field(default=None, min_length=1, max_length=240)
    source_revision: str | None = Field(default=None, min_length=1, max_length=120)
    source_kind: NoteSourceKind
    raw_statement_ref: str | None = Field(default=None, min_length=1, max_length=400)
    raw_statement_checksum: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    author_ref: str | None = Field(default=None, min_length=1, max_length=240)
    author_display: str | None = Field(default=None, min_length=1, max_length=240)
    asserted_time: NoteSourceTime = NoteSourceTime()
    observed_time: NoteSourceTime | None = None
    context_kind: NoteContextKind = NoteContextKind.other
    support_state: NoteSupportState = NoteSupportState.attributed
    lifecycle: NoteLifecycle = NoteLifecycle.active
    promise_status: PromiseStatus | None = None
    revision: int = Field(default=1, ge=1)
    predecessor_note_id: str | None = Field(default=None, pattern=r"^note-[0-9a-f]{64}$")
    predecessor_primary_evidence_id: EvidenceRecordId | None = None
    correction_reason: str | None = Field(default=None, min_length=1, max_length=280)

    @model_validator(mode="after")
    def _known_fields_are_complete_and_lineage_is_explicit(self) -> LegacyNoteRecoveryRow:
        if (self.author_ref is None) != (self.author_display is None):
            raise ValueError("legacy author requires both reference and display")
        predecessor_fields = (
            self.predecessor_note_id,
            self.predecessor_primary_evidence_id,
            self.correction_reason,
        )
        if self.revision == 1 and any(value is not None for value in predecessor_fields):
            raise ValueError("a root legacy note cannot invent correction lineage")
        if self.revision > 1 and any(value is None for value in predecessor_fields):
            raise ValueError("a legacy correction requires its complete explicit predecessor")
        return self


class LegacyNoteRecoveryManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["legacy-note-recovery-manifest.v1"] = "legacy-note-recovery-manifest.v1"
    source_id: str = Field(min_length=1, max_length=120)
    tenant_id: str = Field(min_length=1, max_length=120)
    namespace: str = Field(min_length=1, max_length=120)
    recovery_revision: int = Field(default=1, ge=1)
    retry_of_manifest_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    rows: tuple[LegacyNoteRecoveryRow, ...]
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _contiguous_and_checksummed(self) -> LegacyNoteRecoveryManifest:
        if (self.recovery_revision == 1) != (self.retry_of_manifest_ref is None):
            raise ValueError("only an explicit later recovery revision names the prior manifest")
        if tuple(row.row_ordinal for row in self.rows) != tuple(range(len(self.rows))):
            raise ValueError("legacy recovery rows must be contiguous and ordered")
        if len({row.stable_row_id for row in self.rows}) != len(self.rows):
            raise ValueError("legacy recovery stable row identities must be unique")
        expected = _checksum(self.model_dump(mode="json", exclude={"content_checksum"}))
        if self.content_checksum != expected:
            raise ValueError("legacy recovery manifest checksum does not match")
        return self


def build_legacy_note_recovery_manifest(**values: object) -> LegacyNoteRecoveryManifest:
    payload: dict[str, Any] = {**values, "content_checksum": "0" * 64}
    unchecked = LegacyNoteRecoveryManifest.model_construct(**payload)
    checksum = _checksum(unchecked.model_dump(mode="json", exclude={"content_checksum"}))
    return LegacyNoteRecoveryManifest.model_validate({**values, "content_checksum": checksum})


class LegacyNoteRecoveryReceipt(BaseModel):
    """Sanitized aggregate: it contains no raw locator, note text, or person ID."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["legacy-note-recovery-receipt.v1"] = "legacy-note-recovery-receipt.v1"
    manifest_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    replay_id: str = Field(pattern=r"^legacy-note-recovery-[0-9a-f]{64}$")
    dry_run: bool
    #: ``recovered`` and ``unchanged`` are the durable outcomes fixed by the replay's
    #: first completed attempt. Invocation-specific writes and retained-note presence are
    #: reported separately; presence does not imply current qualification.
    input_rows: int = Field(ge=0)
    recovered: int = Field(ge=0)
    unchanged: int = Field(ge=0)
    unresolvable: int = Field(ge=0)
    unavailable: int = Field(ge=0)
    present_before: int = Field(ge=0)
    would_write: int = Field(ge=0)
    writes_this_run: int = Field(ge=0)
    present_after: int = Field(ge=0)
    completed_through_row: int | None = Field(default=None, ge=0)
    recorded_at: AwareDatetime
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _counts_and_checksum_reconcile(self) -> LegacyNoteRecoveryReceipt:
        total = self.recovered + self.unchanged + self.unresolvable + self.unavailable
        if total != self.input_rows:
            raise ValueError("legacy recovery aggregate must reconcile every input row")
        if self.present_after != self.present_before + self.writes_this_run:
            raise ValueError("legacy recovery before/write/after counts do not reconcile")
        if self.writes_this_run > self.would_write:
            raise ValueError("legacy recovery writes cannot exceed prospective writes")
        if not self.dry_run and self.writes_this_run != self.would_write:
            raise ValueError("non-dry-run recovery must persist every prospective write")
        if self.present_after > self.recovered + self.unchanged:
            raise ValueError("legacy recovery cannot present more notes than successful rows")
        expected_through = None if self.input_rows == 0 else self.input_rows - 1
        if self.completed_through_row != expected_through:
            raise ValueError("legacy recovery completion boundary must cover the manifest")
        expected = _checksum(self.model_dump(mode="json", exclude={"content_checksum"}))
        if self.content_checksum != expected:
            raise ValueError("legacy recovery receipt checksum does not match")
        return self


def build_legacy_note_recovery_receipt(**values: object) -> LegacyNoteRecoveryReceipt:
    payload: dict[str, Any] = {**values, "content_checksum": "0" * 64}
    unchecked = LegacyNoteRecoveryReceipt.model_construct(**payload)
    checksum = _checksum(unchecked.model_dump(mode="json", exclude={"content_checksum"}))
    return LegacyNoteRecoveryReceipt.model_validate({**values, "content_checksum": checksum})


@runtime_checkable
class LegacyRawNoteReader(Protocol):
    """Source adapter seam returning the exact historical note, or ``None`` if absent."""

    def read_note(self, row: LegacyNoteRecoveryRow) -> str | None: ...


__all__ = [
    "LegacyNoteRecoveryManifest",
    "LegacyNoteRecoveryOutcome",
    "LegacyNoteRecoveryReceipt",
    "LegacyNoteRecoveryRow",
    "LegacyRawNoteReader",
    "build_legacy_note_recovery_manifest",
    "build_legacy_note_recovery_receipt",
]
