"""R1 footprint triage — the pass, its bounds, and its refusal to write (Phase 2 §3 step
2.8, F3.9).

The rule this whole file is about is one sentence from FR2: **R1 routes, it never cuts.**
Everything below is that sentence made executable — the verdict lands on the run record
where the planner can read it, and nothing at all lands on the household.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from research_doubles import ChainLLM, refusal

from mip_contracts.config import ResearchBounds
from mip_contracts.domain import ResearchFlags
from mip_contracts.enums import (
    CallSite,
    FootprintVerdict,
    IdentityStatus,
    RunOutcome,
    SlotState,
    StageStatus,
    TaskKind,
)
from mip_contracts.ids import Money
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import (
    GOLDEN_MANUAL_SEED,
    GOLDEN_R1_RUNS,
    GOLDEN_SNAPSHOTS,
    FakeBudgetLease,
    FakeLLMService,
)
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import (
    ROUTE_ONLY_CALL_SITES,
    ResearchPass,
    mvp_research_config,
    render_triage_prompt,
    stages,
)
from mip_research.prompts import load_prompts
from mip_research.seed import build_seed

CONFIG = mvp_research_config()
SEED = build_seed(GOLDEN_MANUAL_SEED)
VERDICTS = sorted(GOLDEN_R1_RUNS)


def triage_llm(name: str, **kwargs: Any) -> FakeLLMService:
    """A fake serving one named golden triage payload for the R1 task kind."""
    return FakeLLMService(
        responses={TaskKind.research_r1: copy.deepcopy(GOLDEN_R1_RUNS[name].payload)},
        **kwargs,
    )


def run_triage(store, gates, name: str) -> Any:
    pass_ = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=triage_llm(name),
        gates=gates,
        config=CONFIG,
        call_site=CallSite.R1,
    )
    return pass_, pass_.research(SEED, CallSite.R1, "2026-H2")


# --- the four verdicts ---------------------------------------------------------------------


@pytest.mark.parametrize("name", VERDICTS)
def test_every_verdict_persists_with_its_leads_and_passes_the_gate(store, gates, name) -> None:
    """One golden fixture per verdict, each through the real pass: connector → gate →
    persisted run. The verdict is what Stage 2 reads, so it has to be on the row."""
    expected = GOLDEN_R1_RUNS[name].record
    _pass, run = run_triage(store, gates, name)

    assert run.call_site is CallSite.R1
    assert run.footprint_verdict is expected.footprint_verdict
    assert [lead.url for lead in run.source_leads] == [lead.url for lead in expected.source_leads]
    assert run.review_state.value == "passed"
    assert store.research_runs[run.run_id].footprint_verdict is expected.footprint_verdict
    assert "gate:review_research" in store.events


@pytest.mark.parametrize("name", VERDICTS)
def test_no_verdict_writes_anything_to_the_household(store, gates, name) -> None:
    """R1 routes, never cuts (FR2). No fact, no slot, no flag — for *every* verdict,
    including the substantial one: a lead is not evidence, and the deep pass is what earns
    a fact."""
    _pass, _run = run_triage(store, gates, name)

    assert store.facts == {}
    assert all(slot.state is SlotState.UNKNOWN for slot in store.slots.values())
    assert store.research_flags == {}
    assert "write:fact" not in store.events and "write:slot" not in store.events


def test_none_found_leaves_e_untouched_and_writes_no_flag(store, gates) -> None:
    """The named test the step exists for. ``none_found`` is a completeness statement that
    steers Stage-2 dollars toward identity and property appends — never a negative signal
    about the household, and never a mark on its record (FR2, FR8)."""
    store.set_research_flags(HH_JORDAN, ResearchFlags())
    before = copy.deepcopy(store.research_flags[HH_JORDAN])

    _pass, run = run_triage(store, gates, "r1_none_found")

    assert run.footprint_verdict is FootprintVerdict.none_found
    assert store.research_flags[HH_JORDAN] == before
    assert store.research_flags[HH_JORDAN].research_exhausted is False
    assert store.research_flags[HH_JORDAN].last_run_id is None
    # E is a function of facts and resolved slots; neither moved.
    assert store.facts == {}
    assert all(slot.state is SlotState.UNKNOWN for slot in store.slots.values())


def test_a_triage_that_confirms_identity_still_maps_nothing(store, gates) -> None:
    """Route-only is a property of the call site, not of the outcome. Even a CONFIRMED,
    gate-passed triage carrying a claim resolves no slot: R1's job is the verdict."""
    payload = copy.deepcopy(GOLDEN_R1_RUNS["r1_substantial"].payload)
    payload["claims"] = [
        {
            "category": "career",
            "state": "CONFIRMED",
            "claim": "Co-founder of Vale Payments.",
            "source_url": "https://example.org/source-01135e59",
            "source_date": "2023-04-11",
            "confidence": "high",
            "anchors": ["name+employer", "name+geography"],
        }
    ]
    pass_ = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=FakeLLMService(responses={TaskKind.research_r1: payload}),
        gates=gates,
        config=CONFIG,
        call_site=CallSite.R1,
    )
    run = pass_.research(SEED, CallSite.R1, "2026-H2")

    assert run.identity_status is IdentityStatus.CONFIRMED
    assert run.claims_returned == 1
    assert run.claims_mapped == 0
    assert store.facts == {}
    assert CallSite.R1 in ROUTE_ONLY_CALL_SITES


# --- bounds, chain, cache -------------------------------------------------------------------


def test_the_search_budget_is_the_configured_r1_bound_not_the_deep_one(store, gates) -> None:
    """1–3 searches, from config (F3.14). The whole cost argument for Stage 1.5 collapses
    if R1 quietly inherits R2's 25-search ceiling."""
    llm = triage_llm("r1_substantial")
    pass_ = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=llm,
        gates=gates,
        config=CONFIG,
        call_site=CallSite.R1,
    )
    pass_.research(SEED, CallSite.R1, "2026-H2")

    task, payload = llm.calls[0]
    assert task is TaskKind.research_r1
    assert payload.max_searches == ResearchBounds().r1_max_searches <= 3
    assert payload.max_tokens == ResearchBounds().r1_max_tokens
    assert payload.call_site is CallSite.R1


def test_the_bound_is_config_and_moves_with_it(store, gates) -> None:
    tight = mvp_research_config(research=ResearchBounds(r1_max_searches=1))
    llm = triage_llm("r1_thin")
    ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=llm,
        gates=gates,
        config=tight,
        call_site=CallSite.R1,
    ).research(SEED, CallSite.R1, "2026-H2")

    assert llm.calls[0][1].max_searches == 1


def test_an_exhausted_chain_is_not_a_none_found_verdict(store, gates) -> None:
    """The rail that keeps an outage from becoming a statement about a person (F3.13).
    Every tier declining means we do not know; ``none_found`` means we looked and the
    public web was empty. Recording the first as the second would route spend on a fiction.
    """
    chain = ChainLLM([refusal()])
    pass_ = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=chain,
        gates=gates,
        config=mvp_research_config(),
        call_site=CallSite.R1,
    )
    run = pass_.research(SEED, CallSite.R1, "2026-H2")

    assert run.outcome is RunOutcome.exhausted
    assert run.footprint_verdict is None
    assert run.source_leads == []
    assert store.research_flags == {}, "a triage writes no flag, not even on exhaustion"


def test_a_triage_and_a_deep_pass_do_not_share_a_cache_entry(store, gates) -> None:
    """``call_site`` is in the cache key because R1 and R2 can terminate on the same model
    (Tech §2). A shared entry would serve a triage where a dossier was asked for."""
    _pass, r1 = run_triage(store, gates, "r1_substantial")
    assert "|R1|" in r1.cache_key

    deep = ResearchPass(
        household=HH_JORDAN, store=store, llm=FakeLLMService(), gates=gates, config=CONFIG
    ).research(SEED, CallSite.R2, "2026-H2")
    assert deep.cache_key != r1.cache_key


def test_a_second_triage_inside_the_window_re_reads_rather_than_re_spends(store, gates) -> None:
    llm = triage_llm("r1_substantial")
    pass_ = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=llm,
        gates=gates,
        config=CONFIG,
        call_site=CallSite.R1,
    )
    first = pass_.research(SEED, CallSite.R1, "2026-H2")
    second = pass_.research(SEED, CallSite.R1, "2026-H2")

    assert second.run_id == first.run_id
    assert len(llm.calls) == 1


# --- the prompt --------------------------------------------------------------------------


def test_the_triage_prompt_asks_the_triage_question_under_the_same_rails() -> None:
    """One contract, four call sites: the §2 system text is sent unchanged and the task
    block is appended. R1 runs on everything, so trimming its rails would be the widest
    possible mistake."""
    rendered = render_triage_prompt(SEED)

    assert rendered.system == load_prompts().system
    assert "SUBJECT RELEVANCE AND QUALIFICATION" in rendered.system
    assert "STATE THE COVERAGE LIMIT" in rendered.system
    assert "footprint_verdict" in rendered.user
    assert "none_found" in rendered.user
    assert SEED.name in rendered.user
    # The seed template is still the whole of what a third party learns about a household:
    # the task block adds instructions, never another hole to put a person's details in.
    assert "{" not in rendered.user and "}" not in rendered.user


def test_the_connector_sends_the_triage_prompt_and_the_triage_schema(store, gates) -> None:
    from mip_contracts.research import FootprintTriageOutput
    from mip_research import DeepResearchConnector

    connector = DeepResearchConnector(
        household=HH_JORDAN,
        llm=FakeLLMService(),
        runs=store,
        config=CONFIG,
        call_site=CallSite.R1,
    )
    assert connector.output_model is FootprintTriageOutput
    assert "TASK OVERRIDE" in connector.rendered_prompt(SEED).user
    assert connector.max_searches == ResearchBounds().r1_max_searches


# --- the stage function --------------------------------------------------------------------


def test_the_stage_is_registered_and_fails_as_a_status_when_unconfigured() -> None:
    from mip_contracts.testing.conformance import check_stage_fn_conformance

    check_stage_fn_conformance(stages.research_r1, stage="research_r1")
    result = stages.research_r1(_ctx())
    assert result.status is StageStatus.error
    assert result.detail["reason"] == "research_not_configured"


@pytest.mark.parametrize("name", VERDICTS)
def test_the_stage_advances_on_every_verdict_because_stage_1_5_is_not_a_cut(
    store, gates, name
) -> None:
    """Functional §3: "Stage 1.5 is not a cut". Not on ``none_found``, and not on
    ``ambiguous`` either — parking is the deep pass's decision on its own evidence."""
    result = stages.research_r1(
        _ctx(
            budget=FakeBudgetLease(),
            store=store,
            llm=triage_llm(name),
            gates=gates,
            app_config=CONFIG,
        )
    )

    assert result.status is StageStatus.advanced
    assert result.detail["footprint_verdict"] == (
        GOLDEN_R1_RUNS[name].record.footprint_verdict.value
    )
    assert result.detail["slots_resolved"] == []


def test_the_stage_reserves_cents_rather_than_dollars(store, gates) -> None:
    """H5's arithmetic, asserted: the triage reserves two orders of magnitude below the
    deep pass, then reconciles to the measured actual (Tech tenet 7)."""
    budget = FakeBudgetLease()
    result = stages.research_r1(
        _ctx(budget=budget, store=store, llm=triage_llm("r1_thin"), gates=gates, app_config=CONFIG)
    )

    lease = budget.leases[0]
    assert lease.reserved == CONFIG.budgets.research_r1_estimate
    assert lease.reserved < CONFIG.budgets.research_run_estimate
    assert lease.committed == result.cost
    assert result.cost == Money(result.cost)
    assert result.self_metered is True


def _ctx(budget=None, **settings) -> StageContext:
    return StageContext(
        record=GOLDEN_SNAPSHOTS["operator_seeded"],
        stage="research_r1",
        budget=budget,
        config=StageConfig(name="research_r1", settings={"ttl_window": "2026-H2", **settings}),
    )
