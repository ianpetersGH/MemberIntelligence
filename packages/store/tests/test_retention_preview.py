"""Current, read-only retention preview reconciliation for #621 S8."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from mip_contracts.ids import DeedId
from mip_contracts.ingest import TerritorialDeedRecord
from mip_contracts.retention import ArtifactClass, DisposalReason, RetentionDecision
from mip_contracts.source_chassis import CapturedArtifact, CaptureFormat, EvidenceScope
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance.notes import HH, note_pair
from mip_contracts.watch import RawHit
from mip_ingest.vault import Vault
from mip_orchestrator.retention import preview_retention, run_retention
from mip_store import PostgresStore

NOW = datetime(2026, 9, 9, 12, tzinfo=UTC)


def _hit(name: str) -> RawHit:
    return RawHit(
        hit_id=f"preview-{name}",
        feed_id="preview-feed",
        url=f"https://example.test/{name}",
        title=f"Preview {name}",
        body_snippet="source-backed fixture",
        published_at=NOW - timedelta(days=1),
        fetched_at=NOW - timedelta(hours=1),
        dedupe_hash=(name[0] * 64),
    )


def _disposal(hit: RawHit, *, at: datetime) -> RetentionDecision:
    return RetentionDecision(
        subject_kind="raw_hit",
        subject_id=str(hit.hit_id),
        artifact_class=ArtifactClass.disposable,
        disposal_reason=DisposalReason.demonstrably_disposable,
        disposal_basis_ref=f"operator-record:{hit.hit_id}",
        live_reference_count=0,
        decided_at=at,
        decided_by="retention-preview-test",
    )


def test_preview_reconciles_current_buckets_and_unavailable_history_read_only(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    removed = _hit("removed")
    store.raw_hits[str(removed.hit_id)] = removed
    store._record_audit("store", "retention:raw=1,dnt=0", "retention", "raw_hit")
    store.backfill_retention_classifications(
        operation_key="preview-bootstrap", decided_at=NOW, decided_by="test"
    )
    store.append_retention_decisions((_disposal(removed, at=NOW + timedelta(seconds=1)),))
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    run_retention(
        SimpleNamespace(store=store, vault=lambda: vault),
        apply=True,
        clock=lambda: NOW + timedelta(seconds=2),
    )

    retained = _hit("retained")
    protected = _hit("protected")
    eligible = _hit("eligible")
    for hit in (retained, protected, eligible):
        store.raw_hits[str(hit.hit_id)] = hit
    store.backfill_retention_classifications(
        operation_key="preview-current",
        decided_at=NOW + timedelta(seconds=3),
        decided_by="test",
    )
    store.append_retention_decisions(
        (
            _disposal(protected, at=NOW + timedelta(seconds=4)),
            _disposal(eligible, at=NOW + timedelta(seconds=4)),
        )
    )
    store.ensure_fastlane_pending(protected.dedupe_hash, now=NOW + timedelta(seconds=5))
    audit_before = tuple(store.audit)
    decisions_before = store.retention_decisions()

    preview = preview_retention(
        SimpleNamespace(store=store), clock=lambda: NOW + timedelta(seconds=6)
    )

    assert preview.retained_by_class == {
        ArtifactClass.accepted_evidence: 0,
        ArtifactClass.useful_history: 1,
        ArtifactClass.duplicate: 0,
        ArtifactClass.temporary_work: 0,
        ArtifactClass.disposable: 0,
    }
    assert preview.disposal_eligible == 1
    assert preview.protected_by_live_reference == 1
    assert (
        sum(preview.retained_by_class.values())
        + preview.disposal_eligible
        + preview.protected_by_live_reference
        == 3
    )
    assert preview.current_live_reference_counts[f"raw_hit:{protected.hit_id}"] == 1
    assert len(preview.unavailable) == 2
    assert sum(row.unavailable_count for row in preview.unavailable) == 2
    assert preview.current_bytes_by_class is None
    assert preview.growth_90d_bytes_by_class is None
    assert preview.projected_bytes_by_class is None
    assert "unavailable" in preview.storage_measurement_detail
    assert tuple(store.audit) == audit_before
    assert store.retention_decisions() == decisions_before


def test_preview_keeps_unclassified_subjects_separate_from_recorded_decisions() -> None:
    store = InMemoryStore()
    hit = _hit("unclassified")
    store.raw_hits[str(hit.hit_id)] = hit

    preview = store.retention_preview(at=NOW)

    assert preview.decisions == ()
    assert preview.unclassified_subjects == (f"raw_hit:{hit.hit_id}",)
    assert preview.retained_by_class[ArtifactClass.useful_history] == 1
    assert set(preview.retained_by_class) == set(ArtifactClass)


def _populate_shared_deed(store, tmp_path: Path) -> str:
    store.create_household(HH, "Preview note household")
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"shared source", source_id="manual", filename="shared.txt", at=NOW)
    deed = TerritorialDeedRecord(
        deed_id=DeedId("preview-shared-deed"),
        source_id="manual",
        instrument_ref="preview-shared",
        grantee_name="Preview Shared LLC",
        grantee_kind="entity",
        household_id=None,
        person_id=None,
        fact_ref=None,
        consideration_band="unknown",
        municipality="Alderbrook",
        recorded_on=NOW.date(),
        parcel_ref=None,
        property_address_hash=None,
        tax_mailing_address_hash=None,
        vault_path=path,
        ingested_at=NOW,
    )
    store.write_territorial_deed(deed)
    note, evidence = note_pair("f", source_revision="preview-shared")
    evidence = evidence.model_copy(update={"source_url": path})
    store.append_evidence_record(evidence)
    store.append_note(
        note.model_copy(
            update={"source": note.source.model_copy(update={"raw_statement_ref": path})}
        )
    )
    return "first_party_record:territorial_deed:preview-shared-deed"


def test_preview_rechecks_shared_physical_references_for_a_disposal_decision(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    key = _populate_shared_deed(store, tmp_path)
    store.append_retention_decisions(
        (
            RetentionDecision(
                subject_kind="first_party_record",
                subject_id="territorial_deed:preview-shared-deed",
                artifact_class=ArtifactClass.disposable,
                disposal_reason=DisposalReason.demonstrably_disposable,
                disposal_basis_ref="operator-record:preview-shared-deed",
                live_reference_count=0,
                decided_at=NOW,
                decided_by="retention-preview-test",
            ),
        )
    )

    preview = store.retention_preview(at=NOW + timedelta(seconds=1))

    assert preview.disposal_eligible == 0
    assert preview.protected_by_live_reference == 1
    assert preview.current_live_reference_counts[key] == 2


def test_preview_reports_shared_physical_references_for_an_unclassified_subject(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    key = _populate_shared_deed(store, tmp_path)

    preview = store.retention_preview(at=NOW + timedelta(seconds=1))

    assert preview.unclassified_subjects == (key,)
    assert preview.retained_by_class[ArtifactClass.useful_history] == 1
    assert preview.current_live_reference_counts[key] == 2


def test_preview_reports_shared_physical_references_for_a_retained_decision(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    key = _populate_shared_deed(store, tmp_path)
    store.append_retention_decisions(
        (
            RetentionDecision(
                subject_kind="first_party_record",
                subject_id="territorial_deed:preview-shared-deed",
                artifact_class=ArtifactClass.accepted_evidence,
                live_reference_count=0,
                decided_at=NOW,
                decided_by="retention-preview-test",
            ),
        )
    )

    preview = store.retention_preview(at=NOW + timedelta(seconds=1))

    assert preview.unclassified_subjects == ()
    assert preview.retained_by_class[ArtifactClass.accepted_evidence] == 1
    assert preview.current_live_reference_counts[key] == 2


@pytest.mark.postgres
def test_postgres_preview_reports_shared_references_for_retained_and_unclassified_subjects(
    pg_store,
    tmp_path: Path,
) -> None:
    key = _populate_shared_deed(pg_store, tmp_path)

    unclassified = pg_store.retention_preview(at=NOW + timedelta(seconds=1))

    assert unclassified.unclassified_subjects == (key,)
    assert unclassified.current_live_reference_counts[key] == 2
    pg_store.append_retention_decisions(
        (
            RetentionDecision(
                subject_kind="first_party_record",
                subject_id="territorial_deed:preview-shared-deed",
                artifact_class=ArtifactClass.accepted_evidence,
                live_reference_count=0,
                decided_at=NOW + timedelta(seconds=2),
                decided_by="retention-preview-test",
            ),
        )
    )

    retained = pg_store.retention_preview(at=NOW + timedelta(seconds=3))

    assert retained.unclassified_subjects == ()
    assert retained.retained_by_class[ArtifactClass.accepted_evidence] == 1
    assert retained.current_live_reference_counts[key] == 2


def test_preview_rejects_a_duplicate_decision_when_its_survivor_is_gone() -> None:
    store = InMemoryStore()
    survivor = _hit("basis")
    duplicate = survivor.model_copy(
        update={"hit_id": "preview-copy", "fetched_at": NOW - timedelta(minutes=30)}
    )
    store.raw_hits[str(survivor.hit_id)] = survivor
    store.raw_hits[str(duplicate.hit_id)] = duplicate
    store.backfill_retention_classifications(
        operation_key="preview-duplicate", decided_at=NOW, decided_by="test"
    )
    del store.raw_hits[str(survivor.hit_id)]

    preview = store.retention_preview(at=NOW + timedelta(seconds=1))

    key = "raw_hit:preview-copy"
    assert preview.disposal_eligible == 0
    assert preview.retained_by_class[ArtifactClass.duplicate] == 1
    assert "survivor" in preview.ineligible_disposal_reasons[key]


def test_memory_preview_serializes_with_retention_decision_writes() -> None:
    class RendezvousStore(InMemoryStore):
        pause_preview = False
        preview_read = Event()
        release_preview = Event()

        def _retention_live_reference_count(self, subject_kind, subject_id):
            count = super()._retention_live_reference_count(subject_kind, subject_id)
            if self.pause_preview:
                self.pause_preview = False
                self.preview_read.set()
                assert self.release_preview.wait(timeout=2)
            return count

    store = RendezvousStore()
    hit = _hit("serialized")
    store.raw_hits[str(hit.hit_id)] = hit
    store.backfill_retention_classifications(
        operation_key="preview-serialized", decided_at=NOW, decided_by="test"
    )
    store.pause_preview = True
    preview_result = []
    preview_thread = Thread(
        target=lambda: preview_result.append(store.retention_preview(at=NOW + timedelta(seconds=1)))
    )
    preview_thread.start()
    assert store.preview_read.wait(timeout=2)

    decision_finished = Event()

    def append_decision() -> None:
        store.append_retention_decisions((_disposal(hit, at=NOW + timedelta(seconds=2)),))
        decision_finished.set()

    decision_thread = Thread(target=append_decision)
    decision_thread.start()
    assert not decision_finished.wait(timeout=0.1)
    store.release_preview.set()
    preview_thread.join(timeout=2)
    decision_thread.join(timeout=2)

    assert not preview_thread.is_alive()
    assert not decision_thread.is_alive()
    assert preview_result[0].retained_by_class[ArtifactClass.useful_history] == 1
    assert store.retention_decision("raw_hit", str(hit.hit_id)).disposal_reason is not None  # type: ignore[union-attr]


@pytest.mark.postgres
def test_postgres_preview_measures_source_bytes_and_labels_projection_unavailable(
    pg_store,
    tmp_path: Path,
) -> None:
    path = str((tmp_path / "shared-capture.bin").resolve())
    pg_store.record_captured_artifact(
        CapturedArtifact(
            receipt_id="preview-capture",
            source_id="preview-source",
            evidence_scope=EvidenceScope.production,
            capture_format=CaptureFormat.csv,
            artifact_checksum="1" * 64,
            byte_count=123,
            vault_path=path,
            completeness="complete",
            received_at=NOW,
        )
    )
    pg_store.record_raw_hit(_hit("postgres"))

    preview = pg_store.retention_preview(at=NOW + timedelta(seconds=1))

    assert preview.captured_source_bytes == 123
    assert preview.canonical_relation_bytes is not None
    assert preview.canonical_relation_bytes > 0
    assert preview.unallocated_relation_bytes is not None
    assert preview.current_bytes_by_class is not None
    assert sum(preview.current_bytes_by_class.values()) + preview.unallocated_relation_bytes == (
        preview.captured_source_bytes + preview.canonical_relation_bytes
    )
    assert preview.growth_90d_bytes_by_class is None
    assert preview.projected_bytes_by_class is None
    assert "per-class estimate" in preview.storage_measurement_detail
    assert "no historical storage-size observations" in preview.storage_measurement_detail


@pytest.mark.postgres
def test_postgres_preview_uses_one_read_only_repeatable_read_snapshot(
    pg_store,
    dsn: str,
    monkeypatch,
) -> None:
    hit = _hit("snapshot")
    pg_store.record_raw_hit(hit)
    first_subject_read = Event()
    release_preview = Event()
    observed_transaction: dict[str, str] = {}
    original_fetchall = pg_store._fetchall

    def pause_after_first_subject_read(statement, params=()):
        rows = original_fetchall(statement, params)
        if statement == "SELECT hit_id FROM raw_hit ORDER BY hit_id":
            isolation = pg_store._conn.execute("SHOW transaction_isolation").fetchone()
            read_only = pg_store._conn.execute("SHOW transaction_read_only").fetchone()
            observed_transaction["isolation"] = str(isolation["transaction_isolation"])
            observed_transaction["read_only"] = str(read_only["transaction_read_only"])
            first_subject_read.set()
            assert release_preview.wait(timeout=2)
        return rows

    monkeypatch.setattr(pg_store, "_fetchall", pause_after_first_subject_read)
    previews = []
    preview_thread = Thread(
        target=lambda: previews.append(pg_store.retention_preview(at=NOW + timedelta(seconds=1)))
    )
    preview_thread.start()
    assert first_subject_read.wait(timeout=2)

    writer = PostgresStore.connect(dsn, migrate=False, actor="retention-preview-test")
    try:
        writer.append_retention_decisions((_disposal(hit, at=NOW),))
    finally:
        writer.close()
    release_preview.set()
    preview_thread.join(timeout=2)

    assert not preview_thread.is_alive()
    assert observed_transaction == {"isolation": "repeatable read", "read_only": "on"}
    assert previews[0].decisions == ()
    assert previews[0].unclassified_subjects == (f"raw_hit:{hit.hit_id}",)
    monkeypatch.setattr(pg_store, "_fetchall", original_fetchall)
    current = pg_store.retention_preview(at=NOW + timedelta(seconds=1))
    assert current.decisions == (_disposal(hit, at=NOW),)
    assert current.unclassified_subjects == ()


@pytest.mark.postgres
def test_postgres_preview_refuses_a_caller_owned_transaction(pg_store) -> None:
    with pg_store._conn.transaction():
        pg_store._conn.execute("SELECT 1")
        with pytest.raises(
            RuntimeError, match="retention preview requires an independent read-only snapshot"
        ):
            pg_store.retention_preview(at=NOW)
