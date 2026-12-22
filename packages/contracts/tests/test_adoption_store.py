from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event

from mip_contracts.adoption import AdoptionEventKind, RollbackTrigger, build_adoption_event
from mip_contracts.learning import (
    LearningCandidateKind,
    ModelPayload,
    TrainingLease,
    build_learning_candidate,
)
from mip_contracts.testing.conformance.adoption import (
    adoption_chain,
    check_adoption_store,
    check_automatic_model_adoption_store,
)
from mip_contracts.testing.conformance.exploration_learning import (
    check_exploration_learning_store,
    live_batch_fixture,
)
from mip_contracts.testing.memory_store import InMemoryStore


def test_in_memory_adoption_store_conformance() -> None:
    check_adoption_store(InMemoryStore())


def test_in_memory_automatic_model_adoption_store_conformance() -> None:
    store = InMemoryStore()
    check_exploration_learning_store(
        store, household="hh-model-adoption-a", other="hh-model-adoption-b"
    )
    assembled_at = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
    fixture = live_batch_fixture(prefix="memory-adoption", assembled_at=assembled_at)
    store.put_outcome_batch_spec(fixture.spec)
    token = "8" * 64
    assert (
        store.claim_training_run(
            TrainingLease(
                spec_ref=fixture.spec.content_checksum,
                claim_token=token,
                owner="memory-adoption-test",
                claimed_at=assembled_at - timedelta(minutes=1),
                expires_at=assembled_at + timedelta(minutes=5),
            )
        )
        is not None
    )
    store.complete_training_batch(fixture.batch, token)
    for transition, appearance, decision in fixture.lineage:
        store.record_rate_decision(decision)
        store.record_outcome_appearance(appearance)
        store.record_behavior_transition(transition)
    store.put_batch_assembly_report(fixture.report)
    native = store.put_learning_candidate(
        build_learning_candidate(
            training_batch_ref=fixture.batch.content_checksum,
            kind=LearningCandidateKind.heuristic_weights,
            payload=ModelPayload(label="memory-qualified-native", weights={"intent": 1.0}),
            created_at=assembled_at,
        )
    )
    check_automatic_model_adoption_store(store, native)


def test_in_memory_qualification_snapshot_never_mixes_concurrent_rollback() -> None:
    store = InMemoryStore()
    candidate, preregistration, integrity, evaluation, evidence, decision, event = adoption_chain()
    store.put_adoption_candidate(candidate)
    store.put_preregistration(preregistration)
    store.put_integrity_floor_result(integrity)
    store.put_evaluation(evaluation)
    store.put_acceptance_evidence(evidence)
    store.put_acceptance_decision(decision)
    store.append_adoption_event(event, expected_current=preregistration.incumbent_ref)
    rollback = build_adoption_event(
        sequence=2,
        subject_kind=candidate.subject_kind,
        subject_key=candidate.subject_key,
        kind=AdoptionEventKind.rollback,
        decision_ref=decision.content_checksum,
        prior_version_checksum=candidate.payload_ref,
        new_version_checksum=preregistration.incumbent_ref,
        new_payload_ref=preregistration.incumbent_ref,
        trigger=RollbackTrigger.integrity_violation,
        reverts_event_id=event.event_id,
        caller_context="service.adoption.rollback",
        recorded_at=event.recorded_at + timedelta(seconds=1),
    )
    start = Event()

    def read_snapshots():
        start.wait()
        return tuple(
            store.active_adoption_qualification(
                candidate_ref=candidate.content_checksum,
                decision_ref=decision.content_checksum,
            )
            for _ in range(500)
        )

    def roll_back() -> None:
        start.wait()
        store.append_adoption_event(rollback, expected_current=candidate.payload_ref)

    with ThreadPoolExecutor(max_workers=2) as pool:
        reads = pool.submit(read_snapshots)
        write = pool.submit(roll_back)
        start.set()
        snapshots = reads.result()
        write.result()

    assert all(snapshot is None or snapshot.event == event for snapshot in snapshots)
    assert (
        store.active_adoption_qualification(
            candidate_ref=candidate.content_checksum,
            decision_ref=decision.content_checksum,
        )
        is None
    )
