"""ADR-0024 slice 5 against a real database, through a real repair.

The research-layer tests build the lineage by hand, which proves the selection rule but not
that the rule matches what ``identity_repair_profile_move()`` actually writes. These drive
``repair_merge`` and ``repair_split`` end to end and then ask the cadence question of the
rows the repair left behind.

Nothing here exports a DSN. ``pg_store`` comes from ``conftest.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mip_contracts.domain import Person
from mip_contracts.enums import DateStatus, IdentitySourceKind, PersonKind, SourceKind
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
OVERDUE = NOW - timedelta(days=1)
HH_A = HouseholdId("hh-295-cadence-a")
HH_B = HouseholdId("hh-295-cadence-b")
PERSON_A = PersonId("person-295-cadence-a")
PERSON_B = PersonId("person-295-cadence-b")
DISPOSITION = "operator-disposition:295-slice5"


def _ref(upstream: str) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id=upstream,
        observed_at=NOW,
        payload_fingerprint="c" * 64,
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
            profile_id=ProfileId(f"profile-295-cadence-{person}"),
            household_id=household,
            person_id=person,
            display_name=name,
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref=f"patron_crm:{person}",
            instantiated_at=NOW - timedelta(days=200),
        )
    )


def test_a_merged_then_due_profile_is_selected_once_at_the_inherited_date(pg_store) -> None:
    """Slice 5's flagship property, over the rows a real repair leaves behind.

    The survivor is unprofiled, so the repair instantiates a fresh successor and hands it the
    superseded profile's clock (ADR-0024 §2). Both rows then carry the identical overdue
    refresh date — one live, one belonging to a person the merge has tombstoned — and reading
    them as profile rows alone selects that member twice.
    """

    from mip_research.profile_orchestration import (
        profiles_due_for_refresh,
        superseded_profile_ids_for,
    )

    _household(pg_store, HH_A, PERSON_A, "Survivor")
    _household(pg_store, HH_B, PERSON_B, "Duplicate")
    superseded = _profile(pg_store, HH_B, PERSON_B, "Duplicate")
    pg_store.record_profile_research_posture(
        str(superseded.profile_id),
        ProfileResearchPosture.thin,
        attempted_at=OVERDUE - timedelta(days=180),
        next_refresh_due_at=OVERDUE,
    )
    pg_store.record_source_ref(PERSON_B, _ref("cadence-b"))

    result = pg_store.repair_merge(
        PERSON_A,
        PERSON_B,
        reason="filed as two people, is one",
        operator="operator",
        apply=True,
        disposition_ref=DISPOSITION,
    )
    assert result.applied is True

    successor = pg_store.profile_for_person(HH_A, PERSON_A)
    assert successor is not None
    # The inherited clock, not a fresh one: this is what makes the double-selection possible.
    assert successor.next_refresh_due_at == OVERDUE
    assert successor.research_posture is ProfileResearchPosture.thin
    retired = pg_store.profile_for_person(HH_B, PERSON_B)
    assert retired is not None
    assert retired.next_refresh_due_at == OVERDUE

    selected = [
        profile.profile_id
        for household in (HH_A, HH_B)
        for profile in profiles_due_for_refresh(
            pg_store.profiles_for_household(household),
            now=NOW,
            superseded_profile_ids=superseded_profile_ids_for(pg_store, household),
        )
    ]
    assert selected == [successor.profile_id]

    # And the lineage the selection rests on is the one the repair wrote.
    assert superseded_profile_ids_for(pg_store, HH_B) == frozenset({superseded.profile_id})
    assert superseded_profile_ids_for(pg_store, HH_A) == frozenset()
    assert pg_store.profile_lineage(successor.profile_id) == (
        superseded.profile_id,
        successor.profile_id,
    )


def test_a_split_successor_becomes_due_at_its_parked_window_and_not_before(pg_store) -> None:
    """ADR-0024 §6.2 made operative rather than merely written.

    Slice 3 parks the successor at ``repaired_at + 180d``. Until this slice, the ADR-0017
    due-selection admitted only ``thin`` and ``ambiguous`` postures, so the parked date was
    inert: a split successor was ``not_yet_researched`` forever unless an operator noticed it
    by hand. The repair still spends nothing at the moment it runs — that is the assertion
    immediately below — and now it does become due when the ruling says it does.
    """

    from mip_research.profile_orchestration import (
        profiles_due_for_refresh,
        superseded_profile_ids_for,
    )

    _household(pg_store, HH_A, PERSON_A, "Fused")
    _profile(pg_store, HH_A, PERSON_A, "Fused")
    keep, move = _ref("cadence-keep"), _ref("cadence-move")
    pg_store.record_source_ref(PERSON_A, keep)
    pg_store.record_source_ref(PERSON_A, move)
    from mip_contracts.domain import NewFact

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

    extracted_person = PersonId("person-295-cadence-extracted")
    extracted_household = HouseholdId("hh-295-cadence-extracted")
    result = pg_store.repair_split(
        PERSON_A,
        [move],
        reason="two people filed as one",
        operator="operator",
        new_person_id=extracted_person,
        new_household_id=extracted_household,
        apply=True,
        disposition_ref=DISPOSITION,
    )
    assert result.applied is True

    successor = pg_store.profile_for_person(extracted_household, extracted_person)
    assert successor is not None
    assert successor.research_posture is ProfileResearchPosture.not_yet_researched
    window = successor.next_refresh_due_at
    assert window is not None

    # A split supersedes nothing, so there is no link to walk and none is looked for
    # (ADR-0024 §1's dated correction).
    assert superseded_profile_ids_for(pg_store, extracted_household) == frozenset()
    assert superseded_profile_ids_for(pg_store, HH_A) == frozenset()
    assert pg_store.supersession_for(successor.profile_id) is None

    def _due(at: datetime) -> list[ProfileId]:
        return [
            profile.profile_id
            for household in (HH_A, extracted_household)
            for profile in profiles_due_for_refresh(
                pg_store.profiles_for_household(household),
                now=at,
                superseded_profile_ids=superseded_profile_ids_for(pg_store, household),
            )
        ]

    # Spends nothing at the moment it runs: neither side is due, and nothing is queued.
    assert _due(successor.instantiated_at) == []
    assert _due(window - timedelta(seconds=1)) == []
    assert pg_store.queued_candidates() == []
    assert (
        pg_store._fetchall(
            "SELECT run_id FROM research_run WHERE profile_id=%s", (str(successor.profile_id),)
        )
        == []
    )

    # And at the window it is due, exactly once.
    assert _due(window) == [successor.profile_id]


def test_a_cycle_forced_past_the_write_guard_raises_identically_in_both_stores(
    pg_store, raw_conn
) -> None:
    """The branch slice 5's raise exists for, driven past the API in both stores.

    A cycle cannot be written: slice 2's guard refuses one and slice 2's review made that
    refusal concurrency-safe under a shared advisory lock. So this is the shape that can only
    arrive as a schema-level anomaly — and it is exactly the shape that used to come back as a
    short, plausible chain in both stores. A truncated lineage read as if it were whole makes
    cadence see a live successor as never-researched, so the honest answer is a refusal.

    Asserted in both stores together because the recursive CTE and the hand-written walk reach
    the bound by different mechanisms — the CTE deduplicates on ``(profile_id, distance)`` so a
    loop keeps producing deeper rows, while the Python walk follows edges — and an in-memory
    store that quietly disagrees with Postgres on a profile rail is this issue's #298.
    """

    import pytest

    from mip_contracts.person_profile import ProfileRepairKind, ProfileSupersession
    from mip_contracts.testing.memory_store import InMemoryStore

    names = ("cycle-a", "cycle-b", "cycle-c")
    message = "deeper than the walk bound"

    def _seed(store) -> list[PersonProfile]:  # type: ignore[no-untyped-def]
        store.create_household(
            HH_A,
            "Cycle household",
            people=[
                Person(
                    person_id=PersonId(f"person-295-{name}"),
                    household_id=HH_A,
                    full_name=name,
                    kind=PersonKind.household_member,
                )
                for name in names
            ],
        )
        return [
            store.instantiate_profile(
                PersonProfile(
                    profile_id=ProfileId(f"profile-295-{name}"),
                    household_id=HH_A,
                    person_id=PersonId(f"person-295-{name}"),
                    display_name=name,
                    instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                    instantiation_source_ref=f"patron_crm:{name}",
                    instantiated_at=NOW,
                )
            )
            for name in names
        ]

    profiles = _seed(pg_store)
    ids = [str(profile.profile_id) for profile in profiles]
    # The guarded writer refuses this, so the cycle is inserted as the schema owner.
    for superseded, successor in zip(ids, ids[1:] + ids[:1], strict=True):
        raw_conn.execute(
            """INSERT INTO person_profile_supersession
                   (superseded_profile_id, successor_profile_id, repair_kind, operator,
                    reason, disposition_ref, repaired_at)
               VALUES (%s,%s,'merge','probe','probe','operator-disposition:probe', now())""",
            (superseded, successor),
        )
    with pytest.raises(ValueError, match=message):
        pg_store.profile_lineage(profiles[0].profile_id)

    memory = InMemoryStore()
    memory_profiles = _seed(memory)
    memory_ids = [profile.profile_id for profile in memory_profiles]
    for superseded, successor in zip(memory_ids, memory_ids[1:] + memory_ids[:1], strict=True):
        memory.profile_supersessions[str(superseded)] = ProfileSupersession(
            superseded_profile_id=superseded,
            successor_profile_id=successor,
            repair_kind=ProfileRepairKind.MERGE,
            operator="probe",
            reason="probe",
            disposition_ref="operator-disposition:probe",
            repaired_at=NOW,
        )
    with pytest.raises(ValueError, match=message):
        memory.profile_lineage(memory_profiles[0].profile_id)
