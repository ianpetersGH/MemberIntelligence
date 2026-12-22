"""O1's explicit read-only profile-source authority and six-field narrowing."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import ResearchSeed
from mip_store.errors import StoreNotConfigured
from mip_store.retrieval_profile_source import PostgresReadOnlyResearchSeedSource


class _Result:
    def __init__(self, *, one: dict[str, object] | None = None, all_: list[dict] | None = None):  # type: ignore[type-arg]
        self._one = one
        self._all = all_ or []

    def fetchone(self) -> dict[str, object] | None:
        return self._one

    def fetchall(self) -> list[dict]:  # type: ignore[type-arg]
        return self._all


class _Connection:
    def __init__(
        self,
        *,
        default_read_only: bool = True,
        transaction_read_only: bool = True,
        can_mutate: bool = False,
    ) -> None:
        self.default_read_only = default_read_only
        self.transaction_read_only = transaction_read_only
        self.can_mutate = can_mutate
        self.statements: list[str] = []
        self.closed = False

    def execute(self, sql: str, params: object = None) -> _Result:
        del params
        normalized = " ".join(sql.split())
        self.statements.append(normalized)
        if normalized == "SHOW default_transaction_read_only":
            return _Result(
                one={"default_transaction_read_only": "on" if self.default_read_only else "off"}
            )
        if "FROM pg_catalog.pg_roles" in normalized:
            return _Result(
                one={
                    "rolsuper": False,
                    "rolcreatedb": False,
                    "rolcreaterole": False,
                    "rolreplication": False,
                    "rolbypassrls": False,
                }
            )
        if "has_table_privilege" in normalized:
            return _Result(
                one={"can_read": True, "can_mutate": self.can_mutate, "owns_relation": False}
            )
        if normalized == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY":
            return _Result()
        if normalized == "SHOW transaction_read_only":
            return _Result(
                one={"transaction_read_only": "on" if self.transaction_read_only else "off"}
            )
        if normalized.startswith("SELECT pp.profile_id"):
            return _Result(
                all_=[
                    {
                        "profile_id": "profile-a",
                        "display_name": "Ada North",
                        "municipality": "Alderbrook, NY",
                        "age_band": "40s",
                    }
                ]
            )
        raise AssertionError(f"unexpected SQL: {normalized}")

    def transaction(self) -> Any:
        return nullcontext()

    def close(self) -> None:
        self.closed = True


def _source(connection: _Connection) -> PostgresReadOnlyResearchSeedSource:
    return PostgresReadOnlyResearchSeedSource(connection)  # type: ignore[arg-type]


def test_source_proves_authority_and_returns_only_research_seed() -> None:
    connection = _Connection()
    source = _source(connection)
    seeds = source.read_research_seeds((ProfileId("profile-a"),))

    assert seeds == {
        ProfileId("profile-a"): ResearchSeed(
            name="Ada North",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint=None,
            disambiguators=(),
        )
    }
    assert not any(
        term in " ".join(connection.statements).lower()
        for term in (" insert ", " update ", " delete ", "fact", "slot", "retrieval_result")
    )
    assert "SHOW transaction_read_only" in connection.statements
    assert "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY" in connection.statements


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"default_read_only": False}, "default_transaction_read_only"),
        ({"can_mutate": True}, "prohibited profile mutation authority"),
        ({"transaction_read_only": False}, "transaction is not read-only"),
    ],
)
def test_source_fails_closed_when_authority_is_not_read_only(
    kwargs: dict[str, bool], message: str
) -> None:
    source = _source(_Connection(**kwargs))
    with pytest.raises(StoreNotConfigured, match=message):
        source.read_research_seeds((ProfileId("profile-a"),))


def test_source_refuses_missing_duplicate_or_unordered_profiles() -> None:
    source = _source(_Connection())
    with pytest.raises(ValueError, match="unique"):
        source.read_research_seeds(())
    with pytest.raises(ValueError, match="unique"):
        source.read_research_seeds((ProfileId("profile-a"), ProfileId("profile-a")))
    with pytest.raises(ValueError, match="deterministic order"):
        source.read_research_seeds((ProfileId("profile-b"), ProfileId("profile-a")))
    with pytest.raises(ValueError, match=r"could not resolve 1 requested") as error:
        source.read_research_seeds((ProfileId("profile-secret-name"),))
    assert "profile-secret-name" not in str(error.value)


def test_source_public_surface_contains_no_writer_or_broad_store_reader() -> None:
    public = {name for name in dir(PostgresReadOnlyResearchSeedSource) if not name.startswith("_")}
    assert public == {"close", "connect", "read_research_seeds", "require_read_only_authority"}


def test_postgres_source_uses_a_select_only_principal_and_writes_no_audit(
    dsn: str, pg_store: Any, destructive_postgres_guard
) -> None:
    household = HouseholdId("household-o1-read-only")
    person = PersonId("person-o1-read-only")
    profile = ProfileId("profile-o1-read-only")
    pg_store.create_household(
        household,
        "O1 Source Household",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Ada North",
                kind=PersonKind.candidate,
                age_band="40s",
            )
        ],
        municipality="Alderbrook, NY",
    )
    pg_store.instantiate_profile(
        PersonProfile(
            profile_id=profile,
            household_id=household,
            person_id=person,
            display_name="Ada North",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="patron_crm:o1",
            instantiated_at=datetime(2026, 8, 30, tzinfo=UTC),
        )
    )
    before_audit = pg_store._fetchone("SELECT count(*) AS n FROM audit")["n"]

    suffix = uuid4().hex[:10]
    login = f"o1_profile_reader_{suffix}"
    password = f"o1-{suffix}"
    admin = psycopg.connect(dsn, autocommit=True)
    source = None
    role_created = False
    try:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(login), sql.Literal(password)
            ),
            scope="primary",
            family="create-role",
        )
        role_created = True
        admin.execute(
            sql.SQL(
                "GRANT USAGE ON SCHEMA public TO {}; "
                "GRANT SELECT ON public.person_profile, public.person, public.household TO {}"
            ).format(sql.Identifier(login), sql.Identifier(login))
        )
        reader_dsn = psycopg.conninfo.make_conninfo(dsn, user=login, password=password)
        source = PostgresReadOnlyResearchSeedSource.connect(reader_dsn)
        assert source.read_research_seeds((profile,))[profile] == ResearchSeed(
            name="Ada North",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint=None,
            disambiguators=(),
        )
        assert pg_store._fetchone("SELECT count(*) AS n FROM audit")["n"] == before_audit

        control = psycopg.connect(reader_dsn, autocommit=True)
        try:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                control.execute(
                    "UPDATE public.person_profile SET display_name=display_name WHERE false"
                )
        finally:
            control.close()
    finally:
        if source is not None:
            source.close()
        if role_created:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(login)))
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP ROLE {}").format(sql.Identifier(login)),
                scope="primary",
                family="drop-role",
            )
        admin.close()
