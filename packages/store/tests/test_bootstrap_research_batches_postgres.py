"""Postgres proof for Issue #369's immutable bootstrap batch/attempt ledger."""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.errors import RaiseException
from psycopg.rows import dict_row

from mip_contracts.bootstrap_research import (
    BootstrapAttemptOutcome,
    BootstrapResearchAttemptResult,
    BootstrapResearchBatch,
    BootstrapResearchBatchProfile,
)
from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_store import PostgresStore

NOW = datetime(2026, 8, 23, 20, tzinfo=UTC)


def _identity(pg_store):
    household = HouseholdId("bootstrap-batch-household")
    person = PersonId("bootstrap-batch-person")
    profile = ProfileId("bootstrap-batch-profile")
    pg_store.create_household(
        household,
        "Bootstrap Batch Test",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Test Member",
                kind=PersonKind.member,
            )
        ],
    )
    pg_store.instantiate_profile(
        PersonProfile(
            profile_id=profile,
            household_id=household,
            person_id=person,
            display_name="Test Member",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="roster:test",
            instantiated_at=NOW,
        )
    )
    return household, person, profile


def _batch(household, person, profile, *, suffix="a"):
    return BootstrapResearchBatch(
        batch_id=f"bootstrap-batch-{suffix * 24}",
        batch_checksum=suffix * 64,
        source_manifest_checksum="b" * 64,
        source_content_checksum="c" * 64,
        planned_by="operator@example.test",
        decision_ref="pilot-review:2026-08-23",
        profiles=(
            BootstrapResearchBatchProfile(
                ordinal=1,
                household_id=household,
                person_id=person,
                profile_id=profile,
            ),
        ),
    )


def test_batch_attempts_are_immutable_idempotent_and_explicitly_retried(pg_store) -> None:
    household, person, profile = _identity(pg_store)
    batch = _batch(household, person, profile)

    assert pg_store.register_bootstrap_research_batch(batch) == batch
    assert pg_store.register_bootstrap_research_batch(batch) == batch
    attempt = pg_store.start_bootstrap_research_attempt(batch.batch_id, profile, started_at=NOW)
    assert (
        pg_store.start_bootstrap_research_attempt(batch.batch_id, profile, started_at=NOW)
        == attempt
    )
    failed = BootstrapResearchAttemptResult(
        outcome=BootstrapAttemptOutcome.failed,
        marginal_spend="1.25",
        failure_type="RuntimeError",
        completed_at=NOW,
    )
    completed = pg_store.complete_bootstrap_research_attempt(attempt.attempt_id, failed)
    assert completed.result == failed
    assert pg_store.complete_bootstrap_research_attempt(attempt.attempt_id, failed) == completed
    assert (
        pg_store.start_bootstrap_research_attempt(batch.batch_id, profile, started_at=NOW)
        == completed
    )

    retry = pg_store.start_bootstrap_research_attempt(
        batch.batch_id, profile, started_at=NOW, retry_failed=True
    )
    assert retry.attempt_number == 2
    assert retry.attempt_id != attempt.attempt_id
    assert pg_store.bootstrap_research_attempts(batch.batch_id) == (completed, retry)
    assert pg_store.bootstrap_research_spend(since=NOW.replace(day=1, hour=0)) == {
        household: failed.marginal_spend
    }

    with pytest.raises(RaiseException, match="append-only"):
        pg_store._conn.execute(
            "UPDATE bootstrap_research_batch SET decision_ref='changed' WHERE batch_id=%s",
            (batch.batch_id,),
        )


def test_profile_can_belong_to_only_one_initial_batch(pg_store) -> None:
    household, person, profile = _identity(pg_store)
    pg_store.register_bootstrap_research_batch(_batch(household, person, profile, suffix="a"))

    with pytest.raises(ValueError, match="already belongs to an initial bootstrap research batch"):
        pg_store.register_bootstrap_research_batch(_batch(household, person, profile, suffix="d"))


def test_append_only_operator_role_can_register_batch_and_start_attempt(dsn, pg_store) -> None:
    """Runtime setup must not require UPDATE authority on immutable batch tables."""

    household, person, profile = _identity(pg_store)
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    connection.execute("SET ROLE operator")
    runtime = PostgresStore(connection)
    try:
        batch = _batch(household, person, profile)
        assert runtime.register_bootstrap_research_batch(batch) == batch
        assert runtime.register_bootstrap_research_batch(batch) == batch
        attempt = runtime.start_bootstrap_research_attempt(batch.batch_id, profile, started_at=NOW)
        assert attempt.attempt_number == 1
        assert (
            runtime.start_bootstrap_research_attempt(batch.batch_id, profile, started_at=NOW)
            == attempt
        )
        result = BootstrapResearchAttemptResult(
            outcome=BootstrapAttemptOutcome.failed,
            marginal_spend="0",
            failure_type="test_failure",
            completed_at=NOW,
        )
        completed = runtime.complete_bootstrap_research_attempt(attempt.attempt_id, result)
        assert completed.result == result
        assert runtime.complete_bootstrap_research_attempt(attempt.attempt_id, result) == completed
    finally:
        runtime.close()
