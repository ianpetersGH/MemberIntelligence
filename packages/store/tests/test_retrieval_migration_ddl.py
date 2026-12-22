"""Static boundary and DDL proofs for issue #465 slice D1."""

from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import get_args

from mip_contracts.retrieval import RetrievalBatch
from mip_store.migrations import discover as discover_primary
from mip_store.retrieval_migrations import (
    BASELINE_VERSION,
    DSN_ENV_VAR,
    MIGRATE_DSN_ENV_VAR,
    SCHEMA_MARKER,
    resolve_dsn,
    resolve_migrate_dsn,
)
from mip_store.retrieval_migrations import discover as discover_retrieval

PRIMARY_MIGRATION_NAMES = [
    "0001_baseline.sql",
    "0002_remove_consent_and_suppression.sql",
    "0003_bootstrap_research_batches.sql",
    "0004_runtime_schema_ledger_read.sql",
    "0005_profile_slot_adoption_collision.sql",
]
PRIMARY_MIGRATION_DIGEST_AT_REVIEWED_SUBSTRATE = (
    "ea618c9d61d3c75e211c974925a6690803e48e4fd4b567e5430327a3042174e5"
)


def _primary_migration_digest() -> str:
    digest = sha256()
    for migration in discover_primary():
        if migration.path.name in PRIMARY_MIGRATION_NAMES:
            digest.update(migration.path.name.encode())
            digest.update(b"\0")
            digest.update(migration.path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()


def test_primary_migration_stream_is_byte_identical_to_reviewed_substrate() -> None:
    reviewed = [m for m in discover_primary() if m.path.name in PRIMARY_MIGRATION_NAMES]
    assert [migration.path.name for migration in reviewed] == PRIMARY_MIGRATION_NAMES
    assert _primary_migration_digest() == PRIMARY_MIGRATION_DIGEST_AT_REVIEWED_SUBSTRATE
    assert all("retrieval" not in migration.sql.lower() for migration in reviewed)


def test_retrieval_stream_is_separate_and_has_the_d4_retention_followup() -> None:
    migrations = discover_retrieval()
    assert [migration.version for migration in migrations] == [
        BASELINE_VERSION,
        "0002_retrieval_artifact_retention",
        "0003_execution_policy",
    ]
    assert all(migration.path.parent.name == "retrieval_migrations" for migration in migrations)


def test_d4_retrieval_ddl_owns_only_path_free_retention_projection() -> None:
    ddl = discover_retrieval()[1].sql
    for table in (
        "retrieval_artifact",
        "retrieval_artifact_reference",
        "retrieval_artifact_reference_tombstone",
        "retrieval_artifact_tombstone",
    ):
        assert f"CREATE TABLE retrieval.{table}" in ddl
    assert "retrieval_artifact_reference_result_identity_unique" in ddl
    assert "retrieval_artifact_reference_tombstone" in ddl
    assert "retrieval_artifact_tombstone" in ddl
    assert "vault_path" not in ddl
    assert "plaintext" not in ddl


def test_retrieval_ddl_owns_marker_tables_indexes_permissions_and_constraints() -> None:
    ddl = discover_retrieval()[0].sql
    for table in (
        "schema_marker",
        "retrieval_batch",
        "retrieval_call",
        "retrieval_call_event",
        "retrieval_result",
        "retrieval_quarantine",
    ):
        assert f"CREATE TABLE retrieval.{table}" in ddl
    for index in (
        "retrieval_batch_created_idx",
        "retrieval_call_batch_status_idx",
        "retrieval_call_reconciliation_idx",
        "retrieval_call_event_history_idx",
        "retrieval_call_event_provider_run_idx",
        "retrieval_result_outcome_idx",
        "retrieval_quarantine_call_idx",
    ):
        assert f"CREATE INDEX {index}" in ddl
    assert SCHEMA_MARKER in ddl
    assert "retrieval_call_batch_subject_repeat_unique" in ddl
    assert "retrieval_call_event_kind_outcome_closed" in ddl
    assert "retrieval_batch_totals_closed" in ddl
    assert "retrieval_operator" in ddl
    assert "REVOKE ALL ON ALL TABLES IN SCHEMA retrieval FROM PUBLIC" in ddl
    assert "GRANT SELECT, INSERT ON retrieval.retrieval_call_event" in ddl
    for trigger in (
        "retrieval_call_event_immutable",
        "retrieval_result_immutable",
        "retrieval_quarantine_immutable",
    ):
        assert f"CREATE TRIGGER {trigger}" in ddl


def test_retrieval_batch_contract_maps_one_to_one_to_d1_columns() -> None:
    fields = RetrievalBatch.model_fields
    assert set(fields) == {
        "batch_id",
        "manifest_checksum",
        "config_version",
        "config_checksum",
        "schema_version",
        "schema_checksum",
        "pricing_version",
        "pricing_checksum",
        "requested_ceiling",
        "policy_id",
        "policy_version",
        "created_at",
        "sealed_at",
        "total_calls",
        "completed_calls",
        "failed_calls",
        "computed_cost",
        "provider_reported_cost",
    }
    for name in (
        "config_version",
        "config_checksum",
        "schema_checksum",
        "pricing_checksum",
    ):
        assert fields[name].annotation is str
    assert fields["computed_cost"].annotation is Decimal
    assert set(get_args(fields["provider_reported_cost"].annotation)) == {Decimal, type(None)}

    ddl = discover_retrieval()[0].sql
    for declaration in (
        "config_version           TEXT NOT NULL",
        "config_checksum          CHAR(64) NOT NULL",
        "schema_checksum          CHAR(64) NOT NULL",
        "pricing_checksum         CHAR(64) NOT NULL",
        "computed_cost            NUMERIC NOT NULL DEFAULT 0",
        "provider_reported_cost   NUMERIC",
    ):
        assert declaration in ddl


def test_retrieval_resolvers_ignore_primary_dsn_names(monkeypatch) -> None:
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://primary-runtime")
    monkeypatch.setenv("MIP_PG_MIGRATE_DSN", "postgresql://primary-migration")
    monkeypatch.setenv(DSN_ENV_VAR, "postgresql://retrieval-runtime")
    monkeypatch.setenv(MIGRATE_DSN_ENV_VAR, "postgresql://retrieval-migration")
    assert resolve_dsn() == "postgresql://retrieval-runtime"
    assert resolve_migrate_dsn() == "postgresql://retrieval-migration"


def test_retrieval_module_contains_no_primary_migration_file() -> None:
    path = Path(__file__).parents[1] / "src" / "mip_store" / "retrieval_migrations"
    assert not any(candidate.name in PRIMARY_MIGRATION_NAMES for candidate in path.glob("*.sql"))
