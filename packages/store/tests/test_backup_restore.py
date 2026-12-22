"""Throwaway Postgres backup/restore proof for Phase 7.6."""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet
from psycopg import sql
from psycopg.rows import dict_row

from mip_contracts.domain import NewFact, Person
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    DateStatus,
    EntryKind,
    OutcomeKind,
    PersonKind,
    RenderKind,
    SourceKind,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.outcomes import OutcomeEvent
from mip_contracts.render import RenderDoc
from mip_contracts.source_chassis import CaptureFormat, EvidenceScope
from mip_ingest.source_chassis import CaptureService
from mip_ingest.vault import Vault
from mip_store import PostgresStore


def test_backup_restore_retains_raw_to_candidate_to_render_to_outcome_lineage(
    dsn: str, pg_store: PostgresStore, tmp_path: Path, destructive_postgres_guard
) -> None:
    """Restore the database and vault without breaking the end-to-end audit chain."""

    missing = [name for name in ("pg_dump", "pg_restore", "psql") if shutil.which(name) is None]
    assert not missing, f"backup/restore proof requires PostgreSQL client tools: {missing}"

    household = HouseholdId("hh-backup-restore")
    pg_store.create_household(
        household,
        "Backup Household",
        people=[
            Person(
                person_id=PersonId("person-backup-restore"),
                household_id=household,
                full_name="Backup Person",
                kind=PersonKind.candidate,
            )
        ],
    )
    vault_root = tmp_path / "vault"
    vault_key = Fernet.generate_key()
    vault = Vault(vault_root, key=vault_key)
    artifact = CaptureService(vault=vault, store=pg_store).capture(
        b"encrypted backup artifact",
        source_id="backup-test",
        filename="raw.json",
        format_=CaptureFormat.json,
        evidence_scope=EvidenceScope.fixture,
        completeness="complete",
        received_at=datetime(2026, 8, 4, tzinfo=UTC),
    )
    fact_id = pg_store.append(
        NewFact(
            household_id=household,
            category="backup_lineage",
            body={"artifact_checksum": artifact.artifact_checksum},
            source_kind=SourceKind.operator_seed,
            source_ref=artifact.artifact_checksum,
            date_status=DateStatus.undated,
            created_by="phase89-backup-drill",
        )
    )
    pg_store.fire(
        CandidateEvent(
            household=household,
            person=PersonId("person-backup-restore"),
            kind=EntryKind.manual_seed,
            strength=0.5,
            evidence_ref=fact_id,
            fired_at=datetime(2026, 8, 4, 12, 0, tzinfo=UTC),
            surfaced_by="Phase 8.9 backup drill",
        )
    )
    render_id = pg_store.create_draft(
        RenderDoc(kind=RenderKind.dossier, household=household, title="Backup lineage proof")
    )
    appeared_at = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)
    pg_store.record_appearance(household, render_id, appeared_at)
    pg_store.record_outcome(
        OutcomeEvent(
            household=household,
            kind=OutcomeKind.contacted,
            observed_at=datetime(2026, 8, 6, 12, 0, tzinfo=UTC),
            crm_ref="fixture:phase89-backup-drill",
        )
    )
    out_root = tmp_path / "out"
    out_root.mkdir()
    (out_root / "report.md").write_text("backup proof", encoding="utf-8")
    backup_dir = tmp_path / "backup"
    repository = Path(__file__).resolve().parents[3]

    subprocess.run(
        [
            str(repository / "scripts/backup.sh"),
            "--dsn",
            dsn,
            "--vault-dir",
            str(vault_root),
            "--out-dir",
            str(out_root),
            "--destination",
            str(backup_dir),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    database = f"mip_phase76_restore_{uuid4().hex[:12]}"
    admin = psycopg.connect(dsn, autocommit=True)
    restored: PostgresStore | None = None
    operator_store: PostgresStore | None = None
    try:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
        target_dsn = psycopg.conninfo.make_conninfo(dsn, dbname=database)
        restored_vault = tmp_path / "restored-vault"
        restored_out = tmp_path / "restored-out"
        destructive_postgres_guard.migrate(
            target_dsn,
            target_dsn,
            lambda: subprocess.run(
                [
                    str(repository / "scripts/restore.sh"),
                    "--source",
                    str(backup_dir),
                    "--dsn",
                    target_dsn,
                    "--vault-dir",
                    str(restored_vault),
                    "--out-dir",
                    str(restored_out),
                ],
                check=True,
                capture_output=True,
                text=True,
            ),
            scope="primary",
            database=database,
        )
        restored = PostgresStore.connect(target_dsn, migrate=False)
        row = restored._conn.execute("SELECT count(*) AS n FROM household").fetchone()
        assert row["n"] == 1
        relative_artifact = Path(artifact.vault_path).relative_to(vault_root)
        assert (
            Vault(restored_vault, key=vault_key).read(restored_vault / relative_artifact)
            == b"encrypted backup artifact"
        )
        assert (restored_out / "report.md").read_text(encoding="utf-8") == "backup proof"

        restored_artifact = restored.captured_artifact_by_checksum(
            artifact.source_id, artifact.evidence_scope, artifact.artifact_checksum
        )
        assert restored_artifact is not None
        [candidate] = restored.queued_candidates()
        assert candidate.evidence_ref == str(fact_id)
        restored_fact = restored._conn.execute(
            "SELECT source_ref FROM fact WHERE fact_id = %s", (str(fact_id),)
        ).fetchone()
        assert restored_fact["source_ref"] == restored_artifact.artifact_checksum
        assert restored.render_doc(render_id).household == household
        assert restored.appearances(household) == [(render_id, appeared_at)]
        [outcome] = restored.outcome_events(household)
        assert outcome.crm_ref == "fixture:phase89-backup-drill"

        # Roles are cluster-global, while restored ACLs are database-local. This proves the
        # recovery script both bootstraps the group role and restores its exact DML boundary.
        operator_conn = psycopg.connect(target_dsn, autocommit=True, row_factory=dict_row)
        operator_conn.execute("SET ROLE operator")
        operator_store = PostgresStore(operator_conn)
        operator_store.create_household(HouseholdId("hh-restored-operator"), "Recovered Runtime")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            operator_store._conn.execute("CREATE TABLE restored_runtime_forbidden (id INTEGER)")
    finally:
        if operator_store is not None:
            operator_store.close()
        if restored is not None:
            restored.close()
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
            (database,),
        )
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
            scope="primary",
            family="drop-database",
        )
        admin.close()


def test_nightly_backup_publishes_both_databases_and_hides_failed_dump(
    dsn: str, tmp_path: Path, destructive_postgres_guard
) -> None:
    """Use only guarded disposable databases; failure cannot publish a partial set."""
    import os
    import shlex

    for binary in ("flock", "pg_dump", "pg_restore", "sha256sum"):
        assert shutil.which(binary), f"nightly backup proof requires {binary}"
    repository = Path(__file__).resolve().parents[3]
    root = tmp_path / "backups"
    vault = tmp_path / "vault"
    out = tmp_path / "out"
    for directory in (root, vault, out):
        directory.mkdir()
    (vault / "encrypted-artifact").write_bytes(b"fixture ciphertext")
    database = f"mip_phase76_restore_{uuid4().hex[:12]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
        try:
            retrieval_dsn = psycopg.conninfo.make_conninfo(dsn, dbname=database)
            with psycopg.connect(retrieval_dsn, autocommit=True) as retrieval:
                retrieval.execute("CREATE TABLE backup_lookup_fixture (id integer)")
                retrieval.execute("INSERT INTO backup_lookup_fixture VALUES (1)")
            env_file = tmp_path / "backup.env"

            def run_backup(connection: str) -> subprocess.CompletedProcess[str]:
                settings = {
                    "MIP_BACKUP_PG_DSN": dsn,
                    "MIP_BACKUP_RETRIEVAL_PG_DSN": connection,
                    "MIP_BACKUP_DIR": str(root),
                    "MIP_BACKUP_VAULT_DIR": str(vault),
                    "MIP_BACKUP_OUT_DIR": str(out),
                }
                env_file.write_text(
                    "\n".join(f"{key}={shlex.quote(value)}" for key, value in settings.items())
                )
                env_file.chmod(0o600)
                return subprocess.run(
                    [str(repository / "scripts/backup-nightly.sh")],
                    env={**os.environ, "MIP_BACKUP_ENV_FILE": str(env_file)},
                    capture_output=True,
                    text=True,
                )

            result = run_backup(retrieval_dsn)
            assert result.returncode == 0, result.stderr
            [published] = root.glob("backup-*")
            assert {path.name for path in published.iterdir()} == {
                "database.dump",
                "retrieval.dump",
                "vault.tar.gz",
                "out.tar.gz",
                "SHA256SUMS",
            }
            contents = subprocess.run(
                ["pg_restore", "--list", str(published / "retrieval.dump")],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            assert "backup_lookup_fixture" in contents
            subprocess.run(["sha256sum", "--check", "SHA256SUMS"], cwd=published, check=True)
            failed = run_backup("invalid-connection-secret-marker")
            assert failed.returncode != 0
            assert "invalid-connection-secret-marker" not in failed.stdout + failed.stderr
            assert list(root.glob("backup-*")) == [published]
            assert not list(root.glob(".staging-*"))
        finally:
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
                scope="primary",
                family="drop-database",
            )


def test_nightly_backup_prunes_only_its_own_dated_backup_sets(
    dsn: str, tmp_path: Path, destructive_postgres_guard
) -> None:
    """Pruning must match only backup-nightly.sh's own dated name format.

    A hand-made directory such as a pre-cutover rollback backup must survive pruning even
    when it is older than the seven-day rolling window, because it was never created by
    this script and does not carry its dated name. An expired set in that exact format is
    still pruned.
    """
    import os
    import shlex
    import time

    for binary in ("flock", "pg_dump", "pg_restore", "sha256sum"):
        assert shutil.which(binary), f"nightly backup proof requires {binary}"
    repository = Path(__file__).resolve().parents[3]
    root = tmp_path / "backups"
    vault = tmp_path / "vault"
    out = tmp_path / "out"
    for directory in (root, vault, out):
        directory.mkdir()
    (vault / "encrypted-artifact").write_bytes(b"fixture ciphertext")

    handmade = root / "backup-handmade"
    expired = root / "backup-20260101T030000Z-AbC12xyZ"
    # Lookalikes of the script's own name and a leftover staging directory must survive.
    kept = [
        handmade,
        root / "backup-20260101",
        root / "backup-20260101T030000Z-AbC12xyZ.tmp",
        root / "backup-20260101T030000Z-AbC12xyZ-keep",
        root / ".staging-AbC12xyZ",
    ]
    for directory in (*kept, expired):
        directory.mkdir()
    (handmade / "database.dump").write_bytes(b"hand-made rollback point")
    eight_days_ago = time.time() - 8 * 24 * 60 * 60
    for directory in (*kept, expired):
        os.utime(directory, (eight_days_ago, eight_days_ago))

    database = f"mip_phase76_restore_{uuid4().hex[:12]}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
        try:
            retrieval_dsn = psycopg.conninfo.make_conninfo(dsn, dbname=database)
            env_file = tmp_path / "backup.env"
            settings = {
                "MIP_BACKUP_PG_DSN": dsn,
                "MIP_BACKUP_RETRIEVAL_PG_DSN": retrieval_dsn,
                "MIP_BACKUP_DIR": str(root),
                "MIP_BACKUP_VAULT_DIR": str(vault),
                "MIP_BACKUP_OUT_DIR": str(out),
            }
            env_file.write_text(
                "\n".join(f"{key}={shlex.quote(value)}" for key, value in settings.items())
            )
            env_file.chmod(0o600)
            result = subprocess.run(
                [str(repository / "scripts/backup-nightly.sh")],
                env={**os.environ, "MIP_BACKUP_ENV_FILE": str(env_file)},
                capture_output=True,
                text=True,
            )
            assert result.returncode == 0, result.stderr
            assert handmade.is_dir(), (
                "pruning removed a hand-made backup that does not match the script's own "
                "dated name format"
            )
            assert (handmade / "database.dump").read_bytes() == b"hand-made rollback point"
            assert all(path.is_dir() for path in kept), "pruning removed a lookalike name"
            assert not expired.exists(), "an expired set in the script's own format survived"
            dated = [path for path in root.glob("backup-*") if path not in kept]
            assert len(dated) == 1, "the script's own dated backup set should still publish"
        finally:
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
                scope="primary",
                family="drop-database",
            )
