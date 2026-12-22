"""ADR-0024 slice 5: a repaired household's research history reads as one person.

``research_run_profile_owner()`` requires a run's household to be its profile's household, so
ADR-0024 §2 rules that run attribution does not move: a merge successor genuinely starts with
no run history and "reads as never-researched" from its own row alone. The consequence the
record names explicitly is that history reads must walk the supersession the repair wrote.

``research_runs_for`` is the per-profile history read in this repository. Left unwalked, the
ordinary duplicate merge — two CRM records for one member, repaired inside one household —
reports two research surfaces for that member, one of them belonging to a tombstoned person.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mip_contracts.domain import HouseholdSnapshot, Person
from mip_contracts.enums import (
    CallSite,
    IdentityStatus,
    PersonKind,
    ReviewState,
    RunOutcome,
)
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileRepairKind,
    ProfileSupersession,
)
from mip_contracts.research import ResearchRunRecord
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.bridges import research_runs_for

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
HH = HouseholdId("hh-295-history")
HH_AWAY = HouseholdId("hh-295-history-away")


def _person(household: HouseholdId, name: str, kind: PersonKind) -> Person:
    return Person(
        person_id=PersonId(f"person-295-{name}"),
        household_id=household,
        full_name=name.title(),
        kind=kind,
    )


def _profile(household: HouseholdId, name: str) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-295-{name}"),
        household_id=household,
        person_id=PersonId(f"person-295-{name}"),
        display_name=name.title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{name}",
        instantiated_at=NOW - timedelta(days=100),
    )


def _run(profile: PersonProfile, *, at: datetime) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RunId(f"run-{profile.profile_id}"),
        household_id=profile.household_id,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.R2,
        prompt_version="12-v2.2",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cost=Money("1.00"),
        cache_key=f"{profile.profile_id}|R2",
        completed_at=at,
    )


def _snapshot(store: InMemoryStore, household: HouseholdId) -> HouseholdSnapshot:
    return store.snapshot(household)


def _seed() -> tuple[InMemoryStore, PersonProfile, PersonProfile]:
    """One household filed as two people: a duplicate record and the surviving member."""

    store = InMemoryStore()
    store.create_household(
        HH,
        "History household",
        people=[
            _person(HH, "duplicate", PersonKind.candidate),
            _person(HH, "survivor", PersonKind.household_member),
        ],
    )
    return (
        store,
        store.instantiate_profile(_profile(HH, "duplicate")),
        store.instantiate_profile(_profile(HH, "survivor")),
    )


def _supersede(store: InMemoryStore, superseded: PersonProfile, successor: PersonProfile) -> None:
    store.supersede_profile(
        ProfileSupersession(
            superseded_profile_id=superseded.profile_id,
            successor_profile_id=successor.profile_id,
            repair_kind=ProfileRepairKind.MERGE,
            operator="reviewer",
            reason="two CRM records, one member",
            disposition_ref="operator-disposition:295-slice5",
            repaired_at=NOW,
        )
    )


def test_history_over_a_repaired_household_reports_the_pre_repair_runs() -> None:
    """The successor carries the retired profile's research rather than reading as fresh.

    This is the shape ADR-0024's Consequences call "the most likely place for a future bug":
    the pre-repair research is real, it is about this person, and it is reachable only by
    following the supersession backwards.
    """

    store, duplicate, survivor = _seed()
    pre_repair = _run(duplicate, at=NOW - timedelta(days=30))
    store.persist(pre_repair)
    snapshot = _snapshot(store, HH)

    # Before the repair these are two adults with one researched between them.
    assert research_runs_for(store, HH, snapshot) == (pre_repair,)

    _supersede(store, duplicate, survivor)

    after = research_runs_for(store, HH, snapshot)
    # One person, one history — and it is the run recorded *before* the repair, now read
    # through the lineage link rather than as a second adult's section.
    assert after == (pre_repair,)
    assert [run.run_id for run in after] == [pre_repair.run_id]
    # The retired profile is still a row; it simply no longer reports a surface of its own.
    assert len(store.profiles_for_household(HH)) == 2


def test_a_successors_own_run_wins_over_the_one_it_inherited() -> None:
    """Inheritance is a fallback, not an override.

    A merge successor that has since been researched in its own right reports that run; the
    predecessor's is history reachable through ``profile_lineage``, not a second section.
    """

    store, duplicate, survivor = _seed()
    inherited = _run(duplicate, at=NOW - timedelta(days=30))
    own = _run(survivor, at=NOW - timedelta(days=1))
    store.persist(inherited)
    store.persist(own)
    _supersede(store, duplicate, survivor)

    assert research_runs_for(store, HH, _snapshot(store, HH)) == (own,)


def test_the_walk_never_leaves_the_household_it_was_asked_about() -> None:
    """The boundary this slice deliberately does not cross.

    A predecessor in another household keeps its runs there. Pulling one in would put a
    narrative built from that household's seed — its address, its parcel, its neighbours —
    into this household's dossier, which is the cross-household evidence reach ADR-0024 §2
    refuses for joint instruments. A successor with only a foreign predecessor genuinely has
    no research *here*, and saying so is the honest answer.
    """

    store, duplicate, survivor = _seed()
    store.create_household(HH_AWAY, "Away", people=[_person(HH_AWAY, "away", PersonKind.candidate)])
    away = store.instantiate_profile(_profile(HH_AWAY, "away"))
    foreign = _run(away, at=NOW - timedelta(days=30))
    store.persist(foreign)
    # The away household's profile is retired into this household's survivor.
    _supersede(store, away, survivor)
    # And this household's own duplicate is retired into the survivor as well, with a run.
    local = _run(duplicate, at=NOW - timedelta(days=40))
    store.persist(local)
    _supersede(store, duplicate, survivor)

    runs = research_runs_for(store, HH, _snapshot(store, HH))
    assert runs == (local,)
    assert {run.household_id for run in runs} == {HH}
    assert foreign.run_id not in {run.run_id for run in runs}


def test_the_reported_runs_are_always_a_subset_of_the_unwalked_read() -> None:
    """The safety property, asserted rather than argued.

    Whatever the lineage says, this slice can only ever remove a run from what the render
    used to receive — it can never add one, and never one from elsewhere. That is what keeps
    the change fail-closed with respect to the render identity gate.
    """

    store, duplicate, survivor = _seed()
    store.persist(_run(duplicate, at=NOW - timedelta(days=30)))
    store.persist(_run(survivor, at=NOW - timedelta(days=20)))
    snapshot = _snapshot(store, HH)

    unwalked = {run.run_id for run in research_runs_for(store, HH, snapshot)}
    assert len(unwalked) == 2

    _supersede(store, duplicate, survivor)
    walked = {run.run_id for run in research_runs_for(store, HH, snapshot)}
    assert walked < unwalked


def test_a_household_with_no_repair_reads_exactly_as_it_did() -> None:
    """The compatibility claim: the walk is invisible where there is no lineage."""

    store, duplicate, survivor = _seed()
    first = _run(duplicate, at=NOW - timedelta(days=30))
    second = _run(survivor, at=NOW - timedelta(days=20))
    store.persist(first)
    store.persist(second)

    assert store.supersessions_for_household(HH) == ()
    runs = research_runs_for(store, HH, _snapshot(store, HH))
    assert {run.run_id for run in runs} == {first.run_id, second.run_id}


def test_a_converging_merge_answers_with_the_most_recently_retired_duplicate() -> None:
    """Three records for one member is the ordinary case, not an exotic one.

    ``UNIQUE(successor_profile_id)`` was dropped in slice 2 for exactly this shape, so the
    backward walk is a tree and needs a defined answer when two predecessors both hold runs.
    Nearest-first, and among equals the newer run — the same ordering ``latest_profile_run``
    applies within one profile, so the tie-break is not a second, private notion of "latest".

    Deliberately not sorted by profile id: ``profile-295-duplicate`` sorts first and holds the
    *older* run, so an id-ordered walk would answer with stale research and still look
    deterministic.
    """

    store, duplicate, survivor = _seed()
    store.add_person(_person(HH, "third", PersonKind.household_member))
    third = store.instantiate_profile(_profile(HH, "third"))
    older = _run(duplicate, at=NOW - timedelta(days=90))
    newer = _run(third, at=NOW - timedelta(days=10))
    store.persist(older)
    store.persist(newer)
    _supersede(store, duplicate, survivor)
    _supersede(store, third, survivor)
    assert str(duplicate.profile_id) < str(third.profile_id)

    runs = research_runs_for(store, HH, _snapshot(store, HH))
    assert [run.run_id for run in runs] == [newer.run_id]
