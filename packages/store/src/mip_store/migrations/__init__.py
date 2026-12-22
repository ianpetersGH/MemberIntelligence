"""Migrations — plain, numbered ``.sql`` files applied in filename order.

No migration framework. Tech §1's stack row asks for "a thin repository layer … no ORM
ceremony", and the same applies here: a migration is a file, the applied set is a table,
and ``apply_migrations`` is twenty lines anyone can audit. Adopting Alembic later is a
seam, not a rewrite.

Migrations are **not** idempotent internally (``CREATE TABLE`` means what it says); the
runner is, because it skips anything already recorded in ``schema_migrations``.

Idempotent is not the same as concurrency-safe. Two processes starting at the same moment
— two supervised workers after a deploy, two test subprocesses — would otherwise both read
the same "already applied" set and both try to apply the same file, or both race on the
``CREATE TABLE IF NOT EXISTS`` bootstrap, which Postgres resolves with a unique-violation
on ``pg_type`` rather than a no-op. ``apply_migrations`` therefore holds a session-level
advisory lock across the whole run: the second process waits and then finds nothing to do.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from psycopg import Connection

MIGRATIONS_DIR = Path(__file__).parent

#: Advisory-lock key for the migration runner. Arbitrary but fixed forever: every process
#: that migrates this database must name the same number to queue behind the same lock.
MIGRATION_LOCK_KEY = 7_264_051_198_360_411
BASELINE_VERSION = "0001_baseline"

#: The reset baseline contains ``call_log.research_run_id`` from its first instant. Per-run
#: spend reporting therefore uses the baseline application time as its durable cutover.
RESEARCH_CALL_ATTRIBUTION_VERSION = "0001_baseline"

_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS public.schema_migrations (
    version    TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


@dataclass(frozen=True)
class Migration:
    version: str
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")


def discover() -> list[Migration]:
    """Every migration on disk, in application order."""
    return [
        Migration(version=path.stem, path=path)
        for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.sql"))
    ]


def applied_versions(conn: Connection[Any]) -> set[str]:
    """The versions already recorded. Uses its own tuple-row cursor so the runner works
    whatever row factory the caller's connection carries."""
    from psycopg.rows import tuple_row

    conn.execute(_BOOTSTRAP)
    with conn.cursor(row_factory=tuple_row) as cur:
        return {row[0] for row in cur.execute("SELECT version FROM public.schema_migrations")}


@contextmanager
def migration_lock(conn: Connection[Any]) -> Iterator[None]:
    """Hold the migration advisory lock for the block, and always give it back.

    Session-level rather than transaction-level: the runner opens one transaction per
    migration, and the lock has to span all of them.
    """
    conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
    try:
        yield
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))


def apply_migrations(conn: Connection[Any]) -> list[str]:
    """Apply every migration not yet recorded. Returns the versions applied this call.

    Each migration runs inside its own transaction together with its ``schema_migrations``
    row, so a half-applied schema is not a state this system can reach. The whole run is
    serialised against other migrating processes by ``migration_lock``; the applied set is
    read *inside* that lock, so a waiter sees what the holder just did.
    """
    with migration_lock(conn):
        already = applied_versions(conn)
        available = discover()
        if (
            any(migration.version == BASELINE_VERSION for migration in available)
            and already
            and BASELINE_VERSION not in already
        ):
            raise RuntimeError(
                "pre-baseline schema cannot be upgraded in place; restore with the "
                "pre-baseline-reset tag or recreate the database from 0001_baseline"
            )
        newly: list[str] = []
        for migration in available:
            if migration.version in already:
                continue
            with conn.transaction():
                conn.execute(migration.sql)  # type: ignore[arg-type]
                conn.execute(
                    "INSERT INTO public.schema_migrations (version) VALUES (%s)",
                    (migration.version,),
                )
                # pg_dump deliberately clears search_path. Do not leak that session setting
                # into the application connection after applying the reset baseline.
                conn.execute('SET search_path TO "$user", public')
            newly.append(migration.version)
        return newly


def schema_state(conn: Connection[Any]) -> tuple[str | None, list[Migration]]:
    """Return the recorded schema version and migrations still pending.

    This is read-only. Runtime-role startup uses it when no migration DSN was supplied;
    it must never bootstrap ``schema_migrations`` or accidentally turn a capability check
    into DDL.
    """

    from psycopg.rows import tuple_row

    with conn.cursor(row_factory=tuple_row) as cur:
        exists = cur.execute(
            "SELECT to_regclass('public.schema_migrations') IS NOT NULL"
        ).fetchone()
        if not exists or not exists[0]:
            return None, discover()
        applied = {row[0] for row in cur.execute("SELECT version FROM public.schema_migrations")}
    migrations = discover()
    version = max(applied) if applied else None
    return version, [migration for migration in migrations if migration.version not in applied]


__all__ = [
    "MIGRATIONS_DIR",
    "MIGRATION_LOCK_KEY",
    "BASELINE_VERSION",
    "RESEARCH_CALL_ATTRIBUTION_VERSION",
    "Migration",
    "applied_versions",
    "apply_migrations",
    "discover",
    "migration_lock",
    "schema_state",
]
