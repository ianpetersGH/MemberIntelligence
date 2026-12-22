"""Profile remap reads current post-repair slots rather than frozen base history (#332)."""

from __future__ import annotations

from datetime import date

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    ReviewState,
    RunOutcome,
    SlotState,
)
from mip_contracts.ids import ClaimId, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.testing.conformance.profiles import (
    _MOVE_A,
    MOVE_HH_A,
    _apply_profile_split,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research.routing import mvp_research_config
from mip_research.service import ResearchPass


def test_remap_does_not_treat_a_departed_slot_as_the_profiles_incumbent() -> None:
    store, profile, _repair, departed_fact, _mixed = _apply_profile_split(InMemoryStore)
    run_id = RunId("run-332-remap-departed")
    claim = ResearchClaim(
        claim_id=ClaimId("claim-332-remap-departed"),
        run_id=run_id,
        category=ClaimCategory.capacity,
        state=ResearchClaimState.CONTRADICTED,
        claim=f"The reported $180M sale by {profile.display_name} was disproved.",
        source_url="https://example.test/332/remap-departed",
        source_date=date(2024, 2, 20),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot="capacity_band",
    )
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=MOVE_HH_A,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.R2,
        prompt_version="12-v2.2",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        claims=[claim],
        claims_returned=1,
        cache_key="issue-332-remap-departed",
    )
    config = mvp_research_config()
    # This is the row the pre-fix mapper persisted after the repair: it saw the frozen
    # CONFIRMED base slot as occupied, so the otherwise valid claim remained unmapped.
    persisted = run.model_copy(update={"review_state": ReviewState.passed})
    store.persist(persisted)
    frozen = next(
        slot
        for slot in store.slots_for_profile(MOVE_HH_A, _MOVE_A)
        if slot.slot_name == "capacity_band"
    )
    effective = next(
        slot
        for slot in store.effective_slots_for_profile(MOVE_HH_A, _MOVE_A)
        if slot.slot_name == "capacity_band"
    )
    assert frozen.state is SlotState.CONFIRMED
    assert frozen.fact_ref == departed_fact
    assert effective.state is SlotState.UNKNOWN
    assert [fact for fact in store.facts_for(MOVE_HH_A) if fact.category == "capacity_band"] == []

    outcome = ResearchPass(
        household=MOVE_HH_A,
        profile=profile,
        store=store,
        llm=None,
        gates=None,
        config=config,
    ).remap(run_id)

    assert len(outcome.changes) == 1
    assert outcome.changes[0].before is None
    assert outcome.changes[0].after == "capacity_band"
    assert outcome.replacements == ()
    assert outcome.run.claims[0].mapped_slot == "capacity_band"
    [replacement] = [
        fact for fact in store.facts_for(MOVE_HH_A) if fact.category == "capacity_band"
    ]
    assert replacement.fact_id != departed_fact
    assert replacement.person_id == _MOVE_A
    assert (
        next(
            slot
            for slot in store.effective_slots_for_profile(MOVE_HH_A, _MOVE_A)
            if slot.slot_name == "capacity_band"
        ).state
        is SlotState.CONTRADICTED
    )
