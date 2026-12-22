"""Two-database safety proof for the retrieval promotion bridge.

Run only through ``scripts/test-bridge-postgres.sh``.  The test deliberately exercises no
provider and no local/live database; the script creates both reserved throwaway targets and
passes both destructive-test acknowledgements inline.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet
from psycopg import sql
from psycopg.rows import dict_row

from mip_contracts.domain import Person
from mip_contracts.enums import CallSite, IdentityStatus, PersonKind, ReviewState, RunOutcome
from mip_contracts.ids import (
    HouseholdId,
    ModelRef,
    PersonId,
    ProfileId,
    RetrievalBatchId,
    RetrievalCallEventId,
    RetrievalCallId,
    RetrievalResultId,
    RunId,
)
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchRunRecord, ResearchSeed
from mip_contracts.retrieval import (
    AdmittedRetrievalResult,
    DateBasis,
    RetrievalArtifactReference,
    RetrievalArtifactRole,
    RetrievalBatch,
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalEventOutcome,
    RetrievalUsage,
    RetrievedSource,
    retrieval_request_checksum,
)
from mip_contracts.retrieval_retention import RETRIEVAL_ADMITTED_NAMESPACE
from mip_ingest.vault import Vault
from mip_orchestrator.retrieval_promotion import promote_retrieval_batch
from mip_research.retrieval_request import build_person_research_request
from mip_store.postgres import PostgresStore
from mip_store.retrieval_migrations import migrate_database
from mip_store.retrieval_postgres import (
    PostgresRetrievalStore,
    harden_retrieval_runtime_grants,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.retrieval_postgres,
]

_RETRIEVAL_TEST_NAME = re.compile(r"mip_retrieval_test(?:_[a-z0-9_]+)?\Z")
_NOW = datetime(2026, 9, 3, 18, 0, tzinfo=UTC)


_RETRIEVAL_DSN_SKIP_REASON = (
    "no retrieval postgres dsn: run scripts/test-retrieval-postgres.sh or set mip_retrieval_pg_dsn"
)


def _retrieval_owner_dsn() -> str:
    dsn = os.environ.get("MIP_RETRIEVAL_PG_DSN", "")
    acknowledged = os.environ.get("MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE", "")
    if not dsn:
        pytest.skip(_RETRIEVAL_DSN_SKIP_REASON)
    if _RETRIEVAL_TEST_NAME.fullmatch(acknowledged) is None:
        raise pytest.UsageError(
            "bridge retrieval database must be explicitly acknowledged as "
            "mip_retrieval_test or mip_retrieval_test_*"
        )
    parsed = psycopg.conninfo.conninfo_to_dict(dsn)
    if parsed.get("dbname") != acknowledged:
        raise pytest.UsageError("bridge retrieval DSN does not match its test acknowledgement")
    return dsn


@pytest.fixture()
def retrieval_database(
    tmp_path: Path,
    destructive_postgres_guard,
) -> Iterator[tuple[PostgresRetrievalStore, PostgresRetrievalStore, Vault]]:
    owner_dsn = _retrieval_owner_dsn()
    migration_dsn = os.environ.get("MIP_RETRIEVAL_PG_MIGRATE_DSN") or owner_dsn
    destructive_postgres_guard.migrate(
        owner_dsn,
        migration_dsn,
        lambda: migrate_database(owner_dsn, migrate_dsn=migration_dsn),
        scope="retrieval",
    )
    suffix = uuid4().hex[:10]
    login = f"retrieval_bridge_{suffix}"
    password = f"retrieval-bridge-{suffix}"
    owner = psycopg.connect(owner_dsn, autocommit=True, row_factory=dict_row)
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
    writer = PostgresRetrievalStore.connect(runtime_dsn)
    reader: PostgresRetrievalStore | None = None
    vault = Vault(tmp_path / "retrieval-vault", key=Fernet.generate_key())
    try:
        reader = PostgresRetrievalStore.connect_read_only(runtime_dsn)
        yield writer, reader, vault
    finally:
        if reader is not None:
            reader.close()
        writer.close()
        destructive_postgres_guard.execute(
            owner,
            sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login)),
            scope="retrieval",
            family="drop-role",
        )
        owner.close()


@pytest.fixture()
def bridge_primary_store(
    destructive_postgres_guard,
) -> Iterator[PostgresStore]:
    dsn = os.environ.get("MIP_PG_DSN")
    if not dsn:
        pytest.skip(_RETRIEVAL_DSN_SKIP_REASON)
    migrate_dsn = os.environ.get("MIP_PG_MIGRATE_DSN") or dsn
    store = destructive_postgres_guard.migrate(
        dsn,
        migrate_dsn,
        lambda: PostgresStore.connect(dsn, migrate=True, migrate_dsn=migrate_dsn),
        scope="primary",
    )
    destructive_postgres_guard.execute(
        store._conn,
        "TRUNCATE TABLE household, person, person_profile, profile_research_anchor, "
        "research_run, research_claim, retrieval_promotion CASCADE",
        scope="primary",
        family="truncate",
    )
    try:
        yield store
    finally:
        store.close()


def test_bridge_targets_are_distinct_and_retrieval_snapshot_is_database_enforced_read_only(
    retrieval_database: tuple[PostgresRetrievalStore, PostgresRetrievalStore, Vault],
    bridge_primary_store: PostgresStore,
) -> None:
    _writer, retrieval_reader, _vault = retrieval_database
    primary_database = bridge_primary_store._conn.execute("SELECT current_database()").fetchone()
    retrieval_name = retrieval_reader._conn.execute("SELECT current_database()").fetchone()
    assert primary_database is not None and retrieval_name is not None
    assert next(iter(primary_database.values())) != next(iter(retrieval_name.values()))

    with (
        pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
        retrieval_reader.read_only_transaction(),
    ):
        setting = retrieval_reader._conn.execute("SHOW transaction_read_only").fetchone()
        assert setting is not None and next(iter(setting.values())) == "on"
        retrieval_reader._conn.execute(
            "INSERT INTO retrieval.retrieval_batch "
            "(batch_id,manifest_checksum,config_version,config_checksum,schema_version,"
            "schema_checksum,pricing_version,pricing_checksum,requested_ceiling,created_at) "
            "VALUES ('forbidden',repeat('a',64),'1',repeat('b',64),'1',repeat('c',64),"
            "'1',repeat('d',64),1,now())"
        )


def _output(
    *,
    identity_status: str,
    employer: str | None = None,
    version: str = "2",
) -> dict[str, Any]:
    confirmed = identity_status == "CONFIRMED"
    output: dict[str, Any] = {
        "identity_status": identity_status,
        "identity_anchors_used": ["name", "employer"] if confirmed else ["name"],
        "ambiguous_candidates": [] if confirmed else ["candidate one", "candidate two"],
        "claims": (
            [
                {
                    "category": "career",
                    "state": "CONFIRMED",
                    "claim": "Jordan Example founded Example Widgets.",
                    "source_url": "https://example.test/bio",
                    "source_date": "undated",
                    "confidence": "high",
                    "anchors": ["name", "employer"],
                    "slot": "business_owner",
                }
            ]
            if confirmed
            else []
        ),
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }
    if version == "2":
        output["resolved_anchors"] = (
            [
                {
                    "kind": "employer",
                    "value": employer,
                    "source_url": "https://example.test/bio",
                    "source_date": "undated",
                }
            ]
            if employer is not None
            else []
        )
    return output


def _seed_retrieval_matrix(store: PostgresRetrievalStore, vault: Vault) -> None:
    profiles = {
        "profile-agree": ("2", ("Example Widgets", "Example Widgets")),
        "profile-conflict": ("2", ("Example Widgets", "Other Widgets")),
        "profile-v1": ("1", ("Example Widgets", "Example Widgets")),
        "profile-ambiguous": ("2", (None, None)),
        "profile-failed": ("2", (None, None)),
    }
    total_calls = 2 * len(profiles)
    store.create_batch(
        RetrievalBatch(
            batch_id=RetrievalBatchId("batch-bridge-matrix"),
            manifest_checksum="a" * 64,
            config_version="1",
            config_checksum="b" * 64,
            pricing_version="1",
            pricing_checksum="c" * 64,
            schema_version="2",
            schema_checksum="d" * 64,
            requested_ceiling=total_calls,
            created_at=_NOW,
            sealed_at=_NOW,
            total_calls=total_calls,
        )
    )
    for profile_id, (version, employers) in profiles.items():
        for repeat_ordinal, employer in enumerate(employers, start=1):
            request = build_person_research_request(
                ResearchSeed(
                    name=f"Jordan {profile_id.removeprefix('profile-')}",
                    spouse_name=None,
                    municipality="Brackett, NY",
                    age_band="40s",
                    occupation_hint="Example Widgets",
                ),
                repeat_ordinal=repeat_ordinal,
                version=version,
            )
            call_id = RetrievalCallId(
                f"call-{profile_id.removeprefix('profile-')}-{repeat_ordinal}"
            )
            store.append_call_intent(
                RetrievalCallIntent(
                    call_id=call_id,
                    batch_id=RetrievalBatchId("batch-bridge-matrix"),
                    subject_ref=profile_id,
                    repeat_ordinal=repeat_ordinal,
                    provider_name="parallel",
                    mode=request.mode,
                    tier=request.tier,
                    request_checksum=retrieval_request_checksum(request),
                    idempotency_key=request.idempotency_key,
                    created_at=_NOW,
                ),
                request,
            )
            failed = profile_id == "profile-failed"
            for event in (
                RetrievalCallEvent(
                    event_id=RetrievalCallEventId(f"{call_id}:dispatch"),
                    call_id=call_id,
                    kind=RetrievalCallEventKind.dispatch,
                    occurred_at=_NOW + timedelta(microseconds=1),
                    provider_request_id=f"request-{call_id}",
                ),
                RetrievalCallEvent(
                    event_id=RetrievalCallEventId(f"{call_id}:terminal"),
                    call_id=call_id,
                    kind=RetrievalCallEventKind.terminal,
                    outcome=(
                        RetrievalEventOutcome.provider_failed
                        if failed
                        else RetrievalEventOutcome.ok
                    ),
                    occurred_at=_NOW + timedelta(microseconds=2),
                    provider_request_id=f"request-{call_id}",
                ),
            ):
                store.append_call_event(event)

            admitted: tuple[RetrievalArtifactReference, ...] = ()
            if not failed:
                ambiguous = profile_id == "profile-ambiguous"
                document = AdmittedRetrievalResult(
                    sources=(
                        RetrievedSource(
                            url="https://example.test/bio", date_basis=DateBasis.undated
                        ),
                    ),
                    structured_output=_output(
                        identity_status="AMBIGUOUS" if ambiguous else "CONFIRMED",
                        employer=employer,
                        version=version,
                    ),
                    usage=RetrievalUsage(computed_cost=Decimal("0.40")),
                )
                payload = document.model_dump_json().encode()
                digest = hashlib.sha256(payload).hexdigest()
                vault.store(
                    payload,
                    source_id=RETRIEVAL_ADMITTED_NAMESPACE,
                    filename=f"{digest[:12]}.enc",
                    at=datetime(1970, 1, 1, tzinfo=UTC),
                )
                admitted = (
                    RetrievalArtifactReference(
                        artifact_id=f"admitted-{call_id}-{digest[:12]}",
                        role=RetrievalArtifactRole.admitted,
                        checksum=digest,
                        byte_size=len(payload),
                    ),
                )
            store.record_result(
                RetrievalCallResult(
                    result_id=RetrievalResultId(f"result-{call_id}"),
                    call_id=call_id,
                    outcome=(
                        RetrievalCallStatus.failed if failed else RetrievalCallStatus.completed
                    ),
                    usage=RetrievalUsage(computed_cost=Decimal("0.40")),
                    admitted_artifacts=admitted,
                    provider_request_id=f"request-{call_id}",
                    recorded_at=_NOW + timedelta(microseconds=3),
                )
            )


def _seed_primary_profiles(store: Any) -> None:
    for profile_id in (
        "profile-agree",
        "profile-conflict",
        "profile-v1",
        "profile-ambiguous",
        "profile-failed",
    ):
        suffix = profile_id.removeprefix("profile-")
        household_id = HouseholdId(f"household-{suffix}")
        person_id = PersonId(f"person-{suffix}")
        typed_profile_id = ProfileId(profile_id)
        store.create_household(
            household_id,
            f"Household {suffix}",
            people=[
                Person(
                    person_id=person_id,
                    household_id=household_id,
                    full_name=f"Jordan {suffix}",
                    kind=PersonKind.member,
                )
            ],
        )
        store.instantiate_profile(
            PersonProfile(
                profile_id=typed_profile_id,
                household_id=household_id,
                person_id=person_id,
                display_name=f"Jordan {suffix}",
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref="bridge fixture",
                instantiated_at=_NOW - timedelta(days=30),
            )
        )
        store.record_profile_research_posture(
            str(typed_profile_id),
            ProfileResearchPosture.ambiguous,
            attempted_at=_NOW - timedelta(days=2),
            next_refresh_due_at=_NOW + timedelta(days=178),
        )
        store.persist(
            ResearchRunRecord(
                run_id=RunId(f"run-r2-{suffix}"),
                household_id=household_id,
                person_id=person_id,
                profile_id=typed_profile_id,
                call_site=CallSite.R2,
                prompt_version="12-v2.7",
                model=ModelRef("fixture/model"),
                identity_status=IdentityStatus.AMBIGUOUS,
                ambiguous_candidates=["candidate one", "candidate two"],
                outcome=RunOutcome.completed,
                review_state=ReviewState.passed,
                cache_key=f"{household_id}|profile:{typed_profile_id}|R2|fixture",
                completed_at=_NOW - timedelta(days=2),
            )
        )


def test_two_database_five_profile_matrix_promotes_atomically_and_idempotently(
    retrieval_database: tuple[PostgresRetrievalStore, PostgresRetrievalStore, Vault],
    bridge_primary_store: PostgresStore,
) -> None:
    writer, reader, vault = retrieval_database
    _seed_retrieval_matrix(writer, vault)
    _seed_primary_profiles(bridge_primary_store)

    result = promote_retrieval_batch(
        store=bridge_primary_store,
        retrieval_store=reader,
        retrieval_vault=vault,
        batch_id="batch-bridge-matrix",
        operator="bridge-test",
        decision_ref="issue-525",
        now=lambda: _NOW,
    )
    dispositions = {row.profile_id: row.disposition for row in result.profiles}
    assert dispositions == {
        "profile-agree": "anchored",
        "profile-ambiguous": "unconfirmed",
        "profile-conflict": "conflicting",
        "profile-failed": "unconfirmed",
        "profile-v1": "no_anchor",
    }
    assert len(result.rerun_batches) == 1
    assert [str(row.profile_id) for row in result.rerun_batches[0].profiles] == ["profile-agree"]
    assert all(
        bridge_primary_store.latest_profile_run(ProfileId(profile_id), CallSite.RETRIEVAL)
        is not None
        for profile_id in dispositions
    )
    agree = bridge_primary_store.latest_profile_run(ProfileId("profile-agree"), CallSite.RETRIEVAL)
    conflict = bridge_primary_store.latest_profile_run(
        ProfileId("profile-conflict"), CallSite.RETRIEVAL
    )
    assert agree is not None and len(agree.claims) == 1
    assert conflict is not None and len(conflict.claims) == 1

    replay = promote_retrieval_batch(
        store=bridge_primary_store,
        retrieval_store=reader,
        retrieval_vault=vault,
        batch_id="batch-bridge-matrix",
        operator="bridge-test",
        decision_ref="issue-525",
        now=lambda: _NOW + timedelta(hours=1),
    )
    assert replay.rerun_batches == ()
    assert replay.as_dict()["already_promoted"] == 5
    assert len(bridge_primary_store.retrieval_promotions_for_batch("batch-bridge-matrix")) == 5
