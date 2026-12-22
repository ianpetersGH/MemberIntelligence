"""The in-memory activation registry is the no-Postgres conformance reference."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mip_contracts.activation import (
    ActivationGateEvidenceRequest,
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
)
from mip_contracts.enums import (
    ActivationGateKind,
    ActivationState,
    CapabilityKind,
    CapabilityState,
    RequirementPredicateKind,
    TransitionTrigger,
)
from mip_contracts.errors import (
    ActivationConcurrentTransition,
    ActivationGateMissing,
    ActivationIdempotencyConflict,
)
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import (
    check_every_activation_change_is_append_only_audited,
    check_requirement_observations_and_terms_are_append_only_audited,
    check_retired_abstract_gates_match_both_transition_stores,
)
from mip_contracts.testing.memory_repositories import activation as activation_repository


def test_every_activation_change_is_append_only_audited_in_both_stores() -> None:
    check_every_activation_change_is_append_only_audited(InMemoryStore)


def test_requirement_observations_and_terms_are_append_only_audited_in_both_stores() -> None:
    check_requirement_observations_and_terms_are_append_only_audited(InMemoryStore)


def test_retired_abstract_gates_match_both_transition_stores() -> None:
    check_retired_abstract_gates_match_both_transition_stores(InMemoryStore)


def test_activation_compare_gate_and_transaction_rollback_are_enforced() -> None:
    store = InMemoryStore()
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    request = ActivationTransitionRequest(
        capability=capability,
        expected_prior_state=ActivationState.disabled,
        new_state=ActivationState.active,
        actor="operator",
        evidence_ref="change:active",
        config_checksum="a" * 64,
        capability_fingerprint="f" * 64,
        trigger=TransitionTrigger.requirement,
        observed_state=CapabilityState.active,
    )
    with pytest.raises(ActivationGateMissing):
        store.append_activation_transition(request)

    with pytest.raises(RuntimeError), store.transaction():
        store.append_activation_gate_evidence(
            ActivationGateEvidenceRequest(
                capability=capability,
                gate=ActivationGateKind.source_contract,
                satisfied=True,
                decision_ref="decision:contract",
                evidence_ref="evidence:contract",
                actor="operator",
            )
        )
        raise RuntimeError("roll back")
    assert store.activation_gate_evidence(capability) == ()
    assert store.audit == []

    store.append_activation_transition(
        request.model_copy(
            update={
                "new_state": ActivationState.shadow,
                "capability_fingerprint": None,
                "trigger": TransitionTrigger.operator,
                "observed_state": None,
            }
        )
    )
    with pytest.raises(ActivationConcurrentTransition):
        store.append_activation_transition(
            request.model_copy(update={"new_state": ActivationState.fixture})
        )


def test_memory_requirement_fingerprint_collision_is_refused(monkeypatch) -> None:
    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    first = RequirementPredicateResult(
        capability=capability,
        predicate=RequirementPredicateKind.identity_map_available,
        inspected=True,
        satisfied=True,
        subject="identity-map",
        observed="available",
        observed_at=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
    )
    second = first.model_copy(update={"observed": "different payload"})
    monkeypatch.setattr(
        activation_repository, "_requirement_request_fingerprint", lambda _: "a" * 64
    )
    store = InMemoryStore()
    store.append_requirement_observation(first)
    with pytest.raises(ActivationIdempotencyConflict):
        store.append_requirement_observation(second)
