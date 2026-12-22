"""Append-only activation registry for the in-memory conformance store."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import RLock, get_ident
from typing import TYPE_CHECKING
from uuid import uuid4

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    PERSISTED_ACTIVATION_GATES,
    ActivationGateEvidence,
    ActivationGateEvidenceRequest,
    ActivationTransition,
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
    activation_request_fingerprint,
)
from mip_contracts.enums import ActivationGateKind, ActivationState, RequirementPredicateKind
from mip_contracts.errors import (
    ActivationConcurrentTransition,
    ActivationGateMissing,
    ActivationIdempotencyConflict,
    ConfigError,
)

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


class ActivationRepo(_InMemoryBase):
    """History-only activation repository; records are never replaced or removed."""

    def activation_target_identity(self) -> None:
        return None

    def activation_principal_posture(self) -> None:
        return None

    def _next_activation_sequence(self) -> int:
        self._activation_event_sequence += 1
        return self._activation_event_sequence

    def activation_history_durable(self) -> bool:
        return False

    def require_activation_operator(self) -> None:
        raise ConfigError("activation mutation requires a durable activation_operator store")

    def _activation_lock(self, capability: CapabilityKey) -> RLock:
        with self._activation_locks_guard:
            return self._activation_locks.setdefault(capability, RLock())

    def _activation_operation_owned_by_current_thread(self, capability: CapabilityKey) -> bool:
        with self._activation_locks_guard:
            owner = self._activation_operation_owners.get(capability)
            return owner is not None and owner[0] == get_ident()

    @contextmanager
    def activation_operation(self, capability: CapabilityKey) -> Iterator[None]:
        """Hold one re-entrant capability lock across authorization and its effect."""

        with self._activation_lock(capability):
            thread_id = get_ident()
            with self._activation_locks_guard:
                owner = self._activation_operation_owners.get(capability)
                if owner is None:
                    self._activation_operation_owners[capability] = (thread_id, 1)
                else:
                    assert owner[0] == thread_id
                    self._activation_operation_owners[capability] = (thread_id, owner[1] + 1)
            try:
                yield
            finally:
                with self._activation_locks_guard:
                    owner = self._activation_operation_owners[capability]
                    if owner[1] == 1:
                        del self._activation_operation_owners[capability]
                    else:
                        self._activation_operation_owners[capability] = (thread_id, owner[1] - 1)

    def activation_gate_evidence(
        self, capability: CapabilityKey
    ) -> tuple[ActivationGateEvidence, ...]:
        return tuple(row for row in self.activation_gate_rows if row.capability == capability)

    def latest_activation_gate_evidence(
        self, capability: CapabilityKey, gate: ActivationGateKind
    ) -> ActivationGateEvidence | None:
        rows = (
            row
            for row in reversed(self.activation_gate_rows)
            if row.capability == capability and row.gate is gate
        )
        return next(rows, None)

    def activation_transitions(self, capability: CapabilityKey) -> tuple[ActivationTransition, ...]:
        return tuple(row for row in self.activation_transition_rows if row.capability == capability)

    def latest_activation_transition(
        self, capability: CapabilityKey
    ) -> ActivationTransition | None:
        rows = (
            row for row in reversed(self.activation_transition_rows) if row.capability == capability
        )
        return next(rows, None)

    def requirement_observations(
        self, capability: CapabilityKey
    ) -> tuple[RequirementPredicateResult, ...]:
        return tuple(
            row for _, _, row in self.activation_requirement_rows if row.capability == capability
        )

    def latest_requirement_observation(
        self, capability: CapabilityKey, kind: RequirementPredicateKind
    ) -> RequirementPredicateResult | None:
        rows = (
            row
            for _, _, row in reversed(self.activation_requirement_rows)
            if row.capability == capability and row.predicate is kind
        )
        return next(rows, None)

    def source_use_terms(self, capability: CapabilityKey) -> tuple[SourceUseTerms, ...]:
        return tuple(
            row
            for _, _, row in self.activation_source_use_terms_rows
            if row.capability == capability
        )

    def latest_source_use_terms(self, capability: CapabilityKey) -> SourceUseTerms | None:
        rows = (
            row
            for _, _, row in reversed(self.activation_source_use_terms_rows)
            if row.capability == capability
        )
        return next(rows, None)

    def append_requirement_observation(
        self, result: RequirementPredicateResult
    ) -> RequirementPredicateResult:
        if result.predicate is not RequirementPredicateKind.execution_receipt_recent and not any(
            result.predicate in predicates
            for predicates in CAPABILITY_REQUIREMENTS[result.capability.kind].values()
        ):
            raise ActivationGateMissing(
                f"predicate {result.predicate.value} does not apply to capability "
                f"{result.capability.kind.value}"
            )
        fingerprint = _requirement_request_fingerprint(result)
        with self.activation_operation(result.capability):
            existing = next(
                (
                    row
                    for _, request_fingerprint, row in self.activation_requirement_rows
                    if request_fingerprint == fingerprint
                ),
                None,
            )
            if existing is not None:
                if existing != result:
                    raise ActivationIdempotencyConflict(
                        "activation requirement fingerprint conflicts with existing observation"
                    )
                return existing
            observation_id = f"activation-requirement-{fingerprint}"
            self.activation_requirement_rows.append((observation_id, fingerprint, result))
            self._next_activation_sequence()
            self._record_audit(
                "activation-requirement",
                "append_requirement_observation",
                "activation_requirement_observation",
                observation_id,
            )
            return result

    def append_source_use_terms(self, terms: SourceUseTerms) -> SourceUseTerms:
        fingerprint = _requirement_request_fingerprint(terms)
        with self.activation_operation(terms.capability):
            existing = next(
                (
                    row
                    for _, request_fingerprint, row in self.activation_source_use_terms_rows
                    if request_fingerprint == fingerprint
                ),
                None,
            )
            if existing is not None:
                if existing != terms:
                    raise ActivationIdempotencyConflict(
                        "activation terms fingerprint conflicts with existing record"
                    )
                return existing
            terms_id = f"activation-terms-{fingerprint}"
            self.activation_source_use_terms_rows.append((terms_id, fingerprint, terms))
            self._next_activation_sequence()
            self._record_audit(
                terms.recorded_by,
                "append_source_use_terms",
                "activation_source_use_terms",
                terms_id,
            )
            return terms

    def append_activation_gate_evidence(
        self, request: ActivationGateEvidenceRequest
    ) -> ActivationGateEvidence:
        with self.activation_operation(request.capability):
            return self._append_activation_gate_evidence_locked(request)

    def _append_activation_gate_evidence_locked(
        self, request: ActivationGateEvidenceRequest
    ) -> ActivationGateEvidence:
        if request.gate not in PERSISTED_ACTIVATION_GATES[request.capability.kind]:
            raise ActivationGateMissing(
                f"gate {request.gate.value} no longer applies to capability "
                f"{request.capability.kind.value}"
            )
        fingerprint = activation_request_fingerprint(request)
        existing = next(
            (row for row in self.activation_gate_rows if row.request_fingerprint == fingerprint),
            None,
        )
        if existing is not None:
            return existing
        row = ActivationGateEvidence(
            **request.model_dump(),
            evidence_id=f"activation-gate-{uuid4()}",
            sequence=self._next_activation_sequence(),
            request_fingerprint=fingerprint,
            at=datetime.now(tz=UTC),
        )
        self.activation_gate_rows.append(row)
        self._record_audit(
            request.actor,
            "append_activation_gate_evidence",
            "activation_gate_evidence",
            row.evidence_id,
        )
        return row

    def append_activation_transition(
        self, request: ActivationTransitionRequest
    ) -> ActivationTransition:
        with self.activation_operation(request.capability):
            return self._append_activation_transition_locked(request)

    def _append_activation_transition_locked(
        self, request: ActivationTransitionRequest
    ) -> ActivationTransition:
        fingerprint = activation_request_fingerprint(request)
        existing = next(
            (
                row
                for row in self.activation_transition_rows
                if row.request_fingerprint == fingerprint
            ),
            None,
        )
        if existing is not None:
            return existing

        latest = self.latest_activation_transition(request.capability)
        current = latest.new_state if latest is not None else ActivationState.disabled
        if current is not request.expected_prior_state:
            raise ActivationConcurrentTransition(
                f"expected {request.expected_prior_state.value}, found {current.value}"
            )
        if request.observed_state is not None and request.capability_fingerprint is None:
            raise ActivationGateMissing(
                "observed-state transition requires a capability fingerprint"
            )
        if request.observed_state is not None and request.observed_state.value == "active":
            missing = [
                predicate.value
                for predicate in CAPABILITY_REQUIREMENTS[request.capability.kind][request.new_state]
                if (evidence := self.latest_requirement_observation(request.capability, predicate))
                is None
                or evidence.satisfied is not True
                or evidence.observed_at > datetime.now(tz=UTC)
            ]
            if missing:
                raise ActivationGateMissing(
                    "active transition requires satisfied latest predicates for: "
                    + ", ".join(missing)
                )

        row = ActivationTransition(
            transition_id=f"activation-transition-{uuid4()}",
            sequence=self._next_activation_sequence(),
            request_fingerprint=fingerprint,
            capability=request.capability,
            prior_state=current,
            new_state=request.new_state,
            actor=request.actor,
            evidence_ref=request.evidence_ref,
            config_checksum=request.config_checksum,
            capability_fingerprint=request.capability_fingerprint,
            trigger=request.trigger,
            observed_state=request.observed_state,
            at=datetime.now(tz=UTC),
        )
        self.activation_transition_rows.append(row)
        self._record_audit(
            request.actor,
            "append_activation_transition",
            "activation_transition",
            row.transition_id,
        )
        return row


def _requirement_request_fingerprint(
    request: RequirementPredicateResult | SourceUseTerms,
) -> str:
    payload = json.dumps(
        request.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(payload).hexdigest()


__all__ = ["ActivationRepo"]
