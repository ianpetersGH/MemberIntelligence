"""Deterministic property checks for the claim-to-slot mapper (Phase 7.14 Item 1)."""

from __future__ import annotations

from datetime import date

from hypothesis import given, settings
from hypothesis import strategies as st

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    RunOutcome,
    SlotState,
)
from mip_contracts.ids import ClaimId, HouseholdId, ModelRef, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import apply_plan_to_claims, mvp_research_config, plan_mapping
from mip_research.mapper import CLAIM_STATE_TO_SLOT_STATE, QUARANTINE_REASONS

PROPERTY_SETTINGS = settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=60,
)
CONFIG = mvp_research_config()
SLOT_NAMES = tuple(spec.slot_name for spec in DEFAULT_SLOT_INVENTORY)
MAPPER_SUPPORTED_CATEGORIES = tuple(
    category
    for category in ClaimCategory
    if category not in {ClaimCategory.contact, ClaimCategory.sourced_staff_note}
)


def _property_store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HH_JORDAN, "Property Mapper Household")
    return store


@st.composite
def _research_run(draw: st.DrawFn) -> ResearchRunRecord:
    count = draw(st.integers(min_value=1, max_value=6))
    claims: list[ResearchClaim] = []
    for index in range(count):
        date_status = draw(st.sampled_from(tuple(DateStatus)))
        category = draw(st.sampled_from(MAPPER_SUPPORTED_CATEGORIES))
        claims.append(
            ResearchClaim(
                claim_id=ClaimId(f"claim-{index}"),
                run_id=RunId("property-run"),
                category=category,
                state=draw(st.sampled_from(tuple(ResearchClaimState))),
                claim=f"Fixture claim {index} establishes a public fact.",
                source_url=f"https://example.org/property/{index}",
                source_date=date(2024, 1, 1) if date_status is DateStatus.dated else None,
                date_status=date_status,
                confidence=draw(st.sampled_from(tuple(ClaimConfidence))),
                # None exercises the legacy unambiguous-category path; named slots exercise
                # the producer-slot/category compatibility rail.
                slot=draw(st.one_of(st.none(), st.sampled_from(SLOT_NAMES))),
            )
        )
    return ResearchRunRecord(
        run_id=RunId("property-run"),
        household_id=HouseholdId(HH_JORDAN),
        call_site=CallSite.R2,
        prompt_version="12-v1.1",
        model=ModelRef("fixture/property-model"),
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        claims=claims,
        claims_returned=len(claims),
        cache_key="property-run-cache",
    )


def _claim_by_id(run: ResearchRunRecord) -> dict[ClaimId, ResearchClaim]:
    return {claim.claim_id: claim for claim in run.claims}


@PROPERTY_SETTINGS
@given(run=_research_run())
def test_a_claim_never_resolves_a_slot_whose_spec_rejects_its_category(
    run: ResearchRunRecord,
) -> None:
    store = _property_store()
    plan = plan_mapping(
        run,
        snapshot=store.snapshot(HH_JORDAN),
        facts=store.facts_for(HH_JORDAN),
        config=CONFIG,
    )
    claims = _claim_by_id(run)
    specs = {spec.slot_name: spec for spec in DEFAULT_SLOT_INVENTORY}

    for claim_id, slot_name in plan.mapped_claims:
        assert claims[claim_id].category in specs[slot_name].research_categories


@PROPERTY_SETTINGS
@given(run=_research_run())
def test_absent_is_unreachable_from_research_claims(run: ResearchRunRecord) -> None:
    store = _property_store()
    plan = plan_mapping(
        run,
        snapshot=store.snapshot(HH_JORDAN),
        facts=store.facts_for(HH_JORDAN),
        config=CONFIG,
    )

    assert SlotState.ABSENT not in CLAIM_STATE_TO_SLOT_STATE.values()
    assert all(
        getattr(operation, "state", None) is not SlotState.ABSENT for operation in plan.operations
    )


@PROPERTY_SETTINGS
@given(run=_research_run())
def test_every_claim_ends_mapped_corroborated_or_quarantined_with_a_registered_reason(
    run: ResearchRunRecord,
) -> None:
    store = _property_store()
    plan = plan_mapping(
        run,
        snapshot=store.snapshot(HH_JORDAN),
        facts=store.facts_for(HH_JORDAN),
        config=CONFIG,
    )
    mapped = {claim_id for claim_id, _ in plan.mapped_claims}
    corroborated = set(plan.corroborated)
    quarantined = {claim_id for claim_id, _ in plan.quarantined}
    # ADR-0021 added a fourth outcome. It is a *partition*, not an extra bucket: a claim is
    # mapped, corroborated, retained as evidence, or quarantined — exactly one.
    attached = {claim_id for claim_id, _ in plan.attached_evidence}
    claim_ids = {claim.claim_id for claim in run.claims}

    assert mapped.isdisjoint(corroborated | quarantined | attached)
    assert corroborated.isdisjoint(quarantined | attached)
    assert quarantined.isdisjoint(attached)
    assert mapped | corroborated | quarantined | attached == claim_ids
    assert all(reason in QUARANTINE_REASONS for _, reason in plan.quarantined)
    assert all(record_id.startswith("evidence-") for _, record_id in plan.attached_evidence)


@PROPERTY_SETTINGS
@given(run=_research_run())
def test_mapping_is_idempotent(run: ResearchRunRecord) -> None:
    store = _property_store()
    snapshot = store.snapshot(HH_JORDAN)
    facts = store.facts_for(HH_JORDAN)
    first = plan_mapping(run, snapshot=snapshot, facts=facts, config=CONFIG)
    stamped_claims = apply_plan_to_claims(run, first)
    stamped_run = run.model_copy(
        update={"claims": stamped_claims, "claims_mapped": first.report().claims_mapped}
    )

    second = plan_mapping(stamped_run, snapshot=snapshot, facts=facts, config=CONFIG)

    assert second == first
    assert apply_plan_to_claims(stamped_run, second) == stamped_claims
