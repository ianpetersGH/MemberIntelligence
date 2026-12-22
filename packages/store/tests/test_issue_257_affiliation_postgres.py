"""PostgreSQL parity and database-bound rails for issue #257 S4."""

from __future__ import annotations

import pytest
from psycopg.types.json import Jsonb

from mip_contracts.testing.conformance.affiliation import (
    AFFILIATION_STORE_CHECKS,
    commit,
    path_for,
    seed_conformance_households,
)
from mip_contracts.testing.memory_store import InMemoryStore


@pytest.mark.parametrize("check", AFFILIATION_STORE_CHECKS, ids=lambda check: check.__name__)
def test_memory_affiliation_store_passes_the_shared_conformance_suite(check) -> None:
    check(InMemoryStore())


@pytest.mark.parametrize("check", AFFILIATION_STORE_CHECKS, ids=lambda check: check.__name__)
def test_postgres_affiliation_store_passes_the_shared_conformance_suite(pg_store, check) -> None:
    check(pg_store)


def test_path_json_cannot_smuggle_a_relationship_type_below_the_model(pg_store) -> None:
    """The database CHECK holds when raw SQL bypasses S1's extra=forbid model rail."""

    seed_conformance_households(pg_store)
    committed = path_for()
    commit(pg_store, [committed], version="affiliation-rebuild-1")
    forged = committed.model_dump(mode="json")
    forged["path_id"] = "affiliation-path-" + "d" * 64
    forged["relationship_type"] = "colleague"

    with pytest.raises(Exception, match="affiliation_path_path_json_check"):
        pg_store._conn.execute(
            """INSERT INTO affiliation_path(
                   path_id,subject_person,subject_household,counterpart_person,
                   counterpart_household,organization_kind,canonical_organization_key,
                   overlap,edge_ids,rule_version,rebuild_version,path_json)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                forged["path_id"],
                forged["subject_person_id"],
                forged["subject_household_id"],
                forged["counterpart_person_id"],
                forged["counterpart_household_id"],
                forged["organization_kind"],
                forged["canonical_organization_key"],
                forged["overlap"],
                Jsonb(forged["edge_ids"]),
                forged["rule_version"],
                forged["rebuild_version"],
                Jsonb(forged),
            ),
        )
    pg_store._conn.rollback()


def test_path_households_are_real_foreign_keys(pg_store) -> None:
    seed_conformance_households(pg_store)
    committed = path_for()
    commit(pg_store, [committed], version="affiliation-rebuild-1")
    forged = committed.model_dump(mode="json")
    forged["path_id"] = "affiliation-path-" + "e" * 64
    forged["subject_household_id"] = "missing-household"

    with pytest.raises(Exception, match="affiliation_path_subject_household_fkey"):
        pg_store._conn.execute(
            """INSERT INTO affiliation_path(
                   path_id,subject_person,subject_household,counterpart_person,
                   counterpart_household,organization_kind,canonical_organization_key,
                   overlap,edge_ids,rule_version,rebuild_version,path_json)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                forged["path_id"],
                forged["subject_person_id"],
                forged["subject_household_id"],
                forged["counterpart_person_id"],
                forged["counterpart_household_id"],
                forged["organization_kind"],
                forged["canonical_organization_key"],
                forged["overlap"],
                Jsonb(forged["edge_ids"]),
                forged["rule_version"],
                forged["rebuild_version"],
                Jsonb(forged),
            ),
        )
    pg_store._conn.rollback()
