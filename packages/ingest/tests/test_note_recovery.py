from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet

from mip_contracts.ids import HouseholdId
from mip_contracts.note_recovery import (
    LegacyNoteRecoveryRow,
    build_legacy_note_recovery_manifest,
)
from mip_contracts.notes import NoteSourceKind, NoteSubject, NoteSubjectKind
from mip_contracts.testing import InMemoryStore
from mip_ingest.note_recovery import LegacyNoteRecoveryService, ManualSeedLegacyRawNoteReader
from mip_ingest.notes import build_note_import_entry
from mip_ingest.vault import Vault

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
HH = HouseholdId("legacy-note-recovery-household")
SUBJECT = NoteSubject(
    kind=NoteSubjectKind.household,
    household_id=HH,
    effective_owner_version=1,
)


class Reader:
    def __init__(self, notes: dict[str, str | None]) -> None:
        self.notes = notes
        self.calls: list[str] = []

    def read_note(self, row: LegacyNoteRecoveryRow) -> str | None:
        self.calls.append(row.stable_row_id)
        return self.notes.get(row.stable_row_id)


def _checksum(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _row(
    ordinal: int,
    stable: str,
    raw: str | None,
    *,
    subject: NoteSubject | None = SUBJECT,
    source_record_id: str | None = None,
    raw_ref: str | None = None,
) -> LegacyNoteRecoveryRow:
    return LegacyNoteRecoveryRow(
        row_ordinal=ordinal,
        stable_row_id=stable,
        subject=subject,
        source_record_id=source_record_id,
        source_kind=NoteSourceKind.operator,
        raw_statement_ref=raw_ref if raw_ref is not None else f"vault://legacy/{stable}",
        raw_statement_checksum=None if raw is None else _checksum(raw),
    )


def _manifest(*rows: LegacyNoteRecoveryRow):
    return build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="manual_seed_legacy",
        rows=rows,
    )


def _store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HH, "Legacy Note Recovery Household")
    return store


def test_dry_run_apply_replay_and_truthful_aggregate_are_idempotent() -> None:
    store = _store()
    recovered_raw = "Préférence historique: une table calme."
    existing_raw = "Existing current-input note."
    existing_row = _row(1, "existing", existing_raw, source_record_id="existing-source")
    existing = build_note_import_entry(
        replay_id="prior-current-input",
        source_id="manual_seed",
        row_ordinal=0,
        tenant_id="local",
        namespace="manual_seed_legacy",
        source_record_id="existing-source",
        source_revision=_checksum(existing_raw),
        raw_statement=existing_raw,
        raw_statement_ref="vault://legacy/existing",
        subject=SUBJECT,
        recorded_at=NOW,
        source_kind=NoteSourceKind.operator,
    )
    store.append_evidence_record(existing.evidence)
    store.append_note(existing.note)
    rows = (
        _row(0, "recoverable", recovered_raw),
        existing_row,
        _row(2, "unresolved", "Owner missing", subject=None),
        _row(3, "unavailable", None),
    )
    manifest = _manifest(*rows)
    reader = Reader(
        {
            "recoverable": recovered_raw,
            "existing": existing_raw,
            "unresolved": "Owner missing",
            "unavailable": None,
        }
    )
    service = LegacyNoteRecoveryService(store, reader, chunk_size=2, now=lambda: NOW)

    before_history = store.note_history(SUBJECT)
    dry = service.recover(manifest, dry_run=True)
    assert (dry.recovered, dry.unchanged, dry.unresolvable, dry.unavailable) == (1, 1, 1, 1)
    assert store.note_history(SUBJECT) == before_history
    assert store.note_import_checkpoint("manual_seed", "manual_seed_legacy") is None
    assert (dry.writes_this_run, dry.would_write, dry.present_before, dry.present_after) == (
        0,
        1,
        1,
        1,
    )

    applied = service.recover(manifest)
    repeated = service.recover(manifest)
    assert (applied.recovered, applied.unchanged, applied.unresolvable, applied.unavailable) == (
        1,
        1,
        1,
        1,
    )
    assert (applied.writes_this_run, applied.would_write) == (1, 1)
    assert (applied.present_before, applied.present_after) == (1, 2)
    assert (repeated.writes_this_run, repeated.would_write) == (0, 0)
    assert (repeated.present_before, repeated.present_after) == (2, 2)
    assert (repeated.recovered, repeated.unchanged) == (applied.recovered, applied.unchanged)
    assert reader.calls.count("recoverable") == 2  # dry run + first apply; replay reads nothing
    notes = store.note_history(SUBJECT).revisions
    recovered = next(note for note in notes if note.statement == recovered_raw)
    assert recovered.source.author_ref is None
    assert recovered.asserted_time.value is None
    assert recovered.observed_time is None


def test_completed_a_b_a_replay_uses_immutable_receipts_not_latest_checkpoint() -> None:
    store = _store()
    raw_a = "Historical note A."
    raw_b = "Historical note B."
    manifest_a = _manifest(_row(0, "row-a", raw_a))
    manifest_b = _manifest(_row(0, "row-b", raw_b))
    reader_a = Reader({"row-a": raw_a})
    reader_b = Reader({"row-b": raw_b})

    first_a = LegacyNoteRecoveryService(store, reader_a, now=lambda: NOW).recover(manifest_a)
    first_b = LegacyNoteRecoveryService(store, reader_b, now=lambda: NOW).recover(manifest_b)
    replay_reader = Reader({"row-a": raw_a})
    replay_a = LegacyNoteRecoveryService(store, replay_reader, now=lambda: NOW).recover(manifest_a)

    assert (first_a.writes_this_run, first_b.writes_this_run) == (1, 1)
    assert (replay_a.recovered, replay_a.writes_this_run, replay_a.would_write) == (1, 0, 0)
    assert (replay_a.present_before, replay_a.present_after) == (1, 1)
    assert replay_reader.calls == []
    assert len(store.note_history(SUBJECT).revisions) == 2


def test_partial_a_b_a_resume_reuses_original_receipt_time() -> None:
    store = _store()
    raw_a0 = "Partially committed historical note A0."
    raw_a1 = "Pending historical note A1."
    manifest_a = _manifest(_row(0, "row-a0", raw_a0), _row(1, "row-a1", raw_a1))
    raw_b = "Interleaved historical note B."
    manifest_b = _manifest(_row(0, "row-b", raw_b))

    class InterruptAfterFirstChunk(Reader):
        def read_note(self, row: LegacyNoteRecoveryRow) -> str | None:
            if row.stable_row_id == "row-a1":
                raise RuntimeError("interrupt A after its first committed chunk")
            return super().read_note(row)

    with pytest.raises(RuntimeError, match="first committed chunk"):
        LegacyNoteRecoveryService(
            store,
            InterruptAfterFirstChunk({"row-a0": raw_a0, "row-a1": raw_a1}),
            chunk_size=1,
            now=lambda: NOW,
        ).recover(manifest_a)
    LegacyNoteRecoveryService(
        store,
        Reader({"row-b": raw_b}),
        now=lambda: NOW + timedelta(days=1),
    ).recover(manifest_b)

    resume_reader = Reader({"row-a1": raw_a1})
    resumed = LegacyNoteRecoveryService(
        store,
        resume_reader,
        chunk_size=1,
        now=lambda: NOW + timedelta(days=2),
    ).recover(manifest_a)

    assert (resumed.recovered, resumed.present_before, resumed.writes_this_run) == (2, 1, 1)
    assert (resumed.would_write, resumed.present_after) == (1, 2)
    assert resume_reader.calls == ["row-a1"]
    assert len(store.note_history(SUBJECT).revisions) == 3


def test_partial_rejected_prefix_stays_terminal_without_reader_recheck() -> None:
    store = _store()
    raw_suffix = "Only the previously unprocessed suffix is read."
    unavailable_prefix = _row(0, "unavailable-prefix", "Later restored raw")
    suffix = _row(1, "suffix", raw_suffix)
    manifest_a = _manifest(unavailable_prefix, suffix)

    class InterruptSuffix(Reader):
        def read_note(self, row: LegacyNoteRecoveryRow) -> str | None:
            if row.stable_row_id == "suffix":
                raise RuntimeError("interrupt after rejected prefix")
            return None

    with pytest.raises(RuntimeError, match="rejected prefix"):
        LegacyNoteRecoveryService(
            store,
            InterruptSuffix({}),
            chunk_size=1,
            now=lambda: NOW,
        ).recover(manifest_a)

    raw_b = "Interleaved checkpoint owner B."
    LegacyNoteRecoveryService(
        store,
        Reader({"row-b": raw_b}),
        now=lambda: NOW + timedelta(days=1),
    ).recover(_manifest(_row(0, "row-b", raw_b)))
    resume_reader = Reader({"unavailable-prefix": "Later restored raw", "suffix": raw_suffix})
    resumed = LegacyNoteRecoveryService(
        store,
        resume_reader,
        chunk_size=1,
        now=lambda: NOW + timedelta(days=2),
    ).recover(manifest_a)

    assert (resumed.recovered, resumed.unavailable, resumed.writes_this_run) == (1, 1, 1)
    assert resume_reader.calls == ["suffix"]


def test_atomic_crash_after_note_write_retries_with_clean_counts(monkeypatch) -> None:
    raw = "Legacy note survives a recovery-worker crash."
    manifest = _manifest(_row(0, "crash-row", raw))
    crashed_store = _store()
    original = crashed_store._persist_note_import_receipt
    fired = False

    def crash_after_note_write(receipt):
        nonlocal fired
        if not fired:
            fired = True
            raise RuntimeError("crash after note write, before receipt/checkpoint")
        return original(receipt)

    monkeypatch.setattr(crashed_store, "_persist_note_import_receipt", crash_after_note_write)
    with pytest.raises(RuntimeError, match="before receipt/checkpoint"):
        LegacyNoteRecoveryService(
            crashed_store, Reader({"crash-row": raw}), now=lambda: NOW
        ).recover(manifest)
    assert crashed_store.note_history(SUBJECT).revisions == ()
    monkeypatch.delattr(crashed_store, "_persist_note_import_receipt")

    recovered = LegacyNoteRecoveryService(
        crashed_store, Reader({"crash-row": raw}), now=lambda: NOW
    ).recover(manifest)
    clean_store = _store()
    clean = LegacyNoteRecoveryService(
        clean_store, Reader({"crash-row": raw}), now=lambda: NOW
    ).recover(manifest)
    assert recovered == clean
    assert recovered.recovered == 1


def test_resume_after_completed_chunk_reports_only_remaining_writes() -> None:
    raw_notes = {f"row-{index}": f"Legacy note {index}." for index in range(3)}
    manifest = _manifest(
        *(_row(index, stable, raw) for index, (stable, raw) in enumerate(raw_notes.items()))
    )
    store = _store()

    class InterruptedReader(Reader):
        def read_note(self, row: LegacyNoteRecoveryRow) -> str | None:
            if row.stable_row_id == "row-2":
                raise RuntimeError("worker interrupted between committed chunks")
            return super().read_note(row)

    with pytest.raises(RuntimeError, match="between committed chunks"):
        LegacyNoteRecoveryService(
            store,
            InterruptedReader(raw_notes),
            chunk_size=2,
            now=lambda: NOW,
        ).recover(manifest)
    assert len(store.note_history(SUBJECT).revisions) == 2

    resumed = LegacyNoteRecoveryService(
        store,
        Reader(raw_notes),
        chunk_size=2,
        now=lambda: NOW,
    ).recover(manifest)

    assert (resumed.recovered, resumed.present_before, resumed.writes_this_run) == (3, 2, 1)
    assert (resumed.would_write, resumed.present_after) == (1, 3)
    assert len(store.note_history(SUBJECT).revisions) == 3


def test_changed_raw_wording_without_explicit_predecessor_is_unresolvable() -> None:
    store = _store()
    original_raw = "The household prefers the patio."
    changed_raw = "The household prefers the dining room."
    first = _manifest(_row(0, "source-row", original_raw, source_record_id="legacy-record-9"))
    LegacyNoteRecoveryService(store, Reader({"source-row": original_raw}), now=lambda: NOW).recover(
        first
    )
    changed = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="manual_seed_legacy_changed",
        rows=(
            _row(0, "source-row", changed_raw, source_record_id="legacy-record-9").model_copy(
                update={"source_revision": "revision-2"}
            ),
        ),
    )

    result = LegacyNoteRecoveryService(
        store, Reader({"source-row": changed_raw}), now=lambda: NOW
    ).recover(changed)

    # A new namespace is independent testimony. Within one namespace the source identity
    # guard below proves changed text needs an explicit predecessor.
    assert result.recovered == 1
    same_namespace_changed = _manifest(
        _row(0, "source-row-v2", changed_raw, source_record_id="legacy-record-9")
    )
    refused = LegacyNoteRecoveryService(
        store, Reader({"source-row-v2": changed_raw}), now=lambda: NOW
    ).recover(same_namespace_changed)
    assert refused.unresolvable == 1
    assert len(store.note_history(SUBJECT).revisions) == 2


def test_checksum_mismatch_and_missing_raw_reference_are_unavailable() -> None:
    store = _store()
    expected = "Expected historical note."
    manifest = _manifest(
        _row(0, "changed-bytes", expected),
        _row(1, "missing-ref", expected).model_copy(update={"raw_statement_ref": None}),
    )
    report = LegacyNoteRecoveryService(
        store,
        Reader({"changed-bytes": "Different bytes", "missing-ref": expected}),
        now=lambda: NOW,
    ).recover(manifest)
    assert report.unavailable == 2
    assert store.note_history(SUBJECT).revisions == ()


def test_service_revalidates_manifest_checksum_before_any_read_or_write() -> None:
    store = _store()
    raw = "A typed manifest can still be copied with an invalid frozen checksum."
    manifest = _manifest(_row(0, "tampered-manifest", raw))
    tampered = manifest.model_copy(update={"namespace": "changed-after-checksum"})
    reader = Reader({"tampered-manifest": raw})

    with pytest.raises(ValueError, match="manifest checksum does not match"):
        LegacyNoteRecoveryService(store, reader, now=lambda: NOW).recover(tampered)

    assert reader.calls == []
    assert store.note_history(SUBJECT).revisions == ()
    assert store.note_import_checkpoint("manual_seed", "changed-after-checksum") is None


def test_unavailable_raw_is_retried_only_by_an_explicit_manifest_revision() -> None:
    store = _store()
    raw = "The vault key became available on a later attended run."
    row = _row(0, "later-available", raw)
    first_manifest = _manifest(row)
    first = LegacyNoteRecoveryService(
        store, Reader({"later-available": None}), now=lambda: NOW
    ).recover(first_manifest)
    assert first.unavailable == 1

    same_manifest_reader = Reader({"later-available": raw})
    same = LegacyNoteRecoveryService(store, same_manifest_reader, now=lambda: NOW).recover(
        first_manifest
    )
    assert same.unavailable == 1
    assert same_manifest_reader.calls == []

    retry_manifest = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="manual_seed_legacy",
        recovery_revision=2,
        retry_of_manifest_ref=first_manifest.content_checksum,
        rows=(row,),
    )
    retry = LegacyNoteRecoveryService(
        store, Reader({"later-available": raw}), now=lambda: NOW
    ).recover(retry_manifest)
    assert retry.recovered == 1
    assert retry.writes_this_run == 1


def test_manual_seed_reader_opens_the_exact_encrypted_manifest_artifact(tmp_path) -> None:
    key = Fernet.generate_key()
    vault = Vault(tmp_path / "vault", key=key)
    raw = "The exact encrypted legacy note."
    artifact = vault.store(
        (
            f'person:\n  name: "Legacy Person"\n  municipality: "Alderbrook, NY"\nnotes: "{raw}"\n'
        ).encode(),
        source_id="manual_seed",
        filename="legacy-person.yaml",
        at=NOW,
    )
    row = _row(0, "encrypted", raw).model_copy(update={"raw_statement_ref": artifact})

    assert ManualSeedLegacyRawNoteReader(vault).read_note(row) == raw
