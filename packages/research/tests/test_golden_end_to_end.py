"""The golden-fixture suite, end to end: connector → gate → mapper (MVP step 5 AC).

Each of the five golden research runs is served to the pass through ``FakeLLMService`` and
followed all the way to what the household looks like afterwards. The five exist precisely
because they are the five shapes the state machine must not blur:

* **CONFIRMED** — gate, then mapper, then slots.
* **AMBIGUOUS** — parked, zero facts, candidates retained.
* **NOT_FOUND** — zero facts, no flag, still in rotation.
* **truncated** — what it has, flagged, still evidence.
* **refused** — the routing chain advances and then exhausts; operational, never a finding.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from research_doubles import ChainLLM, RecordingGates, RecordingTransactionalStore, refusal, serving

from mip_contracts.enums import (
    CallSite,
    IdentityStatus,
    ResolvedBy,
    ReviewState,
    RunOutcome,
    SlotState,
    SourceKind,
)
from mip_contracts.testing import GOLDEN_MANUAL_SEED, GOLDEN_RESEARCH_RUNS
from mip_contracts.testing.golden import HH_COMMON, HH_JORDAN, HH_PRIVATE
from mip_research import ResearchPass, build_seed, decide, mvp_research_config

CONFIG = mvp_research_config()
SEED = build_seed(GOLDEN_MANUAL_SEED)

#: Which household each golden run belongs to, so the fixtures land where they were written.
HOUSEHOLD_FOR = {
    "confirmed_substantial": HH_JORDAN,
    "ambiguous_common_name": HH_COMMON,
    "not_found_private": HH_PRIVATE,
    "truncated_partial": HH_JORDAN,
    "refused_policy": HH_PRIVATE,
}


def _pass(store, gates, llm, household) -> ResearchPass:
    return ResearchPass(household=household, store=store, llm=llm, gates=gates, config=CONFIG)


@pytest.mark.parametrize("name", ["confirmed_substantial", "truncated_partial"])
def test_a_confirmed_run_walks_connector_gate_mapper_and_resolves_slots(
    store, gates, name: str
) -> None:
    household = HOUSEHOLD_FOR[name]
    pass_ = _pass(store, gates, serving(name), household)

    run = pass_.research(SEED, CallSite.R2, "2026-H2")

    assert run.identity_status is IdentityStatus.CONFIRMED
    assert run.review_state is ReviewState.passed
    assert len(gates.research_reviews) == 1, "the gate runs before the mapper (F8.2a)"

    report = pass_.last_report
    assert report is not None and report.claims_mapped == run.claims_returned
    assert report.slots_resolved

    slots = {slot.slot_name: slot for slot in store.snapshot(household).slots}
    for slot_name in report.slots_resolved:
        assert slots[slot_name].state is SlotState.CONFIRMED
        assert slots[slot_name].resolved_by is ResolvedBy.research
        assert slots[slot_name].research_contributed is True

    facts = store.facts_for(household)
    assert len(facts) == len(report.slots_resolved)
    for fact in facts:
        # FR7: the producing run is provenance, and every research fact carries a URL.
        assert fact.source_kind is SourceKind.llm_research
        assert fact.research_run_id == run.run_id
        assert fact.source_url


def test_the_confirmed_golden_run_maps_every_category_to_a_distinct_slot(store, gates) -> None:
    pass_ = _pass(store, gates, serving("confirmed_substantial"), HH_JORDAN)

    run = pass_.research(SEED, CallSite.R2, "2026-H2")

    assert pass_.last_report is not None
    assert sorted(pass_.last_report.slots_resolved) == [
        "capacity_band",
        "club_or_membership_affiliation",
        "exec_or_founder_role",
        "household_has_children",
        "public_profile_prominence",
        "regional_property_tie",
    ]
    assert [claim.mapped_slot for claim in run.claims].count(None) == 0


def test_correctly_mapped_golden_output_is_byte_identical(store, gates) -> None:
    """Phase 4.0 diff lock: repair tooling must not perturb the accepted mapping output."""
    run = _pass(store, gates, serving("confirmed_substantial"), HH_JORDAN).research(
        SEED, CallSite.R2, "2026-H2"
    )
    payload = json.dumps(
        [
            (
                claim.category.value,
                claim.claim,
                claim.mapped_slot,
                claim.quarantine_reason,
            )
            for claim in run.claims
        ],
        separators=(",", ":"),
    ).encode()
    assert hashlib.sha256(payload).hexdigest() == (
        "60560fd9322d0365ecf876765d775e7b0ea6b11a593f0386870e6d93c5b7d61d"
    )


def test_an_ambiguous_seed_parks_with_zero_facts_written(store, gates) -> None:
    """A deliberately ambiguous seed — common name, weak anchors — parks (MVP step 5 AC)."""
    pass_ = _pass(store, gates, serving("ambiguous_common_name"), HH_COMMON)

    run = pass_.research(SEED, CallSite.R2, "2026-H2")

    assert run.identity_status is IdentityStatus.AMBIGUOUS
    assert run.claims == []
    assert store.facts_for(HH_COMMON) == []
    assert store.snapshot(HH_COMMON).research.research_blocked_ambiguous is True
    assert len(run.ambiguous_candidates) == 2


def test_a_not_found_run_writes_nothing_and_sets_nothing(store, gates) -> None:
    pass_ = _pass(store, gates, serving("not_found_private"), HH_PRIVATE)

    run = pass_.research(SEED, CallSite.R2, "2026-H2")
    flags = store.snapshot(HH_PRIVATE).research

    assert run.identity_status is IdentityStatus.NOT_FOUND
    assert store.facts_for(HH_PRIVATE) == []
    assert (flags.research_blocked_ambiguous, flags.research_exhausted) == (False, False)
    assert run.unknowns, "a NOT_FOUND run says what it checked — that is the gap language"


def test_a_refused_chain_exhausts_and_records_why(store, gates) -> None:
    llm = ChainLLM([refusal("m/one"), refusal("m/two")])
    pass_ = _pass(store, gates, llm, HH_PRIVATE)

    run = pass_.research(SEED, CallSite.R2, "2026-H2")

    assert run.outcome is RunOutcome.exhausted
    assert "refused" in (run.refusal_reason or "")
    assert store.snapshot(HH_PRIVATE).research.research_exhausted is True
    assert store.facts_for(HH_PRIVATE) == []


@pytest.mark.parametrize("name", sorted(GOLDEN_RESEARCH_RUNS))
def test_every_golden_run_record_has_a_decision_and_none_of_them_write_evidence_by_accident(
    name: str,
) -> None:
    """Branch on ``outcome`` before ``identity_status``: the refused fixture carries a
    NOT_FOUND-shaped payload and must not be read as a finding about the household."""
    record = GOLDEN_RESEARCH_RUNS[name].record
    decision = decide(record)

    expected_evidential = record.identity_status is IdentityStatus.CONFIRMED and record.outcome in {
        RunOutcome.completed,
        RunOutcome.truncated,
    }
    assert decision.evidential is expected_evidential
    if name == "refused_policy":
        assert decision.evidential is False
        assert decision.reason_code == "research_exhausted"
        assert decision.flags.research_blocked_ambiguous is False


def test_every_run_persists_whatever_its_outcome(gates) -> None:
    """Refusals and ambiguities are completeness information and prompt-tuning signal, not
    failures to discard (Tech §3)."""
    for name, household in HOUSEHOLD_FOR.items():
        store = RecordingTransactionalStore()
        store.create_household(household, "Golden Household")
        local_gates = RecordingGates(store)
        llm = (
            ChainLLM([refusal("m/one"), refusal("m/two")])
            if name == "refused_policy"
            else serving(name)
        )
        pass_ = _pass(store, local_gates, llm, household)

        run = pass_.research(SEED, CallSite.R2, "2026-H2")

        assert store.lookup(run.cache_key) is not None, f"{name} was not persisted"
        assert store.research_runs[run.run_id].run_id == run.run_id
