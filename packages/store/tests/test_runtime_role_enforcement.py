"""Postgres-only proof that runtime authority is DML, not migration authority."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from mip_contracts.testing.conformance import (
    RESEARCH_RELATIONSHIP_CHECKS,
    STORE_INVARIANT_CHECKS,
)
from mip_store import PostgresStore, StoreNotConfigured
from mip_store.postgres import _database_target_identity


def _operator_store(dsn: str) -> PostgresStore:
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    conn.execute("SET ROLE operator")
    conn.execute("SET TIME ZONE 'UTC'")
    return PostgresStore(conn)


def _truncate_for_conformance(conn: psycopg.Connection, destructive_postgres_guard) -> None:
    # This deliberately runs on the migration-capable test connection, never as operator:
    # TRUNCATE is DDL-like and is exactly what the runtime role must not be able to do.
    #
    # ``run_state`` is listed even though nothing here writes it: this test takes
    # ``migrated_store``, which unlike ``pg_store``/``pg_factory`` does not truncate
    # between tests, and the conformance checks assert ``run_state_rows() == []``. Without
    # it the test only passes when the previously-run file happened to leave that table
    # empty — an ordering assumption the Postgres shards do not preserve. Everything else
    # in the list is reachable from ``household`` by CASCADE.
    #
    # ``feature_admission_event`` is also listed explicitly: it is a global per-feature_key
    # ledger (migration 0026), not scoped to ``household``, so it is not reachable by the
    # CASCADE above. Without it, ``check_feature_admission_ledger_is_sequenced_and_readable``
    # leaves the ledger non-empty for the next check in the same run, which then fails the
    # CAS compare against the stale, not fresh, sequence it assumes.
    destructive_postgres_guard.execute(
        conn,
        """TRUNCATE TABLE monitor_subject_result, monitor_subject_schedule, monitor_cycle,
           household, dial, raw_hit, run_state,
           feature_admission_event,
           feed_certification, recorded_feed_revision, feed_timing_sample,
           feed_quality_report, smtp_drill_attempt CASCADE""",
        scope="primary",
        family="truncate",
    )


def test_runtime_role_can_run_the_full_pipeline_write_set(
    dsn: str, migrated_store: PostgresStore, destructive_postgres_guard
) -> None:
    admin = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    active: PostgresStore | None = None

    def factory() -> PostgresStore:
        nonlocal active
        if active is not None:
            active.close()
        _truncate_for_conformance(admin, destructive_postgres_guard)
        active = _operator_store(dsn)
        return active

    try:
        for check in STORE_INVARIANT_CHECKS:
            if (
                check.__name__
                == "check_phase88_feed_and_smtp_evidence_is_append_only_and_idempotent"
            ):
                continue
            if check in RESEARCH_RELATIONSHIP_CHECKS:
                # ADR-0020 OP7, and the reason it is an exclusion rather than a grant: the
                # runtime principal holds SELECT on ``family_relationship_fact`` and must
                # keep holding nothing else. Writing a research-derived relationship row
                # requires ``research_relationship_writer``, which ``operator`` is not.
                continue
            check(factory)
    finally:
        if active is not None:
            active.close()
        admin.close()


def test_runtime_role_cannot_execute_ddl(dsn: str, migrated_store: PostgresStore) -> None:
    store = _operator_store(dsn)
    try:
        for statement in (
            "CREATE TABLE phase76_runtime_forbidden (id INTEGER)",
            "ALTER TABLE household ADD COLUMN phase76_runtime_forbidden INTEGER",
            "DROP TABLE household",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                store._conn.execute(statement)
    finally:
        store.close()


def test_startup_fails_loudly_when_migrations_pending_and_no_migrate_dsn(
    dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    destructive_postgres_guard,
) -> None:
    database = f"mip_phase76_pending_{uuid4().hex[:12]}"
    admin = psycopg.connect(dsn, autocommit=True)
    try:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {} ").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
        pending_dsn = psycopg.conninfo.make_conninfo(dsn, dbname=database)
        monkeypatch.delenv("MIP_PG_MIGRATE_DSN", raising=False)
        with pytest.raises(pytest.UsageError, match="migration requires both DSNs"):
            destructive_postgres_guard.migrate(
                pending_dsn,
                None,
                lambda: PostgresStore.connect(pending_dsn, migrate=True),
                scope="primary",
                database=database,
            )
    finally:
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


def test_migration_dsn_cannot_silently_target_a_different_runtime_database(
    dsn: str, destructive_postgres_guard
) -> None:
    """A valid migration login is still refused when it migrates a different database."""

    database = f"mip_phase76_mismatch_{uuid4().hex[:12]}"
    admin = psycopg.connect(dsn, autocommit=True)
    try:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {} ").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
        runtime_dsn = psycopg.conninfo.make_conninfo(dsn, dbname=database)
        with pytest.raises(pytest.UsageError, match="migration DSN target changed"):
            destructive_postgres_guard.migrate(
                runtime_dsn,
                dsn,
                lambda: PostgresStore.connect(runtime_dsn, migrate=True, migrate_dsn=dsn),
                scope="primary",
                database=database,
            )
    finally:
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


def test_migration_dsn_refuses_a_fully_current_but_distinct_runtime_database(
    dsn: str, destructive_postgres_guard
) -> None:
    """Equal migration versions do not prove that two DSNs name the same target."""

    database = f"mip_phase76_fully_current_mismatch_{uuid4().hex[:12]}"
    admin = psycopg.connect(dsn, autocommit=True)
    try:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {} ").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
        runtime_dsn = psycopg.conninfo.make_conninfo(dsn, dbname=database)
        seeded = destructive_postgres_guard.migrate(
            runtime_dsn,
            runtime_dsn,
            lambda: PostgresStore.connect(runtime_dsn, migrate=True, migrate_dsn=runtime_dsn),
            scope="primary",
            database=database,
        )
        seeded.close()

        with pytest.raises(pytest.UsageError, match="migration DSN target changed"):
            destructive_postgres_guard.migrate(
                runtime_dsn,
                dsn,
                lambda: PostgresStore.connect(runtime_dsn, migrate=True, migrate_dsn=dsn),
                scope="primary",
                database=database,
            )
    finally:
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


def test_database_target_identity_is_readable_by_runtime_role(dsn: str) -> None:
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        conn.execute("SET ROLE operator")
        database, address, port = _database_target_identity(conn)
        assert database
        assert address
        assert port is not None
    finally:
        conn.close()


def test_migration_dsn_refuses_distinct_socket_clusters_with_the_same_database_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Socket paths, unlike ``inet_server_addr``, identify the local cluster endpoint."""

    class SocketConnection:
        def __init__(self, socket_directory: str) -> None:
            self.info = SimpleNamespace(host=socket_directory, port=5432)
            self.socket_directory = socket_directory
            self.closed = False

        def execute(self, statement: str, *args: object, **kwargs: object) -> SimpleNamespace:
            if "current_database()" in statement:
                return SimpleNamespace(
                    fetchone=lambda: {
                        "database_name": "mip",
                        "server_address": None,
                        "server_port": None,
                    }
                )
            return SimpleNamespace(fetchone=lambda: None)

        def close(self) -> None:
            self.closed = True

    runtime = SocketConnection("/private/tmp/mip-runtime-socket")
    migration = SocketConnection("/private/tmp/mip-migration-socket")
    connections = iter((runtime, migration))
    monkeypatch.setattr(
        "mip_store.postgres.psycopg.connect", lambda *args, **kwargs: next(connections)
    )

    with pytest.raises(StoreNotConfigured, match="must target the same database"):
        PostgresStore.connect(
            "postgresql:///mip?host=/private/tmp/mip-runtime-socket",
            migrate=True,
            migrate_dsn="postgresql:///mip?host=/private/tmp/mip-migration-socket",
        )

    assert runtime.closed and migration.closed
