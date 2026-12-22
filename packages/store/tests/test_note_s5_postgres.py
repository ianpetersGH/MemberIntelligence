"""PostgreSQL persistence proof for #598 recovery plus the actual S7 ledger."""

from __future__ import annotations

import hashlib
import sys
from datetime import timedelta
from pathlib import Path

import pytest

_ORCHESTRATOR_TESTS = Path(__file__).resolve().parents[2] / "orchestrator" / "tests"
sys.path.insert(0, str(_ORCHESTRATOR_TESTS))

from note_s5_support import (  # noqa: E402
    NOW,
    FixtureNoteMeasurementAdapter,
    _adopt_fixture_measurement,
    _append,
    _entry,
    _subject,
)

from mip_contracts.note_recovery import (  # noqa: E402
    LegacyNoteRecoveryRow,
    build_legacy_note_recovery_manifest,
)
from mip_contracts.notes import NoteQualificationState, NoteSourceKind  # noqa: E402
from mip_ingest.note_recovery import LegacyNoteRecoveryService  # noqa: E402
from mip_research.note_measurement import VerifiedNoteContextProjector  # noqa: E402


def test_postgres_note_qualification_uses_one_coherent_persisted_s7_snapshot(pg_store) -> None:
    pg_store.create_household(_subject().household_id, "Postgres Note Closure Household")
    first = _entry(1, "The household prefers a quiet table near the window.")
    second = _entry(2, "The household prefers a quiet room for dinner.")
    _append(pg_store, first)
    _append(pg_store, second)
    context = pg_store.effective_note_context(_subject(), as_of=NOW + timedelta(minutes=3))

    _service, _clock, _monitor, candidate, decision, artifact = _adopt_fixture_measurement(pg_store)
    snapshot = pg_store.active_adoption_qualification(
        candidate_ref=candidate.content_checksum,
        decision_ref=decision.content_checksum,
    )
    assert snapshot is not None
    adapter = FixtureNoteMeasurementAdapter.build(
        candidate.content_checksum,
        decision.content_checksum,
        candidate.payload_ref,
        artifact,
    )
    for row in context.notes:
        adapter.register(row)
    projector = VerifiedNoteContextProjector(
        producer=adapter,
        receipt_reader=adapter,
        adoption_reader=pg_store,
        qualifier=adapter,
    )

    qualified = projector.qualify_note_context(context)

    assert len(qualified.notes) == 2
    assert {row.qualification.state for row in qualified.notes} == {
        NoteQualificationState.qualified
    }
    assert {row.qualification.measurement_ref for row in qualified.notes} == set(adapter.receipts)

    window, _selected, _outputs = _service.open_canary(
        decision.decision_id,
        household_refs=tuple(f"household-{index}" for index in range(10)),
        closes_at=NOW + timedelta(hours=1),
    )
    _monitor.trip = True
    _clock.now = NOW + timedelta(hours=2)
    assert _service.check_and_rollback(decision.decision_id, window_id=window.window_id) is not None
    invalidated = projector.qualify_note_context(context)
    assert {row.qualification.state for row in invalidated.notes} == {
        NoteQualificationState.candidate
    }


def test_postgres_legacy_recovery_persists_note_receipt_and_checkpoint_atomically(pg_store) -> None:
    pg_store.create_household(_subject().household_id, "Postgres Legacy Recovery Household")
    raw = "PostgreSQL recovers this exact attributed legacy note."
    row = LegacyNoteRecoveryRow(
        row_ordinal=0,
        stable_row_id="postgres-legacy-row",
        subject=_subject(),
        source_kind=NoteSourceKind.operator,
        raw_statement_ref="vault://postgres-fixture/legacy-row",
        raw_statement_checksum=hashlib.sha256(raw.encode()).hexdigest(),
    )
    manifest = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="postgres_legacy_recovery",
        rows=(row,),
    )

    class Reader:
        def read_note(self, requested):
            return raw if requested == row else None

    service = LegacyNoteRecoveryService(pg_store, Reader(), now=lambda: NOW)
    first = service.recover(manifest)
    replay = service.recover(manifest)

    raw_b = "PostgreSQL recovers a second interleaved legacy note."
    row_b = LegacyNoteRecoveryRow(
        row_ordinal=0,
        stable_row_id="postgres-legacy-row-b",
        subject=_subject(),
        source_kind=NoteSourceKind.operator,
        raw_statement_ref="vault://postgres-fixture/legacy-row-b",
        raw_statement_checksum=hashlib.sha256(raw_b.encode()).hexdigest(),
    )
    manifest_b = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="postgres_legacy_recovery",
        rows=(row_b,),
    )

    class ReaderB:
        def read_note(self, requested):
            return raw_b if requested == row_b else None

    first_b = LegacyNoteRecoveryService(pg_store, ReaderB(), now=lambda: NOW).recover(manifest_b)
    replay_a_after_b = service.recover(manifest)

    assert (first.recovered, first.writes_this_run, first.present_after) == (1, 1, 1)
    assert (replay.recovered, replay.writes_this_run, replay.present_before) == (1, 0, 1)
    assert first_b.writes_this_run == 1
    assert (
        replay_a_after_b.recovered,
        replay_a_after_b.writes_this_run,
        replay_a_after_b.present_before,
        replay_a_after_b.present_after,
    ) == (1, 0, 1, 1)
    assert len(pg_store.note_history(_subject()).revisions) == 2


def test_postgres_partial_a_b_a_resume_preserves_original_entry_identity(pg_store) -> None:
    pg_store.create_household(_subject().household_id, "Postgres Partial Recovery Household")
    raw_a = ("PostgreSQL partial A0.", "PostgreSQL partial A1.")
    rows_a = tuple(
        LegacyNoteRecoveryRow(
            row_ordinal=index,
            stable_row_id=f"postgres-partial-a-{index}",
            subject=_subject(),
            source_kind=NoteSourceKind.operator,
            raw_statement_ref=f"vault://postgres-fixture/partial-a-{index}",
            raw_statement_checksum=hashlib.sha256(raw.encode()).hexdigest(),
        )
        for index, raw in enumerate(raw_a)
    )
    manifest_a = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="postgres_partial_interleave",
        rows=rows_a,
    )

    class InterruptedReader:
        def read_note(self, requested):
            if requested.row_ordinal == 1:
                raise RuntimeError("interrupt partial PostgreSQL A")
            return raw_a[requested.row_ordinal]

    with pytest.raises(RuntimeError, match="partial PostgreSQL A"):
        LegacyNoteRecoveryService(
            pg_store,
            InterruptedReader(),
            chunk_size=1,
            now=lambda: NOW,
        ).recover(manifest_a)

    raw_b = "PostgreSQL interleaved B."
    row_b = LegacyNoteRecoveryRow(
        row_ordinal=0,
        stable_row_id="postgres-partial-b",
        subject=_subject(),
        source_kind=NoteSourceKind.operator,
        raw_statement_ref="vault://postgres-fixture/partial-b",
        raw_statement_checksum=hashlib.sha256(raw_b.encode()).hexdigest(),
    )
    manifest_b = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="postgres_partial_interleave",
        rows=(row_b,),
    )

    class ReaderB:
        def read_note(self, _requested):
            return raw_b

    LegacyNoteRecoveryService(
        pg_store,
        ReaderB(),
        now=lambda: NOW + timedelta(days=1),
    ).recover(manifest_b)

    class ReaderA:
        calls = []

        def read_note(self, requested):
            self.calls.append(requested.row_ordinal)
            return raw_a[1] if requested.row_ordinal == 1 else None

    reader_a = ReaderA()
    resumed = LegacyNoteRecoveryService(
        pg_store,
        reader_a,
        chunk_size=1,
        now=lambda: NOW + timedelta(days=2),
    ).recover(manifest_a)

    assert (resumed.recovered, resumed.present_before, resumed.writes_this_run) == (2, 1, 1)
    assert reader_a.calls == [1]
    assert len(pg_store.note_history(_subject()).revisions) == 3
