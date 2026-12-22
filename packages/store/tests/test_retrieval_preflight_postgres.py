"""Disposable PostgreSQL acceptance for O2 retrieval-environment preflight."""

from __future__ import annotations

import os
from collections.abc import Iterator
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import mip_store.retrieval_preflight as retrieval_preflight_module
from mip_store.retrieval_migrations import (
    DSN_ENV_VAR,
    SCHEMA_MARKER,
    discover,
    migrate_database,
)
from mip_store.retrieval_postgres import harden_retrieval_runtime_grants
from mip_store.retrieval_preflight import (
    RetrievalEnvironmentPreflightError,
    cluster_fingerprint,
    preflight_retrieval_environment,
)


def _configured_dsn() -> str:
    dsn = os.environ.get(DSN_ENV_VAR)
    if not dsn:
        pytest.skip(
            f"no retrieval Postgres DSN: run scripts/test-retrieval-postgres.sh or set {DSN_ENV_VAR}"
        )
    return dsn


@pytest.fixture(scope="module")
def evaluation_database(
    destructive_postgres_guard,
) -> Iterator[tuple[str, str, psycopg.Connection, str, str, str]]:
    owner_dsn = _configured_dsn()
    migration_dsn = os.environ.get("MIP_RETRIEVAL_PG_MIGRATE_DSN")
    destructive_postgres_guard.migrate(
        owner_dsn,
        migration_dsn,
        lambda: migrate_database(owner_dsn, migrate_dsn=migration_dsn),
        scope="retrieval",
    )
    owner = psycopg.connect(owner_dsn, autocommit=True, row_factory=dict_row)
    suffix = uuid4().hex[:12]
    login = f"retrieval_o2_{suffix}"
    password = f"retrieval-o2-{suffix}"
    destructive_postgres_guard.execute(
        owner,
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(login), sql.Literal(password)
        ),
        scope="retrieval",
        family="create-role",
    )
    owner.execute(sql.SQL("GRANT retrieval_operator TO {}").format(sql.Identifier(login)))
    harden_retrieval_runtime_grants(owner)
    runtime_dsn = psycopg.conninfo.make_conninfo(owner_dsn, user=login, password=password)
    with psycopg.connect(runtime_dsn, autocommit=True, row_factory=dict_row) as runtime:
        row = runtime.execute(
            """SELECT current_database() AS database_name,
                      inet_server_addr()::text AS address,
                      inet_server_port() AS port"""
        ).fetchone()
        assert row is not None
        address = row["address"] or runtime.info.host
        port = row["port"] or runtime.info.port
        fingerprint = cluster_fingerprint(address=str(address), port=int(port))
        database_name = str(row["database_name"])
    try:
        yield owner_dsn, runtime_dsn, owner, login, database_name, fingerprint
    finally:
        destructive_postgres_guard.execute(
            owner,
            sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login)),
            scope="retrieval",
            family="drop-role",
        )
        owner.close()


def _run(
    monkeypatch: pytest.MonkeyPatch,
    setup: tuple[str, str, psycopg.Connection, str, str, str],
    **overrides: str,
):
    _owner_dsn, runtime_dsn, _owner, login, database_name, fingerprint = setup
    monkeypatch.setenv(DSN_ENV_VAR, runtime_dsn)
    # A primary DSN must be irrelevant even when it is present and unusable.
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://primary-secret@invalid/production")
    return preflight_retrieval_environment(
        expected_database_name=overrides.get("database_name", database_name),
        expected_cluster_fingerprint=overrides.get("fingerprint", fingerprint),
        expected_runtime_role=overrides.get("runtime_role", login),
    )


def test_exact_dedicated_identity_role_cluster_and_schema_pass(
    evaluation_database: tuple[str, str, psycopg.Connection, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = _run(monkeypatch, evaluation_database)
    assert identity.database_name == evaluation_database[4]
    assert identity.cluster_fingerprint == evaluation_database[5]
    assert identity.runtime_role == evaluation_database[3]
    assert identity.schema_marker == SCHEMA_MARKER
    assert identity.schema_version == discover()[-1].version


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"database_name": "primary"}, "database name"),
        ({"fingerprint": "f" * 64}, "cluster fingerprint"),
        ({"runtime_role": "other"}, "runtime role"),
    ],
)
def test_identity_mismatches_fail_closed(
    evaluation_database: tuple[str, str, psycopg.Connection, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str],
    message: str,
) -> None:
    with pytest.raises(RetrievalEnvironmentPreflightError, match=message):
        _run(monkeypatch, evaluation_database, **overrides)


def test_database_owner_and_unsafe_privileges_are_refused(
    evaluation_database: tuple[str, str, psycopg.Connection, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
    destructive_postgres_guard,
) -> None:
    owner_dsn, runtime_dsn, owner, login, database_name, fingerprint = evaluation_database
    monkeypatch.setenv(DSN_ENV_VAR, owner_dsn)
    with pytest.raises(RetrievalEnvironmentPreflightError, match="preflight failed"):
        preflight_retrieval_environment(
            expected_database_name=database_name,
            expected_cluster_fingerprint=fingerprint,
            expected_runtime_role="mip",
        )

    destructive_postgres_guard.execute(
        owner,
        sql.SQL("ALTER ROLE {} CREATEDB").format(sql.Identifier(login)),
        scope="retrieval",
        family="alter-role",
    )
    monkeypatch.setenv(DSN_ENV_VAR, runtime_dsn)
    try:
        with pytest.raises(RetrievalEnvironmentPreflightError, match="preflight failed"):
            preflight_retrieval_environment(
                expected_database_name=database_name,
                expected_cluster_fingerprint=fingerprint,
                expected_runtime_role=login,
            )
    finally:
        destructive_postgres_guard.execute(
            owner,
            sql.SQL("ALTER ROLE {} NOCREATEDB").format(sql.Identifier(login)),
            scope="retrieval",
            family="alter-role",
        )


def test_missing_marker_and_modified_migration_checksum_are_refused(
    evaluation_database: tuple[str, str, psycopg.Connection, str, str, str],
    monkeypatch: pytest.MonkeyPatch,
    destructive_postgres_guard,
) -> None:
    _owner_dsn, _runtime_dsn, owner, _login, _database_name, _fingerprint = evaluation_database
    destructive_postgres_guard.execute(
        owner,
        "DELETE FROM retrieval.schema_marker",
        scope="retrieval",
        family="schema-mutation",
    )
    try:
        with pytest.raises(RetrievalEnvironmentPreflightError, match="schema identity"):
            _run(monkeypatch, evaluation_database)
    finally:
        destructive_postgres_guard.execute(
            owner,
            "INSERT INTO retrieval.schema_marker(singleton,marker) VALUES (true,%s)",
            (SCHEMA_MARKER,),
            scope="retrieval",
            family="schema-mutation",
        )

    migration = discover()[0]
    destructive_postgres_guard.execute(
        owner,
        "UPDATE retrieval.schema_migrations SET checksum=%s WHERE version=%s",
        ("f" * 64, migration.version),
        scope="retrieval",
        family="schema-mutation",
    )
    try:
        with pytest.raises(RetrievalEnvironmentPreflightError, match="version or checksum"):
            _run(monkeypatch, evaluation_database)
    finally:
        destructive_postgres_guard.execute(
            owner,
            "UPDATE retrieval.schema_migrations SET checksum=%s WHERE version=%s",
            (migration.checksum, migration.version),
            scope="retrieval",
            family="schema-mutation",
        )


def test_unavailable_error_never_leaks_dsn_or_password(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "o2-password-must-not-leak"
    monkeypatch.setenv(DSN_ENV_VAR, f"postgresql://retrieval:{secret}@127.0.0.1:1/mip_retrieval")
    with pytest.raises(RetrievalEnvironmentPreflightError) as raised:
        preflight_retrieval_environment(
            expected_database_name="mip_retrieval",
            expected_cluster_fingerprint="a" * 64,
            expected_runtime_role="retrieval_runtime",
        )
    assert secret not in str(raised.value)
    assert "postgresql://" not in str(raised.value)


def test_preflight_session_is_read_only_before_any_schema_inspection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """O2 may use O3's runtime login, but its own connection cannot mutate data."""

    class _Result:
        def __init__(self, rows: list[dict[str, str]]) -> None:
            self._rows = rows

        def __iter__(self):
            return iter(self._rows)

    class _Connection:
        def __init__(self) -> None:
            self.statements: list[str] = []
            self.closed = False

        def execute(self, statement: str) -> _Result:
            self.statements.append(statement)
            if statement.startswith("SELECT version, checksum"):
                migration = discover()[0]
                return _Result([{"version": migration.version, "checksum": migration.checksum}])
            return _Result([])

        def close(self) -> None:
            self.closed = True

    connection = _Connection()
    migration = discover()[0]
    monkeypatch.setenv(DSN_ENV_VAR, "postgresql://unused")
    monkeypatch.setattr(
        retrieval_preflight_module.psycopg, "connect", lambda *_args, **_kwargs: connection
    )
    monkeypatch.setattr(
        retrieval_preflight_module,
        "_target_row",
        lambda _connection: {
            "database_name": "mip_retrieval_eval",
            "runtime_role": "retrieval_o2_runtime",
            "server_address": "127.0.0.1",
            "server_port": 5432,
            "primary_ledger": False,
            "primary_household": False,
            "schema_marker": SCHEMA_MARKER,
        },
    )
    monkeypatch.setattr(
        retrieval_preflight_module.PostgresRetrievalStore,
        "_assert_runtime_posture",
        lambda _connection: None,
    )
    monkeypatch.setattr(retrieval_preflight_module, "discover", lambda: [migration])

    preflight_retrieval_environment(
        expected_database_name="mip_retrieval_eval",
        expected_cluster_fingerprint=cluster_fingerprint(address="127.0.0.1", port=5432),
        expected_runtime_role="retrieval_o2_runtime",
    )

    assert connection.statements[:2] == [
        "SET default_transaction_read_only = on",
        "SET TIME ZONE 'UTC'",
    ]
    assert connection.closed is True
