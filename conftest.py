"""Repository-wide pytest policy hooks."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeAlias

import psycopg
import pytest
from cryptography.fernet import Fernet

# Ephemeral in-memory store opt-in for the test session (Issue #816).
os.environ.setdefault("MIP_STORE", "memory")


@pytest.fixture(autouse=True)
def _test_vault_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep pre-existing fixture ingest paths explicit about test-only encryption.

    Individual security tests delete or replace this value when they prove fail-closed
    behavior. Nothing outside pytest receives this generated key.
    """

    monkeypatch.setenv("MIP_VAULT_KEY", Fernet.generate_key().decode("ascii"))


POSTGRES_MARK = "postgres"
RETRIEVAL_POSTGRES_MARK = "retrieval_postgres"
_DESTRUCTIVE_TEST_DATABASE_ENV = "MIP_DESTRUCTIVE_TEST_DATABASE"
_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE_ENV = "MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE"
_VALIDATED_TEST_TARGET_ATTR = "_mip_validated_destructive_test_target"
_VALIDATED_RETRIEVAL_TEST_TARGET_ATTR = "_mip_validated_destructive_retrieval_test_target"
_TEST_DATABASE_PATTERN = re.compile(r"mip_test(?:_[a-z0-9_]+)?\Z")
_RETRIEVAL_TEST_DATABASE_PATTERN = re.compile(r"mip_retrieval_test(?:_[a-z0-9_]+)?\Z")
_PostgresTarget: TypeAlias = tuple[str, str | None, int | None]
# Every store-harness fixture reaches the database through ``dsn``
# (packages/store/tests/conftest.py); ``item.fixturenames`` is the transitive closure.
_POSTGRES_FIXTURES = frozenset({"dsn", "migrated_store", "pg_store", "pg_factory", "raw_conn"})


def _is_retrieval_postgres_path(node_path: str) -> bool:
    name = Path(node_path).name
    return (
        node_path.startswith("packages/store/tests/")
        and name.startswith("test_retrieval_")
        and name.endswith("postgres.py")
    )


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if _POSTGRES_FIXTURES.intersection(getattr(item, "fixturenames", ())):
            item.add_marker(POSTGRES_MARK)
        node_path = item.nodeid.split("::", 1)[0]
        if _is_retrieval_postgres_path(node_path):
            item.add_marker(RETRIEVAL_POSTGRES_MARK)


def _destructive_test_error(reason: str) -> pytest.UsageError:
    """Return a static error that never repeats a DSN, host, user, or password."""

    return pytest.UsageError(f"destructive Postgres test safety check failed: {reason}")


def _database_name_from_dsn(dsn: str, *, label: str) -> str:
    try:
        database = psycopg.conninfo.conninfo_to_dict(dsn).get("dbname")
    except pytest.UsageError:
        raise
    except Exception:
        raise _destructive_test_error(f"{label} DSN cannot be parsed") from None
    if not database:
        raise _destructive_test_error(f"{label} DSN must name a database explicitly")
    return str(database)


def _target_from_connection_row(conn: Any, row: Sequence[Any]) -> _PostgresTarget:
    address = row[1]
    port = row[2]
    if address is None:
        address = getattr(getattr(conn, "info", None), "host", None)
    if port is None:
        port = getattr(getattr(conn, "info", None), "port", None)
    return (
        str(row[0]),
        None if address is None else str(address),
        None if port is None else int(port),
    )


def _connection_target(conn: Any) -> _PostgresTarget:
    row = conn.execute(
        "SELECT current_database(), inet_server_addr()::text, inet_server_port()"
    ).fetchone()
    if row is None:
        raise _destructive_test_error("live target identity returned no row")
    values = tuple(row.values()) if isinstance(row, dict) else row
    return _target_from_connection_row(conn, values)


def _probe_postgres_target(dsn: str) -> _PostgresTarget:
    """Read the server identity with read-only mode active from connection startup."""

    try:
        with psycopg.connect(
            dsn,
            autocommit=True,
            connect_timeout=5,
            options="-c default_transaction_read_only=on",
        ) as conn:
            row = conn.execute(
                "SELECT current_database(), inet_server_addr()::text, inet_server_port(), "
                "current_setting('transaction_read_only')"
            ).fetchone()
            if row is None or row[3] != "on":
                raise _destructive_test_error("live target identity was not verified read-only")
            return _target_from_connection_row(conn, row)
    except Exception:
        raise _destructive_test_error(
            "live target identity could not be verified read-only"
        ) from None


def _validate_destructive_test_target(
    runtime_dsn: str | None,
    migrate_dsn: str | None,
    acknowledged_database: str | None,
    *,
    acknowledgement_env: str = _DESTRUCTIVE_TEST_DATABASE_ENV,
    probe: Callable[[str], _PostgresTarget] = _probe_postgres_target,
) -> _PostgresTarget:
    """Require an exact, live-verified, explicitly acknowledged test-only target."""

    if not runtime_dsn:
        raise _destructive_test_error("runtime DSN is required")
    if not migrate_dsn:
        raise _destructive_test_error("migration DSN is required")
    if not acknowledged_database:
        raise _destructive_test_error(
            f"{acknowledgement_env} must explicitly acknowledge the target database"
        )
    retrieval = acknowledgement_env == _DESTRUCTIVE_RETRIEVAL_TEST_DATABASE_ENV
    allowed_pattern = _RETRIEVAL_TEST_DATABASE_PATTERN if retrieval else _TEST_DATABASE_PATTERN
    allowed_names = (
        "mip_retrieval_test or mip_retrieval_test_*" if retrieval else "mip_test or mip_test_*"
    )
    if allowed_pattern.fullmatch(acknowledged_database) is None:
        raise _destructive_test_error(f"{acknowledgement_env} must be {allowed_names}")

    configured = (("runtime", runtime_dsn), ("migration", migrate_dsn))
    for label, dsn in configured:
        if _database_name_from_dsn(dsn, label=label) != acknowledged_database:
            raise _destructive_test_error(
                f"{label} DSN database does not match {acknowledgement_env}"
            )

    identities = tuple(probe(dsn) for _label, dsn in configured)
    if any(identity[0] != acknowledged_database for identity in identities):
        raise _destructive_test_error(f"live database does not match {acknowledgement_env}")
    if any(identity != identities[0] for identity in identities[1:]):
        raise _destructive_test_error("runtime and migration DSNs target different servers")
    return identities[0]


class DestructivePostgresTestGuard:
    """Recheck the live target immediately before every destructive test operation."""

    def __init__(
        self,
        *,
        primary: _PostgresTarget | None,
        retrieval: _PostgresTarget | None,
    ) -> None:
        self._targets = {"primary": primary, "retrieval": retrieval}

    def _expected(self, scope: str) -> _PostgresTarget:
        expected = self._targets.get(scope)
        if expected is None:
            raise _destructive_test_error(f"{scope} target was not validated at collection")
        return expected

    def recheck_connection(
        self,
        conn: Any,
        *,
        scope: str,
        family: str,
        database: str | None = None,
    ) -> _PostgresTarget:
        expected = self._expected(scope)
        expected_for_operation = (database or expected[0], expected[1], expected[2])
        try:
            observed = _connection_target(conn)
        except Exception:
            raise _destructive_test_error(f"{scope} live target changed before {family}") from None
        if observed != expected_for_operation:
            raise _destructive_test_error(f"{scope} live target changed before {family}")
        return observed

    def execute(
        self,
        conn: Any,
        statement: Any,
        *args: Any,
        scope: str,
        family: str,
        database: str | None = None,
        **kwargs: Any,
    ) -> Any:
        if family not in {
            "truncate",
            "create-role",
            "alter-role",
            "drop-role",
            "create-database",
            "drop-database",
            "create-schema",
            "drop-schema",
            "schema-mutation",
        }:
            raise _destructive_test_error("unknown destructive SQL family")
        self.recheck_connection(conn, scope=scope, family=family, database=database)
        return conn.execute(statement, *args, **kwargs)

    def migrate(
        self,
        runtime_dsn: str | None,
        migration_dsn: str | None,
        operation: Callable[[], Any],
        *,
        scope: str,
        database: str | None = None,
        probe: Callable[[str], _PostgresTarget] = _probe_postgres_target,
    ) -> Any:
        if not runtime_dsn or not migration_dsn:
            raise _destructive_test_error(f"{scope} migration requires both DSNs")
        expected = self._expected(scope)
        expected_database = database or expected[0]
        for label, dsn in (("runtime", runtime_dsn), ("migration", migration_dsn)):
            if _database_name_from_dsn(dsn, label=label) != expected_database:
                raise _destructive_test_error(f"{scope} migration DSN target changed")
        observed = (probe(runtime_dsn), probe(migration_dsn))
        expected_operation = (expected_database, expected[1], expected[2])
        if any(target != expected_operation for target in observed):
            raise _destructive_test_error(f"{scope} live target changed before migration")
        return operation()


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    """Stop selected Postgres tests before any fixture can migrate or truncate."""

    selected_postgres = any(
        item.get_closest_marker(POSTGRES_MARK) is not None for item in session.items
    )
    runtime_dsn = os.environ.get("MIP_PG_DSN")
    primary_configuration_present = any(
        os.environ.get(name)
        for name in ("MIP_PG_DSN", "MIP_PG_MIGRATE_DSN", _DESTRUCTIVE_TEST_DATABASE_ENV)
    )
    if selected_postgres and primary_configuration_present:
        identity = _validate_destructive_test_target(
            runtime_dsn,
            os.environ.get("MIP_PG_MIGRATE_DSN"),
            os.environ.get(_DESTRUCTIVE_TEST_DATABASE_ENV),
        )
        setattr(session.config, _VALIDATED_TEST_TARGET_ATTR, identity)

    selected_retrieval_postgres = any(
        item.get_closest_marker(RETRIEVAL_POSTGRES_MARK) is not None for item in session.items
    )
    retrieval_runtime_dsn = os.environ.get("MIP_RETRIEVAL_PG_DSN")
    retrieval_configuration_present = any(
        os.environ.get(name)
        for name in (
            "MIP_RETRIEVAL_PG_DSN",
            "MIP_RETRIEVAL_PG_MIGRATE_DSN",
            _DESTRUCTIVE_RETRIEVAL_TEST_DATABASE_ENV,
        )
    )
    if selected_retrieval_postgres and retrieval_configuration_present:
        retrieval_identity = _validate_destructive_test_target(
            retrieval_runtime_dsn,
            os.environ.get("MIP_RETRIEVAL_PG_MIGRATE_DSN"),
            os.environ.get(_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE_ENV),
            acknowledgement_env=_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE_ENV,
        )
        setattr(session.config, _VALIDATED_RETRIEVAL_TEST_TARGET_ATTR, retrieval_identity)


@pytest.fixture(scope="session")
def destructive_postgres_guard(pytestconfig: pytest.Config) -> DestructivePostgresTestGuard:
    return DestructivePostgresTestGuard(
        primary=getattr(pytestconfig, _VALIDATED_TEST_TARGET_ATTR, None),
        retrieval=getattr(pytestconfig, _VALIDATED_RETRIEVAL_TEST_TARGET_ATTR, None),
    )
