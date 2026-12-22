"""ADR-0023 person-profile parity and raw-SQL boundary checks."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import EntryKind
from mip_contracts.source_chassis import canonical_json
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import PROFILE_STORE_CHECKS, ProfileStoreFactory
from mip_contracts.testing.conformance.profiles import (
    EXPECTED_FAILURE_BY_CHECK,
    EXPECTED_TO_FAIL_UNTIL,
)
from mip_store import PostgresStore


def _role_store(dsn: str, role: str) -> PostgresStore:
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    connection.execute(f"SET SESSION AUTHORIZATION {role}")
    return PostgresStore(connection)


def _profile_store_check_params() -> list[object]:
    assert set(EXPECTED_FAILURE_BY_CHECK.values()) <= EXPECTED_TO_FAIL_UNTIL
    return [
        pytest.param(
            check,
            marks=pytest.mark.xfail(
                strict=True,
                reason=f"contract staged until {EXPECTED_FAILURE_BY_CHECK[check.__name__]}",
            ),
        )
        if check.__name__ in EXPECTED_FAILURE_BY_CHECK
        else pytest.param(check)
        for check in PROFILE_STORE_CHECKS
    ]


@pytest.mark.parametrize("factory", [InMemoryStore], ids=["memory"])
@pytest.mark.parametrize("check", _profile_store_check_params(), ids=lambda item: item.__name__)
def test_memory_person_profile_store_conformance(
    factory: ProfileStoreFactory, check: Callable[[ProfileStoreFactory], None]
) -> None:
    check(factory)


@pytest.mark.parametrize("check", _profile_store_check_params(), ids=lambda item: item.__name__)
def test_memory_and_postgres_person_profile_stores_pass_the_same_conformance_suite(
    pg_factory: ProfileStoreFactory, check: Callable[[ProfileStoreFactory], None]
) -> None:
    check(pg_factory)


def test_a_profile_cannot_be_rebased_or_deleted_after_instantiation(pg_store, raw_conn) -> None:
    from mip_contracts.domain import Person
    from mip_contracts.enums import PersonKind
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis

    household = HouseholdId("hh-283-raw-profile")
    person = PersonId("person-283-raw")
    pg_store.create_household(
        household,
        "Raw profile boundary",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Raw Person",
                kind=PersonKind.candidate,
            )
        ],
    )
    profile = pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-283-raw"),
            household_id=household,
            person_id=person,
            display_name="Raw Person",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="patron_crm:raw",
            instantiated_at=datetime.now(UTC),
        )
    )
    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute(
            "UPDATE person_profile SET instantiation_source_ref='forged' WHERE profile_id=%s",
            (profile.profile_id,),
        )
    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute("DELETE FROM person_profile WHERE profile_id=%s", (profile.profile_id,))
    assert pg_store.profile_for_person(household, person) == profile


def test_authorized_household_deletion_cascades_its_append_only_profile_rows(pg_store) -> None:
    """Append-only #283 rows must not defeat the declared household FK cascades."""

    from mip_contracts.domain import Person
    from mip_contracts.enums import PersonKind
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import (
        HouseholdProjection,
        PersonProfile,
        ProfileContribution,
        ProfileInstantiationBasis,
        ProfileResearchPosture,
    )

    household = HouseholdId("hh-283-profile-cascade")
    person = PersonId("person-283-profile-cascade")
    pg_store.create_household(
        household,
        "Profile cascade boundary",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Cascade Person",
                kind=PersonKind.candidate,
            )
        ],
    )
    profile = pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-283-profile-cascade"),
            household_id=household,
            person_id=person,
            display_name="Cascade Person",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="patron_crm:cascade",
            instantiated_at=datetime.now(UTC),
        )
    )
    receipt = pg_store.append_household_projection(
        HouseholdProjection(
            household_id=household,
            profiles=(
                ProfileContribution(
                    person_id=person,
                    display_name="Cascade Person",
                    completeness=0.0,
                    research_posture=ProfileResearchPosture.not_yet_researched,
                ),
            ),
            completeness=0.0,
        ),
        computed_at=datetime.now(UTC),
    )

    with pytest.raises(psycopg.Error), pg_store._conn.transaction():
        pg_store._conn.execute(
            "DELETE FROM household_projection_receipt WHERE household_id=%s", (household,)
        )

    pg_store._conn.execute("DELETE FROM household WHERE household_id=%s", (household,))

    assert pg_store._conn.execute(
        "SELECT count(*) AS n FROM person_profile WHERE profile_id=%s", (profile.profile_id,)
    ).fetchone() == {"n": 0}
    assert pg_store._conn.execute(
        """SELECT count(*) AS n FROM household_projection_receipt
             WHERE household_id=%s AND projection_version=%s""",
        (household, receipt.projection_version),
    ).fetchone() == {"n": 0}


def test_a_confirmed_profile_posture_clears_a_prior_refresh_date(pg_store) -> None:
    """The guarded Postgres writer must match the in-memory cadence contract."""

    from mip_contracts.domain import Person
    from mip_contracts.enums import PersonKind
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import (
        PersonProfile,
        ProfileInstantiationBasis,
        ProfileResearchPosture,
    )

    household = HouseholdId("hh-283-clear-refresh")
    person = PersonId("person-283-clear-refresh")
    at = datetime.now(UTC)
    pg_store.create_household(
        household,
        "Clear profile refresh",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Refresh Person",
                kind=PersonKind.candidate,
            )
        ],
    )
    profile = pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-283-clear-refresh"),
            household_id=household,
            person_id=person,
            display_name="Refresh Person",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="patron_crm:refresh",
            instantiated_at=at,
        )
    )
    due = at + timedelta(days=180)
    pg_store.record_profile_research_posture(
        str(profile.profile_id),
        ProfileResearchPosture.ambiguous,
        attempted_at=at,
        next_refresh_due_at=due,
    )

    confirmed = pg_store.record_profile_research_posture(
        str(profile.profile_id),
        ProfileResearchPosture.confirmed,
        attempted_at=at + timedelta(days=1),
        next_refresh_due_at=None,
    )

    assert confirmed.next_refresh_due_at is None


def test_unprofiled_legacy_research_fact_keeps_its_single_person_slot_owner(pg_store) -> None:
    """Evaluation/pre-gate runs retain their old personless fact surface without bypassing profiles."""

    from mip_contracts.domain import FactHalf, NewFact, Person
    from mip_contracts.enums import DateStatus, PersonKind, ResolvedBy, SlotState, SourceKind
    from mip_contracts.ids import HouseholdId, PersonId

    household = HouseholdId("hh-283-unprofiled-legacy")
    person = PersonId("person-283-unprofiled-legacy")
    pg_store.create_household(
        household,
        "Unprofiled legacy household",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Legacy Research Person",
                kind=PersonKind.candidate,
            )
        ],
    )
    fact = pg_store.append(
        NewFact(
            household_id=household,
            half=FactHalf.inside,
            category="exec_or_founder_role",
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/legacy-research",
            date_status=DateStatus.undated,
            body={"legacy": True},
            created_by="research",
        )
    )

    pg_store.resolve(
        household,
        "exec_or_founder_role",
        SlotState.CONFIRMED,
        fact,
        ResolvedBy.research,
    )

    slot = next(
        entry
        for entry in pg_store.slots_for(household)
        if entry.slot_name == "exec_or_founder_role"
    )
    assert (slot.person_id, slot.fact_ref) == (person, fact)


def test_triggering_profile_and_distinct_first_party_reentry_are_store_enforced(
    pg_store, raw_conn
) -> None:
    from mip_contracts.domain import Person
    from mip_contracts.enums import PersonKind
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis

    household = HouseholdId("hh-283-profile-entry")
    alice, bob = PersonId("person-283-alice"), PersonId("person-283-bob")
    pg_store.create_household(
        household,
        "Profile entry household",
        people=[
            Person(
                person_id=alice,
                household_id=household,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=household,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    at = datetime.now(UTC)
    alice_profile = pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-283-alice"),
            household_id=household,
            person_id=alice,
            display_name="Alice",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="patron_crm:alice",
            instantiated_at=at,
        )
    )
    bob_profile = pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-283-bob"),
            household_id=household,
            person_id=bob,
            display_name="Bob",
            instantiation_basis=ProfileInstantiationBasis.first_party_co_party,
            instantiation_source_ref="retail:bob",
            instantiated_at=at,
        )
    )
    for person, surfaced_by in ((alice, "Alice intake"), (bob, "Bob cart")):
        pg_store.fire(
            CandidateEvent(
                household=household,
                person=person,
                kind=EntryKind.inbound_lead,
                strength=0.8,
                fired_at=at,
                cooldown_until=at.replace(year=at.year + 1),
                first_party_trigger=True,
                surfaced_by=surfaced_by,
            )
        )
    assert [row.triggering_profile_id for row in pg_store.queue] == [
        alice_profile.profile_id,
        bob_profile.profile_id,
    ]
    # Legacy/manual direct inserts with no evidence must retain the non-null false value;
    # SQL three-valued logic in the derived first-party expression may not turn it into NULL.
    raw_conn.execute(
        """INSERT INTO candidate_queue(
               household_id,person_id,entry,entry_strength,surfaced_by,fired_at,evidence_ref
           ) VALUES (%s,%s,'inbound_lead',0.1,'manual legacy no evidence',%s,NULL)""",
        (household, alice, at + timedelta(seconds=1)),
    )
    # An arbitrary prefix is not canonical admission provenance and cannot manufacture the
    # distinct-profile cooldown exception through direct operator DML.
    raw_conn.execute(
        """INSERT INTO candidate_queue(
               household_id,person_id,entry,entry_strength,surfaced_by,fired_at,evidence_ref
           ) VALUES (%s,%s,'inbound_lead',0.1,'spoofed prefix',%s,%s)""",
        (household, bob, at + timedelta(seconds=2), "candidate-admission-spoof"),
    )
    derived = raw_conn.execute(
        """SELECT surfaced_by,first_party_trigger FROM candidate_queue
             WHERE household_id=%s AND surfaced_by IN ('manual legacy no evidence','spoofed prefix')
             ORDER BY fired_at""",
        (household,),
    ).fetchall()
    assert derived == [
        {"surfaced_by": "manual legacy no evidence", "first_party_trigger": False},
        {"surfaced_by": "spoofed prefix", "first_party_trigger": False},
    ]
    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute(
            """INSERT INTO candidate_queue(
                   household_id,person_id,entry,entry_strength,surfaced_by,fired_at,
                   first_party_trigger,triggering_profile_id
               ) VALUES (%s,%s,'inbound_lead',0.8,'forged profile owner',%s,true,%s)""",
            (household, bob, at, alice_profile.profile_id),
        )


def test_household_slot_reader_uses_the_projection_tie_breaker(pg_store) -> None:
    """The legacy household reader is a projection, including contributor tie order."""

    from mip_contracts.domain import Person
    from mip_contracts.enums import PersonKind, ResolvedBy, SlotState
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis, SlotRef

    household = HouseholdId("hh-283-projection-tie")
    alice, zoe = PersonId("person-283-tie-alice"), PersonId("person-283-tie-zoe")
    pg_store.create_household(
        household,
        "Projection tie household",
        people=[
            Person(
                person_id=alice,
                household_id=household,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=zoe,
                household_id=household,
                full_name="Zoe",
                kind=PersonKind.household_member,
            ),
        ],
    )
    at = datetime.now(UTC)
    for person in (alice, zoe):
        profile = pg_store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-283-tie-{person}"),
                household_id=household,
                person_id=person,
                display_name=str(person).rsplit("-", maxsplit=1)[-1].title(),
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=at,
            )
        )
        pg_store.resolve_profile_slot(
            SlotRef(
                household_id=household,
                person_id=profile.person_id,
                slot_name="capacity_band",
            ),
            SlotState.CONFIRMED,
            None,
            ResolvedBy.deterministic,
        )

    projected = next(
        slot for slot in pg_store.slots_for(household) if slot.slot_name == "capacity_band"
    )
    assert projected.person_id == zoe


def test_projection_receipt_raw_sql_refuses_forged_checksums_cross_profile_facts_and_duplicates(
    pg_store, raw_conn
) -> None:
    """The SECURITY DEFINER append path rechecks every auditable receipt boundary."""

    from mip_contracts.domain import FactHalf, NewFact, Person
    from mip_contracts.enums import DateStatus, PersonKind, SlotState, SourceKind
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import (
        HouseholdProjection,
        PersonProfile,
        ProfileContribution,
        ProfileInstantiationBasis,
        ProfileResearchPosture,
        ProjectedSlot,
    )

    household = HouseholdId("hh-283-projection-raw")
    alice, bob = PersonId("alice-projection-raw"), PersonId("bob-projection-raw")
    pg_store.create_household(
        household,
        "Projection raw boundary",
        people=[
            Person(
                person_id=alice,
                household_id=household,
                full_name="Alice Projection",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=household,
                full_name="Bob Projection",
                kind=PersonKind.household_member,
            ),
        ],
    )
    at = datetime.now(UTC)
    for person in (alice, bob):
        pg_store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household,
                person_id=person,
                display_name=str(person).split("-", maxsplit=1)[0].title(),
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=at,
            )
        )
    bob_fact = pg_store.append(
        NewFact(
            household_id=household,
            person_id=bob,
            half=FactHalf.inside,
            category="exec_or_founder_role",
            body={"underlying_event_key": "bob-role"},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/bob",
            date_status=DateStatus.undated,
            created_by="test",
        )
    )

    def checksum(payload: dict[str, object]) -> str:
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()

    base = HouseholdProjection(
        household_id=household,
        profiles=(
            ProfileContribution(
                person_id=alice,
                display_name="Alice",
                completeness=0.0,
                research_posture=ProfileResearchPosture.not_yet_researched,
            ),
            ProfileContribution(
                person_id=bob,
                display_name="Bob",
                completeness=0.0,
                research_posture=ProfileResearchPosture.not_yet_researched,
            ),
        ),
        completeness=0.0,
    ).model_dump(mode="json")

    with pytest.raises(psycopg.Error, match="checksum"), raw_conn.transaction():
        raw_conn.execute(
            "SELECT household_projection_append(%s,%s,%s,%s)",
            (household, Jsonb(base), "0" * 64, at),
        )

    cross_profile = HouseholdProjection.model_validate(
        {
            **base,
            "projected_slots": [
                ProjectedSlot(
                    slot_name="exec_or_founder_role",
                    state=SlotState.CONFIRMED,
                    contributing_person_id=alice,
                    contributing_fact_ref=bob_fact,
                ).model_dump(mode="json")
            ],
        }
    ).model_dump(mode="json")
    with (
        pytest.raises(psycopg.Error, match="another profile projection slot"),
        raw_conn.transaction(),
    ):
        raw_conn.execute(
            "SELECT household_projection_append(%s,%s,%s,%s)",
            (household, Jsonb(cross_profile), checksum(cross_profile), at),
        )

    duplicate_profiles = dict(base)
    assert isinstance(base["profiles"], list)
    duplicate_profiles["profiles"] = [base["profiles"][0], base["profiles"][0]]
    with (
        pytest.raises(psycopg.Error, match="duplicate profile contributions"),
        raw_conn.transaction(),
    ):
        raw_conn.execute(
            "SELECT household_projection_append(%s,%s,%s,%s)",
            (household, Jsonb(duplicate_profiles), checksum(duplicate_profiles), at),
        )
    assert raw_conn.execute(
        "SELECT count(*) AS n FROM household_projection_receipt WHERE household_id=%s",
        (household,),
    ).fetchone() == {"n": 0}


def test_projection_receipt_accepts_a_joint_instrument_from_an_unprofiled_origin(
    pg_store, raw_conn
) -> None:
    """The receipt guard shares the slot trigger's narrow legacy-instrument allowance."""

    from mip_contracts.domain import FactHalf, NewFact, Person
    from mip_contracts.enums import DateStatus, PersonKind, SlotState, SourceKind
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import (
        HouseholdProjection,
        PersonProfile,
        ProfileContribution,
        ProfileInstantiationBasis,
        ProfileResearchPosture,
        ProjectedSlot,
    )

    household = HouseholdId("hh-283-projection-joint-instrument")
    person = PersonId("person-283-projection-joint-instrument")
    legacy = PersonId("unprofiled-origin-hh-283-projection-joint-instrument")
    pg_store.create_household(
        household,
        "Projection joint instrument",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Profiled Person",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=legacy,
                household_id=household,
                full_name="Legacy Research Subject",
                kind=PersonKind.household_member,
            ),
        ],
    )
    pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-283-projection-joint-instrument"),
            household_id=household,
            person_id=person,
            display_name="Profiled Person",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="patron_crm:projection-joint-instrument",
            instantiated_at=datetime.now(UTC),
        )
    )
    fact = pg_store.append(
        NewFact(
            household_id=household,
            person_id=legacy,
            half=FactHalf.inside,
            category="capacity_band",
            body={
                "claim": "Joint legacy evidence",
                "joint_instrument_person_ids": [str(person), str(legacy)],
            },
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/projection-joint-instrument",
            date_status=DateStatus.undated,
            created_by="test",
        )
    )
    at = datetime.now(UTC)
    projection = HouseholdProjection(
        household_id=household,
        profiles=(
            ProfileContribution(
                person_id=person,
                display_name="Profiled Person",
                completeness=1.0,
                research_posture=ProfileResearchPosture.confirmed,
            ),
        ),
        projected_slots=(
            ProjectedSlot(
                slot_name="capacity_band",
                state=SlotState.CONFIRMED,
                contributing_person_id=person,
                contributing_fact_ref=fact,
                research_contributed=True,
            ),
        ),
        completeness=1.0,
    ).model_dump(mode="json")
    checksum = hashlib.sha256(canonical_json(projection).encode("utf-8")).hexdigest()

    receipt = raw_conn.execute(
        "SELECT household_projection_append(%s,%s,%s,%s) AS receipt",
        (household, Jsonb(projection), checksum, at),
    ).fetchone()["receipt"]

    assert receipt["projection_version"] == 1
    assert receipt["projection"]["projected_slots"][0]["contributing_fact_ref"] == str(fact)


def test_repair_overlay_raw_sql_cannot_resolve_one_profiles_slot_with_anothers_fact(
    pg_store, raw_conn
) -> None:
    """Issue #295 / ADR-0024 slice 1, asserted past the API rather than at it.

    The baseline addresses ``identity_slot_assignment`` by person *because* identity
    repair writes to it, and installs ``slot_profile_fact_owner()`` on ``slot`` alone.  The
    Python refusal in ``_repair_merge_locked``/``_repair_split_locked`` is now
    household-scoped and closes the reachable path, but the rail has to hold for SQL that
    never went through it — the same standard #252/#253/#254 set for their rails.
    """

    from mip_contracts.domain import FactHalf, NewFact, Person
    from mip_contracts.enums import DateStatus, PersonKind, SourceKind
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis

    household = HouseholdId("hh-295-overlay")
    elsewhere = HouseholdId("hh-295-overlay-elsewhere")
    alice, bob = PersonId("person-295-overlay-alice"), PersonId("person-295-overlay-bob")
    stranger = PersonId("person-295-overlay-stranger")
    pg_store.create_household(
        household,
        "Overlay household",
        people=[
            Person(
                person_id=alice,
                household_id=household,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=household,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    pg_store.create_household(
        elsewhere,
        "Elsewhere household",
        people=[
            Person(
                person_id=stranger,
                household_id=elsewhere,
                full_name="Stranger",
                kind=PersonKind.candidate,
            )
        ],
    )
    at = datetime.now(UTC)
    for person, basis, ref in (
        (alice, ProfileInstantiationBasis.first_party_declaration, "patron_crm:alice"),
        (bob, ProfileInstantiationBasis.first_party_co_party, "retail:bob"),
    ):
        pg_store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-295-{person}"),
                household_id=household,
                person_id=person,
                display_name=str(person),
                instantiation_basis=basis,
                instantiation_source_ref=ref,
                instantiated_at=at,
            )
        )

    def alices_fact() -> str:
        return pg_store.append(
            NewFact(
                household_id=household,
                person_id=alice,
                half=FactHalf.inside,
                category="capacity_band",
                source_kind=SourceKind.operator_seed,
                source_url="https://example.test/alice-overlay",
                date_status=DateStatus.undated,
                body={"claim": "Alice's evidence"},
                created_by="test",
            )
        )

    fact = alices_fact()
    foreign_fact = pg_store.append(
        NewFact(
            household_id=elsewhere,
            person_id=stranger,
            half=FactHalf.inside,
            category="capacity_band",
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/stranger-overlay",
            date_status=DateStatus.undated,
            body={"claim": "Stranger's evidence"},
            created_by="test",
        )
    )

    def overlay(person: PersonId, fact_ref: str | None, *, slot: str = "capacity_band") -> None:
        raw_conn.execute(
            """INSERT INTO identity_slot_assignment
                   (household_id, person_id, slot_name, state, fact_ref, resolved_by,
                    research_contributed, operation, reason, operator)
                 VALUES (%s,%s,%s,'CONFIRMED',%s,'deterministic',FALSE,'merge',
                         'raw sql overlay probe','tester')""",
            (household, person, slot, fact_ref),
        )

    # The defect itself: Alice's fact resolving Bob's slot through the overlay table.
    with (
        pytest.raises(psycopg.Error, match="one profile evidence cannot resolve another"),
        raw_conn.transaction(),
    ):
        overlay(bob, fact)
    # A household boundary is not crossable through the overlay either.
    with (
        pytest.raises(psycopg.Error, match="slot fact must belong to the same household"),
        raw_conn.transaction(),
    ):
        overlay(alice, foreign_fact)
    # An unresolving overlay row — what a repair writes to clear the source slot — is
    # exactly what it always was.
    with raw_conn.transaction():
        overlay(bob, None, slot="liquidity_event")
    # And the legitimate row stands.
    with raw_conn.transaction():
        overlay(alice, fact)

    # The owner the rail reads is the *effective* owner.  Reassign the fact to Bob the way a
    # repair does, and the same two inserts swap verdicts: the base ``fact`` row still says
    # Alice, and a rail that read it would refuse every cross-household merge instead of
    # only the cross-profile ones.
    later = alices_fact()
    raw_conn.execute(
        """INSERT INTO identity_fact_assignment
               (fact_id, person_id, household_id, operation, reason, operator)
             VALUES (%s,%s,%s,'merge','raw sql effective-owner probe','tester')""",
        (later, bob, household),
    )
    with raw_conn.transaction():
        overlay(bob, later, slot="exec_or_founder_role")
    with (
        pytest.raises(psycopg.Error, match="one profile evidence cannot resolve another"),
        raw_conn.transaction(),
    ):
        overlay(alice, later, slot="exec_or_founder_role")


def test_a_repaired_household_gains_its_first_profile_without_rewriting_the_overlay(
    pg_store, raw_conn
) -> None:
    """Issue #298: the adoption trigger cannot re-address append-only repair history.

    ``person_profile_adopt_preprofile_slots()`` originally issued
    ``UPDATE identity_slot_assignment SET person_id=NEW.person_id`` when a household's first
    origin profile arrived.  The baseline's ``immutable_identity_slot_assignment_trg`` refuses
    every ``UPDATE`` on that table, so a household that was repaired and *then* profiled
    raised ``identity_slot_assignment is append-only`` out of
    ``person_profile_instantiate()`` and could never instantiate its first profile at all.

    The baseline declines the adoption rather than widening the immutability rail.  The
    two properties this asserts past the repository are the whole fix: the profile is
    admitted, and every overlay row is exactly where the operator left it — same owner,
    same sequence, same everything.  The immutability trigger still refuses a direct
    rewrite, which is why declining was the only available answer.
    """

    from mip_contracts.domain import FactHalf, NewFact, Person
    from mip_contracts.enums import (
        DateStatus,
        IdentitySourceKind,
        PersonKind,
        ResolvedBy,
        SlotState,
        SourceKind,
    )
    from mip_contracts.identity import SourceRecordRef
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis

    destination = HouseholdId("hh-298-destination")
    source = HouseholdId("hh-298-source")
    keeper, leaver = PersonId("person-298-keeper"), PersonId("person-298-leaver")
    newcomer = PersonId("person-298-newcomer")
    at = datetime.now(UTC)

    for household, person in ((destination, keeper), (source, leaver)):
        pg_store.create_household(
            household,
            f"Household {household}",
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name=str(person),
                    kind=PersonKind.candidate,
                )
            ],
        )
    ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="source-298-leaver",
        observed_at=at,
        payload_fingerprint="e" * 64,
    )
    pg_store.record_source_ref(leaver, ref)
    fact = pg_store.append(
        NewFact(
            household_id=source,
            person_id=leaver,
            half=FactHalf.inside,
            category="capacity_band",
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/leaver",
            source_ref="source-298-leaver",
            date_status=DateStatus.undated,
            body={"claim": "The leaver's evidence"},
            created_by="test",
        )
    )
    pg_store.link_fact_source_refs(fact, [ref])
    pg_store.resolve(source, "capacity_band", SlotState.CONFIRMED, fact, ResolvedBy.deterministic)
    assert pg_store.repair_merge(
        keeper, leaver, reason="duplicate", operator="reviewer", apply=True
    ).applied

    def overlay_rows() -> list[dict[str, object]]:
        return raw_conn.execute(
            """SELECT assignment_seq, household_id, person_id, slot_name, state, fact_ref,
                      resolved_by, research_contributed, operation, reason, operator
                 FROM identity_slot_assignment ORDER BY assignment_seq"""
        ).fetchall()

    before = overlay_rows()
    # The repair happened, and the destination overlay is addressed to the person who owns
    # that household's pre-profile inventory — not to the newcomer below.
    assert [(row["household_id"], row["person_id"]) for row in before] == [
        (destination, keeper),
        (source, leaver),
    ]

    # The immutability trigger still refuses to re-address that row, which is what made the old trigger body
    # unrunnable.  The fix did not move this rail; it stopped asking it to bend.
    with (
        pytest.raises(psycopg.Error, match="append-only; UPDATE is prohibited"),
        raw_conn.transaction(),
    ):
        raw_conn.execute(
            "UPDATE identity_slot_assignment SET person_id=%s WHERE household_id=%s",
            (newcomer, destination),
        )

    pg_store.add_person(
        Person(
            person_id=newcomer,
            household_id=destination,
            full_name="Newcomer",
            kind=PersonKind.household_member,
        )
    )
    profile = pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-298-newcomer"),
            household_id=destination,
            person_id=newcomer,
            display_name="Newcomer",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="patron_crm:newcomer",
            instantiated_at=at,
        )
    )
    assert profile.is_origin_profile is True
    assert overlay_rows() == before

    # The pre-profile owner keeps the surface the overlay history describes, so the repair
    # is still legible through ``_effective_slots_for``'s owner-matched join.
    assert {
        str(row["person_id"])
        for row in raw_conn.execute(
            "SELECT DISTINCT person_id FROM slot WHERE household_id=%s", (destination,)
        ).fetchall()
    } == {str(keeper), str(newcomer)}
    assert {slot.state for slot in pg_store.slots_for_profile(destination, newcomer)} == {
        SlotState.UNKNOWN
    }


def test_first_profile_adopts_researched_slots_over_duplicate_unknown_inventory(
    pg_store, raw_conn
) -> None:
    """Roster backfill preserves legacy research when both slot inventories exist."""

    from mip_contracts.domain import FactHalf, NewFact, Person
    from mip_contracts.enums import (
        DateStatus,
        PersonKind,
        ResolvedBy,
        SlotState,
        SourceKind,
    )
    from mip_contracts.ids import HouseholdId, PersonId, ProfileId
    from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis, SlotRef

    household = HouseholdId("hh-283-roster-adoption")
    person = PersonId("person-283-roster-adoption")
    legacy = PersonId("unprofiled-origin-hh-283-roster-adoption")
    pg_store.create_household(
        household,
        "Roster adoption",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Approved Person",
                kind=PersonKind.candidate,
            )
        ],
    )
    pg_store.add_person(
        Person(
            person_id=legacy,
            household_id=household,
            full_name="Legacy research subject",
            kind=PersonKind.household_member,
        )
    )
    raw_conn.execute(
        """INSERT INTO slot(
               household_id,person_id,slot_name,family,applicable,value_weight,cost
           )
           SELECT household_id,%s,slot_name,family,applicable,value_weight,cost
             FROM slot
            WHERE household_id=%s AND person_id=%s""",
        (legacy, household, person),
    )
    fact = pg_store.append(
        NewFact(
            household_id=household,
            person_id=legacy,
            half=FactHalf.inside,
            category="capacity_band",
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/legacy-research",
            source_ref="legacy-research",
            date_status=DateStatus.undated,
            body={
                "claim": "Legacy researched evidence",
                "joint_instrument_person_ids": [str(person), str(legacy)],
            },
            created_by="test",
        )
    )
    raw_conn.execute(
        """UPDATE slot
              SET state='CONFIRMED',fact_ref=%s,resolved_by='research'
            WHERE household_id=%s AND person_id=%s AND slot_name='capacity_band'""",
        (fact, household, legacy),
    )

    profile = pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId("profile-283-roster-adoption"),
            household_id=household,
            person_id=person,
            display_name="Approved Person",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="roster:approved-person",
            instantiated_at=datetime.now(UTC),
        )
    )

    assert profile.is_origin_profile is True
    rows = raw_conn.execute(
        """SELECT person_id,slot_name,state,fact_ref
             FROM slot WHERE household_id=%s ORDER BY slot_name""",
        (household,),
    ).fetchall()
    assert {row["person_id"] for row in rows} == {str(person)}
    assert len(rows) == len({row["slot_name"] for row in rows})
    adopted = next(row for row in rows if row["slot_name"] == "capacity_band")
    assert adopted["state"] == SlotState.CONFIRMED.value
    assert adopted["fact_ref"] == str(fact)

    # Re-resolving an already-resolved slot to the same state (monotone corroboration)
    # touches research_contributed and as_of, without triggering the cross-profile fact rail.
    pg_store.resolve_profile_slot(
        SlotRef(household_id=household, person_id=person, slot_name="capacity_band"),
        SlotState.CONFIRMED,
        fact,
        ResolvedBy.research,
    )
