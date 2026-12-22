"""ADR-0024 slice 5: cadence and bench read a lineage chain as one person.

``person_profile`` is append-only, so a repair retires a profile without removing it. Every
household-scoped reader therefore keeps seeing the retired row, carrying the very
``next_refresh_due_at`` its successor inherited. Left alone that reads as two people: the
merged member is selected twice by due-selection, gets two bench rows, and buys a ladder for
a profile whose person has been tombstoned and whose slots the baseline's freeze trigger refuses.

These are the research half. The store half is in the profile conformance suite; the render
history half is ``test_issue_295_lineage_history.py`` in ``orchestrator``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileRepairKind,
    ProfileResearchPosture,
    ProfileSupersession,
    parked_refresh_due_at,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research.profile_orchestration import (
    profiles_due_for_refresh,
    superseded_profile_ids_for,
)

NOW = datetime(2026, 8, 15, 12, tzinfo=UTC)
HH = HouseholdId("hh-295-cadence")
HH_AWAY = HouseholdId("hh-295-cadence-away")
DUE = NOW - timedelta(days=1)


def _profile(household: HouseholdId, name: str) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-295-{name}"),
        household_id=household,
        person_id=PersonId(f"person-295-{name}"),
        display_name=name.title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{name}",
        instantiated_at=NOW - timedelta(days=200),
    )


def _store() -> tuple[InMemoryStore, PersonProfile, PersonProfile]:
    """One household, two profiled adults, both thin and both overdue."""

    store = InMemoryStore()
    store.create_household(
        HH,
        "Cadence household",
        people=[
            Person(
                person_id=PersonId("person-295-duplicate"),
                household_id=HH,
                full_name="Duplicate Record",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("person-295-survivor"),
                household_id=HH,
                full_name="Survivor",
                kind=PersonKind.household_member,
            ),
        ],
    )
    duplicate = store.instantiate_profile(_profile(HH, "duplicate"))
    survivor = store.instantiate_profile(_profile(HH, "survivor"))
    for profile in (duplicate, survivor):
        store.record_profile_research_posture(
            str(profile.profile_id),
            ProfileResearchPosture.thin,
            attempted_at=DUE - timedelta(days=180),
            next_refresh_due_at=DUE,
        )
    return (
        store,
        store.person_profiles[str(duplicate.profile_id)],
        store.person_profiles[str(survivor.profile_id)],
    )


def _supersede(
    store: InMemoryStore, superseded: PersonProfile, successor: PersonProfile
) -> ProfileSupersession:
    return store.supersede_profile(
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


def test_a_merged_then_due_profile_is_selected_once_at_the_inherited_date() -> None:
    """The flagship defect, and the reason this slice is cut separately.

    Before the repair both rows are due, which is correct: they are two profiled adults.
    After it they are one member, and the retired row still carries the identical refresh
    date the successor inherited — so the household's profile rows *alone* select that member
    twice, once live and once tombstoned.
    """

    store, duplicate, survivor = _store()
    profiles = store.profiles_for_household(HH)
    assert len(profiles) == 2
    assert {profile.next_refresh_due_at for profile in profiles} == {DUE}

    before = profiles_due_for_refresh(
        profiles, now=NOW, superseded_profile_ids=superseded_profile_ids_for(store, HH)
    )
    assert before == tuple(sorted(profiles, key=lambda item: str(item.profile_id)))

    _supersede(store, duplicate, survivor)

    after = profiles_due_for_refresh(
        store.profiles_for_household(HH),
        now=NOW,
        superseded_profile_ids=superseded_profile_ids_for(store, HH),
    )
    assert after == (survivor,)
    # Once — and at the date the repair handed forward, not a fresh one.
    assert after[0].next_refresh_due_at == DUE
    # The retired row is still there, still carrying that date. It is filtered, not erased.
    assert len(store.profiles_for_household(HH)) == 2
    retired = store.profile_for_person(HH, duplicate.person_id)
    assert retired is not None
    assert retired.next_refresh_due_at == DUE


def test_a_retired_profile_is_not_due_even_on_a_first_party_re_attempt() -> None:
    """The trap in the second admission branch.

    ``first_party_profile_ids`` bypasses the posture and cadence tests entirely, so a filter
    applied only to the automatic branch would still buy a tombstoned person a ladder the
    moment an operator asked for one. The live successor is the profile that request means.
    """

    store, duplicate, survivor = _store()
    _supersede(store, duplicate, survivor)

    due = profiles_due_for_refresh(
        store.profiles_for_household(HH),
        now=NOW - timedelta(days=400),  # nothing is cadence-due this early
        superseded_profile_ids=superseded_profile_ids_for(store, HH),
        first_party_profile_ids=frozenset({duplicate.profile_id, survivor.profile_id}),
    )
    assert due == (survivor,)


def test_a_cross_household_merge_retires_the_source_households_row_not_the_destinations() -> None:
    """The successor may land anywhere; the retirement belongs to the household that lost it."""

    store, duplicate, survivor = _store()
    store.create_household(
        HH_AWAY,
        "Destination household",
        people=[
            Person(
                person_id=PersonId("person-295-away"),
                household_id=HH_AWAY,
                full_name="Away",
                kind=PersonKind.candidate,
            )
        ],
    )
    away = store.instantiate_profile(_profile(HH_AWAY, "away"))
    store.record_profile_research_posture(
        str(away.profile_id),
        ProfileResearchPosture.thin,
        attempted_at=DUE - timedelta(days=180),
        next_refresh_due_at=DUE,
    )
    _supersede(store, duplicate, away)

    assert superseded_profile_ids_for(store, HH) == frozenset({duplicate.profile_id})
    # The receiving household is not told one of *its* profiles was retired, because none was.
    assert superseded_profile_ids_for(store, HH_AWAY) == frozenset()
    assert profiles_due_for_refresh(
        store.profiles_for_household(HH),
        now=NOW,
        superseded_profile_ids=superseded_profile_ids_for(store, HH),
    ) == (survivor,)
    assert [
        profile.profile_id
        for profile in profiles_due_for_refresh(
            store.profiles_for_household(HH_AWAY),
            now=NOW,
            superseded_profile_ids=superseded_profile_ids_for(store, HH_AWAY),
        )
    ] == [away.profile_id]


def test_a_split_successor_is_due_at_its_parked_window_and_has_no_lineage_row() -> None:
    """ADR-0024 §1's dated correction, from the cadence side.

    A split supersedes nothing — ``repair_split`` leaves its source person live in the source
    household and ``person_profile_person_once`` forbids replacing their profile — so there is
    no link to walk and none is looked for. "Never researched, parked at the next ADR-0017
    window" is the answer, not an empty walk to be worked around.
    """

    store, _duplicate, _survivor = _store()
    extracted = HouseholdId("hh-295-extracted")
    store.create_household(
        extracted,
        "Extracted household",
        people=[
            Person(
                person_id=PersonId("person-295-extracted"),
                household_id=extracted,
                full_name="Extracted",
                kind=PersonKind.candidate,
            )
        ],
    )
    successor = store.instantiate_profile(
        _profile(extracted, "extracted").model_copy(
            update={
                "instantiation_basis": ProfileInstantiationBasis.operator,
                "instantiated_by_human": "reviewer",
                "instantiation_source_ref": "operator-disposition:295-slice5",
                "instantiated_at": NOW,
            }
        )
    )
    parked = store.record_profile_research_posture(
        str(successor.profile_id),
        ProfileResearchPosture.not_yet_researched,
        next_refresh_due_at=parked_refresh_due_at(NOW),
    )

    superseded = superseded_profile_ids_for(store, extracted)
    assert superseded == frozenset()
    assert store.supersession_for(successor.profile_id) is None
    # A repair spends nothing at the moment it runs (ADR-0024 §6.2).
    assert (
        profiles_due_for_refresh(
            store.profiles_for_household(extracted),
            now=NOW,
            superseded_profile_ids=superseded,
        )
        == ()
    )
    # And it does become due, exactly at the parked window and not one second before.
    window = parked.next_refresh_due_at
    assert window is not None
    assert window == NOW + timedelta(days=180)
    assert (
        profiles_due_for_refresh(
            store.profiles_for_household(extracted),
            now=window - timedelta(seconds=1),
            superseded_profile_ids=superseded,
        )
        == ()
    )
    assert profiles_due_for_refresh(
        store.profiles_for_household(extracted),
        now=window,
        superseded_profile_ids=superseded,
    ) == (parked,)


def test_the_weekly_ladder_reads_a_repaired_household_as_one_live_adult() -> None:
    """The ordinary R1/R2 rung, which is where the money is actually spent.

    ``_co_primary_profiles`` and ``_singleton_profile`` both read the household's profile
    rows, and the two failures they would have are opposite and both bad: the co-primary rung
    would buy a full ladder for a tombstoned person and reserve an N-profile ceiling for
    them, while the singleton reader — which returns ``None`` unless there is *exactly* one
    row — would drop profile attribution off every run for the household entirely, silently.
    """

    from mip_research.stages import _co_primary_profiles, _singleton_profile

    store, duplicate, survivor = _store()
    assert len(_co_primary_profiles(store, HH)) == 2
    assert _singleton_profile(store, HH) is None

    _supersede(store, duplicate, survivor)

    # One live adult: the co-primary rung stands down and the singleton reader finds them.
    assert _co_primary_profiles(store, HH) == ()
    singleton = _singleton_profile(store, HH)
    assert singleton is not None
    assert singleton.profile_id == survivor.profile_id


def test_an_unparked_new_profile_is_not_swept_in_by_the_parked_window_admission() -> None:
    """The bound on the ``not_yet_researched`` admission, stated as a test.

    Every profile is born ``not_yet_researched``. What makes a split successor different is
    that slice 3 gives it a *refresh date*, and that is the only thing in the system that
    does. Admitting the posture without also requiring the date would put every newly
    instantiated adult into the refresh cadence the day they are created.
    """

    store, _duplicate, _survivor = _store()
    fresh = store.record_profile_research_posture(
        str(ProfileId("profile-295-survivor")),
        ProfileResearchPosture.not_yet_researched,
        next_refresh_due_at=None,
    )
    assert fresh.research_posture is ProfileResearchPosture.not_yet_researched
    assert fresh.next_refresh_due_at is None
    assert fresh not in profiles_due_for_refresh(
        store.profiles_for_household(HH),
        now=NOW + timedelta(days=3650),
        superseded_profile_ids=superseded_profile_ids_for(store, HH),
    )


def test_the_bench_measures_a_lineage_chain_once_and_buys_no_retired_ladder(monkeypatch) -> None:
    """The bench half of "attribute a lineage chain to one person".

    ``run_r2_case`` runs a full R1+R2 ladder for every profile the household reports and emits
    one metric row per ladder. A retired profile left in that population is two harms at once:
    a second wrong-person row for a member who is one person, and a paid ladder whose mapper
    writes the baseline's freeze trigger then refuses.
    """

    from mip_research import bench as bench_module
    from mip_research.routing import mvp_research_config

    store, duplicate, survivor = _store()
    _supersede(store, duplicate, survivor)

    ladders: list[tuple[ProfileId, ...]] = []
    ledgers: list[frozenset[ProfileId]] = []
    result = _ladder_result(survivor)

    class _Coordinator:
        def __init__(self, **kwargs: object) -> None:
            budget = kwargs["budget"]
            ledgers.append(frozenset(budget.profile_ids))  # type: ignore[attr-defined]

        def run_profiles(self, profiles, *, ttl_window):  # type: ignore[no-untyped-def]
            ladders.append(tuple(profile.profile_id for profile in profiles))
            return (result,)

        def metrics(self, results, *, wrong_person_checker=None):  # type: ignore[no-untyped-def]
            return _metrics_for(results)

    class _Llm:
        def cost_report(self):  # type: ignore[no-untyped-def]
            return type("Report", (), {"calls": []})()

    class _Pass:
        def __init__(self, **_kwargs: object) -> None:
            self.last_cache_hit = False

        def research(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("a profiled household must not fall to the legacy path")

    monkeypatch.setattr(bench_module, "ResearchPass", _Pass)
    monkeypatch.setattr(bench_module, "ProfileResearchOrchestrator", _Coordinator)
    execution = bench_module.run_r2_case(
        household_id=str(HH),
        config=mvp_research_config(),
        store=store,
        llm=_Llm(),
        gates=object(),
        ttl_window="bench-window",
    )

    # One ladder for one member, and the retired duplicate is not in it.
    assert ladders == [(survivor.profile_id,)]
    # The N-profile budget is sized for that same set, so no ceiling is reserved for a
    # tombstoned adult either.
    assert ledgers == [frozenset({survivor.profile_id})]
    assert execution.profile_metrics is not None
    assert [row.profile_id for row in execution.profile_metrics.profiles] == [survivor.profile_id]


def _ladder_result(profile: PersonProfile):  # type: ignore[no-untyped-def]
    from mip_contracts.enums import CallSite, IdentityStatus, ReviewState, RunOutcome
    from mip_contracts.ids import Money, RunId
    from mip_contracts.research import ResearchRunRecord
    from mip_research.profile_orchestration import ProfileResearchResult

    r1 = ResearchRunRecord(
        run_id=RunId(f"run-{profile.profile_id}-r1"),
        household_id=profile.household_id,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.R1,
        prompt_version="12-v2.2",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cost=Money("0.10"),
        cache_key=f"{profile.profile_id}|R1",
        completed_at=NOW,
    )
    return ProfileResearchResult(
        profile=profile,
        r1=r1,
        r2=r1.model_copy(
            update={
                "run_id": RunId(f"run-{profile.profile_id}-r2"),
                "call_site": CallSite.R2,
                "cache_key": f"{profile.profile_id}|R2",
            }
        ),
        r1_cached=False,
        r2_cached=False,
        marginal_spend=Money("0.20"),
        resulting_posture=ProfileResearchPosture.confirmed,
    )


def _metrics_for(results):  # type: ignore[no-untyped-def]
    from mip_contracts.ids import Money
    from mip_research.profile_orchestration import ProfileMetric, ProfileResearchMetrics

    rows = tuple(
        ProfileMetric(
            profile_id=result.profile.profile_id,
            person_id=result.profile.person_id,
            marginal_spend=result.marginal_spend,
            identity_hold=False,
        )
        for result in results
    )
    return ProfileResearchMetrics(
        profiles=rows,
        household_marginal_spend=sum((row.marginal_spend for row in rows), Money(0)),
        household_identity_hold_count=0,
        household_wrong_person_any=None,
    )


def test_due_selection_will_not_silently_default_the_superseded_set() -> None:
    """The population is closed by the signature, not by a list of callers I remembered.

    A default here would be wrong everywhere except a store with no repairs in it, and the
    caller who forgot it would be handed exactly the bug this slice removes.
    """

    store, _duplicate, _survivor = _store()
    with pytest.raises(TypeError):
        profiles_due_for_refresh(store.profiles_for_household(HH), now=NOW)  # type: ignore[call-arg]
