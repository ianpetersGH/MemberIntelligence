"""Read-only identity and authority preflight for the retrieval evaluation database.

Only D1's dedicated ``MIP_RETRIEVAL_PG_DSN`` resolver is reachable here.  The
primary store/DSN and every retrieval write API are intentionally absent.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .retrieval_migrations import (
    BASELINE_VERSION,
    SCHEMA_MARKER,
    discover,
    resolve_dsn,
)
from .retrieval_postgres import PostgresRetrievalStore


class RetrievalEnvironmentPreflightError(RuntimeError):
    """The dedicated evaluation database did not match its sealed deployment identity."""


@dataclass(frozen=True)
class RetrievalEnvironmentIdentity:
    """Non-secret identity evidence returned after every fail-closed check passes."""

    database_name: str
    cluster_fingerprint: str
    runtime_role: str
    schema_marker: str
    schema_version: str


def cluster_fingerprint(*, address: str, port: int) -> str:
    """Hash the resolved PostgreSQL cluster endpoint without exposing its address."""

    if not address.strip() or not 0 < port <= 65535:
        raise ValueError("invalid PostgreSQL cluster endpoint")
    payload = f"mip-retrieval-cluster-v1\0{address.strip()}\0{port}".encode()
    return hashlib.sha256(payload).hexdigest()


def _target_row(connection: psycopg.Connection[Any]) -> dict[str, Any]:
    row = connection.execute(
        """SELECT current_database() AS database_name,
                  current_user AS runtime_role,
                  inet_server_addr()::text AS server_address,
                  inet_server_port() AS server_port,
                  to_regclass('public.schema_migrations') IS NOT NULL AS primary_ledger,
                  to_regclass('public.household') IS NOT NULL AS primary_household,
                  marker.marker AS schema_marker
             FROM retrieval.schema_marker AS marker
            WHERE marker.singleton"""
    ).fetchone()
    if row is None:
        raise RetrievalEnvironmentPreflightError(
            "retrieval evaluation schema identity is unavailable"
        )
    return dict(row)


def preflight_retrieval_environment(
    *,
    expected_database_name: str,
    expected_cluster_fingerprint: str,
    expected_runtime_role: str,
) -> RetrievalEnvironmentIdentity:
    """Prove the dedicated target, cluster, role, privileges, marker, and ledger.

    Error messages are intentionally static and contain no DSN, host, port, database
    credentials, or exception text.
    """

    if not expected_database_name.strip() or not expected_runtime_role.strip():
        raise RetrievalEnvironmentPreflightError(
            "retrieval evaluation identity expectations are incomplete"
        )
    if len(expected_cluster_fingerprint) != 64 or any(
        character not in "0123456789abcdef" for character in expected_cluster_fingerprint
    ):
        raise RetrievalEnvironmentPreflightError(
            "retrieval evaluation cluster fingerprint expectation is invalid"
        )
    try:
        connection = psycopg.connect(resolve_dsn(), autocommit=True, row_factory=dict_row)
    except Exception as exc:
        raise RetrievalEnvironmentPreflightError(
            "dedicated retrieval evaluation database is unavailable"
        ) from exc
    try:
        # O2 only inspects deployment evidence.  The O3 runtime role can write its
        # own ledger later, so make this particular session read-only before any
        # inspection to ensure a future preflight edit cannot gain write authority.
        connection.execute("SET default_transaction_read_only = on")
        connection.execute("SET TIME ZONE 'UTC'")
        row = _target_row(connection)
        address = row["server_address"] or connection.info.host
        port = row["server_port"] or connection.info.port
        observed_fingerprint = cluster_fingerprint(address=str(address), port=int(port))
        if row["database_name"] != expected_database_name.strip():
            raise RetrievalEnvironmentPreflightError(
                "retrieval evaluation database name does not match the deployment seal"
            )
        if observed_fingerprint != expected_cluster_fingerprint:
            raise RetrievalEnvironmentPreflightError(
                "retrieval evaluation cluster fingerprint does not match the deployment seal"
            )
        if row["runtime_role"] != expected_runtime_role.strip():
            raise RetrievalEnvironmentPreflightError(
                "retrieval evaluation runtime role does not match the deployment seal"
            )
        if row["primary_ledger"] or row["primary_household"]:
            raise RetrievalEnvironmentPreflightError(
                "retrieval evaluation target contains primary application schema markers"
            )
        if row["schema_marker"] != SCHEMA_MARKER:
            raise RetrievalEnvironmentPreflightError(
                "retrieval evaluation schema marker is missing or incorrect"
            )
        # Consume D2/D3's exact least-privilege assertion. It is read-only and opens
        # no store object or writer; O2 cannot append a batch, intent, event, or result.
        PostgresRetrievalStore._assert_runtime_posture(connection)

        migrations = discover()
        expected = {migration.version: migration.checksum for migration in migrations}
        applied = {
            str(item["version"]): str(item["checksum"]).strip()
            for item in connection.execute(
                "SELECT version, checksum FROM retrieval.schema_migrations"
            )
        }
        if not migrations or applied != expected or BASELINE_VERSION not in applied:
            raise RetrievalEnvironmentPreflightError(
                "retrieval evaluation schema version or checksum is not current"
            )
        return RetrievalEnvironmentIdentity(
            database_name=str(row["database_name"]),
            cluster_fingerprint=observed_fingerprint,
            runtime_role=str(row["runtime_role"]),
            schema_marker=SCHEMA_MARKER,
            schema_version=migrations[-1].version,
        )
    except RetrievalEnvironmentPreflightError:
        raise
    except Exception as exc:
        raise RetrievalEnvironmentPreflightError(
            "retrieval evaluation environment preflight failed"
        ) from exc
    finally:
        connection.close()


__all__ = [
    "RetrievalEnvironmentIdentity",
    "RetrievalEnvironmentPreflightError",
    "cluster_fingerprint",
    "preflight_retrieval_environment",
]
