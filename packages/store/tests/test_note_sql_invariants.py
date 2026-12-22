"""Raw SQL cannot bypass sourced-note provenance and atomic-history rules (#598 S2)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from psycopg import DatabaseError
from psycopg.types.json import Jsonb

from mip_contracts.ids import ClaimId, EvidenceRecordId, RunId
from mip_contracts.note_ingest import (
    NOTE_IMPORT_ERROR_DETAILS,
    NoteImportErrorCode,
    note_import_receipt_id,
)
from mip_contracts.testing.conformance.notes import HH, NOW, note_pair


def _raw_insert_note(conn, note, document: dict[str, object], evidence_ids) -> None:
    conn.execute(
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
            Jsonb(document),
        ),
    )
    for evidence_id in evidence_ids:
        conn.execute(
            """INSERT INTO attributed_note_evidence (note_id,evidence_id,is_primary)
               VALUES (%s,%s,%s)""",
            (note.note_id, evidence_id, evidence_id == note.primary_evidence_id),
        )


def _raw_rejected_receipt(
    conn,
    *,
    replay_id: str,
    source_id: str,
    row_ordinal: int,
    error_code: NoteImportErrorCode = NoteImportErrorCode.invalid_note_shape,
) -> None:
    source_record_id = f"raw-row-{row_ordinal}"
    source_revision = f"revision-{row_ordinal}"
    receipt_id = note_import_receipt_id(
        replay_id=replay_id,
        source_id=source_id,
        source_record_id=source_record_id,
        source_revision=source_revision,
        row_ordinal=row_ordinal,
    )
    detail = NOTE_IMPORT_ERROR_DETAILS[error_code]
    document = {
        "schema_version": "note-import-receipt.v1",
        "receipt_id": receipt_id,
        "replay_id": replay_id,
        "source_id": source_id,
        "source_record_id": source_record_id,
        "source_revision": source_revision,
        "row_ordinal": row_ordinal,
        "outcome": "rejected",
        "note_id": None,
        "error_code": error_code.value,
        "error_detail": detail,
        "recorded_at": NOW.isoformat(),
    }
    conn.execute(
        """INSERT INTO note_import_receipt
               (receipt_id,replay_id,source_id,source_record_id,source_revision,
                row_ordinal,outcome,note_id,recorded_at,document)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            receipt_id,
            replay_id,
            source_id,
            source_record_id,
            source_revision,
            row_ordinal,
            "rejected",
            None,
            NOW,
            Jsonb(document),
        ),
    )


def test_raw_sql_accepts_only_closed_source_quarantine_receipt_detail(pg_store) -> None:
    _raw_rejected_receipt(
        pg_store._conn,
        replay_id="raw-source-quarantine-replay",
        source_id="raw-source",
        row_ordinal=0,
        error_code=NoteImportErrorCode.source_row_quarantined,
    )
    stored = pg_store._fetchone(
        "SELECT document FROM note_import_receipt WHERE replay_id=%s",
        ("raw-source-quarantine-replay",),
    )
    assert (
        stored["document"]["error_detail"]
        == NOTE_IMPORT_ERROR_DETAILS[NoteImportErrorCode.source_row_quarantined]
    )


def _raw_checkpoint(
    conn,
    *,
    source_id: str,
    replay_id: str,
    generation: int,
    through_row_ordinal: int,
    namespace: str = "staff-notes",
) -> None:
    advanced_at = NOW + timedelta(minutes=generation)
    document = {
        "schema_version": "note-import-checkpoint.v1",
        "source_id": source_id,
        "namespace": namespace,
        "generation": generation,
        "replay_id": replay_id,
        "artifact_checksum": "a" * 64,
        "through_row_ordinal": through_row_ordinal,
        "advanced_at": advanced_at.isoformat(),
    }
    conn.execute(
        """INSERT INTO note_import_checkpoint
               (source_id,namespace,generation,replay_id,artifact_checksum,
                through_row_ordinal,advanced_at,document)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            source_id,
            namespace,
            generation,
            replay_id,
            "a" * 64,
            through_row_ordinal,
            advanced_at,
            Jsonb(document),
        ),
    )


def _raw_accepted_receipt(
    conn,
    *,
    note,
    replay_id: str,
    source_id: str,
    row_ordinal: int = 0,
) -> None:
    receipt_id = note_import_receipt_id(
        replay_id=replay_id,
        source_id=source_id,
        source_record_id=note.source.source_record_id,
        source_revision=note.source.source_revision,
        row_ordinal=row_ordinal,
    )
    document = {
        "schema_version": "note-import-receipt.v1",
        "receipt_id": receipt_id,
        "replay_id": replay_id,
        "source_id": source_id,
        "source_record_id": note.source.source_record_id,
        "source_revision": note.source.source_revision,
        "row_ordinal": row_ordinal,
        "outcome": "accepted",
        "note_id": note.note_id,
        "error_code": None,
        "error_detail": None,
        "recorded_at": NOW.isoformat(),
    }
    conn.execute(
        """INSERT INTO note_import_receipt
               (receipt_id,replay_id,source_id,source_record_id,source_revision,
                row_ordinal,outcome,note_id,recorded_at,document)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            receipt_id,
            replay_id,
            source_id,
            note.source.source_record_id,
            note.source.source_revision,
            row_ordinal,
            "accepted",
            note.note_id,
            NOW,
            Jsonb(document),
        ),
    )


def test_sql_source_identity_matches_tracking_fragment_rules_and_preserves_meaningful_query(
    pg_store,
) -> None:
    row = pg_store._fetchone(
        """SELECT
             note_source_identity_v1(%s) = note_source_identity_v1(%s) AS same_tracking,
             note_source_identity_v1(%s) = note_source_identity_v1(%s) AS same_encoding,
             note_source_identity_v1(%s) = note_source_identity_v1(%s) AS same_vault,
             note_source_identity_v1(%s) <> note_source_identity_v1(%s) AS different_member""",
        (
            "HTTPS://Example.ORG:443/member?id=41&utm_source=mail#top",
            "https://example.org/member?id=41",
            "https://example.org/member?name=Casey+Morgan&%75tm_source=mail",
            "https://example.org/member?name=Casey%20Morgan",
            "vault://private/object-1#row=1",
            "vault://private/object-1#row=2",
            "https://example.org/member?id=41",
            "https://example.org/member?id=42",
        ),
    )
    assert row == {
        "same_tracking": True,
        "same_encoding": True,
        "same_vault": True,
        "different_member": True,
    }


def test_raw_sql_rejects_empty_and_same_source_verification(pg_store) -> None:
    pg_store.create_household(HH, "Raw note invariant household")
    empty, empty_evidence = note_pair("c", source_revision="1")
    pg_store.append_evidence_record(empty_evidence)
    empty_document = empty.model_dump(mode="json")
    empty_document["support_state"] = "verified"
    with (
        pytest.raises(DatabaseError, match="independent source evidence") as caught,
        pg_store._conn.transaction(),
    ):
        _raw_insert_note(
            pg_store._conn,
            empty,
            empty_document,
            (empty.primary_evidence_id,),
        )
    assert caught.value.sqlstate == "MI018"

    for marker, verification_marker, same_run, future_recorded in (
        ("2", "3", True, False),
        ("4", "5", False, True),
    ):
        note, primary = note_pair(marker, source_revision=f"revision-{marker}")
        verification_id = EvidenceRecordId(f"evidence-{verification_marker * 64}")
        verification = primary.model_copy(
            update={
                "record_id": verification_id,
                "run_id": (
                    primary.run_id if same_run else RunId(f"run-independent-{verification_marker}")
                ),
                "claim_id": ClaimId(f"claim-independent-{verification_marker}"),
                "source_url": f"vault://independent/source-{verification_marker}",
                "recorded_at": (
                    primary.recorded_at + timedelta(seconds=1)
                    if future_recorded
                    else primary.recorded_at
                ),
            }
        )
        pg_store.append_evidence_record(primary)
        pg_store.append_evidence_record(verification)
        document = note.model_dump(mode="json")
        document["support_state"] = "verified"
        document["evidence_ids"] = [str(note.primary_evidence_id), str(verification_id)]
        document["verification_evidence"] = [
            {
                "evidence_id": str(verification_id),
                "source_ref": verification.source_url,
            }
        ]
        with (
            pytest.raises(DatabaseError, match="independent confirmed source") as caught,
            pg_store._conn.transaction(),
        ):
            _raw_insert_note(
                pg_store._conn,
                note,
                document,
                (note.primary_evidence_id, verification_id),
            )
        assert caught.value.sqlstate == "MI018"

    note, primary = note_pair("d", source_revision="2")
    primary_url = "https://example.org/member?id=41&utm_source=mail#first"
    note = note.model_copy(
        update={"source": note.source.model_copy(update={"raw_statement_ref": primary_url})}
    )
    primary = primary.model_copy(update={"source_url": primary_url})
    verification_id = EvidenceRecordId(f"evidence-{'e' * 64}")
    verification = primary.model_copy(
        update={
            "record_id": verification_id,
            "run_id": RunId("run-independent-looking"),
            "claim_id": ClaimId("claim-independent-looking"),
            "source_url": "https://example.org/member?id=41",
        }
    )
    pg_store.append_evidence_record(primary)
    pg_store.append_evidence_record(verification)
    document = note.model_dump(mode="json")
    document["support_state"] = "verified"
    document["evidence_ids"] = [str(note.primary_evidence_id), str(verification_id)]
    document["verification_evidence"] = [
        {
            "evidence_id": str(verification_id),
            "source_ref": verification.source_url,
        }
    ]
    with (
        pytest.raises(DatabaseError, match="independent confirmed source") as caught,
        pg_store._conn.transaction(),
    ):
        _raw_insert_note(
            pg_store._conn,
            note,
            document,
            (note.primary_evidence_id, verification_id),
        )
    assert caught.value.sqlstate == "MI018"


def test_raw_sql_rejects_primary_source_disagreement(pg_store) -> None:
    pg_store.create_household(HH, "Raw note source household")
    note, evidence = note_pair("f", source_revision="1")
    pg_store.append_evidence_record(
        evidence.model_copy(update={"source_url": "vault://different/private-object"})
    )
    with (
        pytest.raises(DatabaseError, match="primary evidence disagrees") as caught,
        pg_store._conn.transaction(),
    ):
        _raw_insert_note(
            pg_store._conn,
            note,
            note.model_dump(mode="json"),
            (note.primary_evidence_id,),
        )
    assert caught.value.sqlstate == "MI018"


def test_raw_sql_keeps_staff_note_evidence_slotless_and_non_scoring(pg_store) -> None:
    pg_store.create_household(HH, "Raw note evidence household")
    _, evidence = note_pair("1", source_revision="1")
    pg_store.append_evidence_record(evidence)
    with (
        pytest.raises(DatabaseError, match="slotless non-scoring context") as caught,
        pg_store._conn.transaction(),
    ):
        pg_store._conn.execute(
            """UPDATE research_evidence_record
                  SET scoring_eligibility='requires_human_resolution',
                      document=jsonb_set(
                          document,
                          '{scoring_eligibility}',
                          '"requires_human_resolution"'::jsonb
                      )
                WHERE record_id=%s""",
            (evidence.record_id,),
        )
    assert caught.value.sqlstate == "MI018"


def test_raw_sql_rejects_pii_error_detail_and_checkpoint_without_row_receipts(
    pg_store,
) -> None:
    receipt_id = note_import_receipt_id(
        replay_id="raw-replay",
        source_id="raw-source",
        source_record_id="raw-row",
        source_revision="1",
        row_ordinal=0,
    )
    receipt_document = {
        "schema_version": "note-import-receipt.v1",
        "receipt_id": receipt_id,
        "replay_id": "raw-replay",
        "source_id": "raw-source",
        "source_record_id": "raw-row",
        "source_revision": "1",
        "row_ordinal": 0,
        "outcome": "rejected",
        "note_id": None,
        "error_code": "invalid_note_shape",
        "error_detail": "private note text leaked here",
        "recorded_at": NOW.isoformat(),
    }
    with (
        pytest.raises(DatabaseError, match="columns disagree") as caught,
        pg_store._conn.transaction(),
    ):
        pg_store._conn.execute(
            """INSERT INTO note_import_receipt
                   (receipt_id,replay_id,source_id,source_record_id,source_revision,
                    row_ordinal,outcome,note_id,recorded_at,document)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                receipt_id,
                "raw-replay",
                "raw-source",
                "raw-row",
                "1",
                0,
                "rejected",
                None,
                NOW,
                Jsonb(receipt_document),
            ),
        )
    assert caught.value.sqlstate == "MI018"

    checkpoint_document = {
        "schema_version": "note-import-checkpoint.v1",
        "source_id": "raw-source",
        "namespace": "staff-notes",
        "generation": 1,
        "replay_id": "raw-replay",
        "artifact_checksum": "a" * 64,
        "through_row_ordinal": 0,
        "advanced_at": (NOW + timedelta(minutes=1)).isoformat(),
    }
    with (
        pytest.raises(DatabaseError, match="one durable receipt") as caught,
        pg_store._conn.transaction(),
    ):
        pg_store._conn.execute(
            """INSERT INTO note_import_checkpoint
                   (source_id,namespace,generation,replay_id,artifact_checksum,
                    through_row_ordinal,advanced_at,document)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                "raw-source",
                "staff-notes",
                1,
                "raw-replay",
                "a" * 64,
                0,
                NOW + timedelta(minutes=1),
                Jsonb(checkpoint_document),
            ),
        )
    assert caught.value.sqlstate == "MI018"


def test_raw_sql_checkpoint_cannot_borrow_receipts_from_another_source(pg_store) -> None:
    replay_id = "raw-foreign-source-replay"
    _raw_rejected_receipt(
        pg_store._conn,
        replay_id=replay_id,
        source_id="foreign-source",
        row_ordinal=0,
    )

    with (
        pytest.raises(DatabaseError, match="one durable receipt") as caught,
        pg_store._conn.transaction(),
    ):
        _raw_checkpoint(
            pg_store._conn,
            source_id="expected-source",
            replay_id=replay_id,
            generation=1,
            through_row_ordinal=0,
        )
    assert caught.value.sqlstate == "MI018"


def test_raw_sql_checkpoint_cannot_regress_a_replay_ordinal(pg_store) -> None:
    replay_id = "raw-regressing-replay"
    for row_ordinal in range(2):
        _raw_rejected_receipt(
            pg_store._conn,
            replay_id=replay_id,
            source_id="raw-source",
            row_ordinal=row_ordinal,
        )
    _raw_checkpoint(
        pg_store._conn,
        source_id="raw-source",
        replay_id=replay_id,
        generation=1,
        through_row_ordinal=1,
    )

    with (
        pytest.raises(DatabaseError, match="generation or time is not contiguous") as caught,
        pg_store._conn.transaction(),
    ):
        _raw_checkpoint(
            pg_store._conn,
            source_id="raw-source",
            replay_id=replay_id,
            generation=2,
            through_row_ordinal=0,
        )
    assert caught.value.sqlstate == "MI018"


def test_raw_sql_checkpoint_requires_accepted_note_namespace_to_match(pg_store) -> None:
    pg_store.create_household(HH, "Raw checkpoint namespace household")
    note, evidence = note_pair("2", source_revision="namespace-1")
    pg_store.append_evidence_record(evidence)
    pg_store.append_note(note)
    replay_id = "raw-wrong-namespace-replay"
    _raw_accepted_receipt(
        pg_store._conn,
        note=note,
        replay_id=replay_id,
        source_id="raw-source",
    )

    with (
        pytest.raises(DatabaseError, match="one durable receipt") as caught,
        pg_store._conn.transaction(),
    ):
        _raw_checkpoint(
            pg_store._conn,
            source_id="raw-source",
            replay_id=replay_id,
            generation=1,
            through_row_ordinal=0,
            namespace="another-namespace",
        )
    assert caught.value.sqlstate == "MI018"
