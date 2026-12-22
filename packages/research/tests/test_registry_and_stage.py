"""The call-site registry, the panel policy, and the registered stage function."""

from __future__ import annotations

import hashlib

import pytest
from research_doubles import serving

from mip_contracts.config import MVP_LADDER, ResearchBounds
from mip_contracts.enums import CallSite, IdentityStatus, RunOutcome, StageStatus, TaskKind
from mip_contracts.errors import ConfigError, NotInMVP
from mip_contracts.evaluation import (
    EvaluationExecutionContext,
    EvaluationExecutionSnapshot,
    canonical_research_seed_json,
)
from mip_contracts.ids import DeedId, EvaluationRunId, Money, RunId
from mip_contracts.research import ResearchRunRecord
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import GOLDEN_SNAPSHOTS, FakeBudgetLease
from mip_contracts.testing.conformance import check_stage_fn_conformance
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import (
    CALL_SITE_REGISTRY,
    CALL_SITES,
    MVP_CALL_SITES,
    ResearchPass,
    mvp_research_config,
    posture_for_deep_run,
    require,
    should_fan_out,
    stages,
)
from mip_research.routing import TASK_FOR_CALL_SITE, chain_for

CONFIG = mvp_research_config()


# --- the registry -------------------------------------------------------------------------


def test_there_are_four_call_sites_and_this_build_wires_all_four() -> None:
    """Phase 4.3 opens R3 and Phase 4.5 opens R4 without displacing either lane."""
    assert CALL_SITES == (CallSite.R1, CallSite.R2, CallSite.R3, CallSite.R4)
    assert set(CALL_SITE_REGISTRY) == set(CALL_SITES)
    assert MVP_CALL_SITES == CALL_SITES


@pytest.mark.parametrize("call_site", CALL_SITES)
def test_every_registered_call_site_is_available(call_site: CallSite) -> None:
    assert require(call_site).in_mvp is True


def test_retrieval_is_persisted_provenance_not_a_fifth_llm_call_site() -> None:
    assert CallSite.RETRIEVAL not in CALL_SITES
    assert CallSite.RETRIEVAL not in MVP_CALL_SITES
    assert CallSite.RETRIEVAL not in CALL_SITE_REGISTRY
    assert CallSite.RETRIEVAL not in TASK_FOR_CALL_SITE
    with pytest.raises(NotInMVP, match="promotion bridge"):
        require(CallSite.RETRIEVAL)
    with pytest.raises(ConfigError, match="retrieval runs are never routed through LLMService"):
        chain_for(CONFIG, CallSite.RETRIEVAL)


def test_research_pass_accepts_retrieval_construction_but_refuses_research(
    store, gates, llm
) -> None:
    pass_ = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=llm,
        gates=gates,
        config=CONFIG,
        call_site=CallSite.RETRIEVAL,
    )
    assert pass_.call_site is CallSite.RETRIEVAL
    with pytest.raises(ValueError, match="RETRIEVAL"):
        pass_.research(_seed(), CallSite.RETRIEVAL)
    with pytest.raises(ValueError, match="RETRIEVAL"):
        pass_.research(_seed())


def test_retrieval_cannot_enter_the_r2_posture_classifier() -> None:
    from mip_contracts.enums import IdentityStatus, RunOutcome
    from mip_contracts.ids import HouseholdId, RunId
    from mip_contracts.research import ResearchRunRecord

    run = ResearchRunRecord(
        run_id=RunId("run-retrieval-posture-audit"),
        household_id=HouseholdId("hh-retrieval-posture-audit"),
        call_site=CallSite.RETRIEVAL,
        prompt_version="retrieval-request-v2",
        gateway="parallel",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key="retrieval-posture-audit",
    )
    with pytest.raises(ValueError, match="R2 results only"):
        posture_for_deep_run(run)


def test_r3_uses_its_narrow_method_not_the_person_seed_method(store, gates, llm) -> None:
    pass_ = ResearchPass(household=HH_JORDAN, store=store, llm=llm, gates=gates, config=CONFIG)
    with pytest.raises(ValueError, match="hypothesize_entities"):
        pass_.research(_seed(), CallSite.R3, "2026-H2")


def test_r3_generates_hypotheses_and_persists_a_zero_claim_run(store, gates, llm) -> None:
    llm.responses[TaskKind.research_r3] = {
        "hypotheses": [
            {
                "entity_name": "Hemlock Ridge Holdings LLC",
                "hypothesized_link": "Ridge family",
                "rationale": "Test this naming link in deterministic records.",
            }
        ]
    }
    pass_ = ResearchPass(household=HH_JORDAN, store=store, llm=llm, gates=gates, config=CONFIG)
    hypotheses = pass_.hypothesize_entities("Hemlock Ridge Holdings LLC", DeedId("deed-hemlock"))
    assert [item.hypothesized_link for item in hypotheses] == ["Ridge family"]
    (run,) = store.research_runs.values()
    assert run.call_site is CallSite.R3
    assert run.household_id is None
    assert run.profile_id is None and run.person_id is None
    assert run.deed_id == DeedId("deed-hemlock")
    assert run.identity_status is None
    assert run.claims == []
    assert run.claims_returned == run.claims_mapped == 0

    cached = pass_.hypothesize_entities("Hemlock Ridge Holdings LLC", DeedId("deed-hemlock"))
    assert cached == []
    assert len([call for call in llm.calls if call[0] is TaskKind.research_r3]) == 1
    assert len(store.research_runs) == 1


def test_untyped_anchor_list_sweep_stays_outside_the_r4_entry_point(store, gates, llm) -> None:
    """Watch builds the frozen ResearchSeed; callers cannot pass an untyped anchor list."""
    pass_ = ResearchPass(household=HH_JORDAN, store=store, llm=llm, gates=gates, config=CONFIG)
    with pytest.raises(NotInMVP):
        pass_.sweep([])


# --- the panel policy (F3.16) ---------------------------------------------------------------


def test_a_panel_never_fires_on_an_ambiguous_identity() -> None:
    from mip_contracts.testing import GOLDEN_RESEARCH_RUNS

    ambiguous = GOLDEN_RESEARCH_RUNS["ambiguous_common_name"].record
    enabled = mvp_research_config(research=ResearchBounds(panel_enabled=True))

    assert should_fan_out(ambiguous, enabled) is False


def test_the_legacy_panel_policy_fires_only_on_a_completeness_condition() -> None:
    from mip_contracts.testing import GOLDEN_RESEARCH_RUNS

    thin = GOLDEN_RESEARCH_RUNS["truncated_partial"].record  # footprint_verdict = thin
    assert should_fan_out(thin, CONFIG) is False, "panel_enabled is off in the MVP config"

    enabled = mvp_research_config(research=ResearchBounds(panel_enabled=True))
    assert should_fan_out(thin, enabled) is True


# --- the stage function (C.3) ----------------------------------------------------------------


def test_the_ladder_names_this_component_s_entry_point() -> None:
    entry = {stage.name: stage.stage_fn_entrypoint for stage in MVP_LADDER}
    assert entry["research_deep"] == "mip_research.stages:research_deep"
    assert callable(stages.research_deep)


def test_stage_fn_conformance_when_unconfigured() -> None:
    """A failure is a status, not an exception (C.3)."""
    check_stage_fn_conformance(stages.research_deep, stage="research_deep")
    result = stages.research_deep(_ctx())
    assert result.status is StageStatus.error
    assert result.detail["reason"] == "research_not_configured"


def test_the_stage_runs_the_pass_and_reports_what_it_did(store, gates) -> None:
    result = stages.research_deep(
        _ctx(
            budget=FakeBudgetLease(),
            store=store,
            llm=serving("confirmed_substantial"),
            gates=gates,
            app_config=CONFIG,
        )
    )

    assert result.status is StageStatus.advanced
    assert result.detail["identity_status"] == "CONFIRMED"
    assert result.detail["review_state"] == "passed"
    assert result.detail["slots_resolved"]
    assert result.cost == Money(result.cost)


def test_the_r2_stage_ignores_a_persisted_retrieval_run_instead_of_routing_it(store, gates) -> None:
    retrieval = ResearchRunRecord(
        run_id=RunId("run-retrieval-stage-audit"),
        household_id=HH_JORDAN,
        call_site=CallSite.RETRIEVAL,
        prompt_version="retrieval-request-v2",
        model=None,
        gateway="parallel",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key="retrieval-stage-audit",
    )
    store.persist(retrieval)

    result = stages.research_deep(
        _ctx(store=store, llm=serving("confirmed_substantial"), gates=gates, app_config=CONFIG)
    )

    assert result.status is StageStatus.advanced
    assert store.get_run(retrieval.run_id) == retrieval
    assert any(run.call_site is CallSite.R2 for run in store.research_runs.values())


def test_research_preview_is_byte_equal_to_the_payload_passed_to_research(store, gates) -> None:
    llm = serving("confirmed_substantial")
    seed = _seed()
    config_json = "{}"
    execution = EvaluationExecutionContext(
        run_id=EvaluationRunId("preview-byte-equality"),
        snapshot=EvaluationExecutionSnapshot(
            profile="low",
            seed_hash="0" * 64,
            routes=(),
            config_json=config_json,
            config_hash=hashlib.sha256(config_json.encode()).hexdigest(),
            score_version="test",
            code_version="test",
            schema_version="test",
            cache_generation="test-preview",
        ),
        research_seed=seed,
    )
    stages.research_deep(
        _ctx(evaluation=execution, store=store, llm=llm, gates=gates, app_config=CONFIG)
    )
    payload = llm.calls[0][1]
    assert payload.seed == seed
    assert canonical_research_seed_json(payload.seed) == canonical_research_seed_json(seed)


def test_the_stage_defers_a_parked_household_rather_than_cutting_it(store, gates) -> None:
    """Stage 3 research routes; it never cuts. A low-completeness outcome defers (FR4)."""
    result = stages.research_deep(
        _ctx(store=store, llm=serving("ambiguous_common_name"), gates=gates, app_config=CONFIG)
    )

    assert result.status is StageStatus.deferred
    assert result.detail["reason_code"] == "research_blocked_ambiguous"


def test_the_stage_reserves_and_reconciles_its_budget(store, gates) -> None:
    """Research reserves an estimated ceiling and reconciles to the measured actual: a run
    charges after the fact rather than at a known cost per call (Tech tenet 7)."""
    budget = FakeBudgetLease()
    result = stages.research_deep(
        _ctx(
            budget=budget,
            store=store,
            llm=serving("confirmed_substantial"),
            gates=gates,
            app_config=CONFIG,
        )
    )

    assert len(budget.leases) == 1
    lease = budget.leases[0]
    assert lease.reserved == CONFIG.budgets.research_run_estimate
    assert lease.committed == result.cost
    assert result.self_metered is True


def test_a_cache_hit_spends_nothing_and_says_so(store, gates) -> None:
    """Phase 2 §6 exit run: the second walk over the same household inside its TTL window
    made no model call, and must not report the first walk's price as spend.

    ``cost`` is marginal spend. The cached run's original price rides in ``cached_cost``,
    where the operator can still see what the reused answer was worth without it being
    added to a run total.
    """
    first = stages.research_deep(
        _ctx(
            budget=FakeBudgetLease(),
            store=store,
            llm=serving("confirmed_substantial"),
            gates=gates,
            app_config=CONFIG,
        )
    )
    assert first.cached is False

    budget = FakeBudgetLease()
    second = stages.research_deep(
        _ctx(
            budget=budget,
            store=store,
            llm=serving("confirmed_substantial"),
            gates=gates,
            app_config=CONFIG,
        )
    )

    assert second.cached is True
    assert second.detail["cache_hit"] is True
    assert second.cost == Money(0)
    assert second.cached_cost == first.cost
    assert second.self_metered is True
    # The reservation reconciles to zero: a cached record is not charged twice.
    assert budget.leases[0].committed == Money(0)


def _ctx(budget=None, evaluation=None, **settings) -> StageContext:
    return StageContext(
        record=GOLDEN_SNAPSHOTS["operator_seeded"],
        stage="research_deep",
        budget=budget,
        config=StageConfig(name="research_deep", settings={"ttl_window": "2026-H2", **settings}),
        evaluation=evaluation,
    )


def _seed():
    from mip_contracts.testing import GOLDEN_MANUAL_SEED
    from mip_research import build_seed

    return build_seed(GOLDEN_MANUAL_SEED)
