"""Read-only profile-to-ResearchSeed source for retrieval planning (issue #465 O1).

This is intentionally not a ``PostgresStore`` facade.  It owns one read-only connection,
proves that the principal has SELECT and no mutation authority on the three source tables,
opens a repeatable-read/read-only transaction, and projects each row immediately into the
closed six-field :class:`mip_contracts.research.ResearchSeed`.  No broader profile, person,
household, fact, snapshot, audit writer, or retrieval-result surface leaves this module.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

import psycopg
from psycopg.rows import dict_row

from mip_contracts.ids import ProfileId
from mip_contracts.research import ResearchSeed

from .errors import StoreNotConfigured


def _resolve_primary_read_dsn(dsn: str | None = None) -> str:
    """Resolve only the planning reader's DSN without importing the writer facade."""
    resolved = dsn or os.environ.get("MIP_PG_DSN")
    if not resolved:
        raise StoreNotConfigured("MIP_PG_DSN is required")
    return resolved


_SOURCE_RELATIONS: tuple[str, ...] = (
    "public.person_profile",
    "public.person",
    "public.household",
)


class PostgresReadOnlyResearchSeedSource:
    """The production O1 authority: one narrow, verified read-only source session."""

    def __init__(self, connection: psycopg.Connection[dict[str, object]]) -> None:
        self._connection = connection

    @classmethod
    def connect(cls, dsn: str | None = None) -> PostgresReadOnlyResearchSeedSource:
        connection = psycopg.connect(
            _resolve_primary_read_dsn(dsn), autocommit=True, row_factory=dict_row
        )
        try:
            connection.execute("SET TIME ZONE 'UTC'")
            connection.execute("SET default_transaction_read_only = on")
            source = cls(connection)
            source.require_read_only_authority()
            return source
        except BaseException:
            connection.close()
            raise

    def require_read_only_authority(self) -> None:
        """Fail closed unless both the session and inherited DB grants are read-only."""
        setting = self._connection.execute("SHOW default_transaction_read_only").fetchone()
        if setting is None or str(next(iter(setting.values()))).lower() != "on":
            raise StoreNotConfigured(
                "retrieval planning source must enforce default_transaction_read_only=on"
            )
        posture = self._connection.execute(
            """SELECT r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication,
                      r.rolbypassrls
                 FROM pg_catalog.pg_roles AS r
                WHERE r.rolname = current_user"""
        ).fetchone()
        if posture is None or any(bool(value) for value in posture.values()):
            raise StoreNotConfigured(
                "retrieval planning requires an unprivileged read-only source principal"
            )
        for relation in _SOURCE_RELATIONS:
            privilege = self._connection.execute(
                """SELECT has_table_privilege(current_user, %s, 'SELECT') AS can_read,
                          (has_table_privilege(current_user, %s, 'INSERT') OR
                           has_table_privilege(current_user, %s, 'UPDATE') OR
                           has_table_privilege(current_user, %s, 'DELETE') OR
                           has_table_privilege(current_user, %s, 'TRUNCATE') OR
                           has_table_privilege(current_user, %s, 'REFERENCES') OR
                           has_table_privilege(current_user, %s, 'TRIGGER') OR
                           has_any_column_privilege(current_user, %s, 'INSERT') OR
                           has_any_column_privilege(current_user, %s, 'UPDATE') OR
                           has_any_column_privilege(current_user, %s, 'REFERENCES')) AS can_mutate,
                          pg_catalog.pg_has_role(
                              current_user, c.relowner, 'MEMBER'
                          ) AS owns_relation
                     FROM pg_catalog.pg_class AS c
                    WHERE c.oid = to_regclass(%s)""",
                (
                    relation,
                    relation,
                    relation,
                    relation,
                    relation,
                    relation,
                    relation,
                    relation,
                    relation,
                    relation,
                    relation,
                ),
            ).fetchone()
            if privilege is None or not bool(privilege["can_read"]):
                raise StoreNotConfigured(
                    "retrieval planning source principal lacks required profile SELECT authority"
                )
            if bool(privilege["can_mutate"]) or bool(privilege["owns_relation"]):
                raise StoreNotConfigured(
                    "retrieval planning source principal has prohibited profile mutation authority"
                )

    def read_research_seeds(
        self, profile_ids: tuple[ProfileId, ...]
    ) -> Mapping[ProfileId, ResearchSeed]:
        """Read only the columns needed to construct the six closed outbound fields."""
        self.require_read_only_authority()
        if not profile_ids or len(profile_ids) != len(set(profile_ids)):
            raise ValueError("retrieval planning requires unique profile IDs")
        ordered = tuple(sorted(profile_ids, key=str))
        if profile_ids != ordered:
            raise ValueError("retrieval planning profile IDs must be in deterministic order")
        with self._connection.transaction():
            self._connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            transaction = self._connection.execute("SHOW transaction_read_only").fetchone()
            if transaction is None or str(next(iter(transaction.values()))).lower() != "on":
                raise StoreNotConfigured("retrieval planning source transaction is not read-only")
            rows = self._connection.execute(
                """SELECT pp.profile_id, pp.display_name, h.municipality, p.age_band
                     FROM public.person_profile AS pp
                     JOIN public.household AS h ON h.household_id = pp.household_id
                     JOIN public.person AS p
                       ON p.household_id = pp.household_id AND p.person_id = pp.person_id
                    WHERE pp.profile_id = ANY(%s)
                    ORDER BY pp.profile_id""",
                ([str(profile_id) for profile_id in profile_ids],),
            ).fetchall()
        seeds = {
            ProfileId(str(row["profile_id"])): ResearchSeed(
                name=str(row["display_name"]),
                spouse_name=None,
                municipality=str(row["municipality"] or ""),
                age_band=str(row["age_band"] or "unknown"),
                occupation_hint=None,
                disambiguators=(),
            )
            for row in rows
        }
        missing = tuple(profile_id for profile_id in profile_ids if profile_id not in seeds)
        if missing:
            raise ValueError(
                f"read-only profile source could not resolve {len(missing)} requested profile ID(s)"
            )
        return seeds

    def close(self) -> None:
        self._connection.close()


def open_read_only_research_seed_source(
    dsn: str | None = None,
) -> PostgresReadOnlyResearchSeedSource:
    """Entry point used by ``mip retrieval plan``; never migrates or opens a writer."""
    return PostgresReadOnlyResearchSeedSource.connect(dsn)


__all__ = [
    "PostgresReadOnlyResearchSeedSource",
    "open_read_only_research_seed_source",
]
