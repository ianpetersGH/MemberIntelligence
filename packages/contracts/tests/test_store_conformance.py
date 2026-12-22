"""The store invariant suite, run against ``InMemoryStore``.

Parametrised by check so every invariant is named individually in CI output. The identical
suite runs against Postgres at MVP step 1 (Architecture E.3); if the two ever diverge, the
fake stops being a safe thing for other agents to build against.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from threading import Barrier, Thread

import pytest

from mip_contracts.research import ResearchClaim
from mip_contracts.slot_semantics import ClaimRemapRecord, RemapBasis
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import STORE_INVARIANT_CHECKS, StoreFactory
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS


@pytest.mark.parametrize("check", STORE_INVARIANT_CHECKS, ids=lambda c: c.__name__)
def test_in_memory_store_invariant(check: Callable[[StoreFactory], None]) -> None:
    check(InMemoryStore)


def test_concurrent_remap_collision_keeps_exactly_one_immutable_record(monkeypatch) -> None:
    store = InMemoryStore()
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    assert run.household_id is not None
    store.create_household(run.household_id, "Concurrent remap household")
    store.persist(run)
    claim = run.claims[0]
    base = ClaimRemapRecord(
        run_id=run.run_id,
        claim_id=claim.claim_id,
        from_disposition="first-content",
        to_slot=claim.slot,
        basis=RemapBasis.operator_remap,
        rule_version="e27-concurrent-v1",
        recorded_by="conformance",
        recorded_at=datetime(2026, 9, 8, 12, tzinfo=UTC),
    )
    contenders = (base, base.model_copy(update={"from_disposition": "second-content"}))
    barrier = Barrier(2)
    results: list[ClaimRemapRecord] = []
    errors: list[BaseException] = []
    validate_claim_owner = ClaimRemapRecord.validate_claim_owner

    def synchronize_after_initial_lookup(record: ClaimRemapRecord, claim: ResearchClaim) -> None:
        validate_claim_owner(record, claim)
        barrier.wait(timeout=5)

    monkeypatch.setattr(ClaimRemapRecord, "validate_claim_owner", synchronize_after_initial_lookup)

    def append(record: ClaimRemapRecord) -> None:
        try:
            results.append(store.append_claim_remap_record(record))
        except BaseException as exc:  # noqa: BLE001 - assertion captures the loser
            errors.append(exc)

    threads = [Thread(target=append, args=(record,)) for record in contenders]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not any(thread.is_alive() for thread in threads)
    assert len(results) == len(errors) == 1
    assert isinstance(errors[0], ValueError)
    assert store.claim_remap_records_for(run.run_id) == (results[0],)
