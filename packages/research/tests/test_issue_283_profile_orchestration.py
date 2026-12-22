"""Issue #283's full-ladder, refresh, budget, and per-profile metric proofs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from mip_contracts.domain import Person, ResearchFlags
from mip_contracts.enums import (
    CallSite,
    FootprintVerdict,
    IdentityStatus,
    PersonKind,
    ReviewState,
    RunOutcome,
    StageStatus,
)
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchRunRecord, ResearchSeed
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import FakeBudgetLease
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research import ResearchPass, mvp_research_config, stages
from mip_research.profile_orchestration import (
    ProfileBudgetLedger,
    ProfileResearchBudget,
    ProfileResearchOrchestrator,
    profiles_due_for_refresh,
)

NOW = datetime(2026, 8, 14, 12, tzinfo=UTC)
HH = HouseholdId("hh-283-orchestration")
DEFAULT_COST = Money("1.00")


def _profile(name: str) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{name}"),
        household_id=HH,
        person_id=PersonId(name),
        display_name=name.title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{name}",
        instantiated_at=NOW,
    )


def _run(
    profile: PersonProfile,
    call_site: CallSite,
    *,
    identity: IdentityStatus = IdentityStatus.CONFIRMED,
    cost: Money = DEFAULT_COST,
) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RunId(f"run-{profile.person_id}-{call_site.value}"),
        household_id=HH,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=call_site,
        prompt_version="12-v2.2",
        identity_status=identity,
        ambiguous_candidates=["same-name person"] if identity is IdentityStatus.AMBIGUOUS else [],
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cost=cost,
        cache_key=f"{profile.profile_id}|{call_site.value}",
        completed_at=NOW,
    )


class _Pass:
    def __init__(self, profile: PersonProfile, *, r2_identity: IdentityStatus) -> None:
        self.profile = profile
        self.r2_identity = r2_identity
        self.last_cache_hit = False
        self.calls: list[CallSite] = []

    def research(
        self, seed: ResearchSeed, call_site: CallSite = CallSite.R2, ttl_window: str = "current"
    ) -> ResearchRunRecord:
        assert seed.name == self.profile.display_name
        assert seed.spouse_name is None
        assert ttl_window == "profile-window"
        self.calls.append(call_site)
        run = _run(
            self.profile,
            call_site,
            identity=self.r2_identity if call_site is CallSite.R2 else IdentityStatus.CONFIRMED,
        )
        if call_site is CallSite.R2 and self.r2_identity is IdentityStatus.CONFIRMED:
            return run.model_copy(
                update={"footprint_verdict": FootprintVerdict.substantial, "claims_mapped": 1}
            )
        return run


def _store_and_profiles(
    names: tuple[str, ...] = ("alice", "bob"),
) -> tuple[InMemoryStore, tuple[PersonProfile, ...]]:
    store = InMemoryStore()
    store.create_household(
        HH,
        "Profile Research Household",
        people=[
            Person(
                person_id=PersonId(name),
                household_id=HH,
                full_name=name.title(),
                kind=PersonKind.candidate if index == 0 else PersonKind.household_member,
            )
            for index, name in enumerate(names)
        ],
    )
    return store, tuple(store.instantiate_profile(_profile(name)) for name in names)


def _orchestrator(
    store: InMemoryStore,
    passes: dict[ProfileId, _Pass],
    *,
    clock=lambda: NOW,
) -> ProfileResearchOrchestrator:
    return ProfileResearchOrchestrator(
        store=store,
        make_pass=lambda profile: passes[profile.profile_id],
        seed_for_profile=lambda profile: ResearchSeed(
            name=profile.display_name,
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="adult",
            occupation_hint=None,
        ),
        budget=ProfileBudgetLedger(
            ProfileResearchBudget(per_profile_ceiling=Decimal("2.40")),
            profile_ids=frozenset(passes),
        ),
        ladder_estimate=Money("2.00"),
        clock=clock,
    )


def test_every_profiled_adult_receives_the_full_research_ladder_under_the_same_identity_rails() -> (
    None
):
    store, profiles = _store_and_profiles()
    passes = {
        profiles[0].profile_id: _Pass(profiles[0], r2_identity=IdentityStatus.CONFIRMED),
        profiles[1].profile_id: _Pass(profiles[1], r2_identity=IdentityStatus.AMBIGUOUS),
    }

    results = _orchestrator(store, passes).run_profiles(profiles, ttl_window="profile-window")

    assert [result.profile.person_id for result in results] == [PersonId("alice"), PersonId("bob")]
    assert all(pass_.calls == [CallSite.R1, CallSite.R2] for pass_ in passes.values())
    # The second adult's ambiguity is retained, not treated as a reason to skip their R2.
    assert results[1].resulting_posture is ProfileResearchPosture.ambiguous
    assert results[1].next_refresh_due_at == NOW + timedelta(days=180)


def test_an_ambiguous_profile_re_attempts_on_the_180_day_refresh_without_an_operator_trigger() -> (
    None
):
    store, profiles = _store_and_profiles()
    due = NOW + timedelta(days=180)
    updated = store.record_profile_research_posture(
        str(profiles[1].profile_id),
        ProfileResearchPosture.ambiguous,
        attempted_at=NOW,
        next_refresh_due_at=due,
    )
    assert profiles_due_for_refresh(
        (profiles[0], updated), now=due, superseded_profile_ids=frozenset()
    ) == (updated,)

    retry = _Pass(updated, r2_identity=IdentityStatus.AMBIGUOUS)
    results = _orchestrator(
        store,
        {updated.profile_id: retry},
        clock=lambda: due,
    ).refresh_due_profiles(
        (profiles[0], updated),
        ttl_window="profile-window",
        superseded_profile_ids=frozenset(),
    )

    assert len(results) == 1
    assert retry.calls == [CallSite.R1, CallSite.R2]


def test_a_confirmed_retry_clears_the_profiles_prior_automatic_refresh_date() -> None:
    store, profiles = _store_and_profiles()
    due = NOW + timedelta(days=180)
    ambiguous = store.record_profile_research_posture(
        str(profiles[1].profile_id),
        ProfileResearchPosture.ambiguous,
        attempted_at=NOW,
        next_refresh_due_at=due,
    )
    confirmed_pass = _Pass(ambiguous, r2_identity=IdentityStatus.CONFIRMED)

    result = _orchestrator(
        store,
        {ambiguous.profile_id: confirmed_pass},
        clock=lambda: due,
    ).run_profiles((ambiguous,), ttl_window="profile-window")[0]

    assert result.resulting_posture is ProfileResearchPosture.confirmed
    assert result.next_refresh_due_at is None
    persisted = store.profile_for_person(HH, PersonId("bob"))
    assert persisted is not None
    assert persisted.next_refresh_due_at is None


def test_household_ambiguity_clears_only_after_every_live_profile_confirms() -> None:
    store, profiles = _store_and_profiles()
    store.set_research_flags(
        HH,
        ResearchFlags(research_blocked_ambiguous=True, last_run_id=RunId("run-parked")),
    )

    bob = profiles[1]
    _orchestrator(
        store,
        {bob.profile_id: _Pass(bob, r2_identity=IdentityStatus.CONFIRMED)},
    ).run_profiles((bob,), ttl_window="profile-window")
    assert store.snapshot(HH).research.research_blocked_ambiguous is True

    alice = profiles[0]
    _orchestrator(
        store,
        {alice.profile_id: _Pass(alice, r2_identity=IdentityStatus.CONFIRMED)},
    ).run_profiles((alice,), ttl_window="profile-window")
    assert store.snapshot(HH).research.research_blocked_ambiguous is False


def test_wrong_person_and_identity_hold_metrics_are_reported_per_profile() -> None:
    store, profiles = _store_and_profiles()
    passes = {
        profiles[0].profile_id: _Pass(profiles[0], r2_identity=IdentityStatus.CONFIRMED),
        profiles[1].profile_id: _Pass(profiles[1], r2_identity=IdentityStatus.AMBIGUOUS),
    }
    coordinator = _orchestrator(store, passes)
    results = coordinator.run_profiles(profiles, ttl_window="profile-window")

    metrics = coordinator.metrics(
        results,
        wrong_person_checker=lambda profile, _run: profile.person_id == PersonId("alice"),
    )

    by_person = {row.person_id: row for row in metrics.profiles}
    assert by_person[PersonId("alice")].wrong_person is True
    assert by_person[PersonId("bob")].identity_hold is True
    assert metrics.household_wrong_person_any is True
    assert metrics.household_identity_hold_count == 1
    assert metrics.household_marginal_spend == Money("4.00")


def test_profile_budget_enforces_a_full_ladder_for_each_profiled_adult() -> None:
    profile_ids = frozenset({ProfileId("alice"), ProfileId("bob"), ProfileId("freddie")})
    ledger = ProfileBudgetLedger(
        ProfileResearchBudget(per_profile_ceiling=Money("2.40")),
        profile_ids=profile_ids,
    )
    assert ledger.household_ceiling == Money("7.20")
    for profile_id in sorted(profile_ids):
        ledger.reserve(profile_id, Money("2.40"))

    from pytest import raises

    from mip_contracts.errors import BudgetExhausted

    with raises(BudgetExhausted):
        ledger.reserve(ProfileId("alice"), Money("0.01"))
    with raises(ValueError):
        ledger.reserve(ProfileId("dana"), Money("0.01"))


def test_profile_ladder_preflights_every_admitted_adult_before_any_provider_call() -> None:
    """A global durable-budget refusal cannot leave a third profile unattempted after spend."""

    store, profiles = _store_and_profiles(("alice", "bob", "freddie"))
    passes = {
        profile.profile_id: _Pass(profile, r2_identity=IdentityStatus.CONFIRMED)
        for profile in profiles
    }

    class _Lease:
        def __init__(self, reserved: Money) -> None:
            self.reserved = reserved
            self.committed: Money | None = None
            self.released = False

        def commit(self, actual: Money) -> None:
            self.committed = actual

        def release(self) -> None:
            self.released = True

    class _RefusingDurableBudget:
        def __init__(self) -> None:
            self.leases: list[_Lease] = []

        def reserve(self, estimate: Money) -> _Lease:
            if len(self.leases) == 2:
                from mip_contracts.errors import BudgetExhausted

                raise BudgetExhausted("fixture refuses the third profile reservation")
            lease = _Lease(estimate)
            self.leases.append(lease)
            return lease

    durable_budget = _RefusingDurableBudget()
    coordinator = ProfileResearchOrchestrator(
        store=store,
        make_pass=lambda profile: passes[profile.profile_id],
        seed_for_profile=lambda profile: ResearchSeed(
            name=profile.display_name,
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="adult",
            occupation_hint=None,
        ),
        budget=ProfileBudgetLedger(
            ProfileResearchBudget(per_profile_ceiling=Money("2.40")),
            profile_ids=frozenset(profile.profile_id for profile in profiles),
        ),
        ladder_estimate=Money("2.00"),
        durable_budget=durable_budget,
    )

    from pytest import raises

    from mip_contracts.errors import BudgetExhausted

    with raises(BudgetExhausted):
        coordinator.run_profiles(profiles, ttl_window="profile-window")

    assert all(pass_.calls == [] for pass_ in passes.values())
    assert all(lease.released for lease in durable_budget.leases)


def test_seven_profile_ladder_admits_every_named_reservation_after_prior_spend_before_call_one() -> (
    None
):
    """The fixed $18 record rail cannot silently cap the operator's full N-profile ruling."""

    from mip_orchestrator.budget import RecordBudget

    names = tuple(f"adult-{index}" for index in range(7))
    store, profiles = _store_and_profiles(names)
    record_budget = RecordBudget(HH, Money("18.00"), spent=Money("3.00"))
    # This is the runner's generic outer lease.  The dynamic window must account for it
    # as well as prior committed spend and every named full-ladder reservation.
    outer = record_budget.reserve(Money("2.40"))
    first_call_outstanding: list[Money] = []

    class _SevenPass(_Pass):
        def research(
            self,
            seed: ResearchSeed,
            call_site: CallSite = CallSite.R2,
            ttl_window: str = "current",
        ) -> ResearchRunRecord:
            if not first_call_outstanding:
                first_call_outstanding.append(record_budget.outstanding)
                assert len(record_budget.leases) == 8  # outer + all seven profile ladders
            return super().research(seed, call_site, ttl_window)

    passes = {
        profile.profile_id: _SevenPass(profile, r2_identity=IdentityStatus.CONFIRMED)
        for profile in profiles
    }
    coordinator = ProfileResearchOrchestrator(
        store=store,
        make_pass=lambda profile: passes[profile.profile_id],
        seed_for_profile=lambda profile: ResearchSeed(
            name=profile.display_name,
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="adult",
            occupation_hint=None,
        ),
        budget=ProfileBudgetLedger(
            ProfileResearchBudget(per_profile_ceiling=Money("2.40")),
            profile_ids=frozenset(profile.profile_id for profile in profiles),
        ),
        ladder_estimate=Money("2.40"),
        durable_budget=record_budget,
    )

    with record_budget.profile_ladder_admission(7, Money("2.40")):
        results = coordinator.run_profiles(profiles, ttl_window="profile-window")

    assert len(results) == 7
    assert first_call_outstanding == [Money("19.20")]
    # The temporary generic outer lease is not profile spend and is released by Runner;
    # prove the accounting returns to ordinary fixed-record semantics once it is gone.
    outer.release()
    assert record_budget.spent == Money("17.00")
    assert record_budget.outstanding == Money(0)


def test_profile_ladder_monthly_admission_remains_the_existing_global_rail() -> None:
    from mip_contracts.errors import BudgetExhausted
    from mip_orchestrator.budget import BudgetBook

    book = BudgetBook(per_stage_monthly_ceiling=Money("16.79"))
    with pytest.raises(BudgetExhausted):
        book.check_profile_ladder_stage(
            "research_deep",
            profile_count=7,
            per_profile_ceiling=Money("2.40"),
        )


def test_co_primary_runtime_runs_the_full_ladder_once_under_profile_subleases(monkeypatch) -> None:
    """The registered stages use the coordinator instead of a second legacy pass.

    This is deliberately a stage-level proof in addition to the coordinator's unit tests:
    a co-primary household must not spend an unprofiled R1 and then independently run two
    profile ladders in R2.  The deep rung owns both calls beneath one explicit profile
    ceiling per adult, while the R1 rung reports that ownership and makes no provider call.
    """

    store, profiles = _store_and_profiles(("alice", "bob", "freddie"))
    calls: dict[ProfileId, list[CallSite]] = {}

    class _StagePass:
        last_cache_hit = False

        def __init__(self, *, profile: PersonProfile, **_kwargs) -> None:
            self.profile = profile
            calls[profile.profile_id] = []

        def research(
            self,
            _seed: ResearchSeed,
            call_site: CallSite = CallSite.R2,
            _ttl_window: str = "current",
        ) -> ResearchRunRecord:
            calls[self.profile.profile_id].append(call_site)
            return _run(self.profile, call_site)

    monkeypatch.setattr(stages, "ResearchPass", _StagePass)
    app_config = mvp_research_config()
    settings = {
        "store": store,
        "llm": object(),
        "gates": object(),
        "app_config": app_config,
        "ttl_window": "profile-window",
    }
    r1 = stages.research_r1(
        StageContext(
            record=store.snapshot(HH),
            stage="research_r1",
            config=StageConfig(name="research_r1", settings=settings),
        )
    )
    assert r1.detail["profile_ladder_owned_by"] == "research_deep"
    assert calls == {}

    budget = FakeBudgetLease()
    deep = stages.research_deep(
        StageContext(
            record=store.snapshot(HH),
            stage="research_deep",
            budget=budget,
            config=StageConfig(name="research_deep", settings=settings),
        )
    )

    assert deep.self_metered is True
    assert deep.cost == Money("6.00")
    assert all(calls[profile.profile_id] == [CallSite.R1, CallSite.R2] for profile in profiles)
    assert [lease.reserved for lease in budget.leases] == [
        Money("2.40"),
        Money("2.40"),
        Money("2.40"),
    ]
    assert [lease.committed for lease in budget.leases] == [
        Money("2.00"),
        Money("2.00"),
        Money("2.00"),
    ]
    assert {row["profile_id"] for row in deep.detail["profile_ladder"]} == {
        str(profile.profile_id) for profile in profiles
    }


def test_new_singleton_r1_and_r2_runs_keep_profile_attribution(
    monkeypatch,
) -> None:
    """Pre-profile historical attribution must continue on the legacy one-profile runtime path."""

    store, (profile,) = _store_and_profiles(("alice",))
    constructed: list[tuple[PersonProfile | None, bool]] = []

    class _PersistingPass:
        last_cache_hit = False
        last_decision = None
        last_report = None

        def __init__(
            self,
            *,
            store: InMemoryStore,
            profile: PersonProfile | None,
            legacy_profile_compatibility: bool = False,
            **_kwargs,
        ) -> None:
            self.store = store
            self.profile = profile
            constructed.append((profile, legacy_profile_compatibility))

        def research(
            self,
            _seed: ResearchSeed,
            call_site: CallSite = CallSite.R2,
            _ttl_window: str = "current",
        ) -> ResearchRunRecord:
            assert self.profile is not None
            run = _run(self.profile, call_site)
            self.store.persist(run)
            return run

    monkeypatch.setattr(stages, "ResearchPass", _PersistingPass)
    settings = {
        "store": store,
        "llm": object(),
        "gates": object(),
        "app_config": mvp_research_config(),
    }
    r1 = stages.research_r1(
        StageContext(
            record=store.snapshot(HH),
            stage="research_r1",
            config=StageConfig(name="research_r1", settings=settings),
        )
    )
    r2 = stages.research_deep(
        StageContext(
            record=store.snapshot(HH),
            stage="research_deep",
            config=StageConfig(name="research_deep", settings=settings),
        )
    )

    assert r1.status is StageStatus.advanced and r2.status is StageStatus.advanced
    assert constructed == [(profile, True), (profile, True)]
    for call_site in (CallSite.R1, CallSite.R2):
        run = store.latest_profile_run(profile.profile_id, call_site)
        assert run is not None
        assert (run.profile_id, run.person_id) == (profile.profile_id, profile.person_id)


def test_an_ambiguous_profile_cannot_park_the_other_adults_legacy_flag_surface() -> None:
    """Profile posture, not household flags, owns a second adult's identity result."""

    store, profiles = _store_and_profiles()

    class _AmbiguousConnector:
        last_cache_hit = False

        def research(self, _seed: ResearchSeed, _ttl_window: str) -> ResearchRunRecord:
            return _run(profiles[1], CallSite.R2, identity=IdentityStatus.AMBIGUOUS)

    result = ResearchPass(
        household=HH,
        store=store,
        llm=object(),
        gates=object(),
        config=mvp_research_config(),
        connector=_AmbiguousConnector(),
        profile=profiles[1],
    ).research(
        ResearchSeed(
            name=profiles[1].display_name,
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="adult",
            occupation_hint=None,
        ),
        CallSite.R2,
        "profile-window",
    )

    assert result.profile_id == profiles[1].profile_id
    assert store.snapshot(HH).research == ResearchFlags()


def test_research_pass_forwards_anchor_digest_and_parent_run_ids() -> None:
    store, profiles = _store_and_profiles()
    r1_parent = RunId("run-parent-r1")
    r2_parent = RunId("run-parent-r2")
    digest = "123456789abc"

    pass_ = ResearchPass(
        household=HH,
        store=store,
        llm=object(),
        gates=object(),
        config=mvp_research_config(),
        profile=profiles[0],
        anchor_digest=digest,
        parent_r1_run_id=r1_parent,
        parent_r2_run_id=r2_parent,
    )

    c_r1 = pass_._build_connector(CallSite.R1)
    assert c_r1.anchor_digest == digest
    assert c_r1.parent_run_id == r1_parent

    c_r2 = pass_._build_connector(CallSite.R2)
    assert c_r2.anchor_digest == digest
    assert c_r2.parent_run_id == r2_parent
