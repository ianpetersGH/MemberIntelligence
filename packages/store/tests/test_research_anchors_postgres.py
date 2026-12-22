"""Postgres-specific tests for profile_research_anchor (issue #429 spec §5, §6, §13)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research_anchor import (
    AnchorClass,
    AnchorOrigin,
    ResearchAnchor,
)
from mip_store.postgres import PostgresStore

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
HH = HouseholdId("hh-anchor-pg-test")
PERSON = PersonId("person-pg-anchor")
PROFILE = ProfileId("profile-pg-anchor")


def _setup_profile(store: PostgresStore) -> PersonProfile:
    store.create_household(
        HH,
        "Anchor Postgres Test Household",
        people=[
            Person(
                person_id=PERSON,
                household_id=HH,
                full_name="Alice Anchor",
                kind=PersonKind.candidate,
            )
        ],
    )
    profile = PersonProfile(
        profile_id=PROFILE,
        household_id=HH,
        person_id=PERSON,
        display_name="Alice Anchor",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="test:anchor:seed",
        instantiated_at=NOW,
    )
    return store.instantiate_profile(profile)


def test_postgres_append_research_anchor_idempotent(pg_store: PostgresStore) -> None:
    _setup_profile(pg_store)
    anchor = ResearchAnchor(
        household_id=HH,
        person_id=PERSON,
        profile_id=PROFILE,
        anchor_class=AnchorClass.municipality,
        anchor_value="Boulder, CO",
        origin=AnchorOrigin.operator,
        origin_ref="ref-001",
        recorded_by="op@example.com",
        recorded_at=NOW,
    )
    first = pg_store.append_research_anchor(anchor)
    assert first.anchor_id == anchor.anchor_id

    # Append again: returns existing row, no duplicate in DB
    second = pg_store.append_research_anchor(anchor)
    assert second.anchor_id == anchor.anchor_id

    rows = pg_store.research_anchors_for_profile(PROFILE)
    assert len(rows) == 1
    assert rows[0].anchor_id == anchor.anchor_id


def test_postgres_profile_research_anchor_immutable_trigger(
    pg_store: PostgresStore, raw_conn: psycopg.Connection
) -> None:
    _setup_profile(pg_store)
    anchor = ResearchAnchor(
        household_id=HH,
        person_id=PERSON,
        profile_id=PROFILE,
        anchor_class=AnchorClass.municipality,
        anchor_value="Aspen, CO",
        origin=AnchorOrigin.operator,
        origin_ref="ref-002",
        recorded_by="op@example.com",
        recorded_at=NOW,
    )
    pg_store.append_research_anchor(anchor)

    # Attempt raw SQL UPDATE -> refused by profile_research_anchor_immutable() trigger
    with pytest.raises(
        psycopg.Error, match="profile_research_anchor rows are append-only; updates are refused"
    ):
        raw_conn.execute(
            "UPDATE profile_research_anchor SET anchor_value = 'Vail, CO' WHERE anchor_id = %s",
            (anchor.anchor_id,),
        )


def test_postgres_profile_research_anchor_no_delete_trigger(
    pg_store: PostgresStore, raw_conn: psycopg.Connection
) -> None:
    _setup_profile(pg_store)
    anchor = ResearchAnchor(
        household_id=HH,
        person_id=PERSON,
        profile_id=PROFILE,
        anchor_class=AnchorClass.municipality,
        anchor_value="Telluride, CO",
        origin=AnchorOrigin.operator,
        origin_ref="ref-003",
        recorded_by="op@example.com",
        recorded_at=NOW,
    )
    pg_store.append_research_anchor(anchor)

    # Attempt raw SQL DELETE -> refused by profile_research_anchor_no_delete() trigger
    with pytest.raises(
        psycopg.Error, match="profile_research_anchor rows are append-only; deletes are refused"
    ):
        raw_conn.execute(
            "DELETE FROM profile_research_anchor WHERE anchor_id = %s",
            (anchor.anchor_id,),
        )


def test_postgres_profile_research_anchor_owner_fk(
    pg_store: PostgresStore, raw_conn: psycopg.Connection
) -> None:
    _setup_profile(pg_store)

    # Attempt raw SQL insert with mismatched owner triple -> foreign key violation
    with pytest.raises(psycopg.Error, match="profile_research_anchor_owner_fk"):
        raw_conn.execute(
            """
            INSERT INTO profile_research_anchor (
                anchor_id, household_id, person_id, profile_id,
                anchor_class, anchor_value, anchor_value_norm,
                origin, origin_ref, source_url, source_date,
                recorded_by, recorded_at
            ) VALUES (
                'anchor-0123456789abcdef01234567',
                'hh-unknown',
                'person-unknown',
                %(profile_id)s,
                'municipality',
                'Denver, CO',
                'denver, co',
                'operator',
                'ref-bad-owner',
                NULL,
                NULL,
                'op',
                now()
            )
            """,
            {"profile_id": str(PROFILE)},
        )


def test_postgres_profile_research_anchor_supersedes_fk(
    pg_store: PostgresStore, raw_conn: psycopg.Connection
) -> None:
    _setup_profile(pg_store)

    # Attempt raw SQL insert with non-existent supersedes_anchor_id -> foreign key violation
    with pytest.raises(psycopg.Error, match="profile_research_anchor_supersedes_same_class_fk"):
        raw_conn.execute(
            """
            INSERT INTO profile_research_anchor (
                anchor_id, household_id, person_id, profile_id,
                anchor_class, anchor_value, anchor_value_norm,
                origin, origin_ref, source_url, source_date,
                recorded_by, recorded_at, supersedes_anchor_id
            ) VALUES (
                'anchor-0123456789abcdef01234567',
                %(hh)s,
                %(person)s,
                %(profile)s,
                'municipality',
                'Denver, CO',
                'denver, co',
                'operator',
                'ref-bad-super',
                NULL,
                NULL,
                'op',
                now(),
                'anchor-999999999999999999999999'
            )
            """,
            {"hh": str(HH), "person": str(PERSON), "profile": str(PROFILE)},
        )


def test_postgres_supersession_fk_requires_same_profile_and_class(
    pg_store: PostgresStore, raw_conn: psycopg.Connection
) -> None:
    _setup_profile(pg_store)
    original = pg_store.append_research_anchor(
        ResearchAnchor(
            household_id=HH,
            person_id=PERSON,
            profile_id=PROFILE,
            anchor_class=AnchorClass.municipality,
            anchor_value="Boulder, CO",
            origin=AnchorOrigin.operator,
            origin_ref="ref-composite-target",
            recorded_by="op",
            recorded_at=NOW,
        )
    )
    with pytest.raises(psycopg.Error, match="profile_research_anchor_supersedes_same_class_fk"):
        raw_conn.execute(
            """
            INSERT INTO profile_research_anchor (
                anchor_id, household_id, person_id, profile_id,
                anchor_class, anchor_value, anchor_value_norm,
                origin, origin_ref, recorded_by, recorded_at, supersedes_anchor_id
            ) VALUES (
                'anchor-444444444444444444444444', %(hh)s, %(person)s, %(profile)s,
                'occupation_hint', 'Architect', 'architect',
                'operator', 'ref-cross-class', 'op', now(), %(supersedes)s
            )
            """,
            {
                "hh": str(HH),
                "person": str(PERSON),
                "profile": str(PROFILE),
                "supersedes": original.anchor_id,
            },
        )


@pytest.mark.parametrize(
    ("value", "use_supersedes"),
    [("none", False), ("NONE", True), ("None", True), (" none ", True)],
)
def test_postgres_withdrawal_shape_rejects_invalid_none_variants(
    pg_store: PostgresStore,
    raw_conn: psycopg.Connection,
    value: str,
    use_supersedes: bool,
) -> None:
    _setup_profile(pg_store)
    original = pg_store.append_research_anchor(
        ResearchAnchor(
            household_id=HH,
            person_id=PERSON,
            profile_id=PROFILE,
            anchor_class=AnchorClass.occupation_hint,
            anchor_value="Architect",
            origin=AnchorOrigin.operator,
            origin_ref="ref-withdraw-original",
            recorded_by="op",
            recorded_at=NOW,
        )
    )
    with pytest.raises(psycopg.Error, match="profile_research_anchor_withdrawal_shape"):
        raw_conn.execute(
            """
            INSERT INTO profile_research_anchor (
                anchor_id, household_id, person_id, profile_id,
                anchor_class, anchor_value, anchor_value_norm,
                origin, origin_ref, recorded_by, recorded_at, supersedes_anchor_id
            ) VALUES (
                'anchor-222222222222222222222222', %(hh)s, %(person)s, %(profile)s,
                'occupation_hint', %(value)s, 'none',
                'operator', 'ref-invalid-withdrawal', 'op', now(), %(supersedes)s
            )
            """,
            {
                "hh": str(HH),
                "person": str(PERSON),
                "profile": str(PROFILE),
                "value": value,
                "supersedes": original.anchor_id if use_supersedes else None,
            },
        )


def test_postgres_parked_profiles_and_effective_anchors(pg_store: PostgresStore) -> None:
    profile = _setup_profile(pg_store)
    t0 = NOW
    t1 = NOW + timedelta(minutes=5)
    t2 = NOW + timedelta(minutes=10)

    # Put profile into ambiguous posture with attempt timestamp t1
    pg_store.record_profile_research_posture(
        str(profile.profile_id),
        ProfileResearchPosture.ambiguous,
        attempted_at=t1,
    )

    # With no anchors, with_new_anchor_since_last_attempt=True returns empty
    assert (
        len(
            pg_store.parked_profiles(
                posture=ProfileResearchPosture.ambiguous, with_new_anchor_since_last_attempt=True
            )
        )
        == 0
    )

    # Add anchor at t0 (before attempt)
    pg_store.append_research_anchor(
        ResearchAnchor(
            household_id=HH,
            person_id=PERSON,
            profile_id=PROFILE,
            anchor_class=AnchorClass.municipality,
            anchor_value="Boulder, CO",
            origin=AnchorOrigin.operator,
            origin_ref="ref-old",
            recorded_by="op",
            recorded_at=t0,
        )
    )
    # Still empty because anchor recorded_at <= attempted_at
    assert (
        len(
            pg_store.parked_profiles(
                posture=ProfileResearchPosture.ambiguous, with_new_anchor_since_last_attempt=True
            )
        )
        == 0
    )

    # Add new anchor at t2 (after attempt)
    pg_store.append_research_anchor(
        ResearchAnchor(
            household_id=HH,
            person_id=PERSON,
            profile_id=PROFILE,
            anchor_class=AnchorClass.occupation_hint,
            anchor_value="Geologist",
            origin=AnchorOrigin.operator,
            origin_ref="ref-new",
            recorded_by="op",
            recorded_at=t2,
        )
    )
    matching = pg_store.parked_profiles(
        posture=ProfileResearchPosture.ambiguous,
        with_new_anchor_since_last_attempt=True,
    )
    assert len(matching) == 1
    assert matching[0].profile_id == PROFILE


def test_postgres_append_research_anchor_refusals_reachability(pg_store: PostgresStore) -> None:
    _setup_profile(pg_store)

    # 1. Non-existent profile
    with pytest.raises(ValueError, match="does not exist"):
        pg_store.append_research_anchor(
            ResearchAnchor(
                household_id=HH,
                person_id=PERSON,
                profile_id=ProfileId("profile-does-not-exist"),
                anchor_class=AnchorClass.municipality,
                anchor_value="Boulder, CO",
                origin=AnchorOrigin.operator,
                origin_ref="ticket-refusal-1",
                recorded_by="op",
                recorded_at=NOW,
            )
        )

    # 2. Mismatched owner triple (wrong household_id)
    with pytest.raises(ValueError, match="does not match profile owner triple"):
        pg_store.append_research_anchor(
            ResearchAnchor(
                household_id=HouseholdId("hh-other"),
                person_id=PERSON,
                profile_id=PROFILE,
                anchor_class=AnchorClass.municipality,
                anchor_value="Boulder, CO",
                origin=AnchorOrigin.operator,
                origin_ref="ticket-refusal-2",
                recorded_by="op",
                recorded_at=NOW,
            )
        )

    # 3. Unknown superseded anchor
    with pytest.raises(ValueError, match="superseded anchor .* does not exist"):
        pg_store.append_research_anchor(
            ResearchAnchor(
                household_id=HH,
                person_id=PERSON,
                profile_id=PROFILE,
                anchor_class=AnchorClass.municipality,
                anchor_value="Boulder, CO",
                origin=AnchorOrigin.operator,
                origin_ref="ticket-refusal-3",
                recorded_by="op",
                recorded_at=NOW,
                supersedes_anchor_id="anchor-111111111111111111111111",
            )
        )

    original = pg_store.append_research_anchor(
        ResearchAnchor(
            household_id=HH,
            person_id=PERSON,
            profile_id=PROFILE,
            anchor_class=AnchorClass.municipality,
            anchor_value="Boulder, CO",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-original",
            recorded_by="op",
            recorded_at=NOW,
        )
    )
    with pytest.raises(ValueError, match="same profile and class"):
        pg_store.append_research_anchor(
            ResearchAnchor(
                household_id=HH,
                person_id=PERSON,
                profile_id=PROFILE,
                anchor_class=AnchorClass.occupation_hint,
                anchor_value="Architect",
                origin=AnchorOrigin.operator,
                origin_ref="ticket-wrong-class",
                recorded_by="op",
                recorded_at=NOW,
                supersedes_anchor_id=original.anchor_id,
            )
        )


def test_postgres_profile_lookup(pg_store: PostgresStore) -> None:
    prof = _setup_profile(pg_store)
    found = pg_store.profile(prof.profile_id)
    assert found is not None
    assert found.profile_id == prof.profile_id
    assert found.person_id == prof.person_id

    missing = pg_store.profile(ProfileId("prof-does-not-exist"))
    assert missing is None


def test_postgres_in_flight_bootstrap_research_attempt(pg_store: PostgresStore) -> None:
    prof = _setup_profile(pg_store)
    assert pg_store.in_flight_bootstrap_research_attempt(prof.profile_id) is False

    from mip_contracts.bootstrap_research import (
        BootstrapAttemptOutcome,
        BootstrapBatchKind,
        BootstrapResearchAttemptResult,
        BootstrapResearchBatch,
        BootstrapResearchBatchProfile,
    )

    batch = BootstrapResearchBatch(
        batch_id="bootstrap-batch-000000000000000000000001",
        batch_checksum="0" * 64,
        kind=BootstrapBatchKind.initial,
        source_manifest_checksum="a" * 64,
        source_content_checksum="b" * 64,
        planned_by="op",
        decision_ref="ref",
        profiles=(
            BootstrapResearchBatchProfile(
                ordinal=1,
                household_id=prof.household_id,
                person_id=prof.person_id,
                profile_id=prof.profile_id,
            ),
        ),
    )
    pg_store.register_bootstrap_research_batch(batch)

    attempt = pg_store.start_bootstrap_research_attempt(
        batch.batch_id, prof.profile_id, started_at=NOW
    )
    assert pg_store.in_flight_bootstrap_research_attempt(prof.profile_id) is True

    pg_store.complete_bootstrap_research_attempt(
        attempt.attempt_id,
        BootstrapResearchAttemptResult(
            outcome=BootstrapAttemptOutcome.failed,
            failure_type="test_stop",
            completed_at=NOW,
        ),
    )
    assert pg_store.in_flight_bootstrap_research_attempt(prof.profile_id) is False


def test_postgres_rerun_batch_persists_sealed_identity_and_anchor_digest(
    pg_store: PostgresStore,
) -> None:
    prof = _setup_profile(pg_store)
    from mip_contracts.bootstrap_research import (
        BootstrapBatchKind,
        BootstrapResearchBatch,
        BootstrapResearchBatchProfile,
        RerunReason,
    )

    batch = BootstrapResearchBatch(
        batch_id="bootstrap-batch-333333333333333333333333",
        batch_checksum="3" * 64,
        kind=BootstrapBatchKind.rerun,
        source_manifest_checksum="a" * 64,
        source_content_checksum="b" * 64,
        planned_by="op",
        decision_ref="ref-rerun-digest",
        reason=RerunReason.freshness,
        generation=1,
        profiles=(
            BootstrapResearchBatchProfile(
                ordinal=1,
                household_id=prof.household_id,
                person_id=prof.person_id,
                profile_id=prof.profile_id,
                anchor_digest="abcdef123456",
            ),
        ),
    )

    assert pg_store.register_bootstrap_research_batch(batch) == batch
    stored = pg_store.bootstrap_research_batch(batch.batch_id)
    assert stored is not None
    # The checksum commits to the reason/generation carried by the sealed manifest.
    assert stored.batch_id == batch.batch_id
    assert stored.batch_checksum == batch.batch_checksum
    assert stored.profiles == batch.profiles


def test_postgres_lock_bootstrap_batch(pg_store: PostgresStore, dsn: str) -> None:
    batch_id = "bootstrap-batch-lock-test"

    # Session re-entrancy
    with pg_store.lock_bootstrap_batch(batch_id), pg_store.lock_bootstrap_batch(batch_id):
        pass

    # Verify advisory lock blocks second connection
    with (
        pg_store.lock_bootstrap_batch(batch_id),
        psycopg.connect(dsn, autocommit=True) as other_conn,
        other_conn.cursor() as cur,
    ):
        # Try to acquire the same lock with pg_try_advisory_lock
        cur.execute(
            "SELECT pg_try_advisory_lock(hashtextextended('mip:bootstrap-batch:' || %s, 0))",
            (batch_id,),
        )
        acquired = cur.fetchone()[0]
        assert acquired is False

    # Once released, second connection can acquire
    with psycopg.connect(dsn, autocommit=True) as other_conn, other_conn.cursor() as cur:
        cur.execute(
            "SELECT pg_try_advisory_lock(hashtextextended('mip:bootstrap-batch:' || %s, 0))",
            (batch_id,),
        )
        acquired = cur.fetchone()[0]
        assert acquired is True
        cur.execute(
            "SELECT pg_advisory_unlock(hashtextextended('mip:bootstrap-batch:' || %s, 0))",
            (batch_id,),
        )
