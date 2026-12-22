"""Backend-neutral conformance checks for the Phase 8.1 activation registry."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    PERSISTED_ACTIVATION_GATES,
    REQUIRED_ACTIVATION_GATES,
    ActivationGateEvidenceRequest,
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
)
from mip_contracts.enums import (
    ActivationState,
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    RequirementPredicateKind,
    TransitionTrigger,
)
from mip_contracts.errors import ActivationGateMissing
from mip_contracts.store import ActivationRequirementStore, ActivationStore


class ActivationStoreUnderTest(ActivationStore, ActivationRequirementStore, Protocol):
    @property
    def audit(self) -> list[object]: ...


ActivationStoreFactory = Callable[[], ActivationStoreUnderTest]


def check_every_activation_change_is_append_only_audited(
    factory: ActivationStoreFactory,
) -> None:
    """Prove structured history, exact replay, ordering and one audit per new event."""

    store = factory()
    assert isinstance(store.activation_history_durable(), bool)
    target = store.activation_target_identity()
    assert target is None or (
        len(target) == 3
        and all(isinstance(value, str) and value for value in target[:2])
        and (target[2] is None or isinstance(target[2], int))
    )
    assert (target is not None) is store.activation_history_durable()
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    with store.activation_operation(capability):
        assert store.latest_activation_transition(capability) is None
    evidence_rows = []
    for gate in REQUIRED_ACTIVATION_GATES[capability.kind]:
        request = ActivationGateEvidenceRequest(
            capability=capability,
            gate=gate,
            satisfied=True,
            decision_ref=f"decision:{gate.value}",
            evidence_ref=f"evidence:{gate.value}",
            actor="activation-test",
        )
        row = store.append_activation_gate_evidence(request)
        assert store.append_activation_gate_evidence(request) == row
        evidence_rows.append(row)

    first = store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.disabled,
            new_state=ActivationState.shadow,
            actor="activation-test",
            evidence_ref="change:shadow",
            config_checksum="1" * 64,
        )
    )
    active_request = ActivationTransitionRequest(
        capability=capability,
        expected_prior_state=ActivationState.shadow,
        new_state=ActivationState.active,
        actor="activation-test",
        evidence_ref="change:active",
        config_checksum="2" * 64,
    )
    second = store.append_activation_transition(active_request)
    assert store.append_activation_transition(active_request) == second

    revoked = store.append_activation_gate_evidence(
        ActivationGateEvidenceRequest(
            capability=capability,
            gate=REQUIRED_ACTIVATION_GATES[capability.kind][0],
            satisfied=False,
            decision_ref="decision:revoked",
            evidence_ref="evidence:revoked",
            actor="activation-test",
        )
    )

    assert store.activation_gate_evidence(capability) == (*evidence_rows, revoked)
    assert store.activation_transitions(capability) == (first, second)
    assert store.latest_activation_transition(capability) == second
    assert store.latest_activation_gate_evidence(capability, revoked.gate) == revoked
    history = sorted((*evidence_rows, first, second, revoked), key=lambda row: row.sequence)
    assert [row.sequence for row in history] == list(
        range(history[0].sequence, history[0].sequence + len(history))
    )

    activation_audit = [
        row
        for row in store.audit
        if getattr(row, "object_kind", "") in {"activation_gate_evidence", "activation_transition"}
    ]
    assert len(activation_audit) == len(history)
    assert {row.object_id for row in activation_audit} == {
        row.evidence_id for row in (*evidence_rows, revoked)
    } | {first.transition_id, second.transition_id}


def check_requirement_observations_and_terms_are_append_only_audited(
    factory: ActivationStoreFactory,
) -> None:
    """Prove exact replay, deterministic latest reads, applicability and audit parity."""

    store = factory()
    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    observed_at = datetime(2026, 9, 8, 14, 0, tzinfo=UTC)
    contract_observation = RequirementPredicateResult(
        capability=capability,
        predicate=RequirementPredicateKind.source_contract_recorded,
        inspected=True,
        satisfied=True,
        subject="contract:access",
        observed="contract record is available",
        observed_at=observed_at,
    )
    identity_unknown = RequirementPredicateResult(
        capability=capability,
        predicate=RequirementPredicateKind.identity_map_available,
        inspected=False,
        satisfied=None,
        subject="identity-map:access",
        observed="identity map was not inspected",
        observed_at=observed_at,
    )
    identity_absent = identity_unknown.model_copy(
        update={
            "inspected": True,
            "satisfied": False,
            "observed": "identity map is absent",
            "observed_at": datetime(2026, 9, 8, 14, 1, tzinfo=UTC),
        }
    )
    for observation in (contract_observation, identity_unknown, identity_absent):
        assert store.append_requirement_observation(observation) == observation
        assert store.append_requirement_observation(observation) == observation

    unknown_terms = SourceUseTerms(
        capability=capability,
        terms_ref="terms:access:unresolved",
        commercial_basis=CommercialBasis.unknown,
        recorded_by="activation-test",
        recorded_at=observed_at,
    )
    affirmative_terms = unknown_terms.model_copy(
        update={
            "terms_ref": "terms:access:recorded",
            "permitted_uses": ("member co-presence",),
            "prohibited_uses": ("external delivery",),
            "commercial_basis": CommercialBasis.included,
            "recorded_at": datetime(2026, 9, 8, 14, 2, tzinfo=UTC),
        }
    )
    for terms in (unknown_terms, affirmative_terms):
        assert store.append_source_use_terms(terms) == terms
        assert store.append_source_use_terms(terms) == terms

    assert store.requirement_observations(capability) == (
        contract_observation,
        identity_unknown,
        identity_absent,
    )
    assert (
        store.latest_requirement_observation(
            capability, RequirementPredicateKind.identity_map_available
        )
        == identity_absent
    )
    assert store.source_use_terms(capability) == (unknown_terms, affirmative_terms)
    assert store.latest_source_use_terms(capability) == affirmative_terms

    inapplicable = contract_observation.model_copy(
        update={"predicate": RequirementPredicateKind.recipient_allowed}
    )
    try:
        store.append_requirement_observation(inapplicable)
    except ActivationGateMissing:
        pass
    else:  # pragma: no cover - assertion branch
        raise AssertionError("inapplicable activation predicate was accepted")

    requirement_audit = [
        row
        for row in store.audit
        if getattr(row, "object_kind", "")
        in {"activation_requirement_observation", "activation_source_use_terms"}
    ]
    assert len(requirement_audit) == 5
    assert [row.action for row in requirement_audit].count("append_requirement_observation") == 3
    assert [row.action for row in requirement_audit].count("append_source_use_terms") == 2


def check_retired_abstract_gates_match_both_transition_stores(
    factory: ActivationStoreFactory,
) -> None:
    """Retired gates cannot be restored and current predicates alone bind active state."""

    store = factory()
    capabilities = (
        CapabilityKey(kind=CapabilityKind.access_rfid),
        CapabilityKey(kind=CapabilityKind.paid_vendor, instance="conformance-vendor"),
    )
    retired = {
        CapabilityKind.access_rfid: "privacy_basis",
        CapabilityKind.paid_vendor: "commercial_classification",
    }
    for capability in capabilities:
        required = PERSISTED_ACTIVATION_GATES[capability.kind]
        assert retired[capability.kind] not in {gate.value for gate in required}
        retired_gate = next(
            gate
            for gate in REQUIRED_ACTIVATION_GATES[capability.kind]
            if gate.value == retired[capability.kind]
        )
        try:
            store.append_activation_gate_evidence(
                ActivationGateEvidenceRequest(
                    capability=capability,
                    gate=retired_gate,
                    satisfied=True,
                    decision_ref="decision:retired",
                    evidence_ref="evidence:retired",
                    actor="activation-test",
                )
            )
        except ActivationGateMissing:
            pass
        else:  # pragma: no cover - assertion branch
            raise AssertionError("retired activation gate was accepted")

        predicates = CAPABILITY_REQUIREMENTS[capability.kind][ActivationState.active]
        observed_at = datetime.now(tz=UTC)
        for predicate in predicates[1:]:
            store.append_requirement_observation(
                RequirementPredicateResult(
                    capability=capability,
                    predicate=predicate,
                    inspected=True,
                    satisfied=True,
                    subject=f"subject:{predicate.value}",
                    observed="satisfied",
                    observed_at=observed_at,
                )
            )
        request = ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.disabled,
            new_state=ActivationState.active,
            actor="activation-test",
            evidence_ref="change:active-with-retired-veto-absent",
            config_checksum="e" * 64,
            capability_fingerprint="f" * 64,
            trigger=TransitionTrigger.requirement,
            observed_state=CapabilityState.active,
        )
        try:
            store.append_activation_transition(request)
        except ActivationGateMissing:
            pass
        else:  # pragma: no cover - assertion branch
            raise AssertionError("active transition ignored a required predicate")
        missing = predicates[0]
        store.append_requirement_observation(
            RequirementPredicateResult(
                capability=capability,
                predicate=missing,
                inspected=True,
                satisfied=True,
                subject=f"subject:{missing.value}",
                observed="satisfied",
                observed_at=observed_at,
            )
        )
        assert store.append_activation_transition(request).new_state is ActivationState.active


ACTIVATION_INVARIANT_CHECKS = (
    check_every_activation_change_is_append_only_audited,
    check_requirement_observations_and_terms_are_append_only_audited,
    check_retired_abstract_gates_match_both_transition_stores,
)

__all__ = [
    "ACTIVATION_INVARIANT_CHECKS",
    "ActivationStoreFactory",
    "ActivationStoreUnderTest",
    "check_every_activation_change_is_append_only_audited",
    "check_requirement_observations_and_terms_are_append_only_audited",
    "check_retired_abstract_gates_match_both_transition_stores",
]
