"""Dedicated migration stream for the retrieval evaluation database.

This module is intentionally independent of :mod:`mip_store.migrations`.  Retrieval
evaluation data has its own database, schema marker, migration ledger, advisory lock,
runtime role, and environment names.  Nothing here consults the primary ``MIP_PG_*``
authority or adds a migration to the primary application stream.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.rows import dict_row, tuple_row

if TYPE_CHECKING:  # pragma: no cover - typing only
    from psycopg import Connection

MIGRATIONS_DIR = Path(__file__).parent
MIGRATION_LOCK_KEY = 6_572_465_001
SCHEMA_NAME = "retrieval"
SCHEMA_MARKER = "MIP_RETRIEVAL_SCHEMA:v1"
BASELINE_VERSION = "0001_retrieval_store"

DSN_ENV_VAR = "MIP_RETRIEVAL_PG_DSN"
MIGRATE_DSN_ENV_VAR = "MIP_RETRIEVAL_PG_MIGRATE_DSN"


class RetrievalMigrationError(RuntimeError):
    """The dedicated retrieval migration target or authority is unsafe."""


@dataclass(frozen=True)
class RetrievalMigration:
    version: str
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @property
    def checksum(self) -> str:
        return sha256(self.path.read_bytes()).hexdigest()


def discover() -> list[RetrievalMigration]:
    """Return only retrieval migrations, in filename order."""
    return [
        RetrievalMigration(version=path.stem, path=path)
        for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql"))
    ]


def resolve_dsn(dsn: str | None = None) -> str:
    """Resolve only the dedicated retrieval runtime DSN."""
    resolved = dsn or os.environ.get(DSN_ENV_VAR)
    if not resolved:
        raise RetrievalMigrationError(f"{DSN_ENV_VAR} is required")
    return resolved


def resolve_migrate_dsn(dsn: str | None = None) -> str:
    """Resolve only the dedicated retrieval DDL authority; there is no fallback."""
    resolved = dsn or os.environ.get(MIGRATE_DSN_ENV_VAR)
    if not resolved:
        raise RetrievalMigrationError(
            f"{MIGRATE_DSN_ENV_VAR} is required; retrieval runtime authority cannot migrate"
        )
    return resolved


def _database_target_identity(conn: Connection[Any]) -> tuple[str, str | None, int | None]:
    row = conn.execute(
        """SELECT current_database() AS database_name,
                  inet_server_addr()::text AS server_address,
                  inet_server_port() AS server_port"""
    ).fetchone()
    if row is None:  # pragma: no cover - PostgreSQL always returns one aggregate row
        raise RetrievalMigrationError("could not identify retrieval database target")
    address = row["server_address"]
    if address is None:
        # Local socket clusters have no inet address.  The connection's resolved host
        # distinguishes two clusters with the same database name.
        address = conn.info.host or None
    return row["database_name"], address, row["server_port"] or conn.info.port


def _assert_migration_target(conn: Connection[Any]) -> None:
    posture = conn.execute(
        """SELECT current_user AS principal,
                  pg_get_userbyid(datdba) AS database_owner,
                  has_database_privilege(current_user, current_database(), 'CREATE') AS can_create,
                  to_regclass('public.schema_migrations') IS NOT NULL AS primary_ledger,
                  to_regclass('public.household') IS NOT NULL AS primary_household
             FROM pg_database
            WHERE datname=current_database()"""
    ).fetchone()
    if posture is None:  # pragma: no cover - current_database() always matches one row
        raise RetrievalMigrationError("could not inspect retrieval migration authority")
    if posture["principal"] != posture["database_owner"] or not posture["can_create"]:
        raise RetrievalMigrationError(
            "retrieval migrations require the dedicated database-owner migration authority"
        )
    if posture["primary_ledger"] or posture["primary_household"]:
        raise RetrievalMigrationError(
            "refusing retrieval migration against a primary application database"
        )

    schema = conn.execute(
        "SELECT to_regnamespace(%s) IS NOT NULL AS exists", (SCHEMA_NAME,)
    ).fetchone()
    if schema is None:  # pragma: no cover - PostgreSQL always returns one scalar row
        raise RetrievalMigrationError("could not inspect retrieval schema")
    if not schema["exists"]:
        return
    relations = {
        row["relname"]
        for row in conn.execute(
            """SELECT c.relname
                 FROM pg_class c
                 JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m','S','f')""",
            (SCHEMA_NAME,),
        )
    }
    # An interrupted first attempt may have created only the stream ledger.  Any other
    # unmarked pre-existing retrieval schema is foreign and must not be captured.
    if relations - {"schema_migrations"} and "schema_marker" not in relations:
        raise RetrievalMigrationError("refusing unmarked pre-existing retrieval schema")
    if "schema_marker" in relations:
        marker = conn.execute(
            "SELECT marker FROM retrieval.schema_marker WHERE singleton"
        ).fetchone()
        if marker is None or marker["marker"] != SCHEMA_MARKER:
            raise RetrievalMigrationError("retrieval schema marker is missing or incorrect")


_BOOTSTRAP = """
CREATE SCHEMA IF NOT EXISTS retrieval;
CREATE TABLE IF NOT EXISTS retrieval.schema_migrations (
    version     TEXT PRIMARY KEY,
    checksum    CHAR(64) NOT NULL CHECK (checksum ~ '^[0-9a-f]{64}$'),
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    applied_by  TEXT NOT NULL DEFAULT current_user
)
"""


def applied_versions(conn: Connection[Any]) -> dict[str, str]:
    """Return applied versions and refuse edits to migration files already recorded."""
    conn.execute(_BOOTSTRAP)
    with conn.cursor(row_factory=tuple_row) as cur:
        applied: dict[str, str] = dict(
            cur.execute(
                "SELECT version, btrim(checksum) FROM retrieval.schema_migrations"
            ).fetchall()
        )
    available = {migration.version: migration for migration in discover()}
    for version, checksum in applied.items():
        migration = available.get(version)
        if migration is not None and migration.checksum != checksum:
            raise RetrievalMigrationError(
                f"retrieval migration {version} checksum differs from its applied record"
            )
    return applied


@contextmanager
def migration_lock(conn: Connection[Any]) -> Iterator[None]:
    conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
    try:
        yield
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))


def apply_migrations(conn: Connection[Any]) -> list[str]:
    """Apply the dedicated stream once; a second call is an audited no-op."""
    _assert_migration_target(conn)
    with migration_lock(conn):
        applied = applied_versions(conn)
        newly: list[str] = []
        for migration in discover():
            if migration.version in applied:
                continue
            with conn.transaction():
                conn.execute(migration.sql)  # type: ignore[arg-type]
                conn.execute(
                    """INSERT INTO retrieval.schema_migrations
                           (version, checksum) VALUES (%s, %s)""",
                    (migration.version, migration.checksum),
                )
            newly.append(migration.version)
        marker = conn.execute(
            "SELECT marker FROM retrieval.schema_marker WHERE singleton"
        ).fetchone()
        if marker is None or marker["marker"] != SCHEMA_MARKER:
            raise RetrievalMigrationError("retrieval migration left no valid schema marker")
        return newly


def schema_state(conn: Connection[Any]) -> tuple[str | None, list[RetrievalMigration]]:
    """Read retrieval marker/ledger state without granting runtime DDL."""
    marker_relation = conn.execute(
        "SELECT to_regclass('retrieval.schema_marker') AS marker"
    ).fetchone()
    if marker_relation is None:  # pragma: no cover - PostgreSQL always returns one scalar row
        raise RetrievalMigrationError("could not inspect retrieval schema marker")
    if marker_relation["marker"] is None:
        return None, discover()
    marker = conn.execute("SELECT marker FROM retrieval.schema_marker WHERE singleton").fetchone()
    if marker is None or marker["marker"] != SCHEMA_MARKER:
        raise RetrievalMigrationError("retrieval schema marker is missing or incorrect")
    with conn.cursor(row_factory=tuple_row) as cur:
        applied = {row[0] for row in cur.execute("SELECT version FROM retrieval.schema_migrations")}
    migrations = discover()
    version = max(applied) if applied else None
    return version, [migration for migration in migrations if migration.version not in applied]


def migrate_database(
    runtime_dsn: str | None = None,
    *,
    migrate_dsn: str | None = None,
) -> list[str]:
    """Migrate only when the dedicated runtime and DDL DSNs name the same target."""
    runtime_target = resolve_dsn(runtime_dsn)
    migration_target = resolve_migrate_dsn(migrate_dsn)
    with (
        psycopg.connect(runtime_target, autocommit=True, row_factory=dict_row) as runtime,
        psycopg.connect(migration_target, autocommit=True, row_factory=dict_row) as migration,
    ):
        runtime.execute("SET TIME ZONE 'UTC'")
        migration.execute("SET TIME ZONE 'UTC'")
        if _database_target_identity(runtime) != _database_target_identity(migration):
            raise RetrievalMigrationError(
                "retrieval runtime and migration DSNs must target the same database"
            )
        newly = apply_migrations(migration)
        version, pending = schema_state(runtime)
        if pending:
            raise RetrievalMigrationError(
                f"retrieval migration authority left {len(pending)} pending migration(s) "
                f"at {version or 'no version'}"
            )
        return newly


__all__ = [
    "BASELINE_VERSION",
    "DSN_ENV_VAR",
    "MIGRATIONS_DIR",
    "MIGRATE_DSN_ENV_VAR",
    "MIGRATION_LOCK_KEY",
    "SCHEMA_MARKER",
    "SCHEMA_NAME",
    "RetrievalMigration",
    "RetrievalMigrationError",
    "applied_versions",
    "apply_migrations",
    "discover",
    "migrate_database",
    "migration_lock",
    "resolve_dsn",
    "resolve_migrate_dsn",
    "schema_state",
]
