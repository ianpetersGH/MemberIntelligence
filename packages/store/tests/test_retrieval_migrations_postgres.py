"""Postgres 16 acceptance for the dedicated issue #465 D1 migration stream."""

from __future__ import annotations

import os
from collections.abc import Iterator
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from mip_store.migrations import apply_migrations as apply_primary_migrations
from mip_store.retrieval_migrations import (
    DSN_ENV_VAR,
    MIGRATE_DSN_ENV_VAR,
    SCHEMA_MARKER,
    RetrievalMigrationError,
    apply_migrations,
    migrate_database,
)
from mip_store.retrieval_migrations import discover as discover_retrieval


def _configured_dsn() -> str:
    dsn = os.environ.get(DSN_ENV_VAR)
    if not dsn:
        pytest.skip(
            f"no retrieval Postgres DSN: run scripts/test-retrieval-postgres.sh or set {DSN_ENV_VAR}"
        )
    return dsn


def _database_dsn(dsn: str, database: str, **overrides: str) -> str:
    parameters = psycopg.conninfo.conninfo_to_dict(dsn)
    parameters["dbname"] = database
    parameters.update(overrides)
    return psycopg.conninfo.make_conninfo(**parameters)


@pytest.fixture(scope="module")
def retrieval_dsn() -> str:
    return _configured_dsn()


@pytest.fixture(scope="module")
def migrated_retrieval(
    retrieval_dsn: str, destructive_postgres_guard
) -> Iterator[psycopg.Connection]:
    migration_dsn = os.environ.get(MIGRATE_DSN_ENV_VAR)
    # Other retrieval modules may have migrated this disposable database already.
    # Start with an empty schema so the first-apply assertion is independent of order.
    with psycopg.connect(retrieval_dsn, autocommit=True) as setup:
        destructive_postgres_guard.execute(
            setup,
            "DROP SCHEMA IF EXISTS retrieval CASCADE",
            scope="retrieval",
            family="drop-schema",
        )
    assert destructive_postgres_guard.migrate(
        retrieval_dsn,
        migration_dsn,
        lambda: migrate_database(retrieval_dsn, migrate_dsn=migration_dsn),
        scope="retrieval",
    ) == [migration.version for migration in discover_retrieval()]
    assert (
        destructive_postgres_guard.migrate(
            retrieval_dsn,
            migration_dsn,
            lambda: migrate_database(retrieval_dsn, migrate_dsn=migration_dsn),
            scope="retrieval",
        )
        == []
    )
    conn = psycopg.connect(retrieval_dsn, autocommit=True, row_factory=dict_row)
    try:
        yield conn
    finally:
        conn.close()


def _insert_batch(conn: psycopg.Connection, batch_id: str = "batch-1") -> None:
    checksum = "a" * 64
    conn.execute(
        """INSERT INTO retrieval.retrieval_batch (
               batch_id, manifest_checksum, config_version, config_checksum,
               schema_version, schema_checksum, pricing_version, pricing_checksum,
               requested_ceiling, created_at, sealed_at, total_calls
           ) VALUES (%s,%s,'config-v1',%s,'schema-v1',%s,'pricing-v1',%s,
                     10,now(),now(),1)""",
        (batch_id, checksum, checksum, checksum, checksum),
    )


def _insert_call(
    conn: psycopg.Connection, call_id: str = "call-1", batch_id: str = "batch-1"
) -> None:
    conn.execute(
        """INSERT INTO retrieval.retrieval_call (
               call_id,batch_id,subject_ref,repeat_ordinal,mode,tier,request_document,
               request_checksum,idempotency_key,created_at
           ) VALUES (%s,%s,'subject-1',1,'research','standard','{}'::jsonb,%s,%s,now())""",
        (call_id, batch_id, "b" * 64, f"idempotency-{call_id}"),
    )


def _catalog(conn: psycopg.Connection) -> tuple[tuple[object, ...], ...]:
    return tuple(
        (row["kind"], row["schema_name"], row["object_name"], row["definition"])
        for row in conn.execute(
            """SELECT 'column' AS kind, table_schema AS schema_name,
                      table_name || '.' || column_name AS object_name,
                      data_type || ':' || is_nullable || ':' || COALESCE(column_default,'')
                          AS definition
                 FROM information_schema.columns
                WHERE table_schema NOT IN ('pg_catalog','information_schema')
                UNION ALL
               SELECT 'constraint', n.nspname, c.relname || '.' || con.conname,
                      pg_get_constraintdef(con.oid, true)
                 FROM pg_constraint con
                 JOIN pg_class c ON c.oid=con.conrelid
                 JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname NOT IN ('pg_catalog','information_schema')
                UNION ALL
               SELECT 'index', schemaname, tablename || '.' || indexname, indexdef
                 FROM pg_indexes
                WHERE schemaname NOT IN ('pg_catalog','information_schema')
                ORDER BY 1,2,3,4"""
        )
    )


def test_apply_reapply_marker_and_primary_absence(migrated_retrieval: psycopg.Connection) -> None:
    conn = migrated_retrieval
    assert conn.execute(
        "SELECT marker FROM retrieval.schema_marker WHERE singleton"
    ).fetchone() == {"marker": SCHEMA_MARKER}
    assert [
        row["version"]
        for row in conn.execute("SELECT version FROM retrieval.schema_migrations ORDER BY version")
    ] == [migration.version for migration in discover_retrieval()]
    assert conn.execute(
        "SELECT to_regclass('public.schema_migrations') AS relation"
    ).fetchone() == {"relation": None}
    assert conn.execute("SELECT to_regclass('public.household') AS relation").fetchone() == {
        "relation": None
    }


def test_closed_values_nonnegative_checks_uniqueness_and_references(
    migrated_retrieval: psycopg.Connection, destructive_postgres_guard
) -> None:
    conn = migrated_retrieval
    destructive_postgres_guard.execute(
        conn,
        "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
        "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
        "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
        "retrieval.retrieval_call_event, retrieval.retrieval_call, "
        "retrieval.retrieval_batch",
        scope="retrieval",
        family="truncate",
    )
    _insert_batch(conn)
    _insert_call(conn)

    bad_statements = (
        """INSERT INTO retrieval.retrieval_call
               (call_id,batch_id,subject_ref,repeat_ordinal,mode,tier,request_document,
                request_checksum,idempotency_key,created_at)
             VALUES ('bad-mode','batch-1','subject-x',2,'browse','standard','{}',
                     repeat('c',64),'idem-bad-mode',now())""",
        """INSERT INTO retrieval.retrieval_call_event
               (event_id,call_id,kind,occurred_at)
             VALUES ('bad-event','call-1','invented',now())""",
        """INSERT INTO retrieval.retrieval_call_event
               (event_id,call_id,kind,occurred_at)
             VALUES ('missing-outcome','call-1','terminal',now())""",
        """INSERT INTO retrieval.retrieval_call_event
               (event_id,call_id,kind,occurred_at,outcome)
             VALUES ('extra-outcome','call-1','poll',now(),'ok')""",
        """INSERT INTO retrieval.retrieval_call_event
               (event_id,call_id,kind,occurred_at,outcome)
             VALUES ('bad-outcome','call-1','terminal',now(),'maybe')""",
        """INSERT INTO retrieval.retrieval_result
               (result_id,call_id,outcome,requests,billable_units,computed_cost,recorded_at)
             VALUES ('negative-usage','call-1','completed',-1,0,0,now())""",
        """INSERT INTO retrieval.retrieval_result
               (result_id,call_id,outcome,requests,billable_units,computed_cost,recorded_at)
             VALUES ('negative-cost','call-1','completed',1,1,-0.01,now())""",
        """INSERT INTO retrieval.retrieval_call
               (call_id,batch_id,subject_ref,repeat_ordinal,mode,tier,request_document,
                request_checksum,idempotency_key,created_at)
             VALUES ('duplicate-repeat','batch-1','subject-1',1,'research','standard','{}',
                     repeat('d',64),'idem-duplicate',now())""",
        """INSERT INTO retrieval.retrieval_call_event
               (event_id,call_id,kind,occurred_at)
             VALUES ('missing-call','not-a-call','dispatch',now())""",
        """UPDATE retrieval.retrieval_batch SET computed_cost=-1
              WHERE batch_id='batch-1'""",
    )
    for statement in bad_statements:
        with pytest.raises(
            (
                psycopg.errors.CheckViolation,
                psycopg.errors.UniqueViolation,
                psycopg.errors.ForeignKeyViolation,
            )
        ):
            conn.execute(statement)


def test_events_results_and_quarantine_are_immutable_even_to_owner(
    migrated_retrieval: psycopg.Connection, destructive_postgres_guard
) -> None:
    conn = migrated_retrieval
    destructive_postgres_guard.execute(
        conn,
        "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
        "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
        "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
        "retrieval.retrieval_call_event, retrieval.retrieval_call, "
        "retrieval.retrieval_batch",
        scope="retrieval",
        family="truncate",
    )
    _insert_batch(conn)
    _insert_call(conn)
    conn.execute(
        """INSERT INTO retrieval.retrieval_call_event
               (event_id,call_id,kind,occurred_at)
             VALUES ('event-1','call-1','dispatch',now())"""
    )
    conn.execute(
        """INSERT INTO retrieval.retrieval_result
               (result_id,call_id,outcome,requests,billable_units,computed_cost,recorded_at)
             VALUES ('result-1','call-1','completed',1,2,0.4,now())"""
    )
    conn.execute(
        """INSERT INTO retrieval.retrieval_quarantine
               (quarantine_id,call_id,admission_outcome,source_document,recorded_at)
             VALUES ('quarantine-1','call-1','quarantined','{"outcome":"quarantined"}',now())"""
    )
    checksum = "a" * 64
    conn.execute(
        """INSERT INTO retrieval.retrieval_artifact (checksum,first_observed_at)
             VALUES (%s,now())""",
        (checksum,),
    )
    conn.execute(
        """INSERT INTO retrieval.retrieval_artifact_reference
               (reference_key,result_id,artifact_id,role,checksum,byte_size,referenced_at)
             VALUES (%s,'result-1','raw-1','raw',%s,1,now())""",
        ("b" * 64, checksum),
    )
    conn.execute(
        """INSERT INTO retrieval.retrieval_artifact_reference_tombstone
               (reference_key,checksum,reason,cutoff,tombstoned_at)
             VALUES (%s,%s,'retention_expired',now(),now())""",
        ("b" * 64, checksum),
    )
    conn.execute(
        """INSERT INTO retrieval.retrieval_artifact_tombstone
               (checksum,reason,cutoff,tombstoned_at,reference_count,reference_set_checksum)
             VALUES (%s,'retention_expired',now(),now(),1,%s)""",
        (checksum, "c" * 64),
    )
    immutable_columns = {
        "retrieval_call_event": "occurred_at",
        "retrieval_result": "recorded_at",
        "retrieval_quarantine": "recorded_at",
        "retrieval_artifact": "checksum",
        "retrieval_artifact_reference": "checksum",
        "retrieval_artifact_reference_tombstone": "tombstoned_at",
        "retrieval_artifact_tombstone": "tombstoned_at",
    }
    for table, column in immutable_columns.items():
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="immutable"):
            conn.execute(
                sql.SQL("UPDATE retrieval.{} SET {}={}").format(
                    sql.Identifier(table), sql.Identifier(column), sql.Identifier(column)
                )
            )
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="immutable"):
            conn.execute(sql.SQL("DELETE FROM retrieval.{}").format(sql.Identifier(table)))


def test_runtime_permissions_and_wrong_authority_are_fail_closed(
    retrieval_dsn: str, migrated_retrieval: psycopg.Connection, destructive_postgres_guard
) -> None:
    suffix = uuid4().hex[:10]
    login = f"retrieval_runtime_{suffix}"
    password = f"retrieval-{suffix}"
    destructive_postgres_guard.execute(
        migrated_retrieval,
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(login), sql.Literal(password)
        ),
        scope="retrieval",
        family="create-role",
    )
    migrated_retrieval.execute(
        sql.SQL("GRANT retrieval_operator TO {}").format(sql.Identifier(login))
    )
    runtime_dsn = psycopg.conninfo.make_conninfo(retrieval_dsn, user=login, password=password)
    try:
        with psycopg.connect(runtime_dsn, autocommit=True, row_factory=dict_row) as runtime:
            assert runtime.execute(
                "SELECT marker FROM retrieval.schema_marker WHERE singleton"
            ).fetchone() == {"marker": SCHEMA_MARKER}
            privileges = runtime.execute(
                """SELECT
                       has_schema_privilege('retrieval_operator','retrieval','USAGE') AS usage,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_batch','SELECT,INSERT,UPDATE') AS batch_dml,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_call','SELECT,INSERT,UPDATE') AS call_dml,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_call_event','SELECT,INSERT') AS event_append,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_result','SELECT,INSERT') AS result_append,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_quarantine','SELECT,INSERT') AS quarantine_append,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_artifact','SELECT,INSERT') AS artifact_append,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_artifact_reference','SELECT,INSERT') AS reference_append,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_artifact_reference_tombstone','SELECT,INSERT')
                           AS reference_tombstone_append,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_artifact_tombstone','SELECT,INSERT')
                           AS artifact_tombstone_append,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_call_event','UPDATE,DELETE') AS event_mutation,
                       has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_artifact','UPDATE,DELETE')
                       OR has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_artifact_reference','UPDATE,DELETE')
                       OR has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_artifact_reference_tombstone','UPDATE,DELETE')
                       OR has_table_privilege('retrieval_operator',
                           'retrieval.retrieval_artifact_tombstone','UPDATE,DELETE')
                           AS retention_mutation,
                       NOT EXISTS (
                           SELECT 1
                             FROM pg_class c
                             CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r',c.relowner))) a
                            WHERE c.oid='retrieval.retrieval_result'::regclass
                              AND a.grantee=0
                       ) AS public_dml_absent"""
            ).fetchone()
            assert privileges == {
                "usage": True,
                "batch_dml": True,
                "call_dml": True,
                "event_append": True,
                "result_append": True,
                "quarantine_append": True,
                "artifact_append": True,
                "reference_append": True,
                "reference_tombstone_append": True,
                "artifact_tombstone_append": True,
                "event_mutation": False,
                "retention_mutation": False,
                "public_dml_absent": True,
            }
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runtime.execute("CREATE TABLE retrieval.runtime_must_not_migrate (id integer)")
            with pytest.raises(RetrievalMigrationError, match="database-owner"):
                destructive_postgres_guard.migrate(
                    runtime_dsn,
                    runtime_dsn,
                    lambda: apply_migrations(runtime),
                    scope="retrieval",
                )
        with pytest.raises(RetrievalMigrationError, match="database-owner"):
            destructive_postgres_guard.migrate(
                runtime_dsn,
                runtime_dsn,
                lambda: migrate_database(runtime_dsn, migrate_dsn=runtime_dsn),
                scope="retrieval",
            )
    finally:
        destructive_postgres_guard.execute(
            migrated_retrieval,
            sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login)),
            scope="retrieval",
            family="drop-role",
        )


def test_mismatched_retrieval_dsns_are_refused_before_migration(
    retrieval_dsn: str, migrated_retrieval: psycopg.Connection, destructive_postgres_guard
) -> None:
    database = f"retrieval_wrong_{uuid4().hex[:12]}"
    destructive_postgres_guard.execute(
        migrated_retrieval,
        sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
        scope="retrieval",
        family="create-database",
    )
    wrong_dsn = _database_dsn(retrieval_dsn, database)
    try:
        with pytest.raises(pytest.UsageError, match="migration DSN target changed"):
            destructive_postgres_guard.migrate(
                retrieval_dsn,
                wrong_dsn,
                lambda: migrate_database(retrieval_dsn, migrate_dsn=wrong_dsn),
                scope="retrieval",
            )
        with psycopg.connect(wrong_dsn, autocommit=True) as wrong:
            assert wrong.execute("SELECT to_regnamespace('retrieval')").fetchone() == (None,)
    finally:
        migrated_retrieval.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s",
            (database,),
        )
        destructive_postgres_guard.execute(
            migrated_retrieval,
            sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
            scope="retrieval",
            family="drop-database",
        )


def test_primary_database_rejects_retrieval_stream_and_catalog_is_unchanged(
    retrieval_dsn: str, migrated_retrieval: psycopg.Connection, destructive_postgres_guard
) -> None:
    database = f"primary_unchanged_{uuid4().hex[:12]}"
    destructive_postgres_guard.execute(
        migrated_retrieval,
        sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
        scope="retrieval",
        family="create-database",
    )
    primary_dsn = _database_dsn(retrieval_dsn, database)
    try:
        with psycopg.connect(primary_dsn, autocommit=True, row_factory=dict_row) as primary:
            destructive_postgres_guard.migrate(
                primary_dsn,
                primary_dsn,
                lambda: apply_primary_migrations(primary),
                scope="retrieval",
                database=database,
            )
            before = _catalog(primary)
            with pytest.raises(RetrievalMigrationError, match="primary application database"):
                destructive_postgres_guard.migrate(
                    primary_dsn,
                    primary_dsn,
                    lambda: apply_migrations(primary),
                    scope="retrieval",
                    database=database,
                )
            assert _catalog(primary) == before
            assert primary.execute("SELECT to_regnamespace('retrieval') AS schema").fetchone() == {
                "schema": None
            }
    finally:
        migrated_retrieval.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s",
            (database,),
        )
        destructive_postgres_guard.execute(
            migrated_retrieval,
            sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
            scope="retrieval",
            family="drop-database",
        )
