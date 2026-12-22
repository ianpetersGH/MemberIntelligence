"""Gate + mapper in one transaction (Tech §2 "research writes are transactional and gated").

The boundary is built from two halves and both are tested here:

1. **Plan, then commit** — nothing is written before the verdict is in hand, whatever the
   store is. A rejected verdict leaves no half-mapped run behind.
2. **The store's own transaction, when it has one** — a failure part-way through applying
   the plan rolls the whole thing back rather than stranding facts without their slots.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from research_doubles import RecordingGates, RecordingTransactionalStore, serving

from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.enums import CallSite, ReviewState, SlotState, TaskKind
from mip_contracts.errors import MonotonicSlotViolation
from mip_contracts.gates import RejectReason
from mip_contracts.testing import (
    GOLDEN_MANUAL_SEED,
    GOLDEN_RESEARCH_RUNS,
    FakeLLMService,
    InMemoryStore,
)
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import ResearchPass, build_seed, mvp_research_config, research_transaction
from mip_research.transaction import supports_transactions

CONFIG = mvp_research_config()
SEED = build_seed(GOLDEN_MANUAL_SEED)


def _pass(store, gates, llm=None) -> ResearchPass:
    return ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=llm or serving("confirmed_substantial"),
        gates=gates,
        config=CONFIG,
    )


def test_the_gate_runs_inside_the_transaction_and_before_the_first_write(store, gates) -> None:
    _pass(store, gates).research(SEED, CallSite.R2, "2026-H2")

    events = store.events
    assert events[0] == "txn:begin"
    assert events[-1] == "txn:commit"
    gate_at = events.index("gate:review_research")
    first_write = min(i for i, event in enumerate(events) if event.startswith("write:"))
    assert gate_at < first_write, "nothing touches a score until the gate passes (F8.2a)"
    assert store.transaction_depth == 0


def test_research_and_its_gate_need_no_separate_permission_state(store, gates) -> None:
    run = _pass(store, gates).research(SEED, CallSite.R2, "2026-H2")

    assert run.review_state is ReviewState.passed
    assert "gate:review_research" in store.events


def test_a_rejected_verdict_writes_no_facts_and_no_slots(store) -> None:
    rejecting = RecordingGates(
        store,
        passes=False,
        reasons=[RejectReason(code="claim_missing_source_url", detail="missing source")],
    )

    run = _pass(store, rejecting).research(SEED, CallSite.R2, "2026-H2")

    assert run.review_state is ReviewState.rejected
    assert [reason.model_dump() for reason in run.review_reasons] == [
        {
            "code": "claim_missing_source_url",
            "detail": "missing source",
            "claim_id": None,
            "sentence_idx": None,
        }
    ]
    assert store.facts_for(HH_JORDAN) == []
    assert all(slot.state is SlotState.UNKNOWN for slot in store.snapshot(HH_JORDAN).slots)
    # A run rejected at review still writes its claims for inspection (Tech §2).
    assert run.claims and all(claim.quarantine_reason for claim in run.claims)


def test_new_empty_narrative_run_calls_the_research_gate_once(store) -> None:
    payload = copy.deepcopy(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)
    payload["narrative"] = ""
    llm = FakeLLMService(responses={TaskKind.research_r2: payload})
    gates = RecordingGates(store)

    run = _pass(store, gates, llm).research(SEED, CallSite.R2, "2026-H2-empty-narrative")

    assert run.review_state is ReviewState.passed
    assert run.narrative == ""
    assert len(gates.research_reviews) == 1


def test_a_failure_mid_plan_rolls_the_whole_mapping_back(gates) -> None:
    """Facts without their slots is the state this boundary exists to prevent."""

    class HostileStore(RecordingTransactionalStore):
        def resolve(self, household: Any, slot: str, *args: Any, **kwargs: Any) -> None:
            if slot == "regional_property_tie":
                raise MonotonicSlotViolation("simulated mid-plan failure")
            super().resolve(household, slot, *args, **kwargs)

    store = HostileStore()
    store.create_household(HH_JORDAN, "Jordan Vale Household")
    hostile_gates = RecordingGates(store)

    with pytest.raises(MonotonicSlotViolation):
        _pass(store, hostile_gates).research(SEED, CallSite.R2, "2026-H2")

    assert store.rollbacks == 1
    assert store.facts_for(HH_JORDAN) == []
    assert all(slot.state is SlotState.UNKNOWN for slot in store.snapshot(HH_JORDAN).slots)


def test_a_typed_transaction_store_still_writes_nothing_before_the_verdict() -> None:
    """The typed transaction boundary still preserves plan-then-commit ordering."""
    plain = InMemoryStore()
    plain.create_household(HH_JORDAN, "Jordan Vale Household")
    assert supports_transactions(plain) is True

    class CountingGates(RecordingGates):
        def review_research(self, run: Any, claims: Any) -> Any:
            assert plain.facts_for(HH_JORDAN) == [], "no write may precede the verdict"
            return super().review_research(run, claims)

    gates = CountingGates(RecordingTransactionalStore())
    run = ResearchPass(
        household=HH_JORDAN,
        store=plain,
        llm=serving("confirmed_substantial"),
        gates=gates,
        config=CONFIG,
    ).research(SEED, CallSite.R2, "2026-H2")

    assert run.review_state is ReviewState.passed
    assert plain.facts_for(HH_JORDAN)


def test_research_transaction_reports_which_boundary_it_got() -> None:
    with research_transaction(InMemoryStore()) as real:
        assert real is True
    with research_transaction(RecordingTransactionalStore()) as real:
        assert real is True


def test_re_entering_a_completed_run_neither_re_spends_nor_double_writes(store, gates) -> None:
    """The orchestrator's crash-resume path: idempotent by cache + review state."""
    llm = serving("confirmed_substantial")
    pass_ = _pass(store, gates, llm)
    pass_.research(SEED, CallSite.R2, "2026-H2")
    facts_after_first = len(store.facts_for(HH_JORDAN))
    reviews_after_first = len(gates.research_reviews)

    pass_.research(SEED, CallSite.R2, "2026-H2")

    assert len(llm.calls) == 1
    assert len(gates.research_reviews) == reviews_after_first
    assert len(store.facts_for(HH_JORDAN)) == facts_after_first


def test_map_passed_run_is_idempotent(store, gates) -> None:
    pass_ = _pass(store, gates)
    run = pass_.research(SEED, CallSite.R2, "2026-H2")
    facts_before = len(store.facts_for(HH_JORDAN))

    report = pass_.map_passed_run(run.run_id)

    assert report.claims_mapped == run.claims_mapped
    assert len(store.facts_for(HH_JORDAN)) == facts_before


def test_map_passed_run_refuses_a_run_that_did_not_pass_review(store) -> None:
    rejecting = RecordingGates(store, passes=False, reasons=[])
    pass_ = _pass(store, rejecting)
    run = pass_.research(SEED, CallSite.R2, "2026-H2")

    with pytest.raises(ValueError, match="review_state"):
        pass_.map_passed_run(run.run_id)


def test_a_snapshot_is_all_the_mapper_reads(store, gates) -> None:
    """The mapper is pure over a snapshot: same snapshot in, same plan out."""
    from mip_research import plan_mapping

    pass_ = _pass(store, gates)
    run = pass_.research(SEED, CallSite.R2, "2026-H2")
    snapshot: HouseholdSnapshot = store.snapshot(HH_JORDAN)

    first = plan_mapping(run, snapshot=snapshot, facts=[], config=CONFIG)
    second = plan_mapping(run, snapshot=snapshot, facts=[], config=CONFIG)
    assert first.quarantined == second.quarantined
    assert first.slots_resolved == second.slots_resolved
