from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from mip_contracts.ids import HouseholdId
from mip_contracts.note_recovery import (
    LegacyNoteRecoveryRow,
    build_legacy_note_recovery_manifest,
    build_legacy_note_recovery_receipt,
)
from mip_contracts.notes import NoteSourceKind, NoteSubject, NoteSubjectKind

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
RAW = "The household prefers a quiet table."
RAW_CHECKSUM = hashlib.sha256(RAW.encode()).hexdigest()
SUBJECT = NoteSubject(
    kind=NoteSubjectKind.household,
    household_id=HouseholdId("note-recovery-contract-household"),
    effective_owner_version=1,
)


def _row(**updates: object) -> LegacyNoteRecoveryRow:
    values = {
        "row_ordinal": 0,
        "stable_row_id": "legacy-row-7",
        "subject": SUBJECT,
        "source_record_id": None,
        "source_revision": None,
        "source_kind": NoteSourceKind.operator,
        "raw_statement_ref": "vault://manual-seed/legacy-row-7",
        "raw_statement_checksum": RAW_CHECKSUM,
    }
    return LegacyNoteRecoveryRow.model_validate({**values, **updates})


def test_manifest_and_sanitized_receipt_are_checksummed_and_text_free() -> None:
    manifest = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="manual_seed_legacy",
        rows=(_row(),),
    )
    receipt = build_legacy_note_recovery_receipt(
        manifest_ref=manifest.content_checksum,
        replay_id=f"legacy-note-recovery-{manifest.content_checksum}",
        dry_run=False,
        input_rows=1,
        recovered=1,
        unchanged=0,
        unresolvable=0,
        unavailable=0,
        present_before=0,
        would_write=1,
        writes_this_run=1,
        present_after=1,
        completed_through_row=0,
        recorded_at=NOW,
    )

    assert RAW not in receipt.model_dump_json()
    assert "vault://" not in receipt.model_dump_json()
    assert type(receipt).model_validate_json(receipt.model_dump_json()) == receipt


def test_manifest_refuses_row_reordering_and_implicit_correction_lineage() -> None:
    with pytest.raises(ValidationError, match="contiguous and ordered"):
        build_legacy_note_recovery_manifest(
            source_id="manual_seed",
            tenant_id="local",
            namespace="manual_seed_legacy",
            rows=(_row(row_ordinal=1),),
        )
    with pytest.raises(ValidationError, match="complete explicit predecessor"):
        _row(revision=2)


def test_aggregate_must_account_for_every_legacy_row() -> None:
    with pytest.raises(ValidationError, match="reconcile every input row"):
        build_legacy_note_recovery_receipt(
            manifest_ref="a" * 64,
            replay_id=f"legacy-note-recovery-{'a' * 64}",
            dry_run=False,
            input_rows=2,
            recovered=1,
            unchanged=0,
            unresolvable=0,
            unavailable=0,
            present_before=0,
            would_write=1,
            writes_this_run=1,
            present_after=1,
            completed_through_row=1,
            recorded_at=NOW,
        )
