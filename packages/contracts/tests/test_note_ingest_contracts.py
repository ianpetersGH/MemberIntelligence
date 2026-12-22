"""Row reconciliation contracts for current-input note imports (#598 S2)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from mip_contracts.note_ingest import (
    NOTE_IMPORT_ERROR_DETAILS,
    NoteImportCheckpoint,
    NoteImportChunk,
    NoteImportErrorCode,
    NoteImportOutcome,
    NoteImportReceipt,
    note_import_receipt_id,
)

NOW = datetime(2026, 9, 8, tzinfo=UTC)


def _rejection(row: int) -> NoteImportReceipt:
    return NoteImportReceipt(
        receipt_id=note_import_receipt_id(
            replay_id="replay-1",
            source_id="source-1",
            source_record_id=f"row-{row}",
            source_revision="1",
            row_ordinal=row,
        ),
        replay_id="replay-1",
        source_id="source-1",
        source_record_id=f"row-{row}",
        source_revision="1",
        row_ordinal=row,
        outcome=NoteImportOutcome.rejected,
        error_code=NoteImportErrorCode.missing_note,
        error_detail=NOTE_IMPORT_ERROR_DETAILS[NoteImportErrorCode.missing_note],
        recorded_at=NOW,
    )


def test_chunk_requires_exact_contiguous_row_coverage() -> None:
    with pytest.raises(ValidationError, match="exactly contiguous"):
        NoteImportChunk(
            source_id="source-1",
            namespace="staff-notes",
            replay_id="replay-1",
            artifact_checksum="a" * 64,
            expected_checkpoint_generation=0,
            rejected_receipts=(_rejection(0), _rejection(2)),
            checkpoint=NoteImportCheckpoint(
                source_id="source-1",
                namespace="staff-notes",
                generation=1,
                replay_id="replay-1",
                artifact_checksum="a" * 64,
                through_row_ordinal=2,
                advanced_at=NOW,
            ),
        )


def test_rejected_receipt_forbids_arbitrary_exception_or_note_text() -> None:
    with pytest.raises(ValidationError, match="closed non-sensitive text"):
        NoteImportReceipt.model_validate(
            {
                **_rejection(0).model_dump(mode="json"),
                "error_detail": "ValueError: private note member@example.test",
            }
        )


def test_receipt_identity_is_unambiguous_and_includes_source_id() -> None:
    base = note_import_receipt_id(
        replay_id="ab",
        source_id="c",
        source_record_id="d",
        source_revision="e",
        row_ordinal=1,
    )
    assert base != note_import_receipt_id(
        replay_id="a",
        source_id="bc",
        source_record_id="d",
        source_revision="e",
        row_ordinal=1,
    )
    assert base != note_import_receipt_id(
        replay_id="ab",
        source_id="other",
        source_record_id="d",
        source_revision="e",
        row_ordinal=1,
    )
