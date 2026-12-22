"""Durable conservative classification and disposal integration for #621 S7."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import psycopg
import pytest
from cryptography.fernet import Fernet
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from mip_contracts.ids import DeedId, HitId
from mip_contracts.ingest import TerritorialDeedRecord
from mip_contracts.retention import ArtifactClass, DisposalReason, RetentionDecision
from mip_contracts.source_chassis import CapturedArtifact, CaptureFormat, EvidenceScope
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance.notes import HH, note_pair
from mip_contracts.watch import RawHit
from mip_ingest.vault import Vault
from mip_orchestrator.retention import run_retention
from mip_store import PostgresStore

NOW = datetime(2026, 9, 8, 16, tzinfo=UTC)


def _hit(name: str, *, title: str = "same payload", fetched_at: datetime = NOW) -> RawHit:
    return RawHit(
        hit_id=HitId(f"hit-{name}"),
        feed_id="retention-feed",
        url="https://example.test/exact-event",
        title=title,
        body_snippet="stable body",
        published_at=NOW - timedelta(days=1),
        fetched_at=fetched_at,
        dedupe_hash="d" * 64,
        upstream_event_id="event-1",
        upstream_revision_id="revision-1",
    )


def _artifact(path: Path) -> CapturedArtifact:
    return CapturedArtifact(
        receipt_id="capture-retention",
        source_id="member-export",
        evidence_scope=EvidenceScope.production,
        capture_format=CaptureFormat.csv,
        artifact_checksum="a" * 64,
        byte_count=10,
        vault_path=str(path),
        completeness="complete",
        received_at=NOW,
    )


def test_backfill_is_resumable_exactly_accounted_and_conservative(tmp_path: Path) -> None:
    store = InMemoryStore()
    first = _hit("a")
    store.raw_hits[str(first.hit_id)] = first
    # A legacy duplicate bypasses today's unique ingest seam. Local fetch time is not identity.
    duplicate = _hit("b", fetched_at=NOW + timedelta(seconds=1))
    store.raw_hits[str(duplicate.hit_id)] = duplicate
    hash_collision = _hit("c", title="different payload")
    store.raw_hits[str(hash_collision.hit_id)] = hash_collision
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = Path(
        vault.store(b"source bytes", source_id="member-export", filename="rows.csv", at=NOW)
    )
    store.record_captured_artifact(_artifact(path))
    store._record_audit("store", "retention:raw=2,dnt=1", "retention", "raw_hit")

    first_report = store.backfill_retention_classifications(
        operation_key="retention-classification-v1", decided_at=NOW, decided_by="test"
    )
    second_report = store.backfill_retention_classifications(
        operation_key="retention-classification-v1",
        decided_at=NOW + timedelta(seconds=1),
        decided_by="test",
    )

    assert (first_report.decisions_written, first_report.decisions_already_present) == (4, 0)
    assert second_report == first_report
    assert len(store.retention_decisions()) == 4
    duplicate_decision = store.retention_decision("raw_hit", "hit-b")
    assert duplicate_decision is not None
    assert duplicate_decision.artifact_class is ArtifactClass.duplicate
    assert duplicate_decision.disposal_basis_ref == "hit-a"
    assert (
        store.retention_decision("raw_hit", "hit-c").artifact_class is ArtifactClass.useful_history
    )  # type: ignore[union-attr]
    assert (
        store.retention_decision(
            "vault_artifact", "captured_artifact:capture-retention"
        ).artifact_class
        is ArtifactClass.useful_history
    )  # type: ignore[union-attr]
    unavailable = store.unavailable_evidence()
    assert len(unavailable) == 1
    assert unavailable[0].subject_id is None
    assert unavailable[0].unavailable_count == 3
    assert not hasattr(unavailable[0], "content")


def test_latest_decision_controls_apply_and_new_disposal_is_not_legacy_loss(tmp_path: Path) -> None:
    store = InMemoryStore()
    hit = _hit("one")
    store.raw_hits[str(hit.hit_id)] = hit
    store.backfill_retention_classifications(
        operation_key="retention-classification-v1", decided_at=NOW, decided_by="backfill"
    )
    disposal = RetentionDecision(
        subject_kind="raw_hit",
        subject_id=str(hit.hit_id),
        artifact_class=ArtifactClass.disposable,
        disposal_reason=DisposalReason.demonstrably_disposable,
        disposal_basis_ref="operator-record:retention-test",
        live_reference_count=0,
        decided_at=NOW + timedelta(seconds=1),
        decided_by="test",
    )
    store.append_retention_decisions((disposal,))
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())

    report = run_retention(
        SimpleNamespace(store=store, vault=lambda: vault),
        apply=True,
        clock=lambda: NOW + timedelta(seconds=2),
    )

    assert report.raw_hits == 1
    assert str(hit.hit_id) not in store.raw_hits
    assert store.retention_tombstone("raw_hit", str(hit.hit_id)) is not None
    assert sum(row.unavailable_count for row in store.unavailable_evidence()) == 1
    assert any(row.action == "retention:v2:classified:raw=1,dnt=0" for row in store.audit)
    store.backfill_retention_classifications(
        operation_key="retention-classification-v1",
        decided_at=NOW + timedelta(seconds=3),
        decided_by="backfill",
    )
    assert sum(row.unavailable_count for row in store.unavailable_evidence()) == 1


def test_live_reference_count_and_hash_only_duplicate_are_refused() -> None:
    store = InMemoryStore()
    first = _hit("a")
    different = _hit("b", title="not the same bytes")
    store.raw_hits[str(first.hit_id)] = first
    store.raw_hits[str(different.hit_id)] = different
    store.ensure_fastlane_pending(first.dedupe_hash, now=NOW)

    with pytest.raises(RuntimeError, match="live-reference count is stale"):
        store.append_retention_decisions(
            (
                RetentionDecision(
                    subject_kind="raw_hit",
                    subject_id=str(first.hit_id),
                    artifact_class=ArtifactClass.disposable,
                    disposal_reason=DisposalReason.demonstrably_disposable,
                    disposal_basis_ref="operator-record:test",
                    live_reference_count=0,
                    decided_at=NOW,
                    decided_by="test",
                ),
            )
        )
    with pytest.raises(ValueError, match="identity and provenance"):
        store.append_retention_decisions(
            (
                RetentionDecision(
                    subject_kind="raw_hit",
                    subject_id=str(different.hit_id),
                    artifact_class=ArtifactClass.duplicate,
                    disposal_reason=DisposalReason.exact_duplicate_of,
                    disposal_basis_ref=str(first.hit_id),
                    live_reference_count=0,
                    decided_at=NOW,
                    decided_by="test",
                ),
            )
        )


def test_apply_rejects_equal_count_changed_raw_candidate_set(tmp_path: Path) -> None:
    class ChangedCandidateStore(InMemoryStore):
        retention_reads = 0

        def retention_candidates(self, *, now: datetime):
            self.retention_reads += 1
            if self.retention_reads == 2:
                self.append_retention_decisions(
                    (
                        RetentionDecision(
                            subject_kind="raw_hit",
                            subject_id="hit-a",
                            artifact_class=ArtifactClass.useful_history,
                            live_reference_count=0,
                            decided_at=NOW + timedelta(seconds=2),
                            decided_by="concurrent-classifier",
                        ),
                        RetentionDecision(
                            subject_kind="raw_hit",
                            subject_id="hit-b",
                            artifact_class=ArtifactClass.disposable,
                            disposal_reason=DisposalReason.demonstrably_disposable,
                            disposal_basis_ref="operator-record:b",
                            live_reference_count=0,
                            decided_at=NOW + timedelta(seconds=2),
                            decided_by="concurrent-classifier",
                        ),
                    )
                )
            return super().retention_candidates(now=now)

    store = ChangedCandidateStore()
    store.raw_hits["hit-a"] = _hit("a")
    store.raw_hits["hit-b"] = _hit("b", title="different")
    store.append_retention_decisions(
        (
            RetentionDecision(
                subject_kind="raw_hit",
                subject_id="hit-a",
                artifact_class=ArtifactClass.disposable,
                disposal_reason=DisposalReason.demonstrably_disposable,
                disposal_basis_ref="operator-record:a",
                live_reference_count=0,
                decided_at=NOW,
                decided_by="test",
            ),
            RetentionDecision(
                subject_kind="raw_hit",
                subject_id="hit-b",
                artifact_class=ArtifactClass.useful_history,
                live_reference_count=0,
                decided_at=NOW,
                decided_by="test",
            ),
        )
    )
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())

    with pytest.raises(RuntimeError, match="candidate set changed"):
        run_retention(
            SimpleNamespace(store=store, vault=lambda: vault),
            apply=True,
            clock=lambda: NOW + timedelta(seconds=3),
        )

    assert set(store.raw_hits) == {"hit-a", "hit-b"}
    assert store.retention_tombstone("raw_hit", "hit-a") is None
    assert store.retention_tombstone("raw_hit", "hit-b") is None


def test_apply_never_deletes_an_exact_duplicate_survivor_in_the_same_batch(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    store.raw_hits["hit-a"] = _hit("a")
    store.raw_hits["hit-b"] = _hit("b", fetched_at=NOW + timedelta(seconds=1))
    store.backfill_retention_classifications(
        operation_key="retention-classification-v1",
        decided_at=NOW,
        decided_by="backfill",
    )
    store.append_retention_decisions(
        (
            RetentionDecision(
                subject_kind="raw_hit",
                subject_id="hit-a",
                artifact_class=ArtifactClass.disposable,
                disposal_reason=DisposalReason.demonstrably_disposable,
                disposal_basis_ref="operator-record:a",
                live_reference_count=0,
                decided_at=NOW + timedelta(seconds=1),
                decided_by="test",
            ),
        )
    )
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())

    with pytest.raises(RuntimeError, match="retained identical survivor"):
        run_retention(
            SimpleNamespace(store=store, vault=lambda: vault),
            apply=True,
            clock=lambda: NOW + timedelta(seconds=2),
        )

    assert set(store.raw_hits) == {"hit-a", "hit-b"}
    assert not store.unavailable_evidence()


def test_standalone_note_and_evidence_refs_preserve_a_classified_deed_file(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    store.create_household(HH, "Retention note household")
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"standalone note source", source_id="manual", filename="note.txt", at=NOW)
    deed = TerritorialDeedRecord(
        deed_id=DeedId("deed-note-source"),
        source_id="manual",
        instrument_ref="note-source-1",
        grantee_name="Historical Note LLC",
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
    note, evidence = note_pair("f", source_revision="standalone-path")
    note = note.model_copy(
        update={"source": note.source.model_copy(update={"raw_statement_ref": path})}
    )
    evidence = evidence.model_copy(update={"source_url": path})
    store.append_evidence_record(evidence)
    store.append_note(note)
    store.append_retention_decisions(
        (
            RetentionDecision(
                subject_kind="first_party_record",
                subject_id="territorial_deed:deed-note-source",
                artifact_class=ArtifactClass.disposable,
                disposal_reason=DisposalReason.demonstrably_disposable,
                disposal_basis_ref="operator-record:deed-note-source",
                live_reference_count=0,
                decided_at=NOW,
                decided_by="test",
            ),
        )
    )

    report = run_retention(
        SimpleNamespace(store=store, vault=lambda: vault),
        apply=True,
        clock=lambda: NOW + timedelta(seconds=1),
    )

    assert (report.vault_references, report.vault_files) == (0, 0)
    assert Path(path).exists()
    active = store.retention_candidates(now=NOW).active_vault_references
    assert {
        row.owner_kind for row in active if Path(row.path).resolve() == Path(path).resolve()
    } == {
        "territorial_deed",
        "attributed_note",
        "research_evidence",
    }


def _assert_alias_note_and_evidence_writers_reject_tombstone(store, canonical: str) -> None:
    store.create_household(HH, "Retention alias household")
    alias = str(Path(canonical).parent / ".." / Path(canonical).parent.name / Path(canonical).name)
    note, evidence = note_pair("e", source_revision="alias-existing")
    note = note.model_copy(
        update={"source": note.source.model_copy(update={"raw_statement_ref": alias})}
    )
    evidence = evidence.model_copy(update={"source_url": alias})
    store.append_evidence_record(evidence)
    if isinstance(store, InMemoryStore):
        store.vault_retention_tombstone_paths.add(str(Path(canonical).resolve()))
    else:
        store._conn.execute(
            "INSERT INTO vault_retention_tombstone(vault_path,deleted_at) VALUES (%s,%s)",
            (str(Path(canonical).resolve()), NOW),
        )
    with pytest.raises(RuntimeError, match="retention-tombstoned"):
        store.append_note(note)
    _unused_note, late_evidence = note_pair("9", source_revision="alias-late")
    late_evidence = late_evidence.model_copy(update={"source_url": alias})
    with pytest.raises(RuntimeError, match="retention-tombstoned"):
        store.append_evidence_record(late_evidence)


def test_memory_alias_note_and_evidence_writers_reject_tombstone(tmp_path: Path) -> None:
    canonical = str(tmp_path / "vault" / "source.bin")
    _assert_alias_note_and_evidence_writers_reject_tombstone(InMemoryStore(), canonical)


def test_postgres_alias_note_and_evidence_writers_reject_tombstone(
    pg_store, tmp_path: Path
) -> None:
    canonical = str(tmp_path / "vault" / "source.bin")
    _assert_alias_note_and_evidence_writers_reject_tombstone(pg_store, canonical)


def test_postgres_retention_sql_rejects_malformed_and_mutable_history(pg_store) -> None:
    hit = _hit("sql-shape")
    assert pg_store.record_raw_hit(hit)
    decision = RetentionDecision(
        subject_kind="raw_hit",
        subject_id=str(hit.hit_id),
        artifact_class=ArtifactClass.useful_history,
        live_reference_count=0,
        decided_at=NOW,
        decided_by="test",
    )
    malformed = decision.model_dump(mode="json")
    malformed["subject_id"] = None
    decision_ref = pg_store._conn.execute(
        "SELECT public.retention_document_ref('retention-decision',%s) AS ref",
        (Jsonb(malformed),),
    ).fetchone()["ref"]
    with pytest.raises(psycopg.errors.CheckViolation), pg_store._conn.transaction():
        pg_store._conn.execute("SET LOCAL ROLE operator")
        pg_store._conn.execute(
            """INSERT INTO retention_decision
                   (decision_ref,subject_kind,subject_id,artifact_class,disposal_reason,
                    live_reference_count,decided_at,decided_by,document)
                   VALUES (%s,'raw_hit',%s,'useful_history',NULL,0,%s,'test',%s)""",
            (decision_ref, str(hit.hit_id), NOW, Jsonb(malformed)),
        )
    pg_store.append_retention_decisions((decision,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), pg_store._conn.transaction():
        pg_store._conn.execute("SET LOCAL ROLE operator")
        pg_store._conn.execute(
            "UPDATE retention_decision SET decided_by='rewritten' WHERE subject_id=%s",
            (str(hit.hit_id),),
        )
    fake_document = {
        "subject_kind": "raw_hit",
        "subject_id": None,
        "reason": "expired_under_retired_timer",
        "tombstone_ref": None,
        "unavailable_count": 1,
        "removal_run_ref": "audit:999999",
    }
    fake_ref = pg_store._conn.execute(
        "SELECT public.retention_named_ref('retention-unavailable','audit:999999') AS ref"
    ).fetchone()["ref"]
    with (
        pytest.raises(psycopg.DatabaseError, match="does not match its audit"),
        pg_store._conn.transaction(),
    ):
        pg_store._conn.execute("SET LOCAL ROLE operator")
        pg_store._conn.execute(
            """INSERT INTO retention_evidence_unavailable
               (unavailable_ref,subject_kind,subject_id,reason,unavailable_count,
                removal_run_ref,tombstone_ref,document)
               VALUES (%s,'raw_hit',NULL,'expired_under_retired_timer',1,
                       'audit:999999',NULL,%s)""",
            (fake_ref, Jsonb(fake_document)),
        )


def test_postgres_backfill_historical_id_is_stable_and_new_apply_is_not_legacy_loss(
    pg_store, tmp_path: Path
) -> None:
    hit = _hit("pg-apply")
    assert pg_store.record_raw_hit(hit)
    pg_store._conn.execute(
        "INSERT INTO audit(actor,action,object_kind,object_id) "
        "VALUES ('legacy','retention:raw=2,dnt=1','retention','raw_hit')"
    )
    report = pg_store.backfill_retention_classifications(
        operation_key="retention-pg-v1", decided_at=NOW, decided_by="test"
    )
    assert (
        pg_store.backfill_retention_classifications(
            operation_key="retention-pg-v1",
            decided_at=NOW + timedelta(seconds=1),
            decided_by="retry",
        )
        == report
    )
    unavailable = pg_store.unavailable_evidence()
    assert len(unavailable) == 1 and unavailable[0].unavailable_count == 3
    pg_store.append_retention_decisions(
        (
            RetentionDecision(
                subject_kind="raw_hit",
                subject_id=str(hit.hit_id),
                artifact_class=ArtifactClass.disposable,
                disposal_reason=DisposalReason.demonstrably_disposable,
                disposal_basis_ref="operator-record:pg-apply",
                live_reference_count=0,
                decided_at=NOW + timedelta(seconds=1),
                decided_by="test",
            ),
        )
    )
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    assert (
        run_retention(
            SimpleNamespace(store=pg_store, vault=lambda: vault),
            apply=True,
            clock=lambda: NOW + timedelta(seconds=2),
        ).raw_hits
        == 1
    )
    assert (
        pg_store.backfill_retention_classifications(
            operation_key="retention-pg-v2",
            decided_at=NOW + timedelta(seconds=3),
            decided_by="test",
        ).unavailable_written
        == 0
    )
    assert sum(row.unavailable_count for row in pg_store.unavailable_evidence()) == 4


def test_postgres_new_retain_decision_serializes_with_raw_disposal(dsn: str, pg_store) -> None:
    hit = _hit("pg-race")
    assert pg_store.record_raw_hit(hit)
    disposal = RetentionDecision(
        subject_kind="raw_hit",
        subject_id=str(hit.hit_id),
        artifact_class=ArtifactClass.disposable,
        disposal_reason=DisposalReason.demonstrably_disposable,
        disposal_basis_ref="operator-record:pg-race",
        live_reference_count=0,
        decided_at=NOW,
        decided_by="test",
    )
    pg_store.append_retention_decisions((disposal,))
    reached_subject_lock = Event()

    class RendezvousStore(PostgresStore):
        def _lock_retention_subject(self, subject_kind: str, subject_id: str) -> None:
            reached_subject_lock.set()
            super()._lock_retention_subject(subject_kind, subject_id)

    runner = RendezvousStore(psycopg.connect(dsn, autocommit=True, row_factory=dict_row))
    outcomes: list[BaseException | tuple[int, int]] = []

    def apply() -> None:
        try:
            outcomes.append(
                runner.apply_expired_raw_hits(
                    now=NOW + timedelta(seconds=2), expected_subject_ids=(str(hit.hit_id),)
                )
            )
        except BaseException as exc:  # noqa: BLE001 - asserted after deterministic join
            outcomes.append(exc)

    thread = Thread(target=apply)
    try:
        with pg_store._conn.transaction():
            pg_store._lock_retention_subject("raw_hit", str(hit.hit_id))
            thread.start()
            assert reached_subject_lock.wait(timeout=5)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                blocked = pg_store._conn.execute(
                    """SELECT wait_event_type='Lock' AND wait_event='advisory' AS blocked
                         FROM pg_stat_activity WHERE pid=%s""",
                    (runner._conn.info.backend_pid,),
                ).fetchone()
                if blocked is not None and blocked["blocked"]:
                    break
                sleep(0.01)
            else:
                pytest.fail("retention apply never blocked on the shared subject advisory lock")
            pg_store.append_retention_decisions(
                (
                    RetentionDecision(
                        subject_kind="raw_hit",
                        subject_id=str(hit.hit_id),
                        artifact_class=ArtifactClass.useful_history,
                        live_reference_count=0,
                        decided_at=NOW + timedelta(seconds=1),
                        decided_by="concurrent-classifier",
                    ),
                )
            )
        thread.join(timeout=10)
    finally:
        runner.close()
    assert not thread.is_alive()
    assert len(outcomes) == 1
    assert isinstance(outcomes[0], RuntimeError)
    assert "candidate set changed" in str(outcomes[0])
    assert (
        pg_store._conn.execute(
            "SELECT count(*) AS count FROM raw_hit WHERE hit_id=%s", (str(hit.hit_id),)
        ).fetchone()["count"]
        == 1
    )
