"""Phase 4.8 production adapter: the bench does not bypass ResearchPass."""

from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.enums import CallSite, IdentityStatus, ReviewState, RunOutcome
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchRunRecord
from mip_contracts.testing.golden import HH_JORDAN
from mip_research.bench import run_r2_case
from mip_research.routing import mvp_research_config


def test_bench_r2_case_is_an_ordinary_cache_keyed_production_run(store, gates, llm) -> None:
    config = mvp_research_config()
    kwargs = {
        "household_id": str(HH_JORDAN),
        "config": config,
        "store": store,
        "llm": llm,
        "gates": gates,
        "ttl_window": "bench-fixture",
    }

    first = run_r2_case(**kwargs)
    second = run_r2_case(**kwargs)

    assert first.cached is False
    assert second.cached is True
    assert second.cost == 0
    assert second.run.run_id == first.run.run_id
    assert len(llm.calls) == 1
    assert len(gates.research_reviews) == 1
    assert store.lookup(first.run.cache_key) is not None


def test_profiled_production_bench_passes_the_named_wrong_person_checker_into_metrics(
    monkeypatch,
) -> None:
    """The live adapter must not leave every profile wrong-person cell as ``None``."""

    import mip_research.bench as bench
    from mip_research.profile_orchestration import (
        ProfileMetric,
        ProfileResearchMetrics,
        ProfileResearchResult,
    )

    at = datetime(2026, 8, 14, tzinfo=UTC)
    household = HouseholdId("hh-profile-bench")
    profile = PersonProfile(
        profile_id=ProfileId("profile-bench"),
        household_id=household,
        person_id=PersonId("person-bench"),
        display_name="Bench Person",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="patron_crm:bench",
        instantiated_at=at,
    )
    r1 = ResearchRunRecord(
        run_id=RunId("bench-r1"),
        household_id=household,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.R1,
        prompt_version="12-v2.2",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cost=Money("0.10"),
        cache_key="bench-r1",
        completed_at=at,
    )
    r2 = r1.model_copy(
        update={
            "run_id": RunId("bench-r2"),
            "call_site": CallSite.R2,
            "cost": Money("0.20"),
            "cache_key": "bench-r2",
        }
    )
    result = ProfileResearchResult(
        profile=profile,
        r1=r1,
        r2=r2,
        r1_cached=False,
        r2_cached=False,
        marginal_spend=Money("0.30"),
        resulting_posture=ProfileResearchPosture.confirmed,
    )

    class Store:
        def snapshot(self, _household):  # noqa: ANN001,ANN201
            return object()

        def profiles_for_household(self, _household):  # noqa: ANN001,ANN201
            return (profile,)

        def supersessions_for_household(self, _household):  # noqa: ANN001,ANN201
            # Issue #295 slice 5: the bench measures live research subjects, so a fake has
            # to say whether any of its profiles has been retired. Nothing here has.
            return ()

    class Llm:
        def cost_report(self):  # noqa: ANN201
            return type("Report", (), {"calls": []})()

    class Pass:
        def __init__(self, **_kwargs) -> None:  # noqa: ANN003
            pass

    class Coordinator:
        def __init__(self, **_kwargs) -> None:  # noqa: ANN003
            pass

        def run_profiles(self, _profiles, *, ttl_window):  # noqa: ANN001,ANN201
            assert ttl_window == "bench-profile"
            return (result,)

        def metrics(self, results, *, wrong_person_checker):  # noqa: ANN001,ANN201
            assert results == (result,)
            assert wrong_person_checker is not None
            assert wrong_person_checker(profile, r2) is True
            return ProfileResearchMetrics(
                profiles=(
                    ProfileMetric(
                        profile_id=profile.profile_id,
                        person_id=profile.person_id,
                        marginal_spend=Money("0.30"),
                        identity_hold=False,
                        wrong_person=True,
                    ),
                ),
                household_marginal_spend=Money("0.30"),
                household_identity_hold_count=0,
                household_wrong_person_any=True,
            )

    monkeypatch.setattr(bench, "ResearchPass", Pass)
    monkeypatch.setattr(bench, "ProfileResearchOrchestrator", Coordinator)
    execution = run_r2_case(
        household_id=str(household),
        config=mvp_research_config(),
        store=Store(),
        llm=Llm(),
        gates=object(),
        ttl_window="bench-profile",
        wrong_person_checker=lambda _profile, _run: True,
    )

    assert execution.profile_metrics is not None
    assert execution.profile_metrics.profiles[0].wrong_person is True
    assert execution.profile_runs == (r2,)
