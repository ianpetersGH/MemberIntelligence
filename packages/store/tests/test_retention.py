"""Phase 7.6 retention behavior against the contract-conformant throwaway store."""

from __future__ import annotations

import io
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import psycopg
import pytest
from cryptography.fernet import Fernet
from psycopg.rows import dict_row

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import DeedId, HitId, HouseholdId, MatchId, PersonId
from mip_contracts.ingest import TerritorialDeedRecord
from mip_contracts.retention import ArtifactClass, DisposalReason, RetentionDecision
from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import Match, RawHit
from mip_ingest.retrieval_vault import (
    RETRIEVAL_ADMITTED_NAMESPACE,
    RETRIEVAL_RAW_NAMESPACE,
)
from mip_ingest.vault import Vault
from mip_orchestrator.cli import cadence as cadence_cli
from mip_orchestrator.retention import run_retention
from mip_store import PostgresStore

NOW = datetime(2026, 8, 4, tzinfo=UTC)


def _hit(
    name: str,
    *,
    fetched_at: datetime,
    title: str = "ordinary public update",
    dnt_class: bool = False,
) -> RawHit:
    return RawHit(
        hit_id=HitId(f"hit-{name}"),
        feed_id="retention-test",
        url=f"https://example.test/{name}",
        title=title,
        fetched_at=fetched_at,
        dnt_class=dnt_class,
        dedupe_hash=f"dedupe-{name}",
    )


def _match(name: str, *, person_id: PersonId = PersonId("person-retention")) -> Match:
    return Match(
        match_id=MatchId(f"match-{name}"),
        hit_id=HitId(f"hit-{name}"),
        person_id=person_id,
        score=1.0,
    )


def _composition(
    store,
    vault: Vault,
    *,
    selected_reference_ids: set[str] | None = None,
) -> SimpleNamespace:  # type: ignore[no-untyped-def]
    if selected_reference_ids is not None:
        decisions = []
        for reference in store.retention_candidates(now=NOW).active_vault_references:
            if reference.reference_id not in selected_reference_ids:
                continue
            assert reference.subject_kind is not None and reference.subject_id is not None
            decisions.append(
                RetentionDecision(
                    subject_kind=reference.subject_kind,
                    subject_id=reference.subject_id,
                    artifact_class=ArtifactClass.disposable,
                    disposal_reason=DisposalReason.demonstrably_disposable,
                    disposal_basis_ref=f"test-fixture:{reference.owner_kind}:{reference.reference_id}",
                    live_reference_count=0,
                    decided_at=NOW - timedelta(seconds=1),
                    decided_by="retention-test",
                )
            )
        store.append_retention_decisions(tuple(decisions))
    return SimpleNamespace(store=store, vault=lambda: vault)


def _apply_selected_unreferenced(store, vault: Vault, path: str | Path) -> None:  # type: ignore[no-untyped-def]
    """Exercise the narrow crash-safe sequence after a fixture supplies eligibility."""

    with vault.maintenance_lock():
        staged = vault.stage_delete(path)
        try:
            store.tombstone_unreferenced_vault_path(path, now=NOW)
        except Exception:
            staged.restore()
            raise
        staged.commit()


def _assert_default_retention_behavior(store) -> None:  # type: ignore[no-untyped-def]
    """Exercise the same 400-day default-retain fixture against either store."""
    household = HouseholdId("hh-retention-category-conformance")
    person = Person(
        person_id=PersonId("person-retention-category-conformance"),
        household_id=household,
        full_name="Retention Category Person",
        kind=PersonKind.candidate,
    )
    store.create_household(household, "Retention Category", people=[])
    store.add_person(person)
    store.record_raw_hit(
        _hit("ordinary-old", fetched_at=NOW - timedelta(days=400), title="useful history")
    )
    store.record_raw_hit(
        _hit(
            "legacy-category-old",
            fetched_at=NOW - timedelta(days=30),
            title="legacy category metadata",
            dnt_class=True,
        )
    )
    store.record_raw_hit(
        _hit(
            "legacy-category-matched",
            fetched_at=NOW - timedelta(days=30),
            title="legacy category matched history",
            dnt_class=True,
        )
    )
    store.record_match(_match("legacy-category-matched", person_id=person.person_id))

    candidates = store.retention_candidates(now=NOW)
    assert (candidates.raw_hits, candidates.dnt_hits) == (0, 0)
    assert store.apply_expired_raw_hits(now=NOW) == (0, 0)


def test_default_retention_conformance_memory() -> None:
    _assert_default_retention_behavior(InMemoryStore())


def test_default_retention_conformance_postgres(pg_store: PostgresStore) -> None:
    _assert_default_retention_behavior(pg_store)


def _deed(
    path: str,
    *,
    deed_id: str = "deed-retention",
    instrument_ref: str = "2024-000123",
    grantee_name: str = "Retention LLC",
    ingested_at: datetime = NOW - timedelta(days=366),
) -> TerritorialDeedRecord:
    return TerritorialDeedRecord(
        deed_id=DeedId(deed_id),
        source_id="county_deeds_area",
        instrument_ref=instrument_ref,
        grantee_name=grantee_name,
        grantee_kind="entity",
        household_id=None,
        person_id=None,
        fact_ref=None,
        consideration_band="1m_2m",
        municipality="Alderbrook",
        recorded_on=NOW.date(),
        parcel_ref=None,
        property_address_hash=None,
        tax_mailing_address_hash=None,
        vault_path=path,
        ingested_at=ingested_at,
    )


def test_retention_dry_run_deletes_nothing_and_reports_counts(tmp_path: Path) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    store.record_raw_hit(_hit("ordinary-old", fetched_at=NOW - timedelta(days=91)))
    store.record_raw_hit(
        _hit(
            "dnt-old",
            fetched_at=NOW - timedelta(days=15),
            title="divorce filing",
            dnt_class=True,
        )
    )
    store.record_raw_hit(_hit("ordinary-boundary", fetched_at=NOW - timedelta(days=90)))

    report = run_retention(_composition(store, vault), clock=lambda: NOW)

    assert report.dry_run
    assert (report.raw_hits, report.dnt_hits) == (0, 0)
    assert report.indefinite_classes == ("accepted_evidence", "useful_history")
    assert "90" not in report.detail and "365" not in report.detail
    assert len(store.raw_hits) == 3
    assert store.retention_runs[-1] == report
    assert any(row.object_kind == "retention" for row in store.audit)


def test_retention_command_names_the_current_indefinite_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    monkeypatch.setattr(
        cadence_cli,
        "build_foundation",
        lambda *, config_path: _composition(store, vault),
    )
    output = io.StringIO()

    assert cadence_cli.cmd_retention(SimpleNamespace(config=None), output) == 0
    assert "indefinite_classes=accepted_evidence,useful_history" in output.getvalue()
    assert "first_party=" not in output.getvalue()


def test_retention_apply_keeps_unclassified_raw_history_at_every_age(tmp_path: Path) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    retention_household = HouseholdId("hh-retention")
    retention_person = Person(
        person_id=PersonId("person-retention"),
        household_id=retention_household,
        full_name="Retention Person",
        kind=PersonKind.candidate,
    )
    store.create_household(retention_household, "Retention", people=[retention_person])
    store.record_raw_hit(_hit("ordinary-old", fetched_at=NOW - timedelta(days=91)))
    store.record_raw_hit(_hit("ordinary-boundary", fetched_at=NOW - timedelta(days=90)))
    store.record_raw_hit(
        _hit(
            "dnt-old",
            fetched_at=NOW - timedelta(days=15),
            title="custody case",
            dnt_class=True,
        )
    )
    store.record_raw_hit(
        _hit(
            "dnt-boundary",
            fetched_at=NOW - timedelta(days=14),
            title="separation",
            dnt_class=True,
        )
    )
    # Unknown classification defaults to useful history regardless of age.
    store.record_raw_hit(
        _hit("unknown-15", fetched_at=NOW - timedelta(days=15), title="routine award")
    )
    store.record_raw_hit(_hit("ordinary-matched-old", fetched_at=NOW - timedelta(days=91)))
    store.record_match(_match("ordinary-matched-old"))
    # Legacy category metadata must not override the matched-history exception.
    store.record_raw_hit(
        _hit(
            "dnt-matched-old",
            fetched_at=NOW - timedelta(days=30),
            title="custody case",
            dnt_class=True,
        )
    )
    store.record_match(_match("dnt-matched-old"))

    report = run_retention(_composition(store, vault), apply=True, clock=lambda: NOW)

    assert (report.raw_hits, report.dnt_hits) == (0, 0)
    assert set(store.raw_hits) == {
        "hit-ordinary-old",
        "hit-ordinary-boundary",
        "hit-ordinary-matched-old",
        "hit-dnt-old",
        "hit-dnt-boundary",
        "hit-unknown-15",
        "hit-dnt-matched-old",
    }
    assert "match-ordinary-matched-old" in store.matches
    assert "match-dnt-matched-old" in store.matches
    assert store.raw_hits["hit-dnt-old"].dnt_class is True
    assert store.raw_hits["hit-dnt-boundary"].dnt_class is True
    assert store.raw_hits["hit-unknown-15"].dnt_class is False


def test_vault_retention_tombstones_references(tmp_path: Path) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"encrypted raw deed", source_id="deeds", filename="retention.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    store.write_territorial_deed(_deed(path))

    report = run_retention(
        _composition(store, vault, selected_reference_ids={"deed-retention"}),
        apply=True,
        clock=lambda: NOW,
    )

    assert report.vault_references == report.vault_files == 1
    assert not Path(path).exists()
    assert store.vault_tombstones == {"deed-retention": NOW}
    assert (
        store.read_territorial_deeds()[0].vault_path
        == "deleted://retention/territorial_deed/deed-retention"
    )
    assert any(
        row.action == "retention:tombstone" and row.object_id == "deed-retention"
        for row in store.audit
    )


def test_shared_vault_artifact_tombstones_every_linked_deed_once(tmp_path: Path) -> None:
    """A multi-grantee raw batch has one file but multiple durable provenance rows."""

    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(
        b"encrypted multi-grantee batch", source_id="deeds", filename="batch.json", at=NOW
    )
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    store.write_territorial_deed(_deed(path))
    store.write_territorial_deed(
        _deed(
            path,
            deed_id="deed-retention-second",
            grantee_name="Retention Holdings LLC",
        )
    )

    report = run_retention(
        _composition(
            store,
            vault,
            selected_reference_ids={"deed-retention", "deed-retention-second"},
        ),
        apply=True,
        clock=lambda: NOW,
    )

    assert (report.vault_references, report.vault_files) == (2, 1)
    assert not Path(path).exists()
    assert set(store.vault_tombstones) == {"deed-retention", "deed-retention-second"}
    assert all(
        row.vault_path.startswith("deleted://retention/territorial_deed/")
        for row in store.read_territorial_deeds()
    )
    assert sum(row.action == "retention:tombstone" for row in store.audit) == 2


def test_mixed_age_shared_vault_artifact_is_retained(tmp_path: Path) -> None:
    """A younger row guards every physical spelling of a shared raw artifact."""

    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"mixed-age deed batch", source_id="deeds", filename="batch.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    alias = str(Path(path).parent / ".." / Path(path).parent.name / Path(path).name)
    store.write_territorial_deed(_deed(path))
    store.write_territorial_deed(
        _deed(
            alias,
            deed_id="deed-retention-young",
            grantee_name="Retention Young LLC",
            ingested_at=NOW - timedelta(days=1),
        )
    )

    candidates = store.retention_candidates(now=NOW)
    assert candidates.vault_references == ()
    assert {reference.reference_id for reference in candidates.active_vault_references} == {
        "deed-retention",
        "deed-retention-young",
    }
    report = run_retention(_composition(store, vault), apply=True, clock=lambda: NOW)

    assert (report.vault_references, report.vault_files, report.vault_unreferenced_files) == (
        0,
        0,
        0,
    )
    assert Path(path).exists()
    assert store.vault_tombstones == {}
    assert {row.vault_path for row in store.read_territorial_deeds()} == {path, alias}


def test_young_vault_reference_guards_an_old_artifact_from_unreferenced_deletion(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"young deed batch", source_id="deeds", filename="young.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    store.write_territorial_deed(_deed(path))
    store.write_territorial_deed(
        _deed(
            path,
            deed_id="deed-retention-live-guard",
            grantee_name="Retention Guard LLC",
            ingested_at=NOW - timedelta(days=1),
        )
    )

    report = run_retention(
        _composition(store, vault, selected_reference_ids={"deed-retention"}),
        apply=True,
        clock=lambda: NOW,
    )

    assert (report.vault_references, report.vault_files, report.vault_unreferenced_files) == (
        0,
        0,
        0,
    )
    assert Path(path).exists()
    assert store.read_territorial_deeds()[0].vault_path == path
    assert store.vault_tombstones == {}


def test_vault_retention_restores_artifact_when_provenance_changes_at_tombstone_boundary(
    tmp_path: Path,
) -> None:
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"boundary race deed batch", source_id="deeds", filename="race.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))

    class BoundaryMutationStore(InMemoryStore):
        def tombstone_vault_references(self, references, *, active_references, now) -> None:  # type: ignore[no-untyped-def]
            self.write_territorial_deed(
                _deed(
                    path,
                    deed_id="deed-retention-boundary-young",
                    grantee_name="Retention Boundary Young LLC",
                    ingested_at=NOW - timedelta(days=1),
                )
            )
            super().tombstone_vault_references(
                references, active_references=active_references, now=now
            )

    store = BoundaryMutationStore()
    store.write_territorial_deed(_deed(path))

    with pytest.raises(RuntimeError, match="provenance changed"):
        run_retention(
            _composition(store, vault, selected_reference_ids={"deed-retention"}),
            apply=True,
            clock=lambda: NOW,
        )

    assert Path(path).exists(), "the staged artifact is restored when the current ref set changes"
    assert store.vault_tombstones == {}
    assert {row.vault_path for row in store.read_territorial_deeds()} == {path}
    assert store.retention_runs[-1].failed is True


def test_400_day_unmatched_hit_and_unreferenced_vault_file_are_retained(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    store.record_raw_hit(_hit("400-day-history", fetched_at=NOW - timedelta(days=400)))
    path = vault.store(b"manual seed raw", source_id="manual_seed", filename="seed.yaml", at=NOW)
    os.utime(path, (NOW.timestamp() - 400 * 86_400, NOW.timestamp() - 400 * 86_400))
    composition = _composition(store, vault)

    planned = run_retention(composition, clock=lambda: NOW)
    assert (planned.raw_hits, planned.vault_unreferenced_files) == (0, 0)
    assert Path(path).exists()
    assert "hit-400-day-history" in store.raw_hits

    applied = run_retention(composition, apply=True, clock=lambda: NOW)
    assert (applied.raw_hits, applied.vault_unreferenced_files) == (0, 0)
    assert Path(path).exists()
    assert "hit-400-day-history" in store.raw_hits
    assert store.vault_tombstones == {}
    assert store.vault_retention_tombstone_paths == set()


def test_primary_retention_explicitly_excludes_retrieval_namespaces(tmp_path: Path) -> None:
    """Even a shared/misconfigured root cannot hand retrieval ciphertext to deed retention."""

    store = InMemoryStore()
    vault = Vault(tmp_path / "shared-vault", key=Fernet.generate_key())
    raw = vault.store(
        b"retrieval raw",
        source_id=RETRIEVAL_RAW_NAMESPACE,
        filename="raw.enc",
        at=NOW,
    )
    admitted = vault.store(
        b"retrieval admitted",
        source_id=RETRIEVAL_ADMITTED_NAMESPACE,
        filename="admitted.enc",
        at=NOW,
    )
    for path in (raw, admitted):
        os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    # A malformed cross-subsystem provenance row must not make territorial retention
    # classify or tombstone retrieval-owned ciphertext either.
    store.write_territorial_deed(_deed(raw, deed_id="deed-crossed-retrieval"))

    report = run_retention(_composition(store, vault), apply=True, clock=lambda: NOW)

    assert report.vault_references == 0
    assert report.vault_files == 0
    assert report.vault_unreferenced_files == 0
    assert Path(raw).exists() and Path(admitted).exists()
    assert store.vault_tombstones == {}
    assert store.read_territorial_deeds()[0].vault_path == raw


def test_unreferenced_retention_restores_the_artifact_if_a_writer_wins_the_db_boundary(
    tmp_path: Path,
) -> None:
    class WriterRaceStore(InMemoryStore):
        def tombstone_unreferenced_vault_path(self, path: str | Path, *, now: datetime) -> None:
            self.write_territorial_deed(
                _deed(
                    str(path),
                    deed_id="deed-unreferenced-race",
                    grantee_name="Unreferenced Race LLC",
                    ingested_at=NOW,
                )
            )
            super().tombstone_unreferenced_vault_path(path, now=now)

    store = WriterRaceStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"manual seed raw", source_id="manual_seed", filename="race.yaml", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))

    with pytest.raises(RuntimeError, match="provenance changed"):
        _apply_selected_unreferenced(store, vault, path)

    assert Path(path).exists()
    assert store.read_territorial_deeds()[0].vault_path == path
    assert store.vault_retention_tombstone_paths == set()


def test_vault_tombstone_restores_file_if_the_db_update_fails(tmp_path: Path) -> None:
    class TombstoneFailureStore(InMemoryStore):
        def tombstone_vault_references(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            raise RuntimeError("simulated db failure")

    store = TombstoneFailureStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"encrypted raw deed", source_id="deeds", filename="retention.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    store.write_territorial_deed(_deed(path))

    with pytest.raises(RuntimeError, match="simulated db failure"):
        run_retention(
            _composition(store, vault, selected_reference_ids={"deed-retention"}),
            apply=True,
            clock=lambda: NOW,
        )

    assert Path(path).exists(), "failed tombstone restores the original artifact path"
    assert store.read_territorial_deeds()[0].vault_path == path
    assert store.retention_runs[-1].failed is True


def test_reingest_does_not_resurrect_a_tombstoned_vault_reference(tmp_path: Path) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(b"encrypted raw deed", source_id="deeds", filename="retention.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    store.write_territorial_deed(_deed(path))
    run_retention(
        _composition(store, vault, selected_reference_ids={"deed-retention"}),
        apply=True,
        clock=lambda: NOW,
    )

    store.write_territorial_deed(_deed("/some/new/raw-file.json", ingested_at=NOW))

    assert (
        store.read_territorial_deeds()[0].vault_path
        == "deleted://retention/territorial_deed/deed-retention"
    )


def test_retention_tombstone_refuses_a_late_reference_to_a_missing_artifact(tmp_path: Path) -> None:
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault", key=Fernet.generate_key())
    path = vault.store(
        b"late reference deed batch", source_id="deeds", filename="late.json", at=NOW
    )
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    store.write_territorial_deed(_deed(path))
    run_retention(
        _composition(store, vault, selected_reference_ids={"deed-retention"}),
        apply=True,
        clock=lambda: NOW,
    )

    with pytest.raises(RuntimeError, match="retention-tombstoned"):
        store.write_territorial_deed(
            _deed(
                path,
                deed_id="deed-retention-late",
                grantee_name="Retention Late LLC",
                ingested_at=NOW,
            )
        )

    assert not Path(path).exists()
    assert len(store.read_territorial_deeds()) == 1


def test_postgres_retention_preserves_legacy_category_metadata_and_tombstones(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    """The concrete store keeps the classified marker and durable deletion provenance."""

    vault = Vault(tmp_path / "vault")
    pg_store.record_raw_hit(_hit("ordinary-old", fetched_at=NOW - timedelta(days=91)))
    pg_store.record_raw_hit(_hit("ordinary-boundary", fetched_at=NOW - timedelta(days=90)))
    pg_store.record_raw_hit(
        _hit(
            "dnt-old",
            fetched_at=NOW - timedelta(days=15),
            title="divorce filing",
            dnt_class=True,
        )
    )
    pg_store.record_raw_hit(
        _hit(
            "dnt-boundary",
            fetched_at=NOW - timedelta(days=14),
            title="custody case",
            dnt_class=True,
        )
    )
    pg_store.record_raw_hit(_hit("ordinary-matched-old", fetched_at=NOW - timedelta(days=91)))
    pg_store.record_raw_hit(
        _hit(
            "dnt-matched-old",
            fetched_at=NOW - timedelta(days=30),
            title="custody case",
            dnt_class=True,
        )
    )
    household = HouseholdId("hh-retention")
    person = Person(
        person_id=PersonId("person-retention"),
        household_id=household,
        full_name="Retention Person",
        kind=PersonKind.member,
    )
    pg_store.create_household(household, "Retention Household")
    pg_store.add_person(person)
    pg_store.record_match(_match("ordinary-matched-old", person_id=person.person_id))
    pg_store.record_match(_match("dnt-matched-old", person_id=person.person_id))

    classified = pg_store._conn.execute(
        "SELECT dnt_class FROM raw_hit WHERE hit_id = %s", ("hit-dnt-old",)
    ).fetchone()
    assert classified["dnt_class"] is True

    path = vault.store(b"encrypted raw deed", source_id="deeds", filename="retention.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    pg_store.write_territorial_deed(_deed(path))
    pg_store.write_territorial_deed(
        _deed(
            path,
            deed_id="deed-retention-second",
            grantee_name="Retention Holdings LLC",
        )
    )

    report = run_retention(_composition(pg_store, vault), apply=True, clock=lambda: NOW)

    assert (report.raw_hits, report.dnt_hits, report.vault_references, report.vault_files) == (
        0,
        0,
        0,
        0,
    )
    remaining = {
        row["hit_id"]: row["dnt_class"]
        for row in pg_store._conn.execute("SELECT hit_id, dnt_class FROM raw_hit")
    }
    assert remaining == {
        "hit-ordinary-old": False,
        "hit-ordinary-boundary": False,
        "hit-ordinary-matched-old": False,
        "hit-dnt-old": True,
        "hit-dnt-boundary": True,
        "hit-dnt-matched-old": True,
    }
    retained_match = pg_store._conn.execute(
        "SELECT count(*) AS count FROM match WHERE match_id = %s", ("match-ordinary-matched-old",)
    ).fetchone()
    deleted_dnt_match = pg_store._conn.execute(
        "SELECT count(*) AS count FROM match WHERE match_id = %s", ("match-dnt-matched-old",)
    ).fetchone()
    assert retained_match["count"] == 1
    assert deleted_dnt_match["count"] == 1
    deeds = pg_store._conn.execute(
        "SELECT vault_path, vault_deleted_at, vault_deletion_reason "
        "FROM territorial_deed ORDER BY deed_id"
    ).fetchall()
    assert [row["vault_path"] for row in deeds] == [path, path]
    assert all(row["vault_deleted_at"] is None for row in deeds)
    assert all(row["vault_deletion_reason"] is None for row in deeds)
    assert Path(path).exists()


def test_postgres_vault_retention_keeps_artifacts_with_young_provenance(
    pg_store: PostgresStore, tmp_path: Path
) -> None:
    vault = Vault(tmp_path / "vault")
    shared = vault.store(b"mixed-age deed batch", source_id="deeds", filename="shared.json", at=NOW)
    young = vault.store(b"young deed batch", source_id="deeds", filename="young.json", at=NOW)
    for path in (shared, young):
        os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    alias = str(Path(shared).parent / ".." / Path(shared).parent.name / Path(shared).name)
    pg_store.write_territorial_deed(_deed(shared))
    pg_store.write_territorial_deed(
        _deed(
            alias,
            deed_id="deed-retention-young-shared",
            grantee_name="Retention Young Shared LLC",
            ingested_at=NOW - timedelta(days=1),
        )
    )
    pg_store.write_territorial_deed(
        _deed(
            young,
            deed_id="deed-retention-young-only",
            grantee_name="Retention Young Only LLC",
            ingested_at=NOW - timedelta(days=1),
        )
    )

    candidates = pg_store.retention_candidates(now=NOW)
    assert candidates.vault_references == ()
    assert {reference.reference_id for reference in candidates.active_vault_references} == {
        "deed-retention",
        "deed-retention-young-shared",
        "deed-retention-young-only",
    }
    report = run_retention(_composition(pg_store, vault), apply=True, clock=lambda: NOW)

    assert (report.vault_references, report.vault_files, report.vault_unreferenced_files) == (
        0,
        0,
        0,
    )
    assert Path(shared).exists()
    assert Path(young).exists()
    rows = pg_store._conn.execute(
        "SELECT deed_id, vault_path, vault_deleted_at FROM territorial_deed ORDER BY deed_id"
    ).fetchall()
    assert [(row["deed_id"], row["vault_path"], row["vault_deleted_at"]) for row in rows] == [
        ("deed-retention", shared, None),
        ("deed-retention-young-only", young, None),
        ("deed-retention-young-shared", alias, None),
    ]


def test_postgres_retention_restores_artifact_when_provenance_changes_at_tombstone_boundary(
    pg_store: PostgresStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault(tmp_path / "vault")
    path = vault.store(b"boundary race deed batch", source_id="deeds", filename="race.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    pg_store.write_territorial_deed(_deed(path))
    original = pg_store.tombstone_vault_references

    def introduce_younger_reference(references, *, active_references, now) -> None:  # type: ignore[no-untyped-def]
        pg_store.write_territorial_deed(
            _deed(
                path,
                deed_id="deed-retention-boundary-young",
                grantee_name="Retention Boundary Young LLC",
                ingested_at=NOW - timedelta(days=1),
            )
        )
        original(references, active_references=active_references, now=now)

    monkeypatch.setattr(pg_store, "tombstone_vault_references", introduce_younger_reference)

    with pytest.raises(RuntimeError, match="provenance changed"):
        run_retention(
            _composition(pg_store, vault, selected_reference_ids={"deed-retention"}),
            apply=True,
            clock=lambda: NOW,
        )

    assert Path(path).exists(), "the staged artifact is restored when the current ref set changes"
    rows = pg_store._conn.execute(
        "SELECT deed_id, vault_path, vault_deleted_at FROM territorial_deed ORDER BY deed_id"
    ).fetchall()
    assert [(row["deed_id"], row["vault_path"], row["vault_deleted_at"]) for row in rows] == [
        ("deed-retention", path, None),
        ("deed-retention-boundary-young", path, None),
    ]


def test_postgres_retention_tombstone_refuses_a_second_writer_after_its_transaction(
    dsn: str, pg_store: PostgresStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault(tmp_path / "vault")
    path = vault.store(b"late writer deed batch", source_id="deeds", filename="late.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    pg_store.write_territorial_deed(_deed(path))
    writer = PostgresStore(psycopg.connect(dsn, autocommit=True, row_factory=dict_row))
    original = pg_store.tombstone_vault_references

    def run_late_writer(references, *, active_references, now) -> None:  # type: ignore[no-untyped-def]
        original(references, active_references=active_references, now=now)
        with pytest.raises(RuntimeError, match="retention-tombstoned"):
            writer.write_territorial_deed(
                _deed(
                    path,
                    deed_id="deed-retention-late",
                    grantee_name="Retention Late LLC",
                    ingested_at=NOW,
                )
            )

    monkeypatch.setattr(pg_store, "tombstone_vault_references", run_late_writer)
    try:
        report = run_retention(
            _composition(pg_store, vault, selected_reference_ids={"deed-retention"}),
            apply=True,
            clock=lambda: NOW,
        )
    finally:
        writer.close()

    assert (report.vault_references, report.vault_files) == (1, 1)
    assert not Path(path).exists()
    rows = pg_store._conn.execute(
        "SELECT deed_id, vault_path, vault_deleted_at FROM territorial_deed ORDER BY deed_id"
    ).fetchall()
    assert [(row["deed_id"], row["vault_path"], row["vault_deleted_at"]) for row in rows] == [
        ("deed-retention", "deleted://retention/territorial_deed/deed-retention", NOW),
    ]


def test_postgres_unreferenced_retention_rechecks_a_writer_at_the_tombstone_boundary(
    dsn: str, pg_store: PostgresStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault(tmp_path / "vault")
    path = vault.store(
        b"unreferenced race batch", source_id="manual_seed", filename="race.json", at=NOW
    )
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    writer = PostgresStore(psycopg.connect(dsn, autocommit=True, row_factory=dict_row))
    original = pg_store.tombstone_unreferenced_vault_path

    def introduce_writer(path: str | Path, *, now: datetime) -> None:
        writer.write_territorial_deed(
            _deed(
                str(path),
                deed_id="deed-unreferenced-race",
                grantee_name="Unreferenced Race LLC",
                ingested_at=NOW,
            )
        )
        original(path, now=now)

    monkeypatch.setattr(pg_store, "tombstone_unreferenced_vault_path", introduce_writer)
    try:
        with pytest.raises(RuntimeError, match="provenance changed"):
            _apply_selected_unreferenced(pg_store, vault, path)
    finally:
        writer.close()

    assert Path(path).exists()
    rows = pg_store._conn.execute(
        "SELECT deed_id, vault_path, vault_deleted_at FROM territorial_deed ORDER BY deed_id"
    ).fetchall()
    assert [(row["deed_id"], row["vault_path"], row["vault_deleted_at"]) for row in rows] == [
        ("deed-unreferenced-race", path, None),
    ]
    assert (
        pg_store._conn.execute(
            "SELECT count(*) AS count FROM vault_retention_tombstone WHERE vault_path = %s",
            (str(Path(path).resolve()),),
        ).fetchone()["count"]
        == 0
    )


def test_postgres_unreferenced_retention_tombstone_refuses_a_writer_after_commit(
    dsn: str, pg_store: PostgresStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault(tmp_path / "vault")
    path = vault.store(
        b"unreferenced late batch", source_id="manual_seed", filename="late.json", at=NOW
    )
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    writer = PostgresStore(psycopg.connect(dsn, autocommit=True, row_factory=dict_row))
    original = pg_store.tombstone_unreferenced_vault_path

    def run_late_writer(path: str | Path, *, now: datetime) -> None:
        original(path, now=now)
        with pytest.raises(RuntimeError, match="retention-tombstoned"):
            writer.write_territorial_deed(
                _deed(
                    str(path),
                    deed_id="deed-unreferenced-late",
                    grantee_name="Unreferenced Late LLC",
                    ingested_at=NOW,
                )
            )

    monkeypatch.setattr(pg_store, "tombstone_unreferenced_vault_path", run_late_writer)
    try:
        _apply_selected_unreferenced(pg_store, vault, path)
    finally:
        writer.close()

    assert not Path(path).exists()
    tombstone = pg_store._conn.execute(
        "SELECT vault_path, reason FROM vault_retention_tombstone WHERE vault_path = %s",
        (str(Path(path).resolve()),),
    ).fetchone()
    assert tombstone == {
        "vault_path": str(Path(path).resolve()),
        "reason": "retention_unreferenced_1y",
    }


def test_rotation_waits_for_retention_to_commit_its_tombstone_before_scanning_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = Fernet.generate_key().decode("ascii")
    next_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("MIP_VAULT_KEY", current)
    monkeypatch.setenv("MIP_VAULT_KEY_NEXT", next_key)
    store = InMemoryStore()
    vault = Vault(tmp_path / "vault")
    path = vault.store(b"retention rotation race", source_id="deeds", filename="race.json", at=NOW)
    os.utime(path, (NOW.timestamp() - 366 * 86_400, NOW.timestamp() - 366 * 86_400))
    store.write_territorial_deed(_deed(path))
    original = store.tombstone_vault_references
    db_tombstoned = Event()
    allow_retention_commit = Event()
    retention_finished = Event()
    rotation_finished = Event()
    retention_errors: list[BaseException] = []
    rotation_errors: list[BaseException] = []
    rotation_reports = []

    def hold_after_db_tombstone(references, *, active_references, now) -> None:  # type: ignore[no-untyped-def]
        original(references, active_references=active_references, now=now)
        db_tombstoned.set()
        assert allow_retention_commit.wait(timeout=5)

    def retain() -> None:
        try:
            run_retention(
                _composition(store, vault, selected_reference_ids={"deed-retention"}),
                apply=True,
                clock=lambda: NOW,
            )
        except BaseException as exc:  # pragma: no cover - asserted after deterministic join.
            retention_errors.append(exc)
        finally:
            retention_finished.set()

    def rotate() -> None:
        try:
            rotation_reports.append(vault.rotate(new_key_env="MIP_VAULT_KEY_NEXT"))
        except BaseException as exc:  # pragma: no cover - asserted after deterministic join.
            rotation_errors.append(exc)
        finally:
            rotation_finished.set()

    monkeypatch.setattr(store, "tombstone_vault_references", hold_after_db_tombstone)
    retention_thread = Thread(target=retain)
    rotation_thread = Thread(target=rotate)
    retention_thread.start()
    assert db_tombstoned.wait(timeout=5)
    rotation_thread.start()
    assert not rotation_finished.wait(timeout=0.2), "rotation must wait for retention's vault lock"
    allow_retention_commit.set()
    assert retention_finished.wait(timeout=5)
    assert rotation_finished.wait(timeout=5)
    retention_thread.join(timeout=5)
    rotation_thread.join(timeout=5)

    assert retention_errors == []
    assert rotation_errors == []
    assert rotation_reports[0].rotated == 0
    assert not Path(path).exists()
    assert store.vault_tombstones == {"deed-retention": NOW}
