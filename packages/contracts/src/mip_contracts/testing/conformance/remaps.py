"""Shared conformance checks for the E22/E27 evidence-policy store surface."""

from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.confidence import DEFAULT_UNDATED_POLICY
from mip_contracts.ids import RunId
from mip_contracts.research import ResearchRunRecord
from mip_contracts.slot_semantics import ClaimRemapRecord, RemapBasis
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS

from ._shared import StoreFactory, StoreUnderTest, raises


def _seeded_run(factory: StoreFactory) -> tuple[StoreUnderTest, ResearchRunRecord]:
    store = factory()
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    assert run.household_id is not None
    store.create_household(run.household_id, "Remap conformance household")
    store.persist(run)
    return store, run


def _record(run: ResearchRunRecord, claim_index: int = 0, *, minute: int = 0) -> ClaimRemapRecord:
    claim = run.claims[claim_index]
    return ClaimRemapRecord(
        run_id=run.run_id,
        claim_id=claim.claim_id,
        from_disposition="category_ambiguous_without_slot",
        to_slot=claim.slot,
        basis=RemapBasis.operator_remap,
        rule_version="e27-conformance-v1",
        recorded_by="conformance",
        decision_ref="fixture:616-s2",
        recorded_at=datetime(2026, 9, 8, 12, minute, tzinfo=UTC),
    )


def check_claim_remap_append_is_idempotent_and_collision_safe(factory: StoreFactory) -> None:
    store, run = _seeded_run(factory)
    record = _record(run)
    assert store.append_claim_remap_record(record) == record
    assert store.append_claim_remap_record(record) == record
    assert store.claim_remap_records_for(record.run_id) == (record,)

    collision = record.model_copy(update={"from_disposition": "different-content"})
    with raises(ValueError, "one remap id cannot be rebound to different content"):
        store.append_claim_remap_record(collision)
    assert store.claim_remap_records_for(record.run_id) == (record,)


def check_claim_remap_requires_same_run_claim_ownership(factory: StoreFactory) -> None:
    store, run = _seeded_run(factory)
    other_run_id = RunId("run-remap-wrong-owner")
    other_run = run.model_copy(
        update={
            "run_id": other_run_id,
            "cache_key": "remap-wrong-owner-conformance",
            "claims": [],
            "claims_returned": 0,
            "claims_mapped": 0,
        }
    )
    store.persist(other_run)
    claim = run.claims[0]
    invalid = ClaimRemapRecord(
        run_id=other_run_id,
        claim_id=claim.claim_id,
        from_disposition="category_ambiguous_without_slot",
        to_slot=claim.slot,
        basis=RemapBasis.operator_remap,
        rule_version="e27-conformance-v1",
        recorded_by="conformance",
        recorded_at=datetime(2026, 9, 8, 12, tzinfo=UTC),
    )
    with raises(ValueError, "the claim id must belong to the record's run id"):
        store.append_claim_remap_record(invalid)
    assert store.claim_remap_records_for(other_run_id) == ()


def check_claim_remap_records_have_deterministic_order(factory: StoreFactory) -> None:
    store, run = _seeded_run(factory)
    later = _record(run, 0, minute=1)
    earlier = _record(run, 1, minute=0)
    store.append_claim_remap_record(later)
    store.append_claim_remap_record(earlier)
    assert store.claim_remap_records_for(run.run_id) == (earlier, later)
    assert store.claim_remap_records_for(RunId("run-with-no-remaps")) == ()


def check_active_undated_policy_matches_the_contract(factory: StoreFactory) -> None:
    store = factory()
    assert store.undated_confidence_policy() == DEFAULT_UNDATED_POLICY


def check_claim_remap_transaction_rolls_back(factory: StoreFactory) -> None:
    store, run = _seeded_run(factory)
    record = _record(run)
    with raises(RuntimeError), store.transaction():
        store.append_claim_remap_record(record)
        raise RuntimeError("force remap rollback")
    assert store.claim_remap_records_for(run.run_id) == ()


REMAP_RECORD_CHECKS = (
    check_claim_remap_append_is_idempotent_and_collision_safe,
    check_claim_remap_requires_same_run_claim_ownership,
    check_claim_remap_records_have_deterministic_order,
    check_active_undated_policy_matches_the_contract,
    check_claim_remap_transaction_rolls_back,
)


__all__ = [
    "REMAP_RECORD_CHECKS",
    "check_active_undated_policy_matches_the_contract",
    "check_claim_remap_append_is_idempotent_and_collision_safe",
    "check_claim_remap_records_have_deterministic_order",
    "check_claim_remap_requires_same_run_claim_ownership",
    "check_claim_remap_transaction_rolls_back",
]
