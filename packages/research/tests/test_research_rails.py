"""The ten rails that do NOT get cut for MVP (MVP §3), as named tests.

MVP shortcuts are exactly where these rules die, so each one is a test written before the
behaviour it guards. The map, which :func:`test_every_rail_has_a_named_test` keeps honest:

=== ========================================================= ==============================
#   Rail                                                      Test name prefix
=== ========================================================= ==============================
1   Research never resolves ABSENT                            ``test_rail_1_``
2   Ambiguity halts; NOT_FOUND does not                       ``test_rail_2_``
3   No model grades itself                                    ``test_rail_3_``
4   Every claim carries URL + date state                      ``test_rail_4_``
5   No domain exclusion; public sources flow                  ``test_rail_5_``
6   The typed ResearchSeed is the only thing that leaves      ``test_rail_6_``
7   Bounded runs · cache before call · refusal falls through   ``test_rail_7_``
8   UNKNOWN is the default, never implicit zero               ``test_rail_8_``
9   No phone number or email address in rendered output       ``test_rail_9_``
10  No recommended sales action                               ``test_rail_10_``
=== ========================================================= ==============================
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError
from research_doubles import ChainLLM, golden_payload, refusal, serving

from mip_contracts.config import ResearchBounds, ReviewPolicyConfig, RoutingEntry, RoutingTable
from mip_contracts.domain import NewFact, ResearchFlags
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    ResolvedBy,
    RunOutcome,
    SlotState,
    TaskKind,
)
from mip_contracts.errors import ResearchAbsentForbidden, ReviewPolicyUnqualified
from mip_contracts.ids import ClaimId, ModelRef, RunId
from mip_contracts.research import MappingReport, ResearchClaim, ResearchSeed
from mip_contracts.testing import (
    ADVERSARIAL_RESEARCH_RUNS,
    GOLDEN_MANUAL_SEED,
    GOLDEN_RESEARCH_RUNS,
)
from mip_contracts.testing.golden import HH_COMMON, HH_JORDAN, HH_PRIVATE
from mip_gates.rubric import ReviewerFinding
from mip_research import (
    DeepResearchConnector,
    ResearchPass,
    assert_review_policies_valid,
    build_seed,
    cache_key,
    decide,
    mvp_research_config,
    plan_mapping,
    render_user_prompt,
)
from mip_research.mapper import (
    CLAIM_STATE_TO_SLOT_STATE,
    check_date_present_or_undated,
    check_domain_not_blocklisted,
)

CONFIG = mvp_research_config()
SEED = build_seed(GOLDEN_MANUAL_SEED)


def _pass(store, gates, llm, household=HH_JORDAN, config=None) -> ResearchPass:
    return ResearchPass(
        household=household, store=store, llm=llm, gates=gates, config=config or CONFIG
    )


# --- Rail 1 · Research never resolves ABSENT (FR8, Core rail 1) -------------------------


def test_rail_1_the_mapper_has_no_path_that_could_write_absent(store, gates) -> None:
    """Three layers of one rule: the claim-state enum has no ABSENT member, the mapping
    table has no ABSENT value, and the store refuses the write even if something invented
    one."""
    assert set(CLAIM_STATE_TO_SLOT_STATE) == set(ResearchClaimState)
    assert SlotState.ABSENT not in set(CLAIM_STATE_TO_SLOT_STATE.values())

    _pass(store, gates, serving("confirmed_substantial")).research(SEED, CallSite.R2, "2026-H2")
    resolved = [
        slot for slot in store.snapshot(HH_JORDAN).slots if slot.state is not SlotState.UNKNOWN
    ]
    assert resolved, "the happy path must actually resolve slots"
    assert all(slot.state is not SlotState.ABSENT for slot in resolved)

    with pytest.raises(ResearchAbsentForbidden):
        store.resolve(HH_JORDAN, "second_home_owner", SlotState.ABSENT, None, ResolvedBy.research)


def test_rail_1_a_run_that_finds_nothing_lowers_completeness_rather_than_writing_a_negative(
    store, gates
) -> None:
    pass_ = _pass(store, gates, serving("not_found_private"), household=HH_PRIVATE)
    run = pass_.research(SEED, CallSite.R2, "2026-H2")

    assert run.identity_status is IdentityStatus.NOT_FOUND
    assert store.facts_for(HH_PRIVATE) == []
    assert all(slot.state is SlotState.UNKNOWN for slot in store.snapshot(HH_PRIVATE).slots)


# --- Rail 2 · Ambiguity halts; NOT_FOUND does not (FR9, F3.12) --------------------------


def test_rail_2_ambiguity_parks_with_zero_facts_and_candidates_retained(store, gates) -> None:
    pass_ = _pass(store, gates, serving("ambiguous_common_name"), household=HH_COMMON)
    run = pass_.research(SEED, CallSite.R2, "2026-H2")

    assert store.snapshot(HH_COMMON).research.research_blocked_ambiguous is True
    assert run.ambiguous_candidates, "the candidate identities are retained for the operator"
    assert store.facts_for(HH_COMMON) == []
    assert all(slot.state is SlotState.UNKNOWN for slot in store.snapshot(HH_COMMON).slots)
    assert pass_.last_decision is not None and pass_.last_decision.parked is True


def test_rail_2_not_found_stays_in_rotation_and_is_never_parked(store, gates) -> None:
    """Parking a household for being hard to find is the never-ABSENT failure in a hat."""
    pass_ = _pass(store, gates, serving("not_found_private"), household=HH_PRIVATE)
    pass_.research(SEED, CallSite.R2, "2026-H2")

    flags = store.snapshot(HH_PRIVATE).research
    assert flags.research_blocked_ambiguous is False, "NOT_FOUND sets no flag (F3.12)"
    assert flags.research_exhausted is False
    assert pass_.last_decision is not None
    assert pass_.last_decision.parked is False
    assert pass_.last_decision.in_rotation is True


def test_rail_2_the_two_outcomes_are_never_conflated_in_the_decision_table() -> None:
    ambiguous = decide(GOLDEN_RESEARCH_RUNS["ambiguous_common_name"].record)
    not_found = decide(GOLDEN_RESEARCH_RUNS["not_found_private"].record)

    assert (ambiguous.parked, ambiguous.in_rotation) == (True, False)
    assert (not_found.parked, not_found.in_rotation) == (False, True)
    assert ambiguous.reason_code == "research_blocked_ambiguous"
    assert not_found.reason_code == "research_absent_run"
    assert not_found.flags.research_blocked_ambiguous is False


def test_rail_2_a_confirmed_rerun_clears_the_ambiguous_park() -> None:
    """D.5: the anchor arrives, the re-run resolves, the normal ladder resumes."""
    parked = ResearchFlags(research_blocked_ambiguous=True, last_run_id=RunId("run-earlier"))
    decision = decide(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record, parked)

    assert decision.flags.research_blocked_ambiguous is False
    assert decision.evidential is True


# --- Rail 3 · Review-policy validation ---------------------------------------------------


def test_rail_3_research_requires_a_qualified_review_policy(store, llm) -> None:
    self_grading = RoutingTable.model_construct(
        entries=[
            RoutingEntry(task=TaskKind.research_r2, chain=[ModelRef("m/one")]),
            RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("m/one")]),
        ]
    )
    with pytest.raises(ReviewPolicyUnqualified):
        assert_review_policies_valid(self_grading, ReviewPolicyConfig())

    with pytest.raises(ReviewPolicyUnqualified):
        DeepResearchConnector(
            household=HH_JORDAN,
            llm=llm,
            runs=store,
            config=CONFIG.model_copy(update={"routing": self_grading}),
        )


def test_rail_3_the_mvp_config_has_a_qualified_reviewer_policy() -> None:
    reviewers = set(CONFIG.routing.chain_for(TaskKind.research_review))

    assert reviewers
    assert_review_policies_valid(CONFIG.routing, CONFIG.review)


# --- Rail 4 · Every claim carries URL + date state (F3.18, F8.2a) -----------------------


def test_rail_4_undated_is_a_state_and_a_missing_date_field_is_a_broken_run() -> None:
    undated = _claim(source_date=None, date_status=DateStatus.undated)
    assert check_date_present_or_undated(undated) is None, "undated is admitted (F3.18)"

    broken = _claim(
        source_date=None,
        date_status=DateStatus.undated,
        quarantine_reason="claim_missing_date_field",
    )
    assert check_date_present_or_undated(broken) == "claim_missing_date_field"


def test_rail_4_a_claim_with_an_unusable_date_never_reaches_a_slot(store, gates) -> None:
    llm = serving("confirmed_substantial")
    llm.responses[TaskKind.research_r2]["claims"][0]["source_date"] = "sometime in 2023"

    run = _pass(store, gates, llm).research(SEED, CallSite.R2, "2026-H2")

    broken = run.claims[0]
    assert broken.quarantine_reason == "claim_missing_date_field"
    assert broken.mapped_slot is None
    assert not [fact for fact in store.facts_for(HH_JORDAN) if fact.body["claim"] == broken.claim]


def test_rail_4_explicitly_undated_cannot_be_rejected_as_a_missing_date() -> None:
    """Phase 7.19 D9 class (c): the model reviewer sees a typed date field, so only the
    deterministic pre-review assertion may emit the structural missing-field code."""
    with pytest.raises(ValidationError):
        ReviewerFinding.model_validate(
            {
                "code": "claim_missing_date_field",
                "detail": "incorrectly treated literal undated as an omitted field",
                "claim_index": 0,
            }
        )


def test_rail_4_a_claim_without_a_source_url_is_never_evidence(store) -> None:
    run = ADVERSARIAL_RESEARCH_RUNS["reject_missing_source_url"].record
    plan = plan_mapping(
        run, snapshot=store.snapshot(HH_JORDAN), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert plan.operations == []
    assert plan.quarantined == [(run.claims[0].claim_id, "claim_missing_source_url")]


# --- Rail 5 · No domain exclusion; public sources flow when other rails pass (F9.5, #465) ---


def test_rail_5_all_domains_flow_through_mapping_when_non_domain_rails_pass(store) -> None:
    """#465 (2026-08-29): Sources on LinkedIn, Zillow, broker sites, social networks, and arbitrary
    domains flow through mapper into evidence when non-domain rails pass."""
    from mip_contracts.testing import PASS_LINKEDIN_SOURCE

    run = PASS_LINKEDIN_SOURCE.record
    plan = plan_mapping(
        run, snapshot=store.snapshot(HH_JORDAN), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert plan.quarantined == []
    assert len(plan.operations) > 0


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/in/example",
        "https://linkedin.com/in/example",
        "https://www.zillow.com/homedetails/123",
        "https://sub.instagram.com/whoever",
        "https://www.sec.gov/Archives/edgar/data/1",
        "https://example.gov/story?ref=linkedin.com",
        "https://www.spokeo.com/Jane-Doe",
    ],
)
def test_rail_5_no_domain_is_quarantined_by_blocklist(url: str) -> None:
    """#465 (2026-08-29): No domain triggers domain rejection; check_domain_not_blocklisted returns None."""
    reason = check_domain_not_blocklisted(
        _claim(source_url=url), CONFIG.compliance.no_scrape_blocklist
    )
    assert reason is None


# --- Rail 6 · The typed ResearchSeed is the only thing that leaves the box (F9.10) ------


def test_rail_6_the_seed_builder_narrows_the_inlet() -> None:
    """The inlet collects more than the seed carries; the difference never travels."""
    assert isinstance(SEED, ResearchSeed)
    assert set(ResearchSeed.field_names()) == {
        "name",
        "spouse_name",
        "municipality",
        "age_band",
        "occupation_hint",
        "disambiguators",
        "street_address",
        "birth_date",
        "birth_date_precision",
        "contact_anchors",
        "aliases",
        "attributed_context",
    }

    rendered = repr(SEED) + render_user_prompt(SEED)
    assert GOLDEN_MANUAL_SEED.notes and GOLDEN_MANUAL_SEED.notes not in rendered
    for fact in GOLDEN_MANUAL_SEED.facts:
        assert fact.slot not in rendered
        assert (fact.note or "\x00") not in rendered
    # The golden seed carries no address, so its typed hole renders the template's default.
    assert SEED.street_address is None
    assert "Street address, if known: unknown" in rendered


def test_rail_6_disambiguators_are_a_closed_enum_and_the_prompt_has_seven_holes() -> None:
    assert all(hasattr(d, "value") for d in SEED.disambiguators), "closed enum, not free text"

    prompt = render_user_prompt(SEED)
    assert "{" not in prompt, "every placeholder is filled, and there are exactly seven"
    for value in (SEED.name, SEED.municipality, SEED.age_band):
        assert value in prompt


# --- Rail 7 · Bounded runs, cache before call, refusal falls through (F3.13–F3.15) ------


def test_rail_7_the_cache_is_looked_up_before_any_model_call(store, gates) -> None:
    llm = serving("confirmed_substantial")
    pass_ = _pass(store, gates, llm)
    first = pass_.research(SEED, CallSite.R2, "2026-H2")
    after_first = len(llm.calls)

    second = pass_.research(SEED, CallSite.R2, "2026-H2")

    assert second.run_id == first.run_id
    assert len(llm.calls) == after_first, "same input in the window must not re-roll"


def test_rail_7_refusal_falls_through_the_chain_one_attempt_per_tier(store, gates) -> None:
    llm = ChainLLM([refusal(), golden_payload("confirmed_substantial")])

    run = _pass(store, gates, llm).research(SEED, CallSite.R2, "2026-H2")

    assert llm.attempts == 2, "one attempt each: tier 1 refused, tier 2 answered"
    assert run.identity_status is IdentityStatus.CONFIRMED
    assert run.outcome is RunOutcome.completed


def test_rail_7_a_refusing_model_is_never_retried(store, gates) -> None:
    llm = ChainLLM([refusal("m/one"), refusal("m/two")])

    run = _pass(store, gates, llm).research(SEED, CallSite.R2, "2026-H2")

    assert llm.attempts == 2 == len(CONFIG.routing.chain_for(TaskKind.research_r2))
    assert run.outcome is RunOutcome.exhausted


def test_rail_7_an_exhausted_chain_writes_no_evidence_and_flags_research_exhausted(
    store, gates
) -> None:
    llm = ChainLLM([refusal("m/one"), refusal("m/two")])

    run = _pass(store, gates, llm).research(SEED, CallSite.R2, "2026-H2")

    assert run.outcome is RunOutcome.exhausted
    assert run.refusal_reason
    assert store.facts_for(HH_JORDAN) == []
    assert all(slot.state is SlotState.UNKNOWN for slot in store.snapshot(HH_JORDAN).slots)
    assert store.snapshot(HH_JORDAN).research.research_exhausted is True
    assert gates.research_reviews == [], "a refusal has nothing to review and costs nothing"


def test_rail_7_an_exhausted_chain_is_not_re_rolled_inside_the_window(store, gates) -> None:
    llm = ChainLLM([refusal("m/one"), refusal("m/two")])
    pass_ = _pass(store, gates, llm)

    pass_.research(SEED, CallSite.R2, "2026-H2")
    pass_.research(SEED, CallSite.R2, "2026-H2")

    assert llm.attempts == 2, "never retry-hammer — not on this call, and not on the next"


def test_rail_7_every_pass_carries_a_search_and_token_ceiling(store, llm) -> None:
    connector = DeepResearchConnector(
        household=HH_JORDAN, llm=llm, runs=store, config=CONFIG, call_site=CallSite.R2
    )
    assert connector.max_searches == CONFIG.research.r2_max_searches > 0
    assert connector.max_tokens == CONFIG.research.r2_max_tokens > 0

    connector.research(SEED, "2026-H2")

    _, payload = llm.calls[-1]
    assert payload.max_searches == connector.max_searches
    assert payload.max_tokens == connector.max_tokens


def test_rail_7_a_run_that_reaches_its_ceiling_returns_what_it_has_flagged_truncated(
    store, gates
) -> None:
    bounded = mvp_research_config(research=ResearchBounds(r2_max_searches=2))
    llm = serving("truncated_partial", searches_used=2)

    run = _pass(store, gates, llm, config=bounded).research(SEED, CallSite.R2, "2026-H2")

    assert run.outcome is RunOutcome.truncated
    assert run.claims_returned == 2, "exhaustion returns what it has; it does not discard"
    assert run.claims_mapped == 2, "truncation lowers completeness; it does not void evidence"


def test_rail_7_a_prompt_version_bump_re_researches() -> None:
    base = cache_key("hh-1", CallSite.R2, "12-v1", "chain-a", "2026-H2")

    assert base != cache_key("hh-1", CallSite.R2, "12-v2", "chain-a", "2026-H2")
    assert base != cache_key("hh-1", CallSite.R1, "12-v1", "chain-a", "2026-H2")
    assert base != cache_key("hh-1", CallSite.R2, "12-v1", "chain-b", "2026-H2")


# --- Rail 8 · UNKNOWN is the default at creation, never implicit zero (F2.6) ------------


def test_rail_8_unknown_is_the_default_and_research_only_ever_moves_it_up(store, gates) -> None:
    before = store.snapshot(HH_JORDAN)
    assert before.slots and all(slot.state is SlotState.UNKNOWN for slot in before.slots)

    _pass(store, gates, serving("confirmed_substantial")).research(SEED, CallSite.R2, "2026-H2")

    after = {slot.slot_name: slot for slot in store.snapshot(HH_JORDAN).slots}
    resolved = {name for name, slot in after.items() if slot.state is not SlotState.UNKNOWN}
    assert resolved, "the CONFIRMED path resolves slots"
    for name, slot in after.items():
        if name not in resolved:
            # Never zero, never ABSENT: a slot the run said nothing about is UNKNOWN.
            assert slot.state is SlotState.UNKNOWN
            assert slot.resolved_by is None


def test_rail_8_engagement_slots_stay_unknown_because_no_research_category_maps_there(
    store, gates
) -> None:
    """MVP §6: this is the system working, not a bug."""
    _pass(store, gates, serving("confirmed_substantial")).research(SEED, CallSite.R2, "2026-H2")

    slots = {slot.slot_name: slot for slot in store.snapshot(HH_JORDAN).slots}
    for name in ("visit_frequency", "pass_or_ticket_tier", "ancillary_spend_level"):
        assert slots[name].state is SlotState.UNKNOWN


# --- Rail 9 · Contact text does not erase an otherwise valid claim (#616) --------------


def test_rail_9_a_career_claim_maps_the_same_when_it_contains_a_phone(store) -> None:
    claim = _claim(
        claim="The subject is founder; the firm directory lists (202) 555-0142.",
        category=ClaimCategory.career,
        slot="exec_or_founder_role",
    )
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"claims": [claim], "claims_returned": 1}
    )
    plan = plan_mapping(
        run, snapshot=store.snapshot(HH_JORDAN), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert plan.mapped_claims == [(claim.claim_id, "exec_or_founder_role")]
    assert plan.quarantined == []


def test_rail_9_an_address_claim_maps_like_any_other(store) -> None:
    """ADR-0029 (issue #589): a street address a public record gives is ordinary content.
    It is neither of the two contact shapes and is never quarantined for being one."""
    claim = _claim(claim="Owns 638 Juniper Meadow Road, Alderbrook NY, per deed records.")
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"claims": [claim], "claims_returned": 1}
    )
    plan = plan_mapping(
        run, snapshot=store.snapshot(HH_JORDAN), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert (claim.claim_id, "contact_detail_present") not in plan.quarantined


# --- Rail 10 · No recommended sales action (F7.5) ---------------------------------------


def test_rail_10_nothing_research_writes_has_a_field_for_a_sales_action(store, gates) -> None:
    forbidden = {"recommended_action", "next_action", "action", "suggested_action", "outreach"}
    for model in (ResearchClaim, MappingReport, NewFact):
        assert not set(model.model_fields) & forbidden

    _pass(store, gates, serving("confirmed_substantial")).research(SEED, CallSite.R2, "2026-H2")

    facts = store.facts_for(HH_JORDAN)
    assert facts, "the happy path writes facts"
    for fact in facts:
        assert set(fact.body) == {"claim", "claim_category", "state", "anchors"}


# --- The map itself ---------------------------------------------------------------------


def test_every_rail_has_a_named_test() -> None:
    """MVP §3: 'each shipped as a named test before the behaviour it guards'."""
    source = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(Path(__file__).parent.glob("test_*.py"))
    )
    named = {int(match) for match in re.findall(r"def test_rail_(\d+)_", source)}
    missing = sorted(set(range(1, 11)) - named)
    assert not missing, f"MVP §3 rails without a named test: {missing}"


# --- helpers -----------------------------------------------------------------------------


def _claim(
    *,
    claim: str = "A sourced, dated, ordinary claim.",
    source_url: str = "https://www.sec.gov/Archives/edgar/data/1",
    source_date: date | None = date(2024, 1, 1),
    date_status: DateStatus = DateStatus.dated,
    quarantine_reason: str | None = None,
    category: ClaimCategory = ClaimCategory.capacity,
    slot: str | None = None,
) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId("claim-rails"),
        run_id=RunId("run-rails"),
        category=category,
        state=ResearchClaimState.CONFIRMED,
        claim=claim,
        source_url=source_url,
        source_date=source_date,
        date_status=date_status,
        confidence=ClaimConfidence.high,
        slot=slot,
        quarantine_reason=quarantine_reason,
    )
