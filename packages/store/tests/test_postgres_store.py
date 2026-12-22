"""``PostgresStore`` behaviour beyond the shared invariant suite.

The conformance suite covers the rules two implementations must agree on. This module
covers the parts that only exist once: the migration runner, the two roles, the audit trail
on reads, point-in-time snapshots, and the write surfaces that deliberately refuse because
their owning component is a stub at MVP.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier, Event, Thread
from time import monotonic

import psycopg
import pytest

from mip_contracts.domain import (
    EnrichCacheRow,
    NewFact,
    Person,
    ReasonCode,
    RunStateRow,
    ScoreRow,
)
from mip_contracts.entry import MANUAL_SEED_SURFACED_BY, CandidateEvent
from mip_contracts.enums import (
    AnchorKind,
    CallSite,
    Disambiguator,
    EntryKind,
    EventKind,
    IdentitySourceKind,
    MatchState,
    PersonKind,
    Quadrant,
    ResolvedBy,
    ReviewState,
    RunOutcome,
    SeedIdentityAttribute,
    SlotState,
    SourceKind,
    StageStatus,
    Tier,
    TTLClass,
)
from mip_contracts.identity import IdentityHold, SourceRecordRef
from mip_contracts.ids import DeedId, HouseholdId, PersonId, RunId
from mip_contracts.ingest import TerritorialDeedRecord
from mip_contracts.outcomes import OutcomeEvent
from mip_contracts.research import ResearchRunRecord
from mip_contracts.seed_identity import SEED_IDENTITY_FACT_CATEGORIES
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_contracts.watch import AnchorIndexRow, Match, RawHit, WatchEvent
from mip_research import seed_from_snapshot
from mip_store import NOT_IN_MVP_SURFACES, PostgresStore, apply_migrations

HH = HouseholdId("hh-pg")


@pytest.fixture()
def household(pg_store) -> HouseholdId:
    pg_store.create_household(HH, "Vale Household", municipality="Alderbrook, NY")
    return HH


# --------------------------------------------------------------------------------------
# Migrations
# --------------------------------------------------------------------------------------


def test_the_real_store_satisfies_the_store_protocol(pg_store) -> None:
    """``Store`` is the composite surface of Architecture C.2. A missing method here is a
    caller that compiles and then fails at 3am on a nightly run."""
    from mip_contracts.store import Store

    assert isinstance(pg_store, Store)


def test_memory_and_postgres_produce_the_same_research_seed(pg_store) -> None:
    household_id = HouseholdId("hh-issue-235-seed-parity")
    candidate_id = PersonId("person-issue-235-seed-parity-candidate")
    spouse_id = PersonId("person-issue-235-seed-parity-00-spouse")
    people = [
        Person(
            person_id=spouse_id,
            household_id=household_id,
            full_name="Tess Thornbury",
            spouse_name="Phil Thornbury",
            kind=PersonKind.household_member,
        ),
        Person(
            person_id=candidate_id,
            household_id=household_id,
            full_name="Phil Thornbury",
            spouse_name="Tess Thornbury",
            kind=PersonKind.candidate,
            age_band="30s",
        ),
    ]
    stores = (InMemoryStore(), pg_store)
    for store in stores:
        store.create_household(
            household_id,
            "Phil Thornbury",
            people=people,
            municipality="Cedar Lake, VT",
        )
        store.append(
            NewFact(
                household_id=household_id,
                person_id=candidate_id,
                category=SEED_IDENTITY_FACT_CATEGORIES[SeedIdentityAttribute.occupation_hint],
                body={"value": "finance"},
                source_kind=SourceKind.operator_seed,
                source_ref="issue-235-parity",
                confidence=0.9,
                source_date=datetime(2026, 8, 12, tzinfo=UTC).date(),
                created_by="test:issue-235",
            )
        )
        store.append(
            NewFact(
                household_id=household_id,
                person_id=candidate_id,
                category=SEED_IDENTITY_FACT_CATEGORIES[SeedIdentityAttribute.disambiguators],
                body={
                    "value": [
                        Disambiguator.has_children.value,
                        Disambiguator.second_home_owner.value,
                    ]
                },
                source_kind=SourceKind.operator_seed,
                source_ref="issue-235-parity",
                confidence=0.9,
                source_date=datetime(2026, 8, 12, tzinfo=UTC).date(),
                created_by="test:issue-235",
            )
        )

    memory_seed, postgres_seed = (
        seed_from_snapshot(store.snapshot(household_id)) for store in stores
    )

    assert memory_seed == postgres_seed
    assert postgres_seed.name == "Phil Thornbury"
    assert postgres_seed.spouse_name == "Tess Thornbury"
    assert postgres_seed.municipality == "Cedar Lake, VT"
    assert postgres_seed.age_band == "30s"
    assert postgres_seed.occupation_hint == "finance"
    assert postgres_seed.disambiguators == (
        Disambiguator.has_children,
        Disambiguator.second_home_owner,
    )


def test_migrations_are_idempotent(dsn: str, migrated_store, destructive_postgres_guard) -> None:
    """The runner is idempotent even though the migrations are not — a migration says
    ``CREATE TABLE`` and means it; ``schema_migrations`` is what makes re-running safe."""
    migration_dsn = os.environ.get("MIP_PG_MIGRATE_DSN")
    assert (
        destructive_postgres_guard.migrate(
            dsn,
            migration_dsn,
            lambda: apply_migrations(migrated_store._conn),
            scope="primary",
        )
        == []
    )


def test_source_provenance_prevents_household_cleanup_deletion(pg_store) -> None:
    """Fixture cleanup must not bypass the identity spine's restrictive source FK."""
    person = Person(
        person_id=PersonId("person-provenance-delete-rail"),
        household_id=HouseholdId("hh-provenance-delete-rail"),
        full_name="Provenance Rail",
        kind=PersonKind.candidate,
    )
    pg_store.create_household(person.household_id, "Provenance Rail Household", people=[person])
    ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="provenance-delete-rail",
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint="a" * 64,
    )
    pg_store.record_source_ref(person.person_id, ref)

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with pg_store._conn.transaction():
            pg_store._conn.execute(
                "DELETE FROM household WHERE household_id = %s", (person.household_id,)
            )
    assert pg_store.source_refs_for(person.person_id) == [ref]


def test_identity_repair_overlays_reject_update_and_delete_even_for_runtime_role(pg_store) -> None:
    """The baseline keeps repair overlay evidence rows append-only even though generated runtime grants include DML."""
    primary = Person(
        person_id=PersonId("person-overlay-primary"),
        household_id=HouseholdId("hh-overlay-primary"),
        full_name="Overlay Primary",
        kind=PersonKind.candidate,
    )
    secondary = Person(
        person_id=PersonId("person-overlay-secondary"),
        household_id=HouseholdId("hh-overlay-secondary"),
        full_name="Overlay Secondary",
        kind=PersonKind.candidate,
    )
    pg_store.create_household(primary.household_id, "Primary", people=[primary])
    pg_store.create_household(secondary.household_id, "Secondary", people=[secondary])
    ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="overlay-immutable-source",
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint="c" * 64,
    )
    pg_store.record_source_ref(secondary.person_id, ref)
    fact_id = pg_store.append(
        NewFact(
            household_id=secondary.household_id,
            person_id=secondary.person_id,
            category="capacity_band",
            body={"claim": "overlay immutable"},
            source_kind=SourceKind.operator_seed,
            source_ref="overlay-immutable-source",
            confidence=0.9,
            source_date=datetime(2026, 8, 4, tzinfo=UTC).date(),
            created_by="test",
        )
    )
    pg_store.link_fact_source_refs(fact_id, [ref])
    pg_store.resolve(
        secondary.household_id,
        "capacity_band",
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )
    pg_store.repair_merge(
        primary.person_id,
        secondary.person_id,
        reason="duplicate",
        operator="tester",
        apply=True,
    )
    pg_store.record_research_identity_subject(primary.person_id, "subject:overlay-primary")

    for table in (
        "source_record_assignment",
        "fact_source_record",
        "identity_fact_assignment",
        "identity_slot_assignment",
        "research_identity_subject",
    ):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            with pg_store._conn.transaction():
                pg_store._conn.execute(f"DELETE FROM {table}")


def test_identity_transition_guards_reject_owner_and_operator_sql_bypasses(
    pg_store, dsn: str
) -> None:
    """The baseline makes identity repairs one-way state transitions even under raw runtime DML."""
    primary = Person(
        person_id=PersonId("person-transition-primary"),
        household_id=HouseholdId("hh-transition-primary"),
        full_name="Transition Primary",
        kind=PersonKind.candidate,
    )
    secondary = Person(
        person_id=PersonId("person-transition-secondary"),
        household_id=HouseholdId("hh-transition-secondary"),
        full_name="Transition Secondary",
        kind=PersonKind.candidate,
    )
    alternate = Person(
        person_id=PersonId("person-transition-alternate"),
        household_id=HouseholdId("hh-transition-alternate"),
        full_name="Transition Alternate",
        kind=PersonKind.candidate,
    )
    for person in (primary, secondary, alternate):
        pg_store.create_household(person.household_id, person.full_name, people=[person])
    ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="transition-source",
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint="d" * 64,
    )
    pg_store.record_source_ref(secondary.person_id, ref)
    pg_store.record_identity_hold(
        IdentityHold(
            hold_id="hold-transition-guard",
            existing_person_id=primary.person_id,
            incoming_person_id=secondary.person_id,
            conflicting_fields={"municipality": ("Alderbrook", "Harrowgate")},
            created_at=datetime(2026, 8, 4, tzinfo=UTC),
        )
    )
    pg_store.record_identity_hold(
        IdentityHold(
            hold_id="hold-transition-invalid-closure",
            existing_person_id=primary.person_id,
            incoming_person_id=alternate.person_id,
            conflicting_fields={"middle_name_or_initial": ("A", "B")},
            created_at=datetime(2026, 8, 4, tzinfo=UTC),
        )
    )
    assert pg_store.repair_merge(
        primary.person_id, secondary.person_id, reason="duplicate", operator="tester", apply=True
    ).applied

    with pytest.raises(psycopg.errors.RaiseException, match="tombstone.*immutable"):
        with pg_store._conn.transaction():
            pg_store._conn.execute(
                "UPDATE person SET identity_tombstone_for = NULL WHERE person_id = %s",
                (secondary.person_id,),
            )
    with pytest.raises(psycopg.errors.RaiseException, match="open-to-closed"):
        with pg_store._conn.transaction():
            pg_store._conn.execute(
                "UPDATE identity_hold SET resolution_reason = 'rewritten' WHERE hold_id = %s",
                ("hold-transition-guard",),
            )
    with pytest.raises(psycopg.errors.RaiseException, match="closure needs"):
        with pg_store._conn.transaction():
            pg_store._conn.execute(
                "UPDATE identity_hold SET status = 'closed', closed_at = now(), closed_by = '', "
                "resolution_reason = '' WHERE hold_id = %s",
                ("hold-transition-invalid-closure",),
            )

    operator_conn = psycopg.connect(dsn, autocommit=True, row_factory=psycopg.rows.dict_row)
    try:
        operator_conn.execute("SET ROLE operator")
        with pytest.raises(psycopg.errors.RaiseException, match="tombstone.*immutable"):
            operator_conn.execute(
                "UPDATE person SET identity_tombstone_for = %s WHERE person_id = %s",
                (alternate.person_id, secondary.person_id),
            )
        with pytest.raises(psycopg.errors.RaiseException, match="open-to-closed"):
            operator_conn.execute(
                "UPDATE identity_hold SET status = 'open', closed_at = NULL, closed_by = NULL, "
                "resolution_reason = NULL WHERE hold_id = %s",
                ("hold-transition-guard",),
            )
    finally:
        operator_conn.close()

    transition_audits = {
        (row["action"], row["object_id"])
        for row in pg_store._fetchall(
            "SELECT action, object_id FROM audit WHERE object_kind IN "
            "('identity_tombstone_transition', 'identity_hold_transition')"
        )
    }
    assert (
        "identity_tombstone:null_to_canonical",
        "person-transition-secondary:NULL->person-transition-primary",
    ) in transition_audits
    assert (
        "identity_hold:open_to_closed",
        "hold-transition-guard:open->closed",
    ) in transition_audits


def test_concurrent_opposite_merges_cannot_create_a_tombstone_cycle(pg_store, dsn: str) -> None:
    """Participant locks serialize inverse repair plans before either can commit a cycle."""
    first = Person(
        person_id=PersonId("person-merge-race-a"),
        household_id=HouseholdId("hh-merge-race-a"),
        full_name="Merge Race A",
        kind=PersonKind.candidate,
    )
    second = Person(
        person_id=PersonId("person-merge-race-b"),
        household_id=HouseholdId("hh-merge-race-b"),
        full_name="Merge Race B",
        kind=PersonKind.candidate,
    )
    for person in (first, second):
        pg_store.create_household(person.household_id, person.full_name, people=[person])
        pg_store.record_source_ref(
            person.person_id,
            SourceRecordRef(
                source_kind=IdentitySourceKind.manual_seed,
                upstream_id=f"merge-race-{person.person_id}",
                observed_at=datetime(2026, 8, 4, tzinfo=UTC),
                payload_fingerprint=("a" if person is first else "b") * 64,
            ),
        )

    barrier = Barrier(2)
    reports: list[object] = []
    expected_failures: list[BaseException] = []
    unexpected_failures: list[BaseException] = []

    def merge(primary: PersonId, secondary: PersonId) -> None:
        store = PostgresStore.connect(dsn, migrate=False)
        try:
            barrier.wait(timeout=5)
            reports.append(
                store.repair_merge(
                    primary, secondary, reason="concurrent duplicate", operator="race", apply=True
                )
            )
        except (ValueError, psycopg.errors.SerializationFailure) as exc:
            expected_failures.append(exc)
        except BaseException as exc:  # noqa: BLE001 - asserted in parent test
            unexpected_failures.append(exc)
        finally:
            store.close()

    threads = [
        Thread(target=merge, args=(first.person_id, second.person_id)),
        Thread(target=merge, args=(second.person_id, first.person_id)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert unexpected_failures == []
    assert len(reports) + len(expected_failures) == 2
    assert sum(bool(getattr(report, "applied", False)) for report in reports) == 1
    rows = pg_store._fetchall(
        "SELECT person_id, identity_tombstone_for FROM person WHERE person_id = ANY(%s)",
        ([str(first.person_id), str(second.person_id)],),
    )
    tombstones = {row["person_id"]: row["identity_tombstone_for"] for row in rows}
    assert sum(value is not None for value in tombstones.values()) == 1
    assert not (
        tombstones[str(first.person_id)] == second.person_id
        and tombstones[str(second.person_id)] == first.person_id
    )


def test_concurrent_operator_sql_tombstones_cannot_create_an_inverse_cycle(
    pg_store, dsn: str
) -> None:
    """The raw-SQL guard's canonical-target lock conflicts with the other source update."""
    first = Person(
        person_id=PersonId("person-raw-tombstone-race-a"),
        household_id=HouseholdId("hh-raw-tombstone-race-a"),
        full_name="Raw Tombstone Race A",
        kind=PersonKind.candidate,
    )
    second = Person(
        person_id=PersonId("person-raw-tombstone-race-b"),
        household_id=HouseholdId("hh-raw-tombstone-race-b"),
        full_name="Raw Tombstone Race B",
        kind=PersonKind.candidate,
    )
    for person in (first, second):
        pg_store.create_household(person.household_id, person.full_name, people=[person])

    barrier = Barrier(2)
    successes: list[PersonId] = []
    expected_failures: list[BaseException] = []
    unexpected_failures: list[BaseException] = []

    def raw_tombstone(source: PersonId, target: PersonId) -> None:
        conn = psycopg.connect(dsn, autocommit=True, row_factory=psycopg.rows.dict_row)
        try:
            conn.execute("SET ROLE operator")
            barrier.wait(timeout=5)
            conn.execute(
                "UPDATE person SET identity_tombstone_for = %s WHERE person_id = %s",
                (target, source),
            )
            successes.append(source)
        except (psycopg.errors.DeadlockDetected, psycopg.errors.RaiseException) as exc:
            expected_failures.append(exc)
        except BaseException as exc:  # noqa: BLE001 - asserted by the parent test
            unexpected_failures.append(exc)
        finally:
            conn.close()

    threads = [
        Thread(target=raw_tombstone, args=(first.person_id, second.person_id)),
        Thread(target=raw_tombstone, args=(second.person_id, first.person_id)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert unexpected_failures == []
    assert len(successes) == len(expected_failures) == 1
    rows = pg_store._fetchall(
        "SELECT person_id, identity_tombstone_for FROM person WHERE person_id = ANY(%s)",
        ([str(first.person_id), str(second.person_id)],),
    )
    tombstones = {row["person_id"]: row["identity_tombstone_for"] for row in rows}
    assert sum(value is not None for value in tombstones.values()) == 1


def test_concurrent_identical_source_record_insert_is_idempotent(pg_store, dsn: str) -> None:
    """A race winner is re-read instead of exposing a raw unique-constraint failure."""
    person = Person(
        person_id=PersonId("person-source-race"),
        household_id=HouseholdId("hh-source-race"),
        full_name="Source Race",
        kind=PersonKind.candidate,
    )
    pg_store.create_household(person.household_id, "Source Race Household", people=[person])
    ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="source-race",
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint="b" * 64,
    )
    winner = PostgresStore.connect(dsn, migrate=False)
    started, done = Event(), Event()
    backend_pid: list[int] = []
    failures: list[BaseException] = []

    def contender() -> None:
        store = PostgresStore.connect(dsn, migrate=False)
        try:
            row = store._fetchone("SELECT pg_backend_pid() AS pid")
            assert row is not None
            backend_pid.append(int(row["pid"]))
            started.set()
            store.record_source_ref(person.person_id, ref)
        except BaseException as exc:  # noqa: BLE001 - asserted by the parent test
            failures.append(exc)
        finally:
            store.close()
            done.set()

    thread = Thread(target=contender)
    try:
        with winner._conn.transaction():
            winner._conn.execute(
                """
                INSERT INTO source_record
                    (source_kind, upstream_id, person_id, observed_at, payload_fingerprint)
                VALUES (%s::identity_source_kind, %s, %s, %s, %s)
                """,
                (
                    ref.source_kind.value,
                    ref.upstream_id,
                    person.person_id,
                    ref.observed_at,
                    ref.payload_fingerprint,
                ),
            )
            thread.start()
            assert started.wait(timeout=2)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                row = winner._fetchone(
                    "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (backend_pid[0],)
                )
                if row is not None and row["wait_event_type"] == "Lock":
                    break
                Event().wait(0.01)
            else:
                raise AssertionError(
                    "contending source insert did not wait on the immutable winner"
                )
        assert done.wait(timeout=5)
        assert failures == []
        assert pg_store.source_refs_for(person.person_id) == [ref]
    finally:
        winner.close()
        thread.join(timeout=5)


def test_a_deed_bound_r3_audit_row_round_trips_without_person_identity(pg_store) -> None:
    deed = TerritorialDeedRecord(
        deed_id=DeedId("deed-pg-r3"),
        source_id="county_deeds_area",
        instrument_ref="INST-PG-R3",
        grantee_name="Hemlock Ridge Holdings LLC",
        grantee_kind="entity",
        consideration_band="1m_2m",
        municipality="Alderbrook",
        vault_path="vault/county_deeds_area/pg-r3.json",
        ingested_at=datetime(2026, 7, 31, tzinfo=UTC),
    )
    pg_store.write_territorial_deed(deed)
    run = ResearchRunRecord(
        run_id=RunId("run-pg-r3"),
        deed_id=deed.deed_id,
        call_site=CallSite.R3,
        prompt_version="r3-v1",
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key="deed-pg-r3|R3|r3-v1|chain|current",
    )

    pg_store.persist(run)
    round_tripped = pg_store.lookup(run.cache_key)

    assert round_tripped is not None
    assert round_tripped.deed_id == deed.deed_id
    assert round_tripped.household_id is None
    assert round_tripped.identity_status is None


def test_the_two_roles_exist_and_render_ro_cannot_write(raw_conn, household) -> None:
    """Tech §9: ``operator`` rw via the jobs, ``render_ro`` read-only for render. A render
    path that could write a folio is a render path that can rewrite the evidence it is
    supposed to be reporting."""
    roles = {
        row["rolname"]
        for row in raw_conn.execute(
            "SELECT rolname FROM pg_roles WHERE rolname IN ('operator','render_ro')"
        ).fetchall()
    }
    assert roles == {"operator", "render_ro"}

    can_select = raw_conn.execute(
        "SELECT has_table_privilege('render_ro', 'fact', 'SELECT') AS ok"
    ).fetchone()
    can_insert = raw_conn.execute(
        "SELECT has_table_privilege('render_ro', 'fact', 'INSERT') AS ok"
    ).fetchone()
    assert can_select["ok"] is True
    assert can_insert["ok"] is False

    operator_insert = raw_conn.execute(
        "SELECT has_table_privilege('operator', 'fact', 'INSERT') AS ok"
    ).fetchone()
    assert operator_insert["ok"] is True
    operator_run_state_sequence = raw_conn.execute(
        """SELECT has_sequence_privilege(
               'operator', 'run_state_attempt_seq_seq', 'USAGE'
           ) AS ok"""
    ).fetchone()
    assert operator_run_state_sequence["ok"] is True


# --------------------------------------------------------------------------------------
# Identity spine + slots
# --------------------------------------------------------------------------------------


def test_creating_a_household_writes_every_slot_unknown(pg_store, household) -> None:
    snapshot = pg_store.snapshot(household)
    assert len(snapshot.slots) == len(pg_store.inventory)
    assert {slot.state for slot in snapshot.slots} == {SlotState.UNKNOWN}


def test_applicability_is_honoured_at_creation(pg_store) -> None:
    """A slot outside the household's applicable set exists — it simply does not count in
    the completeness denominator, and it cannot be resolved."""
    hh = HouseholdId("hh-narrow")
    pg_store.create_household(hh, "Narrow", applicable={"capacity_band"})
    snapshot = pg_store.snapshot(hh)
    applicable = {slot.slot_name for slot in snapshot.slots if slot.applicable}
    assert applicable == {"capacity_band"}


def test_people_round_trip_with_age_band_only(pg_store, household) -> None:
    pg_store.add_person(
        Person(
            person_id=PersonId("person-1"),
            household_id=household,
            full_name="Jordan Vale",
            kind=PersonKind.candidate,
            age_band="40s",
        )
    )
    people = pg_store.snapshot(household).people
    assert [p.full_name for p in people] == ["Jordan Vale"]
    assert people[0].age_band == "40s"
    assert not hasattr(people[0], "dob")


def test_household_municipality_reaches_the_snapshot_seed_attributes(pg_store, household) -> None:
    pg_store.update_household_geo(household, municipality="Alderbrook, NY", geo_anchors={})

    assert pg_store.snapshot(household).attributes == {"municipality": "Alderbrook, NY"}


def test_a_deterministic_slot_later_touched_by_research_stays_deterministic(
    pg_store, household
) -> None:
    """F4.9 / Tech §2: ``resolved_by`` records how the slot was FIRST resolved, while
    ``research_contributed`` goes sticky-TRUE. The research-free variant excludes on the
    flag, not on ``resolved_by`` — tagging this slot 'deterministic' alone would leak the
    research signal into the one claim the backtest promises is leakage-clean."""
    confirmed = SlotState.CONFIRMED
    pg_store.resolve(household, "capacity_band", confirmed, None, ResolvedBy.deterministic)
    pg_store.resolve(household, "capacity_band", confirmed, None, ResolvedBy.research)
    slot = pg_store.snapshot(household).slot("capacity_band")
    assert slot.resolved_by is ResolvedBy.deterministic
    assert slot.research_contributed is True


def test_the_enrich_cache_round_trips_and_upserts_on_its_key(pg_store, household) -> None:
    """``enrich_cache``'s first writer arrives at Phase 2 step 2.0; the table has existed
    since migration 0001. ``as_of`` is the cache stamp the TTL is measured from — the
    store never expires a row itself, because the TTL days are config (F3.2)."""
    assert pg_store.read_enrich_cache(household, "second_home_owner", "nys_parcel") is None

    stamp = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)
    pg_store.write_enrich_cache(
        EnrichCacheRow(
            household_id=household,
            field_name="second_home_owner",
            source="nys_parcel",
            value={"kind": "found", "value": True, "confidence": 0.9},
            as_of=stamp,
            ttl_class=TTLClass.property,
        )
    )
    row = pg_store.read_enrich_cache(household, "second_home_owner", "nys_parcel")
    assert row is not None
    assert row.value == {"kind": "found", "value": True, "confidence": 0.9}
    assert row.as_of == stamp
    assert row.ttl_class is TTLClass.property

    # A MISS caches exactly like a hit, and supersedes on the primary key: never pay twice
    # per season for the same nothing (Core logic 2).
    later = stamp + timedelta(days=31)
    pg_store.write_enrich_cache(
        EnrichCacheRow(
            household_id=household,
            field_name="second_home_owner",
            source="nys_parcel",
            value={"kind": "miss", "reason": "not_found"},
            as_of=later,
            ttl_class=TTLClass.property,
        )
    )
    refreshed = pg_store.read_enrich_cache(household, "second_home_owner", "nys_parcel")
    assert refreshed.value == {"kind": "miss", "reason": "not_found"}
    assert refreshed.as_of == later


# --------------------------------------------------------------------------------------
# Facts and point-in-time reads
# --------------------------------------------------------------------------------------


def _fact(household: HouseholdId, band: int, on: datetime) -> NewFact:
    return NewFact(
        household_id=household,
        category="capacity_band",
        body={"band": band},
        source_kind=SourceKind.operator_seed,
        source_date=on.date(),
        created_by="operator",
    )


def test_supersession_keeps_the_prior_row(pg_store, household) -> None:
    first = pg_store.append(_fact(household, 2, datetime(2026, 1, 1, tzinfo=UTC)))
    second = pg_store.append(_fact(household, 3, datetime(2026, 6, 1, tzinfo=UTC)))
    history = pg_store.fact_history(household)
    assert [f.fact_id for f in history] == [first, second]
    assert history[0].valid_to is not None, "the prior row is closed, not deleted"
    assert history[1].valid_to is None


def test_as_of_snapshots_walk_supersession_history(pg_store, household) -> None:
    """Point-in-time reconstruction is a query (Tech §7) — this is what the out-of-time
    backtest protocol rests on."""
    pg_store.append(_fact(household, 2, datetime(2026, 1, 1, tzinfo=UTC)))
    pg_store.append(_fact(household, 3, datetime(2026, 6, 1, tzinfo=UTC)))
    at_march = pg_store.snapshot(household, as_of=datetime(2026, 3, 1, tzinfo=UTC))
    assert [f.body["band"] for f in at_march.facts] == [2]
    assert at_march.as_of == datetime(2026, 3, 1, tzinfo=UTC)
    assert [f.body["band"] for f in pg_store.snapshot(household).facts] == [3]


def test_corroboration_is_counted_not_merged(pg_store, household) -> None:
    """Two runs returning the same claim from the same URL increment a counter on one fact
    rather than creating two (Tech §2) — the cheapest confidence signal the pass produces."""
    fact_id = pg_store.append(_fact(household, 2, datetime(2026, 1, 1, tzinfo=UTC)))
    pg_store.corroborate(fact_id, RunId("run-a"))
    pg_store.corroborate(fact_id, RunId("run-b"))
    facts = pg_store.facts_for(household)
    assert len(facts) == 1
    assert facts[0].corroborating_runs == 2


# --------------------------------------------------------------------------------------
# Queue, research runs, scores, run_state
# --------------------------------------------------------------------------------------


def test_the_entry_reason_reaches_the_snapshot(pg_store, household) -> None:
    """``surfaced_by`` is human-readable and rides all the way to the dossier header
    (Functional §2)."""
    pg_store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.manual_seed,
            strength=0.5,
            fired_at=datetime.now(tz=UTC),
            surfaced_by=MANUAL_SEED_SURFACED_BY,
        )
    )
    assert pg_store.queue[-1].surfaced_by == MANUAL_SEED_SURFACED_BY
    entry = pg_store.snapshot(household).entry
    assert entry is not None
    assert entry.kind is EntryKind.manual_seed
    assert entry.surfaced_by == MANUAL_SEED_SURFACED_BY


@pytest.mark.parametrize("name", sorted(GOLDEN_RESEARCH_RUNS))
def test_every_golden_run_round_trips(pg_store, name: str) -> None:
    """Refusals and ambiguities are completeness information and prompt-tuning signal, not
    failures to discard (Tech §3) — so all five outcomes must survive a round trip intact,
    claims included."""
    run = GOLDEN_RESEARCH_RUNS[name].record
    pg_store.persist(run)
    loaded = pg_store.lookup(run.cache_key)
    assert loaded is not None
    assert loaded.run_id == run.run_id
    assert loaded.identity_status is run.identity_status
    assert loaded.outcome is run.outcome
    assert [c.claim_id for c in loaded.claims] == [c.claim_id for c in run.claims]
    assert [c.slot for c in loaded.claims] == [c.slot for c in run.claims]
    assert loaded.narrative == run.narrative
    assert loaded.ambiguous_candidates == run.ambiguous_candidates
    assert Decimal(loaded.cost) == Decimal(run.cost)


def test_public_transaction_rolls_back_nested_store_writes(pg_store, household) -> None:
    """Research plans are atomic even though each store API also owns a write scope."""
    with pytest.raises(RuntimeError, match="sabotage"):
        with pg_store.transaction():
            pg_store.resolve(
                household,
                "capacity_band",
                SlotState.CONFIRMED,
                None,
                ResolvedBy.deterministic,
            )
            raise RuntimeError("sabotage")
    assert pg_store.snapshot(household).slot("capacity_band").state is SlotState.UNKNOWN


def test_ambiguous_parks_and_not_found_does_not(pg_store) -> None:
    """F3.12: conflating the two parks households for being private."""
    ambiguous = GOLDEN_RESEARCH_RUNS["ambiguous_common_name"].record
    not_found = GOLDEN_RESEARCH_RUNS["not_found_private"].record
    for run in (ambiguous, not_found):
        pg_store.create_household(run.household_id, str(run.household_id))
        pg_store.persist(run)
        pg_store.apply_research_outcome(run)

    assert pg_store.research_flags(ambiguous.household_id).research_blocked_ambiguous is True
    private = pg_store.research_flags(not_found.household_id)
    assert private.research_blocked_ambiguous is False
    assert private.last_run_id == not_found.run_id


def test_scores_round_trip_without_an_action_field(pg_store, household) -> None:
    pg_store.record_score(
        ScoreRow(
            household_id=household,
            fit=61.0,
            evidence_strength=48.0,
            completeness=0.31,
            quadrant=Quadrant.promising_thin,
            tier=Tier.B,
            families_evidenced=2,
            reason_codes=[ReasonCode(code="capacity_public", phrase="public capacity signal")],
            model_version="heuristic-v0",
        )
    )
    (row,) = pg_store.scores_for(household)
    assert row.quadrant is Quadrant.promising_thin
    assert row.reason_codes[0].code == "capacity_public"
    assert "recommended_action" not in ScoreRow.model_fields


def test_run_state_is_resumable(pg_store, household) -> None:
    """A crashed run restarts from the last completed stage per record (Tech §1) — the
    reason a killed-and-resumed ``mip run`` does not pay for research twice."""
    row = RunStateRow(
        run_id=RunId("run-1"),
        record_id=household,
        stage="research_deep",
        status=StageStatus.advanced,
        cost=Decimal("0.62"),
        completed_at=datetime.now(tz=UTC),
    )
    pg_store.record_run_state(row)
    pg_store.record_run_state(row.model_copy(update={"cost": Decimal("0.70")}))
    states = pg_store.run_state_for(RunId("run-1"), household)
    assert [s.stage for s in states] == ["research_deep"]
    assert states[0].cost == Decimal("0.7000")
    attempts = [state for state in pg_store.run_state_rows() if state.run_id == RunId("run-1")]
    assert [state.cost for state in attempts] == [Decimal("0.6200"), Decimal("0.7000")]


def test_the_call_log_is_durable_provenance(pg_store) -> None:
    """FR7 / Core rail 4: the producing model is provenance, not metadata. ``llm`` binds to
    ``record_call`` duck-typed — it never imports ``store`` — so this test is the seam."""
    from mip_contracts.enums import TaskKind
    from mip_contracts.ids import ModelRef
    from mip_contracts.llm import CallLogEntry

    pg_store.record_call(
        CallLogEntry(
            task=TaskKind.research_r2,
            model=ModelRef("anthropic/claude-sonnet-4"),
            gateway="openrouter",
            search_engine="provider_native",
            tokens_in=24_000,
            tokens_out=3_100,
            cost=Decimal("0.62"),
            modeled_cost=Decimal("0.60"),
            provider_reported_cost=Decimal("0.62"),
            provider_input_cost=Decimal("0.40"),
            provider_output_cost=Decimal("0.18"),
            provider_tool_cost=Decimal("0.04"),
            provider_generation_id="gen-durable-1",
            cost_source="provider_reported",
            duration_ms=8_400,
            searches_used=4,
            search_telemetry_source="usage.server_tool_use.web_search_requests",
        )
    )
    pg_store.record_call(
        CallLogEntry(
            task=TaskKind.research_review,
            model=ModelRef("google/gemini-2.5-pro"),
            cost=Decimal("0.04"),
        )
    )
    report = pg_store.cost_report()
    assert [call.task for call in report.calls] == [
        TaskKind.research_r2,
        TaskKind.research_review,
    ]
    assert report.calls[0].gateway == "openrouter"
    assert report.calls[0].searches_used == 4
    assert report.calls[0].search_telemetry_source == "usage.server_tool_use.web_search_requests"
    assert report.calls[0].modeled_cost == Decimal("0.600000")
    assert report.calls[0].provider_reported_cost == Decimal("0.620000")
    assert report.calls[0].provider_input_cost == Decimal("0.400000")
    assert report.calls[0].provider_output_cost == Decimal("0.180000")
    assert report.calls[0].provider_tool_cost == Decimal("0.040000")
    assert report.calls[0].provider_generation_id == "gen-durable-1"
    assert report.calls[0].cost_source == "provider_reported"
    assert report.calls[0].at is not None, "an unstamped call is an unauditable call"
    assert report.total_cost == Decimal("0.6600")


def test_the_call_log_accepts_subscription_included_cost_provenance(pg_store) -> None:
    from mip_contracts.enums import TaskKind
    from mip_contracts.ids import ModelRef
    from mip_contracts.llm import CallLogEntry

    pg_store.record_call(
        CallLogEntry(
            task=TaskKind.research_r2,
            model=ModelRef("codex/gpt-5.6-sol"),
            gateway="codex-cli",
            cost=Decimal("0"),
            modeled_cost=Decimal("1.23"),
            provider_reported_cost=Decimal("0"),
            provider_generation_id="subscription-generation-1",
            cost_source="subscription_included",
        )
    )

    call = pg_store.cost_report().calls[-1]
    assert call.cost == Decimal("0.0000")
    assert call.modeled_cost == Decimal("1.230000")
    assert call.cost_source == "subscription_included"


def test_a_call_log_row_carries_the_research_run_it_was_spent_on(pg_store, household) -> None:
    """Issue 103. ``research_run_id`` is a correlation id, not a foreign key: ``llm`` writes
    the call row while the run is still in flight, so a REFERENCES constraint would reject
    the rows it exists to carry. What must hold is the join, and that an unattributed row
    still reads — every call logged before the cutover is one."""
    from mip_contracts.enums import TaskKind
    from mip_contracts.ids import ModelRef
    from mip_contracts.llm import CallLogEntry

    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"household_id": household, "cache_key": "call-attribution-key"}
    )
    pg_store.persist(run)
    pg_store.record_call(
        CallLogEntry(
            task=TaskKind.research_r2,
            model=ModelRef("anthropic/claude-sonnet-4"),
            cost=Decimal("1.25"),
            research_run_id=run.run_id,
        )
    )
    pg_store.record_call(CallLogEntry(task=TaskKind.light_score, model=ModelRef("local/screen")))

    report = pg_store.cost_report()
    assert [call.research_run_id for call in report.calls] == [run.run_id, None]

    joined = pg_store._fetchall(
        """
        SELECT c.cost, r.household_id
          FROM call_log c JOIN research_run r ON r.run_id = c.research_run_id
        """
    )
    assert joined == [{"cost": Decimal("1.2500"), "household_id": household}]


def test_a_render_review_call_row_is_bound_to_its_render_by_a_real_foreign_key(
    pg_store, household
) -> None:
    """Issue 186, and the asymmetry with the test above. The render row is committed and
    moved to ``review_pending`` before the reviewer is called, so this parent already exists
    when the money is spent — a REFERENCES constraint rejects nothing it exists to carry,
    and an id pointing at no render is refused rather than silently stored."""
    import psycopg

    from mip_contracts.enums import RenderKind, TaskKind
    from mip_contracts.ids import ModelRef, RenderId
    from mip_contracts.llm import CallLogEntry
    from mip_contracts.render import RenderDoc

    render_id = pg_store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    pg_store.record_call(
        CallLogEntry(
            task=TaskKind.render_review,
            model=ModelRef("x-ai/grok-4"),
            cost=Decimal("0.05"),
            render_id=render_id,
        )
    )

    assert [call.render_id for call in pg_store.cost_report().calls] == [render_id]
    joined = pg_store._fetchall(
        """
        SELECT c.cost, r.household_id
          FROM call_log c JOIN render r ON r.render_id = c.render_id
        """
    )
    assert joined == [{"cost": Decimal("0.0500"), "household_id": household}]

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pg_store.record_call(
            CallLogEntry(
                task=TaskKind.render_review,
                model=ModelRef("x-ai/grok-4"),
                render_id=RenderId("render-that-never-existed"),
            )
        )


def _log_call(store, **overrides) -> None:
    """One call_log row with the fields per-run spend reads, everything else defaulted."""
    from mip_contracts.enums import TaskKind
    from mip_contracts.ids import ModelRef
    from mip_contracts.llm import CallLogEntry

    fields: dict = {
        "task": TaskKind.research_r2,
        "model": ModelRef("anthropic/claude-sonnet-4"),
        "cost": Decimal("1.00"),
    }
    fields.update(overrides)
    store.record_call(CallLogEntry(**fields))


def test_research_spend_rolls_up_per_run_and_breaks_each_run_down_by_task(
    pg_store, household
) -> None:
    """Issue 185. ``cost_report()`` answers "all of it, all time" by loading every row; this
    answers "what did this run cost", in SQL, and reaches the household through
    ``research_run`` rather than by putting identity on a telemetry table."""
    from mip_contracts.enums import TaskKind

    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"household_id": household, "cache_key": "spend-rollup-key"}
    )
    pg_store.persist(run)
    _log_call(pg_store, research_run_id=run.run_id, cost=Decimal("1.25"), searches_used=4)
    _log_call(pg_store, research_run_id=run.run_id, cost=Decimal("0.75"), searches_used=2)
    _log_call(
        pg_store,
        research_run_id=run.run_id,
        task=TaskKind.research_review,
        cost=Decimal("0.10"),
    )

    [rolled] = pg_store.research_spend().runs
    assert rolled.run_id == run.run_id
    assert rolled.household_id == household
    assert rolled.calls == 3
    assert rolled.cost == Decimal("2.1000")
    assert rolled.searches_used == 6
    assert [(spend.task, spend.calls, spend.cost) for spend in rolled.by_task] == [
        (TaskKind.research_r2, 2, Decimal("2.0000")),
        (TaskKind.research_review, 1, Decimal("0.1000")),
    ]


def test_research_spend_separates_pre_cutover_rows_from_uncorrelated_call_sites(
    pg_store, household
) -> None:
    """The reason this API exists. Both populations carry ``research_run_id IS NULL`` for
    unrelated reasons, and neither is zero: reported as one bucket — or dropped — the work
    done before the attribution cutover reached this database reads as free."""
    from datetime import timedelta

    from mip_contracts.enums import TaskKind
    from mip_contracts.llm import SpendAttributionCause

    cutover = pg_store.research_spend().cutover_at
    assert cutover is not None, "the column exists, so its migration is in the ledger"

    _log_call(pg_store, cost=Decimal("3.00"), at=cutover - timedelta(hours=1))
    _log_call(pg_store, task=TaskKind.render_review, cost=Decimal("0.20"))
    _log_call(pg_store, task=TaskKind.dossier_prose, cost=Decimal("0.30"))

    report = pg_store.research_spend()
    assert report.runs == ()
    assert [(row.cause, row.task, row.cost) for row in report.unattributed] == [
        (SpendAttributionCause.PRE_CUTOVER, TaskKind.research_r2, Decimal("3.0000")),
        (SpendAttributionCause.UNCORRELATED_SITE, TaskKind.dossier_prose, Decimal("0.3000")),
        (SpendAttributionCause.UNCORRELATED_SITE, TaskKind.render_review, Decimal("0.2000")),
    ]
    assert report.unattributed_for(SpendAttributionCause.PRE_CUTOVER) == Decimal("3.0000")
    assert report.unattributed_for(SpendAttributionCause.UNCORRELATED_SITE) == Decimal("0.5000")


def test_research_spend_totals_account_for_every_logged_dollar(pg_store, household) -> None:
    """The property that makes the report unmisreadable: what the runs cost and what could
    not be attributed sum to what was actually spent, and to what ``cost_report()`` sees."""
    from datetime import timedelta

    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"household_id": household, "cache_key": "spend-total-key"}
    )
    pg_store.persist(run)
    cutover = pg_store.research_spend().cutover_at
    assert cutover is not None
    _log_call(pg_store, research_run_id=run.run_id, cost=Decimal("2.00"))
    _log_call(pg_store, cost=Decimal("3.00"), at=cutover - timedelta(hours=1))
    _log_call(pg_store, cost=Decimal("0.50"))

    report = pg_store.research_spend()
    assert report.attributed_cost == Decimal("2.0000")
    assert report.unattributed_cost == Decimal("3.5000")
    assert report.total_cost == pg_store.cost_report().total_cost == Decimal("5.5000")


def test_research_spend_keeps_the_spend_of_a_run_that_never_persisted(pg_store) -> None:
    """``research_run_id`` is a correlation id, not a foreign key: it is stamped before
    dispatch, so a process that died mid-chain leaves attributed calls with no parent row.
    An inner join would move that real spend to the unattributed side, where it is not."""
    from mip_contracts.ids import RunId

    _log_call(pg_store, research_run_id=RunId("run-never-landed"), cost=Decimal("4.00"))

    [orphan] = pg_store.research_spend().runs
    assert orphan.run_id == "run-never-landed"
    assert orphan.household_id is None, "no run row means no household, not a guessed one"
    assert orphan.cost == Decimal("4.0000")


def test_research_spend_bounds_both_populations_on_since(pg_store, household) -> None:
    """``since`` is the bound the runbook asks every attribution query to carry. It has to
    apply to the unattributed side too, or a bounded window still drags in old NULLs."""
    from datetime import timedelta

    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"household_id": household, "cache_key": "spend-since-key"}
    )
    pg_store.persist(run)
    cutover = pg_store.research_spend().cutover_at
    assert cutover is not None
    old = cutover - timedelta(days=2)
    _log_call(pg_store, research_run_id=run.run_id, cost=Decimal("9.00"), at=old)
    _log_call(pg_store, cost=Decimal("8.00"), at=old)
    _log_call(pg_store, research_run_id=run.run_id, cost=Decimal("1.00"))

    report = pg_store.research_spend(since=cutover)
    assert report.since == cutover
    assert report.total_cost == Decimal("1.0000")
    assert report.unattributed == ()
    assert [run_spend.cost for run_spend in report.runs] == [Decimal("1.0000")]


def test_research_spend_refuses_to_guess_a_cutover_the_ledger_does_not_record(
    pg_store, raw_conn
) -> None:
    """A schema whose migration ledger has no attribution-cutover row cannot tell the two causes
    apart. Naming that state is the honest answer; splitting it anyway would invent the
    boundary the whole API exists to derive."""
    from mip_contracts.llm import SpendAttributionCause
    from mip_store.migrations import RESEARCH_CALL_ATTRIBUTION_VERSION

    _log_call(pg_store, cost=Decimal("1.50"))
    applied_at = pg_store.research_spend().cutover_at
    raw_conn.execute(
        "DELETE FROM schema_migrations WHERE version = %s", (RESEARCH_CALL_ATTRIBUTION_VERSION,)
    )
    try:
        report = pg_store.research_spend()
        assert report.cutover_at is None
        assert [row.cause for row in report.unattributed] == [SpendAttributionCause.CUTOVER_UNKNOWN]
        assert report.unattributed_cost == Decimal("1.5000")
    finally:
        raw_conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (%s, %s)",
            (RESEARCH_CALL_ATTRIBUTION_VERSION, applied_at),
        )


def test_research_spend_ranks_runs_by_what_they_cost(pg_store, household) -> None:
    from mip_contracts.ids import RunId

    for run_id, cost in (("run-cheap", "0.50"), ("run-dear", "5.00"), ("run-mid", "2.00")):
        _log_call(pg_store, research_run_id=RunId(run_id), cost=Decimal(cost))

    assert [run.run_id for run in pg_store.research_spend().runs] == [
        "run-dear",
        "run-mid",
        "run-cheap",
    ]


def test_the_call_log_sink_is_discoverable_by_name(pg_store) -> None:
    """``mip_llm.sink_for_store`` binds by ``getattr(store, "record_call")`` and falls back
    to an in-memory log when the attribute is missing — a silent fallback, so the seam is
    asserted here by name rather than by importing another component (Architecture E.1)."""
    assert callable(getattr(pg_store, "record_call", None))


def test_outcomes_are_read_not_invented(pg_store, household) -> None:
    pg_store.record_outcome(
        OutcomeEvent(
            household=household,
            kind="toured",  # type: ignore[arg-type]
            observed_at=datetime.now(tz=UTC),
            crm_ref="crm-9",
        )
    )
    assert [e.crm_ref for e in pg_store.outcome_events(household)] == ["crm-9"]


def test_appearances_accumulate_across_renders(pg_store, household) -> None:
    from mip_contracts.enums import RenderKind
    from mip_contracts.render import RenderDoc

    now = datetime.now(tz=UTC)
    for offset in range(2):
        render_id = pg_store.create_draft(RenderDoc(kind=RenderKind.digest))
        pg_store.record_appearance(household, render_id, now + timedelta(days=offset))
    assert len(pg_store.appearances(household)) == 2


# --------------------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------------------


def test_reads_are_audited(pg_store, household) -> None:
    """Every folio read/write writes ``audit`` (F9.9). Postgres has no SELECT trigger, so
    the read half is the API's job — and it is still not optional."""
    before = len(pg_store.audit_for("household", household))
    pg_store.snapshot(household)
    after = pg_store.audit_for("household", household)
    assert len(after) == before + 1
    assert after[-1].action == "read"


def test_writes_name_their_actor(pg_store, household) -> None:
    pg_store.append(_fact(household, 2, datetime(2026, 1, 1, tzinfo=UTC)))
    rows = [row for row in pg_store.audit if row.object_kind == "fact"]
    assert rows and rows[-1].actor == "operator"


# --------------------------------------------------------------------------------------
# MVP-stub surfaces
# --------------------------------------------------------------------------------------


def test_stubbed_write_surfaces_refuse_rather_than_no_op(pg_store) -> None:
    """The rule survives its last case. A stubbed write must refuse, never no-op.

    Phase 8.6 emptied the inventory: ``replace_edges`` was the only entry and the graph is
    no longer a stub, so the flat projection is a real atomic swap. The assertion is kept
    and inverted rather than deleted — the day something new is stubbed, it belongs in this
    tuple, and a test that had been removed would not say so.
    """
    assert NOT_IN_MVP_SURFACES == ()
    pg_store.replace_edges([])  # a real swap now, and an empty one is a legal swap
    assert pg_store.snapshot(HouseholdId("hh-nobody")).graph.strongest_tie is None
    pg_store.set("surfacing_bar", 0.4, "test")
    assert pg_store.get("surfacing_bar").reason == "test"
    assert pg_store.replace_anchor_index([]).anchor_count == 0


def test_stubbed_read_surfaces_answer_empty(pg_store) -> None:
    """Empty is an answer. An undetected tie is UNKNOWN, never a negative (F4.4), so the
    graph read must not raise into the scorer's lap."""
    assert pg_store.read_anchor_index() == ([], None)
    assert pg_store.snapshot(HouseholdId("hh-nobody")).graph.strongest_tie is None


def test_anchor_index_rows_read_back_when_something_writes_them(raw_conn, pg_store) -> None:
    """The DDL is real even though the builder is not (MVP §2: watch is STUB) — so the
    read model is exercised against real rows rather than only against emptiness."""
    pg_store.create_household(HH, "Vale Household")
    pg_store.add_person(
        Person(
            person_id=PersonId("person-anchor"),
            household_id=HH,
            full_name="Jordan Vale",
            kind=PersonKind.member,
        )
    )
    raw_conn.execute(
        "INSERT INTO anchor_index (person_id, anchor_kind, value_normalized, geo_lat, geo_lon)"
        " VALUES ('person-anchor', 'employer', 'vale payments', 40.7, -100.0)"
    )
    rows, stamp = pg_store.read_anchor_index()
    assert rows == [
        AnchorIndexRow(
            person_id=PersonId("person-anchor"),
            anchor_kind="employer",  # type: ignore[arg-type]
            value_normalized="vale payments",
            geo=(40.7, -100.0),
        )
    ]
    assert stamp is None


def test_watch_hit_match_and_event_round_trip_through_postgres(pg_store) -> None:
    pg_store.create_household(HH, "Vale Household")
    person = Person(
        person_id=PersonId("person-watch-pg"),
        household_id=HH,
        full_name="Jordan Vale",
        kind=PersonKind.member,
    )
    pg_store.add_person(person)
    hit = RawHit(
        hit_id="hit-watch-pg",
        feed_id="fixture",
        url="https://news.test/watch-pg",
        title="Jordan Vale appointed",
        dedupe_hash="watch-pg-dedupe",
    )
    assert pg_store.record_raw_hit(hit) is True
    assert pg_store.record_raw_hit(hit) is False
    match = Match(
        match_id="match-watch-pg",
        hit_id=hit.hit_id,
        person_id=person.person_id,
        score=1.0,
        anchors_hit=[AnchorKind.name_variant, AnchorKind.employer],
        state=MatchState.confirmed,
        confirmed_by="multi_anchor",
        confirmed_at=datetime.now(tz=UTC),
    )
    pg_store.record_match(match)
    event_id = pg_store.record(
        WatchEvent(
            person_id=person.person_id,
            match_id=match.match_id,
            kind=EventKind.milestone,
            occurred_at=datetime.now(tz=UTC),
            summary="Appointed chair",
            evidence={"source_url": hit.url},
        )
    )
    [event] = pg_store.events_for_digest()
    assert event.event_id == event_id and event.evidence["source_url"] == hit.url


def test_operator_status_readers_cover_dials_cadence_and_the_watch_bucket(pg_store) -> None:
    pg_store.create_household(HH, "Status Household")
    person = Person(
        person_id=PersonId("person-status-pg"),
        household_id=HH,
        full_name="Status Person",
        kind=PersonKind.member,
    )
    pg_store.add_person(person)
    hit = RawHit(
        hit_id="hit-status-pg",
        feed_id="fixture",
        url="https://news.test/status-pg",
        dedupe_hash="status-pg-dedupe",
    )
    assert pg_store.record_raw_hit(hit) is True
    pg_store.record_match(
        Match(
            match_id="match-status-pg",
            hit_id=hit.hit_id,
            person_id=person.person_id,
            score=0.5,
            anchors_hit=[AnchorKind.employer],
            state=MatchState.possible,
        )
    )
    pg_store.set("surfacing_bar", 0.15, "status fixture")
    row = RunStateRow(
        run_id=RunId("run-nightly-2026-07"),
        record_id=HH,
        stage="ingest",
        status=StageStatus.advanced,
        cost=Decimal("0"),
        completed_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    pg_store.record_run_state(row)

    assert [item.dial for item in pg_store.list_dials()] == ["surfacing_bar"]
    assert pg_store.run_state_rows() == [row]
    [bucket] = pg_store.operator_bucket()
    assert bucket.match.match_id == "match-status-pg" and bucket.seen_at is not None


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------


def test_a_bad_dsn_surfaces_as_a_connection_error_not_a_silent_fallback() -> None:
    """``open_store`` refuses to start rather than handing back something store-shaped
    that loses every write."""
    from mip_store import open_store

    with pytest.raises(psycopg.Error):
        open_store("postgresql://mip:mip@127.0.0.1:1/none-such", migrate=False)


def test_delivery_claim_skips_failed_non_retryable_in_both_stores(pg_store) -> None:
    from mip_contracts.enums import RenderKind
    from mip_contracts.render import RenderDoc

    now = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
    for store in (InMemoryStore(), pg_store):
        render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
        delivery_key = f"render:{render_id}:email"
        claim = store.claim_delivery(
            delivery_key,
            render_id=render_id,
            channel="email",
            event_id=None,
            now=now,
            lease_seconds=300,
        )
        assert claim is not None
        assert claim.claim_token is not None

        # Simulate timeout failure marked retryable=False
        store.fail_delivery(
            delivery_key,
            claim.claim_token,
            reason="SMTP connection timed out",
            retryable=False,
            now=now + timedelta(seconds=10),
        )

        # Second claim: must NOT be claimable
        second_claim = store.claim_delivery(
            delivery_key,
            render_id=render_id,
            channel="email",
            event_id=None,
            now=now + timedelta(seconds=20),
            lease_seconds=300,
        )
        assert second_claim is None, (
            f"{type(store).__name__} must not re-claim non-retryable failed delivery"
        )

        uncertain = store.list_uncertain_deliveries()
        assert len(uncertain) == 1
        assert uncertain[0].delivery_key == delivery_key

        # Resolve not-sent -> retryable
        resolved_retry = store.resolve_delivery(delivery_key, sent=False)
        assert resolved_retry.retryable is True
        assert store.list_uncertain_deliveries() == []

        # Claim can now be acquired
        retried_claim = store.claim_delivery(
            delivery_key,
            render_id=render_id,
            channel="email",
            event_id=None,
            now=now + timedelta(seconds=30),
            lease_seconds=300,
        )
        assert retried_claim is not None
        assert retried_claim.claim_token is not None

        # Fail again with timeout
        store.fail_delivery(
            delivery_key,
            retried_claim.claim_token,
            reason="second timeout",
            retryable=False,
            now=now + timedelta(seconds=40),
        )
        assert len(store.list_uncertain_deliveries()) == 1

        # Resolve sent -> delivered
        resolved_sent = store.resolve_delivery(
            delivery_key, sent=True, note="operator confirmed sent"
        )
        assert resolved_sent.state == "delivered"
        assert resolved_sent.retryable is False
        assert store.list_uncertain_deliveries() == []
        assert store.delivery_receipt(delivery_key) is not None

        # resolve_delivery must refuse anything that isn't currently an uncertain send
        # (state='failed', retryable=False). A delivered row is the #818 double-send bug:
        # --not-sent on it must not reopen it for a fresh claim.
        with pytest.raises(ValueError, match="not an uncertain send"):
            store.resolve_delivery(delivery_key, sent=False)
        assert store.list_uncertain_deliveries() == []
        assert store.delivery_receipt(delivery_key) is not None
        reclaimed = store.claim_delivery(
            delivery_key,
            render_id=render_id,
            channel="email",
            event_id=None,
            now=now + timedelta(seconds=50),
            lease_seconds=300,
        )
        assert reclaimed is not None
        assert reclaimed.state == "delivered", "refused resolve must not reopen a sent delivery"

        # Running the same refusal again is safe: still refused, still unchanged.
        with pytest.raises(ValueError, match="not an uncertain send"):
            store.resolve_delivery(delivery_key, sent=False)
        assert store.delivery_receipt(delivery_key) is not None

        # A live claim (in progress, not yet failed) must also be refused, in both
        # directions, and left untouched.
        live_render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
        live_delivery_key = f"render:{live_render_id}:email"
        live_claim = store.claim_delivery(
            live_delivery_key,
            render_id=live_render_id,
            channel="email",
            event_id=None,
            now=now + timedelta(seconds=60),
            lease_seconds=300,
        )
        assert live_claim is not None
        assert live_claim.state == "claimed"

        with pytest.raises(ValueError, match="not an uncertain send"):
            store.resolve_delivery(live_delivery_key, sent=True)
        with pytest.raises(ValueError, match="not an uncertain send"):
            store.resolve_delivery(live_delivery_key, sent=False)
        assert store.delivery_receipt(live_delivery_key) is None
        second_live_claim = store.claim_delivery(
            live_delivery_key,
            render_id=live_render_id,
            channel="email",
            event_id=None,
            now=now + timedelta(seconds=61),
            lease_seconds=300,
        )
        assert second_live_claim is None, (
            "a live lease must still block a second claim after the refused resolve calls"
        )

        # An unknown delivery key is refused too.
        with pytest.raises(KeyError):
            store.resolve_delivery("no-such-delivery-key", sent=True)
