"""ADR-0024 slice 3's guarded repair move, asserted past the API rather than at it.

The conformance suite proves the two stores answer the same way through the public API.
What it cannot prove is what this slice actually claims: that the move is all-or-nothing in
the database, that no ``person_profile`` provenance row is touched by any of it, that a
superseded profile is frozen by a trigger and not by a repository check, and that the
runtime holds exactly the authority the baseline grants it and no more.

Nothing here exports a DSN.  ``dsn``/``pg_store`` come from ``conftest.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest

from mip_contracts.domain import NewFact, Person
from mip_contracts.enums import (
    DateStatus,
    IdentitySourceKind,
    PersonKind,
    ResolvedBy,
    SlotState,
    SourceKind,
)
from mip_contracts.errors import SlotNotApplicable
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileRepairKind,
    ProfileResearchPosture,
    SlotRef,
    successor_profile_id,
)

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
HH_A = HouseholdId("hh-295-move-a")
HH_B = HouseholdId("hh-295-move-b")
PERSON_A = PersonId("person-295-move-a")
PERSON_B = PersonId("person-295-move-b")
DISPOSITION = "operator-disposition:295-slice3"


def _ref(upstream: str) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id=upstream,
        observed_at=NOW,
        payload_fingerprint="f" * 64,
    )


def _household(pg_store, household: HouseholdId, person: PersonId, name: str) -> None:
    pg_store.create_household(
        household,
        name,
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name=name,
                kind=PersonKind.candidate,
            )
        ],
    )


def _profile(pg_store, household: HouseholdId, person: PersonId, name: str) -> PersonProfile:
    return pg_store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId(f"profile-295-move-{person}"),
            household_id=household,
            person_id=person,
            display_name=name,
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref=f"patron_crm:{person}",
            instantiated_at=NOW,
        )
    )


def _seed_two_profiled_households(pg_store) -> tuple[PersonProfile, PersonProfile]:
    _household(pg_store, HH_A, PERSON_A, "Anne")
    _household(pg_store, HH_B, PERSON_B, "Brett")
    anne = _profile(pg_store, HH_A, PERSON_A, "Anne")
    brett = _profile(pg_store, HH_B, PERSON_B, "Brett")
    pg_store.record_source_ref(PERSON_B, _ref("brett-crm-1"))
    return anne, brett


def _profile_rows(pg_store) -> list[dict[str, object]]:
    return pg_store._fetchall("SELECT * FROM person_profile ORDER BY profile_id", ())


# ----------------------------------------------------------------------------------
# The legacy path, byte for byte
# ----------------------------------------------------------------------------------


def test_a_repair_without_a_disposition_reference_still_refuses_word_for_word(pg_store) -> None:
    """Slice 3's whole opt-in is one keyword argument, and the old path must not notice it.

    The message is asserted in full, not by substring: the refusal text is the thing
    ADR-0024's Context quotes, `test_issue_283_profiles.py` matches on, and the operator
    reads.  A profile-aware repair is not allowed to reword it on its way past.
    """

    _seed_two_profiled_households(pg_store)
    expected = (
        "identity repair must complete before PersonProfile instantiation; "
        "profile-owned slot evidence cannot be transferred across people "
        f"(refused: household {HH_A} already holds a PersonProfile)"
    )
    with pytest.raises(ValueError) as merge_refusal:
        pg_store.repair_merge(
            PERSON_A, PERSON_B, reason="duplicate", operator="operator", apply=True
        )
    assert str(merge_refusal.value) == expected

    with pytest.raises(ValueError) as split_refusal:
        pg_store.repair_split(
            PERSON_A,
            [_ref("brett-crm-1")],
            reason="two people",
            operator="operator",
            new_person_id=PersonId("person-295-move-new"),
            new_household_id=HouseholdId("hh-295-move-new"),
            apply=True,
        )
    # The split refusal names the *source* household, which is the half that had no test at
    # all before this slice (ADR-0024 Context).
    assert str(split_refusal.value) == expected


def test_an_unprofiled_person_in_a_profiled_household_is_still_refused(pg_store) -> None:
    """The path ADR-0024's Context named as having no test at all.

    The baseline profiles exactly one person per household, so an ordinary post-ingest household
    — a candidate plus a spouse added through `add_person` — has one profiled person and
    one unprofiled one.  Slice 1 made the guard household-scoped precisely so a repair
    naming only the unprofiled people is refused; assert that, because it is the shape a
    person-scoped guard let through.
    """

    spouse_a, spouse_b = PersonId("person-295-move-a2"), PersonId("person-295-move-b2")
    _seed_two_profiled_households(pg_store)
    for household, person, name in ((HH_A, spouse_a, "Anne Spouse"), (HH_B, spouse_b, "Brett S")):
        pg_store.add_person(
            Person(person_id=person, household_id=household, full_name=name, kind=PersonKind.member)
        )
    pg_store.record_source_ref(spouse_b, _ref("spouse-crm-1"))

    assert pg_store.profile_for_person(HH_A, spouse_a) is None
    assert pg_store.profile_for_person(HH_B, spouse_b) is None
    with pytest.raises(ValueError, match="before PersonProfile instantiation"):
        pg_store.repair_merge(
            spouse_a, spouse_b, reason="duplicate", operator="operator", apply=True
        )


# ----------------------------------------------------------------------------------
# The move itself
# ----------------------------------------------------------------------------------


def test_a_profile_aware_merge_supersedes_rather_than_moving_a_profile(pg_store) -> None:
    anne, brett = _seed_two_profiled_households(pg_store)
    before = _profile_rows(pg_store)

    result = pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="filed as two people, is one",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )

    assert result.applied is True
    assert result.superseded_profile_id == str(brett.profile_id)
    assert result.successor_profile_id == str(anne.profile_id)
    # ADR-0024 §1: the profile does not follow the person.  Both rows are exactly as they
    # were — asserted on the stored rows, not on the API's reading of them.
    assert _profile_rows(pg_store) == before
    link = pg_store.supersession_for(brett.profile_id)
    assert link is not None
    assert link.successor_profile_id == anne.profile_id
    assert link.repair_kind is ProfileRepairKind.MERGE
    assert link.disposition_ref == DISPOSITION
    assert pg_store.profile_lineage(anne.profile_id) == (brett.profile_id, anne.profile_id)


def test_a_merge_into_an_unprofiled_survivor_instantiates_a_deterministic_operator_successor(
    pg_store,
) -> None:
    """The successor is an operator act with a named human and a disposition reference.

    ADR-0024 §1: B "gets the right authority for free" — `person_profile_operator_human`
    and `person_profile_operator_source` are what a household change ought to demand, and
    the repair is unable to complete without them.
    """

    _household(pg_store, HH_A, PERSON_A, "Anne")
    _household(pg_store, HH_B, PERSON_B, "Brett")
    brett = _profile(pg_store, HH_B, PERSON_B, "Brett")
    pg_store.record_source_ref(PERSON_B, _ref("brett-crm-1"))

    expected = successor_profile_id(
        repair_kind=ProfileRepairKind.MERGE,
        superseded_profile_id=brett.profile_id,
        destination_household_id=HH_A,
        person_id=PERSON_A,
    )
    result = pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="dup",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )
    assert result.successor_profile_id == str(expected)

    successor = pg_store.profile_for_person(HH_A, PERSON_A)
    assert successor is not None
    assert successor.profile_id == expected
    assert successor.instantiation_basis is ProfileInstantiationBasis.operator
    assert successor.instantiated_by_human == "operator"
    assert successor.instantiation_source_ref == DISPOSITION
    # `profile_count=0` makes it the destination household's origin, exactly as ADR-0024 §1
    # says the origin bookkeeping composes without change.
    assert successor.is_origin_profile is True
    # ADR-0024 §2 cadence: a merge successor inherits the clock rather than re-buying the
    # confirmation the store already holds against the same person.
    assert successor.research_posture is brett.research_posture
    assert successor.next_refresh_due_at == brett.next_refresh_due_at


def test_a_split_successor_is_parked_and_the_repair_spends_nothing(pg_store) -> None:
    """ADR-0024 §6.2, ruled by the operator: park until the standing refresh window.

    This is a property to test, not a default to inherit.  Nothing is queued, nothing is
    due, and the successor is `not_yet_researched` — for *either* side of the split.
    """

    from mip_research.profile_orchestration import profiles_due_for_refresh

    _household(pg_store, HH_A, PERSON_A, "Fused")
    fused = _profile(pg_store, HH_A, PERSON_A, "Fused")
    keep, move = _ref("fused-keep"), _ref("fused-move")
    pg_store.record_source_ref(PERSON_A, keep)
    pg_store.record_source_ref(PERSON_A, move)
    fact_id = pg_store.append(
        NewFact(
            household_id=HH_A,
            person_id=PERSON_A,
            category="role",
            body={"title": "Founder"},
            source_kind=SourceKind.operator_seed,
            created_by="test",
            date_status=DateStatus.undated,
        )
    )
    pg_store.link_fact_source_refs(fact_id, [move])
    pg_store.resolve_profile_slot(
        SlotRef(
            household_id=HH_A,
            person_id=PERSON_A,
            slot_name="exec_or_founder_role",
        ),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )

    new_person = PersonId("person-295-move-extracted")
    new_household = HouseholdId("hh-295-move-extracted")
    cost_before = pg_store.cost_report()
    result = pg_store.repair_split(
        PERSON_A,
        [move],
        reason="two people filed as one",
        operator="operator",
        new_person_id=new_person,
        new_household_id=new_household,
        apply=True,
        disposition_ref=DISPOSITION,
    )
    assert result.applied is True
    assert result.moved_slots == ("exec_or_founder_role",)
    # A split supersedes nothing: its source person stays live in the source household and
    # `person_profile_person_once` forbids replacing their profile.  See the baseline's
    # guarded-move commentary.
    assert result.superseded_profile_id is None
    assert pg_store.supersession_for(fused.profile_id) is None
    source_receipt = pg_store.latest_household_projection(HH_A)
    assert source_receipt is not None
    source_slot = next(
        slot
        for slot in source_receipt.projection.projected_slots
        if slot.slot_name == "exec_or_founder_role"
    )
    assert source_slot.state is SlotState.UNKNOWN
    assert source_slot.contributing_fact_ref is None

    successor = pg_store.profile_for_person(new_household, new_person)
    assert successor is not None
    assert successor.research_posture is ProfileResearchPosture.not_yet_researched
    assert successor.last_research_attempt_at is None
    assert successor.next_refresh_due_at is not None
    assert successor.next_refresh_due_at > NOW

    # Spends nothing: neither side is due now and no work item exists.
    assert (
        profiles_due_for_refresh(
            [successor, pg_store.profile_for_person(HH_A, PERSON_A)],
            now=successor.instantiated_at,
            # A split supersedes nothing (the baseline's rule), so slice 5's filter has nothing to
            # remove here and the parking is doing all the work.
            superseded_profile_ids=frozenset(),
        )
        == ()
    )
    assert pg_store.queued_candidates() == []
    assert pg_store.cost_report() == cost_before
    assert (
        pg_store._fetchall(
            "SELECT queue_seq FROM candidate_queue WHERE household_id = ANY(%s)",
            ([str(HH_A), str(new_household)],),
        )
        == []
    )
    assert (
        pg_store._fetchall(
            "SELECT run_id FROM research_run WHERE profile_id=%s", (str(successor.profile_id),)
        )
        == []
    )


def test_the_successor_re_resolves_the_moved_fact_without_a_successor_overlay(
    pg_store,
) -> None:
    """The successor starts UNKNOWN and resolves only through the ordinary guarded writer."""

    anne, brett = _seed_two_profiled_households(pg_store)
    fact_id = pg_store.append(
        NewFact(
            household_id=HH_B,
            person_id=PERSON_B,
            category="role",
            body={"title": "Founder"},
            source_kind=SourceKind.operator_seed,
            created_by="test",
            date_status=DateStatus.undated,
        )
    )
    pg_store.link_fact_source_refs(fact_id, [_ref("brett-crm-1")])
    pg_store.resolve_profile_slot(
        SlotRef(household_id=HH_B, person_id=PERSON_B, slot_name="exec_or_founder_role"),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )

    result = pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="dup",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )

    assert result.restored_slots == ("exec_or_founder_role",)
    assert result.restoration_conflicts == ()
    restored = next(
        slot
        for slot in pg_store.slots_for_profile(HH_A, PERSON_A)
        if slot.slot_name == "exec_or_founder_role"
    )
    assert restored.state is SlotState.CONFIRMED
    assert restored.fact_ref == fact_id
    # Raw rows remain historical evidence: the fact's base owner is Brett while its latest
    # assignment and the restored base slot describe Anne in the destination household.
    raw_owner = pg_store._fetchone(
        "SELECT household_id, person_id FROM fact WHERE fact_id=%s", (fact_id,)
    )
    assert raw_owner == {"household_id": str(HH_B), "person_id": str(PERSON_B)}
    effective_owner = pg_store._fetchone(
        """SELECT household_id, person_id FROM identity_fact_assignment
             WHERE fact_id=%s ORDER BY assignment_seq DESC LIMIT 1""",
        (fact_id,),
    )
    assert effective_owner == {"household_id": str(HH_A), "person_id": str(PERSON_A)}
    # No finished answer crossed by overlay copy. The only successor write is the ordinary
    # slot resolution above; repair assignments remain confined to clearing the source.
    successor_overlays = pg_store._fetchall(
        """SELECT assignment_seq FROM identity_slot_assignment
             WHERE household_id=%s AND person_id=%s AND fact_ref=%s""",
        (HH_A, PERSON_A, fact_id),
    )
    assert successor_overlays == []
    # `identity_slot_assignment`: the same claim against the *effective* owner, which is the
    # predicate `identity_slot_assignment_fact_owner()` enforces.
    crossing_overlay = pg_store._fetchall(
        """SELECT a.household_id, a.person_id, a.slot_name
             FROM identity_slot_assignment AS a
             JOIN fact AS f ON f.fact_id = a.fact_ref
             LEFT JOIN LATERAL (
                 SELECT person_id, household_id FROM identity_fact_assignment AS assignment
                  WHERE assignment.fact_id = f.fact_id
                  ORDER BY assignment_seq DESC LIMIT 1
             ) AS effective ON TRUE
            WHERE a.fact_ref IS NOT NULL
              AND (COALESCE(effective.household_id, f.household_id) IS DISTINCT FROM a.household_id
                   OR COALESCE(effective.person_id, f.person_id) IS DISTINCT FROM a.person_id)""",
        (),
    )
    assert crossing_overlay == []
    # The effective household view reads the guarded restoration and source clear.
    assert (
        next(
            slot
            for slot in pg_store._effective_slots_for(HH_A)
            if slot.slot_name == restored.slot_name
        ).fact_ref
        == fact_id
    )
    assert all(slot.fact_ref != fact_id for slot in pg_store._effective_slots_for(HH_B))
    assert (anne.profile_id, brett.profile_id) == (anne.profile_id, brett.profile_id)


def test_both_affected_households_gain_a_projection_version_and_the_prior_one_is_untouched(
    pg_store,
) -> None:
    """ADR-0024 §2: a repair that leaves a household unable to describe itself is half done."""

    anne, brett = _seed_two_profiled_households(pg_store)
    for household in (HH_A, HH_B):
        pg_store._reproject_repaired_household(household, computed_at=NOW)
    before = {
        household: pg_store.latest_household_projection(household) for household in (HH_A, HH_B)
    }
    assert all(receipt is not None for receipt in before.values())

    pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="dup",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )

    for household in (HH_A, HH_B):
        latest = pg_store.latest_household_projection(household)
        assert latest is not None
        assert latest.projection_version == before[household].projection_version + 1
        # Version N is byte-identical afterwards; receipts are never recomputed.
        assert pg_store.household_projection(household, 1) == before[household]
        live = {profile.person_id for profile in pg_store.profiles_for_household(household)}
        assert {entry.person_id for entry in latest.projection.profiles} == live
    assert (anne.profile_id, brett.profile_id) == (anne.profile_id, brett.profile_id)


def test_an_identical_repair_replayed_creates_one_successor_and_one_supersession(
    pg_store,
) -> None:
    """ADR-0024 §4: replay is idempotence, not compensation."""

    _household(pg_store, HH_A, PERSON_A, "Anne")
    _household(pg_store, HH_B, PERSON_B, "Brett")
    _profile(pg_store, HH_B, PERSON_B, "Brett")
    source_ref = _ref("brett-crm-1")
    pg_store.record_source_ref(PERSON_B, source_ref)
    fact_id = pg_store.append(
        NewFact(
            household_id=HH_B,
            person_id=PERSON_B,
            category="capacity_band",
            body={"claim": "moved once"},
            source_kind=SourceKind.operator_seed,
            created_by="test",
            date_status=DateStatus.undated,
        )
    )
    pg_store.link_fact_source_refs(fact_id, [source_ref])
    pg_store.resolve_profile_slot(
        SlotRef(household_id=HH_B, person_id=PERSON_B, slot_name="capacity_band"),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )

    first = pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="dup",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )
    second = pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="dup",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )
    assert second.idempotent is True
    assert first.restored_slots == ("capacity_band",)
    assert second.restored_slots == ()
    assert (
        next(
            slot
            for slot in pg_store.effective_slots_for_profile(HH_A, PERSON_A)
            if slot.slot_name == "capacity_band"
        ).fact_ref
        == fact_id
    )
    assert len(pg_store.profiles_for_household(HH_A)) == 1
    rows = pg_store._fetchall("SELECT superseded_profile_id FROM person_profile_supersession", ())
    assert len(rows) == 1
    assert first.successor_profile_id == str(pg_store.profile_for_person(HH_A, PERSON_A).profile_id)


def test_a_fault_after_the_successor_is_instantiated_leaves_every_table_unchanged(
    pg_store, monkeypatch
) -> None:
    """All-or-nothing, ADR-0024 §4, with the fault injected exactly where it hurts."""

    _seed_two_profiled_households(pg_store)
    fact_id = pg_store.append(
        NewFact(
            household_id=HH_B,
            person_id=PERSON_B,
            category="capacity_band",
            body={"claim": "rollback restoration"},
            source_kind=SourceKind.operator_seed,
            created_by="test",
            date_status=DateStatus.undated,
        )
    )
    pg_store.link_fact_source_refs(fact_id, [_ref("brett-crm-1")])
    pg_store.resolve_profile_slot(
        SlotRef(household_id=HH_B, person_id=PERSON_B, slot_name="capacity_band"),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )
    before = {
        table: pg_store._fetchall(f"SELECT * FROM {table}", ())  # noqa: S608 - fixed literals
        for table in (
            "person_profile",
            "person_profile_supersession",
            "household_projection_receipt",
            "identity_fact_assignment",
            "identity_slot_assignment",
            "source_record_assignment",
            "merge_decision",
            "slot",
            "fact",
            "audit",
        )
    }
    tombstones_before = pg_store._fetchall(
        "SELECT person_id, identity_tombstone_for FROM person ORDER BY person_id", ()
    )

    def explode(self, *households, computed_at):  # noqa: ANN001, ANN002
        restored = self.effective_slots_for_profile(HH_A, PERSON_A)
        assert (
            next(slot for slot in restored if slot.slot_name == "capacity_band").fact_ref == fact_id
        )
        raise RuntimeError("injected fault after restoration")

    # `monkeypatch.undo()` rather than re-assigning the original: the method is inherited
    # from the repository mixin, and putting it back on the facade would leave a shadow
    # `test_facade_composition.py` refuses.
    monkeypatch.setattr(type(pg_store), "_reproject_repaired_households", explode)
    with pytest.raises(RuntimeError, match="after restoration"):
        pg_store.repair_merge(
            PERSON_A,
            PERSON_B,
            reason="dup",
            operator="operator",
            apply=True,
            disposition_ref=DISPOSITION,
        )
    monkeypatch.undo()

    for table, rows in before.items():
        assert pg_store._fetchall(f"SELECT * FROM {table}", ()) == rows  # noqa: S608
    assert (
        pg_store._fetchall(
            "SELECT person_id, identity_tombstone_for FROM person ORDER BY person_id", ()
        )
        == tombstones_before
    )


# ----------------------------------------------------------------------------------
# The rails, past the API
# ----------------------------------------------------------------------------------


def test_restoration_is_refused_when_the_fact_effective_owner_is_another_profile(
    pg_store, raw_conn
) -> None:
    """The base-slot trigger rejects a fact assigned away from the target profile."""

    _seed_two_profiled_households(pg_store)
    fact_id = pg_store.append(
        NewFact(
            household_id=HH_B,
            person_id=PERSON_B,
            category="capacity_band",
            body={"claim": "still Brett's evidence"},
            source_kind=SourceKind.operator_seed,
            created_by="test",
            date_status=DateStatus.undated,
        )
    )
    raw_conn.execute(
        """INSERT INTO identity_fact_assignment
               (fact_id,person_id,household_id,operation,reason,operator)
             VALUES (%s,%s,%s,'merge','wrong-owner probe','tester')""",
        (fact_id, PERSON_B, HH_B),
    )
    with pytest.raises(psycopg.Error) as caught, raw_conn.transaction():
        raw_conn.execute(
            """UPDATE slot SET state='CONFIRMED',fact_ref=%s,resolved_by='deterministic'
                 WHERE household_id=%s AND person_id=%s AND slot_name='capacity_band'""",
            (fact_id, HH_A, PERSON_A),
        )
    assert caught.value.sqlstate == "MI283"


@pytest.mark.parametrize("effective_owner_is_target", [False, True], ids=["refused", "accepted"])
def test_the_base_trigger_and_the_python_mirror_reach_the_same_effective_owner_verdict(
    pg_store, raw_conn, effective_owner_is_target: bool
) -> None:
    """Repository and raw SQL both use the latest fact assignment, in both directions."""

    _seed_two_profiled_households(pg_store)
    fact_id = pg_store.append(
        NewFact(
            household_id=HH_B,
            person_id=PERSON_B,
            category="capacity_band",
            body={"claim": "effective-owner parity"},
            source_kind=SourceKind.operator_seed,
            created_by="test",
            date_status=DateStatus.undated,
        )
    )
    effective_person = PERSON_A if effective_owner_is_target else PERSON_B
    effective_household = HH_A if effective_owner_is_target else HH_B
    raw_conn.execute(
        """INSERT INTO identity_fact_assignment
               (fact_id,person_id,household_id,operation,reason,operator)
             VALUES (%s,%s,%s,'merge','effective-owner parity','tester')""",
        (fact_id, effective_person, effective_household),
    )
    target_ref = SlotRef(household_id=HH_A, person_id=PERSON_A, slot_name="capacity_band")
    if effective_owner_is_target:
        pg_store.resolve_profile_slot(
            target_ref, SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic
        )
        with raw_conn.transaction():
            raw_conn.execute(
                """UPDATE slot SET state='CONFIRMED',fact_ref=%s,resolved_by='deterministic'
                     WHERE household_id=%s AND person_id=%s
                       AND slot_name='exec_or_founder_role'""",
                (fact_id, HH_A, PERSON_A),
            )
    else:
        with pytest.raises(ValueError, match="another household"):
            pg_store.resolve_profile_slot(
                target_ref, SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic
            )
        with pytest.raises(psycopg.Error) as caught, raw_conn.transaction():
            raw_conn.execute(
                """UPDATE slot SET state='CONFIRMED',fact_ref=%s,resolved_by='deterministic'
                     WHERE household_id=%s AND person_id=%s
                       AND slot_name='exec_or_founder_role'""",
                (fact_id, HH_A, PERSON_A),
            )
        assert caught.value.sqlstate == "MI283"


def test_no_person_profile_row_is_updated_or_deleted_at_any_point(pg_store, raw_conn) -> None:
    """Asserted at the trigger level, not the API level (ADR-0024's test list)."""

    anne, brett = _seed_two_profiled_households(pg_store)
    pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="dup",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )
    for profile in (anne, brett):
        with pytest.raises(psycopg.Error), raw_conn.transaction():
            raw_conn.execute(
                "UPDATE person_profile SET household_id=%s WHERE profile_id=%s",
                (str(HH_A), str(profile.profile_id)),
            )
        with pytest.raises(psycopg.Error), raw_conn.transaction():
            raw_conn.execute(
                "DELETE FROM person_profile WHERE profile_id=%s", (str(profile.profile_id),)
            )


def test_a_superseded_profile_is_frozen_by_a_trigger_and_not_only_by_the_repository(
    pg_store, raw_conn
) -> None:
    """ADR-0024 §2's freeze, made structural by the baseline.

    The repository refusal is the useful error.  The trigger is the rule: raw SQL that
    skipped the repository is refused too, as the migration owner.
    """

    _seed_two_profiled_households(pg_store)
    pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="dup",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )
    ref = SlotRef(household_id=HH_B, person_id=PERSON_B, slot_name="exec_or_founder_role")
    with pytest.raises(SlotNotApplicable, match="superseded person profile"):
        pg_store.resolve_profile_slot(ref, SlotState.CONFIRMED, None, ResolvedBy.deterministic)
    with pytest.raises(psycopg.Error), raw_conn.transaction():
        raw_conn.execute(
            "UPDATE slot SET state='CONFIRMED'::slot_state "
            "WHERE household_id=%s AND person_id=%s AND slot_name=%s",
            (str(HH_B), str(PERSON_B), "exec_or_founder_role"),
        )
    # The surviving successor is untouched by the freeze.
    pg_store.resolve_profile_slot(
        SlotRef(household_id=HH_A, person_id=PERSON_A, slot_name="exec_or_founder_role"),
        SlotState.ABSENT,
        None,
        ResolvedBy.deterministic,
    )


def test_the_guarded_move_refuses_what_the_store_refuses(pg_store, raw_conn) -> None:
    """Every Python pre-check, re-made by SQL that skipped it."""

    anne, brett = _seed_two_profiled_households(pg_store)

    def refuse(*args: object) -> None:
        with pytest.raises(psycopg.Error), raw_conn.transaction():
            raw_conn.execute(
                "SELECT identity_repair_profile_move(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                args,
            )

    common = ("operator", "dup", DISPOSITION, NOW, None, None, None)
    # Web research never creates, moves or supersedes a profile (ADR-0024 §4).
    refuse(
        "merge",
        str(brett.profile_id),
        str(anne.profile_id),
        str(HH_A),
        str(PERSON_A),
        "Anne",
        "operator",
        "dup",
        "https://example.com/i-found-them",
        NOW,
        None,
        None,
        None,
    )
    # A split never supersedes.
    refuse(
        "split",
        str(brett.profile_id),
        str(anne.profile_id),
        str(HH_A),
        str(PERSON_A),
        "Anne",
        *common,
    )
    # An unknown repair kind, and an unknown superseded profile.
    refuse(
        "rebase",
        str(brett.profile_id),
        str(anne.profile_id),
        str(HH_A),
        str(PERSON_A),
        "Anne",
        *common,
    )
    refuse(
        "merge",
        "profile-295-move-ghost",
        str(anne.profile_id),
        str(HH_A),
        str(PERSON_A),
        "Anne",
        *common,
    )
    # A successor that is not the profile the destination person already holds.
    refuse(
        "merge",
        str(brett.profile_id),
        "profile-295-move-invented",
        str(HH_A),
        str(PERSON_A),
        "Anne",
        *common,
    )
    # A blank operator, reason or disposition reference.
    refuse(
        "merge",
        str(brett.profile_id),
        str(anne.profile_id),
        str(HH_A),
        str(PERSON_A),
        "Anne",
        "  ",
        "dup",
        DISPOSITION,
        NOW,
        None,
        None,
        None,
    )
    assert pg_store.supersession_for(brett.profile_id) is None


def test_the_runtime_role_holds_exactly_the_repair_authority_slice_3_grants(
    dsn: str, pg_store
) -> None:
    """The repair grant remains exact after the synthetic acceptance surface is retired.

    **`person_profile_supersede` stays withheld**, as the baseline leaves it. The repair reaches the
    lineage writer from inside `identity_repair_profile_move()`, as the definer, so it needs
    no runtime grant; and granting it would be a door around a rail the baseline itself installs,
    because `person_profile_supersede()` predates the web-only disposition check and does not
    carry it. A lineage row is permanent and at-most-once, so one written on a bare URL would
    foreclose the real repair of that profile with no remedy short of deleting a household.

    **Run this on a fresh database.**  `0001`'s role grants are schema-wide and
    order-dependent, so re-running the migration series against a database that already has
    it — which `test_schema_upgrade.py` does — re-grants `operator=arwd` on every guarded
    table and turns the first assertion below into a `ForeignKeyViolation` instead of an
    `InsufficientPrivilege`.  That is issue #329, it is pre-existing and general (`person_profile`
    has had the identical exposure since profiles were introduced), and it is invisible to CI because each job
    gets its own service container.
    """

    from psycopg.rows import dict_row

    anne, brett = _seed_two_profiled_households(pg_store)
    runtime = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        runtime.execute("SET SESSION AUTHORIZATION operator")
        # The tables stay SELECT-only; the guarded functions are the whole mutation surface.
        with pytest.raises(psycopg.errors.InsufficientPrivilege), runtime.transaction():
            runtime.execute(
                """INSERT INTO person_profile_supersession(
                       superseded_profile_id, successor_profile_id, repair_kind, operator,
                       reason, disposition_ref, repaired_at)
                   VALUES ('a','b','merge','forger','no repair happened','x',now())"""
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege), runtime.transaction():
            runtime.execute("UPDATE person_profile SET display_name='forged'")
        # The repair function is executable, which is the whole of what the repair needs.
        granted = runtime.execute(
            "SELECT has_function_privilege('operator', 'identity_repair_profile_move("
            "text,text,text,text,text,text,text,text,text,timestamptz,text,timestamptz,"
            "timestamptz)', 'EXECUTE') AS ok"
        ).fetchone()
        assert granted is not None and granted["ok"] is True
        # The lineage writer is not, and calling it is refused rather than merely unused.
        withheld = runtime.execute(
            "SELECT has_function_privilege('operator', "
            "'person_profile_supersede(text,text,text,text,text,text,timestamptz)', "
            "'EXECUTE') AS ok"
        ).fetchone()
        assert withheld is not None and withheld["ok"] is False
        with pytest.raises(psycopg.errors.InsufficientPrivilege), runtime.transaction():
            runtime.execute(
                "SELECT person_profile_supersede(%s,%s,'merge','forger','r',"
                "'https://example.com/i-found-this-on-the-web',now())",
                (str(anne.profile_id), str(brett.profile_id)),
            )
    finally:
        runtime.close()

    retired = pg_store._conn.execute(
        "SELECT to_regprocedure("
        "'public.human_acceptance_append_verification(text,text,text,name)') AS function"
    ).fetchone()
    assert retired == {"function": None}

    # The retirement removes the acceptance definer without widening ordinary runtime.
    executable = pg_store._conn.execute(
        """SELECT count(*) AS total
             FROM pg_proc AS function
             JOIN pg_namespace AS space ON space.oid = function.pronamespace
            WHERE space.nspname = current_schema()
              AND function.prosecdef
              AND has_function_privilege('operator', function.oid, 'EXECUTE')"""
    ).fetchone()
    # Migrations 0020 and 0021 add tightly scoped adoption and replay transaction definers.
    # Migration 0026 adds one more: feature_admission_append, the compare-and-set feature
    # admission ledger append, SECURITY DEFINER for the same reason as the others above (the
    # FOR UPDATE row lock it takes needs UPDATE privilege that operator does not otherwise hold).
    assert executable is not None and executable["total"] == 12


def test_the_web_research_refusal_is_one_rule_stated_in_two_places(pg_store) -> None:
    """`identity_repair_disposition_is_web_only()` and its Python twin agree on real inputs.

    The rule is deliberately a prefix test on the reference's own scheme, not a search for a
    URL anywhere in the string: an operator disposition may legitimately quote the page it
    reviewed, and refusing that would refuse the honest case.
    """

    from mip_contracts.person_profile import is_web_only_disposition_ref

    samples = (
        "https://example.com/found-them",
        "http://example.com",
        "HTTPS://EXAMPLE.COM",
        "  https://example.com  ",
        "www.example.com",
        "web:linkedin-profile",
        "websearch:brave/2026-08-15",
        "search:google",
        "research:R2-run-441",
        "serp:bing",
        "operator-disposition:295-slice3",
        "patron_crm:member-4471",
        "crm:duplicate-review-2026-08-15",
        "operator-disposition: reviewed https://example.com and the CRM record",
        "deed:larkspur-county-2019-1184",
    )
    for sample in samples:
        row = pg_store._conn.execute(
            "SELECT identity_repair_disposition_is_web_only(%s) AS web_only", (sample,)
        ).fetchone()
        assert row is not None
        assert bool(row["web_only"]) is is_web_only_disposition_ref(sample), sample


def test_a_disposition_reference_waives_only_what_the_plan_adjudicates(pg_store) -> None:
    """The refusal is not removable by a string that has nothing to do with the condition.

    Keying the waiver on `disposition_ref is not None` rather than on the plan let "nothing
    to move" and "refusal skipped" be true at once, so a repair naming only the *unprofiled*
    adults of profiled households ran the legacy cross-boundary path. The message is asserted
    in full here as well: what changed in that defect was not the wording but *which calls
    reach the message at all*, which a substring match cannot see.
    """

    spouse_a, spouse_b = PersonId("person-295-move-a2"), PersonId("person-295-move-b2")
    _seed_two_profiled_households(pg_store)
    for household, person, name in ((HH_A, spouse_a, "Anne Spouse"), (HH_B, spouse_b, "Brett S")):
        pg_store.add_person(
            Person(person_id=person, household_id=household, full_name=name, kind=PersonKind.member)
        )
    pg_store.record_source_ref(spouse_b, _ref("spouse-crm-1"))
    pg_store.record_source_ref(spouse_a, _ref("spouse-crm-2"))
    assert pg_store.profile_for_person(HH_A, spouse_a) is None
    assert pg_store.profile_for_person(HH_B, spouse_b) is None

    expected = (
        "identity repair must complete before PersonProfile instantiation; "
        "profile-owned slot evidence cannot be transferred across people "
        f"(refused: household {HH_A} already holds a PersonProfile)"
    )
    with pytest.raises(ValueError) as merge_refusal:
        pg_store.repair_merge(
            spouse_a,
            spouse_b,
            reason="duplicate",
            operator="operator",
            apply=True,
            disposition_ref=DISPOSITION,
        )
    assert str(merge_refusal.value) == expected

    with pytest.raises(ValueError) as split_refusal:
        pg_store.repair_split(
            spouse_a,
            [_ref("spouse-crm-2")],
            reason="two people",
            operator="operator",
            new_person_id=PersonId("person-295-move-waiver"),
            new_household_id=HouseholdId("hh-295-move-waiver"),
            apply=True,
            disposition_ref=DISPOSITION,
        )
    assert str(split_refusal.value) == expected

    # Nothing ran: no tombstone, no assignment, no household, no profile.
    assert (
        pg_store._fetchall(
            "SELECT person_id FROM person WHERE identity_tombstone_for IS NOT NULL", ()
        )
        == []
    )
    assert pg_store._fetchall("SELECT assignment_seq FROM source_record_assignment", ()) == []
    assert pg_store.household(HouseholdId("hh-295-move-waiver")) is None
    assert len(pg_store.profiles_for_household(HH_A)) == 1


def test_the_successor_mismatch_refusal_is_a_rail_and_not_only_a_message(
    pg_store, raw_conn
) -> None:
    """Past the API, the branch that refuses a mismatched successor instantiates nothing.

    A mutation check on this guard left every Postgres test green, which read at first like
    redundancy with `person_profile_person_once` and `profile id cannot be rebound`. It is
    not: when the destination person already holds a profile the function takes the branch
    that *loads* it, so neither of those fires, and a caller driving raw SQL past the API can
    append a permanent lineage row naming a successor in an unrelated household belonging to
    an unrelated person. This is the shape that test asserts directly.
    """

    anne, brett = _seed_two_profiled_households(pg_store)
    stranger_household = HouseholdId("hh-295-move-stranger")
    stranger = PersonId("person-295-move-stranger")
    _household(pg_store, stranger_household, stranger, "Stranger")
    stranger_profile = _profile(pg_store, stranger_household, stranger, "Stranger")

    # Anne holds `anne.profile_id` in HH_A.  Naming a stranger's profile as the successor of
    # a move into (HH_A, PERSON_A) is refused, and nothing is written.
    with pytest.raises(psycopg.Error, match="destination person already holds"):
        raw_conn.execute(
            "SELECT identity_repair_profile_move("
            "'merge',%s,%s,%s,%s,'Anne','operator','dup',%s,%s,NULL,NULL,NULL)",
            (
                str(brett.profile_id),
                str(stranger_profile.profile_id),
                str(HH_A),
                str(PERSON_A),
                DISPOSITION,
                NOW,
            ),
        )
    assert pg_store.supersession_for(brett.profile_id) is None
    assert (
        pg_store._fetchall("SELECT superseded_profile_id FROM person_profile_supersession", ())
        == []
    )
    assert pg_store.profile_for_person(HH_A, PERSON_A) == anne


def test_the_replay_branch_holds_when_it_is_reached_past_the_store_api(pg_store, raw_conn) -> None:
    """The one branch of ``identity_repair_profile_move()`` the store API cannot reach.

    ``repair_merge`` short-circuits on the tombstone and returns ``applied=False
    idempotent=True``, so ``_apply_profile_repair_move`` is never entered a second time, and
    every case in ``test_the_guarded_move_refuses_what_the_store_refuses`` is built on a
    profile that has never been superseded. So the two claims this slice makes about
    replay — *"replay is idempotence, not compensation"* (ADR-0024 §4) and *"cadence is
    written only for a profile this call created"* — had no test that entered the branch
    asserting them. This is that test, driven past the API exactly as the raw-SQL rail
    tests elsewhere are.

    Both halves matter and they fail differently. A replayed repair legitimately carries a
    **later clock** than the first attempt — that is what a retry after a lost connection is
    — so the branch deliberately compares the *claim* (which profile succeeded which) rather
    than the operator, reason or timestamp, where ``person_profile_supersede()``'s own
    byte-exact replay branch would refuse it. And a replay must not rewrite a posture:
    research performed between the first attempt and the retry is not the retry's to undo.
    """

    anne, brett = _seed_two_profiled_households(pg_store)
    carol_household = HouseholdId("hh-295-move-carol")
    carol_person = PersonId("person-295-move-carol")
    _household(pg_store, carol_household, carol_person, "Carol")
    carol = _profile(pg_store, carol_household, carol_person, "Carol")

    pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="dup",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )
    # Give the successor a posture the replay would visibly clobber if it wrote one.  This
    # stands in for research performed between a lost connection and its retry.
    attempted = datetime(2026, 8, 16, 9, tzinfo=UTC)
    pg_store.record_profile_research_posture(
        str(anne.profile_id),
        ProfileResearchPosture.confirmed,
        attempted_at=attempted,
        next_refresh_due_at=None,
    )
    posture_before = pg_store.profile_for_person(HH_A, PERSON_A)
    lineage_before = pg_store._fetchall(
        "SELECT * FROM person_profile_supersession ORDER BY superseded_profile_id", ()
    )
    assert posture_before is not None
    assert posture_before.research_posture is ProfileResearchPosture.confirmed
    assert len(lineage_before) == 1

    # (a) An identical replay, carrying a later clock *and* a different posture.
    raw_conn.execute(
        "SELECT identity_repair_profile_move("
        "'merge',%s,%s,%s,%s,'Anne','operator','dup',%s,%s,'not_yet_researched',%s,%s)",
        (
            str(brett.profile_id),
            str(anne.profile_id),
            str(HH_A),
            str(PERSON_A),
            DISPOSITION,
            datetime(2026, 8, 17, 12, tzinfo=UTC),
            datetime(2026, 8, 17, 11, tzinfo=UTC),
            datetime(2027, 2, 13, 12, tzinfo=UTC),
        ),
    )
    # The later clock is accepted — the claim is what must match, not the timestamp — and
    # nothing is written: no second lineage row, and the posture is byte-unchanged.
    assert (
        pg_store._fetchall(
            "SELECT * FROM person_profile_supersession ORDER BY superseded_profile_id", ()
        )
        == lineage_before
    )
    assert pg_store.profile_for_person(HH_A, PERSON_A) == posture_before

    # (b) A different successor for the same superseded profile is a second, different claim.
    # Carol's household is used so the *destination person already holds it* check passes and
    # execution actually reaches the replay comparison rather than stopping short of it.
    with pytest.raises(psycopg.Error, match="superseded only once"), raw_conn.transaction():
        raw_conn.execute(
            "SELECT identity_repair_profile_move("
            "'merge',%s,%s,%s,%s,'Carol','operator','dup',%s,%s,NULL,NULL,NULL)",
            (
                str(brett.profile_id),
                str(carol.profile_id),
                str(carol_household),
                str(carol_person),
                DISPOSITION,
                NOW,
            ),
        )
    assert (
        pg_store._fetchall(
            "SELECT * FROM person_profile_supersession ORDER BY superseded_profile_id", ()
        )
        == lineage_before
    )
    assert pg_store.supersession_for(brett.profile_id).successor_profile_id == anne.profile_id
