"""PostgreSQL repository for the append-only Phase 8.1 activation registry."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from psycopg.pq import TransactionStatus

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    ActivationGateEvidence,
    ActivationGateEvidenceRequest,
    ActivationPrincipalPosture,
    ActivationTransition,
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
    activation_request_fingerprint,
)
from mip_contracts.enums import ActivationGateKind, ActivationState, RequirementPredicateKind
from mip_contracts.errors import ActivationConcurrentTransition, ActivationGateMissing, ConfigError

from ._base import _database_target_identity

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _capability_params(capability: CapabilityKey) -> tuple[str, str | None]:
    return capability.kind.value, capability.instance


def _gate_from_row(row: dict[str, Any]) -> ActivationGateEvidence:
    return ActivationGateEvidence(
        evidence_id=row["evidence_id"],
        sequence=row["event_seq"],
        request_fingerprint=row["request_fingerprint"],
        capability=CapabilityKey(kind=row["capability_kind"], instance=row["capability_instance"]),
        gate=row["gate_kind"],
        satisfied=row["satisfied"],
        decision_ref=row["decision_ref"],
        evidence_ref=row["evidence_ref"],
        actor=row["actor"],
        at=row["recorded_at"],
    )


def _transition_from_row(row: dict[str, Any]) -> ActivationTransition:
    return ActivationTransition(
        transition_id=row["transition_id"],
        sequence=row["event_seq"],
        request_fingerprint=row["request_fingerprint"],
        capability=CapabilityKey(kind=row["capability_kind"], instance=row["capability_instance"]),
        prior_state=row["prior_state"],
        new_state=row["new_state"],
        actor=row["actor"],
        evidence_ref=row["evidence_ref"],
        config_checksum=row["config_checksum"],
        capability_fingerprint=row["capability_fingerprint"],
        trigger=row["trigger"],
        observed_state=row["observed_state"],
        at=row["recorded_at"],
    )


def _requirement_from_row(row: dict[str, Any]) -> RequirementPredicateResult:
    return RequirementPredicateResult(
        capability=CapabilityKey(kind=row["capability_kind"], instance=row["capability_instance"]),
        predicate=row["predicate_kind"],
        inspected=row["inspected"],
        satisfied=row["satisfied"],
        subject=row["subject"],
        observed=row["observed"],
        observed_at=row["observed_at"],
    )


def _terms_from_row(row: dict[str, Any]) -> SourceUseTerms:
    return SourceUseTerms(
        capability=CapabilityKey(kind=row["capability_kind"], instance=row["capability_instance"]),
        terms_ref=row["terms_ref"],
        permitted_uses=tuple(row["permitted_uses"]),
        prohibited_uses=tuple(row["prohibited_uses"]),
        commercial_basis=row["commercial_basis"],
        credential_reference=row["credential_reference"],
        recorded_by=row["recorded_by"],
        recorded_at=row["recorded_at"],
    )


def _requirement_request_fingerprint(
    request: RequirementPredicateResult | SourceUseTerms,
) -> str:
    payload = json.dumps(
        request.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(payload).hexdigest()


class ActivationRepo(_PostgresBase):
    """Compare-and-append writes with database-enforced serialization and audit."""

    def activation_target_identity(self) -> tuple[str, str, int | None]:
        """Return the same non-secret target tuple used for runtime/migration separation."""

        return _database_target_identity(self._conn)

    def activation_principal_posture(self) -> ActivationPrincipalPosture:
        """Return the database's fail-closed authority verdict without credentials."""

        row = self._fetchone(
            """SELECT session_user AS principal,
                      public.activation_authority_allowed('public')
                          AS activation_authority_allowed,
                      public.activation_runtime_authority_allowed('public')
                          AS runtime_authority_allowed"""
        )
        assert row is not None
        return ActivationPrincipalPosture(**row)

    def require_activation_operator(self) -> None:
        """Verify the current login has the separately granted activation authority."""

        row = self._fetchone(
            """SELECT current_user AS login,
                      public.activation_authority_allowed('public') AS allowed"""
        )
        assert row is not None
        if not row["allowed"]:
            raise ConfigError(
                f"activation mutation refused: database login {row['login']!r} lacks separate "
                "least-privilege activation_operator authority; use MIP_ACTIVATION_PG_DSN"
            )

    def activation_history_durable(self) -> bool:
        return True

    @contextmanager
    def activation_operation(self, capability: CapabilityKey) -> Iterator[None]:
        """Serialize one effect without wrapping its durable writes in a transaction.

        The PostgreSQL lock is session-scoped so delivery acceptance markers and other
        protected writes commit independently.  The process lock supplies the missing
        same-session/thread exclusion (session advisory locks are re-entrant).
        """

        key = _capability_params(capability)
        with self._activation_locks_guard:
            process_lock = self._activation_locks.setdefault(key, RLock())
        with process_lock:
            if (
                not self._conn.autocommit
                or self._conn.info.transaction_status is not TransactionStatus.IDLE
            ):
                raise RuntimeError(
                    "activation operation requires autocommit and no pre-existing "
                    "database transaction"
                )
            self._conn.execute(
                "SELECT public.activation_session_lock(%s::public.capability_kind, %s)", key
            )
            try:
                yield
            finally:
                try:
                    row = self._fetchone(
                        """SELECT public.activation_session_unlock(
                                   %s::public.capability_kind, %s
                               ) AS released""",
                        key,
                    )
                except BaseException as error:
                    self._conn.close()
                    raise RuntimeError(
                        "activation operation failed to release its session lock"
                    ) from error
                if row is None or not row["released"]:
                    # Closing is the only reliable way to avoid leaking a session lock
                    # after an invariant violation or connection-level failure.
                    self._conn.close()
                    raise RuntimeError("activation operation failed to release its session lock")

    def activation_gate_evidence(
        self, capability: CapabilityKey
    ) -> tuple[ActivationGateEvidence, ...]:
        rows = self._fetchall(
            """SELECT * FROM public.activation_gate_evidence
               WHERE capability_kind=%s::public.capability_kind
                 AND capability_instance IS NOT DISTINCT FROM %s
               ORDER BY event_seq""",
            _capability_params(capability),
        )
        return tuple(_gate_from_row(row) for row in rows)

    def latest_activation_gate_evidence(
        self, capability: CapabilityKey, gate: ActivationGateKind
    ) -> ActivationGateEvidence | None:
        row = self._fetchone(
            """SELECT * FROM public.activation_gate_evidence
               WHERE capability_kind=%s::public.capability_kind
                 AND capability_instance IS NOT DISTINCT FROM %s
                 AND gate_kind=%s::public.activation_gate_kind
               ORDER BY event_seq DESC LIMIT 1""",
            (*_capability_params(capability), gate.value),
        )
        return _gate_from_row(row) if row is not None else None

    def activation_transitions(self, capability: CapabilityKey) -> tuple[ActivationTransition, ...]:
        rows = self._fetchall(
            """SELECT * FROM public.activation_transition
               WHERE capability_kind=%s::public.capability_kind
                 AND capability_instance IS NOT DISTINCT FROM %s
               ORDER BY event_seq""",
            _capability_params(capability),
        )
        return tuple(_transition_from_row(row) for row in rows)

    def latest_activation_transition(
        self, capability: CapabilityKey
    ) -> ActivationTransition | None:
        row = self._fetchone(
            """SELECT * FROM public.activation_transition
               WHERE capability_kind=%s::public.capability_kind
                 AND capability_instance IS NOT DISTINCT FROM %s
               ORDER BY event_seq DESC LIMIT 1""",
            _capability_params(capability),
        )
        return _transition_from_row(row) if row is not None else None

    def requirement_observations(
        self, capability: CapabilityKey
    ) -> tuple[RequirementPredicateResult, ...]:
        rows = self._fetchall(
            """SELECT * FROM public.activation_requirement_observation
               WHERE capability_kind=%s::public.capability_kind
                 AND capability_instance IS NOT DISTINCT FROM %s
               ORDER BY event_seq""",
            _capability_params(capability),
        )
        return tuple(_requirement_from_row(row) for row in rows)

    def latest_requirement_observation(
        self, capability: CapabilityKey, kind: RequirementPredicateKind
    ) -> RequirementPredicateResult | None:
        row = self._fetchone(
            """SELECT * FROM public.activation_requirement_observation
               WHERE capability_kind=%s::public.capability_kind
                 AND capability_instance IS NOT DISTINCT FROM %s
                 AND predicate_kind=%s::public.requirement_predicate_kind
               ORDER BY event_seq DESC LIMIT 1""",
            (*_capability_params(capability), kind.value),
        )
        return _requirement_from_row(row) if row is not None else None

    def source_use_terms(self, capability: CapabilityKey) -> tuple[SourceUseTerms, ...]:
        rows = self._fetchall(
            """SELECT * FROM public.activation_source_use_terms
               WHERE capability_kind=%s::public.capability_kind
                 AND capability_instance IS NOT DISTINCT FROM %s
               ORDER BY event_seq""",
            _capability_params(capability),
        )
        return tuple(_terms_from_row(row) for row in rows)

    def latest_source_use_terms(self, capability: CapabilityKey) -> SourceUseTerms | None:
        row = self._fetchone(
            """SELECT * FROM public.activation_source_use_terms
               WHERE capability_kind=%s::public.capability_kind
                 AND capability_instance IS NOT DISTINCT FROM %s
               ORDER BY event_seq DESC LIMIT 1""",
            _capability_params(capability),
        )
        return _terms_from_row(row) if row is not None else None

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
        with self._write():
            row = self._fetchone(
                """INSERT INTO public.activation_requirement_observation
                       (observation_id, event_seq, capability_kind, capability_instance,
                        predicate_kind, inspected, satisfied, subject, observed, observed_at,
                        request_fingerprint)
                   VALUES (%s, 0, %s::public.capability_kind, %s,
                           %s::public.requirement_predicate_kind, %s, %s, %s, %s, %s, %s)
                   RETURNING *""",
                (
                    f"activation-requirement-{fingerprint}",
                    result.capability.kind.value,
                    result.capability.instance,
                    result.predicate.value,
                    result.inspected,
                    result.satisfied,
                    result.subject,
                    result.observed,
                    result.observed_at,
                    fingerprint,
                ),
            )
            if row is None:
                row = self._fetchone(
                    """SELECT * FROM public.activation_requirement_observation
                       WHERE request_fingerprint=%s""",
                    (fingerprint,),
                )
            assert row is not None
            return _requirement_from_row(row)

    def append_source_use_terms(self, terms: SourceUseTerms) -> SourceUseTerms:
        fingerprint = _requirement_request_fingerprint(terms)
        with self._write(terms.recorded_by):
            row = self._fetchone(
                """INSERT INTO public.activation_source_use_terms
                       (terms_id, event_seq, capability_kind, capability_instance,
                        terms_ref, permitted_uses, prohibited_uses, commercial_basis,
                        credential_reference, recorded_by, recorded_at, request_fingerprint)
                   VALUES (%s, 0, %s::public.capability_kind, %s,
                           %s, %s, %s, %s::public.commercial_basis,
                           %s, %s, %s, %s)
                   RETURNING *""",
                (
                    f"activation-terms-{fingerprint}",
                    terms.capability.kind.value,
                    terms.capability.instance,
                    terms.terms_ref,
                    list(terms.permitted_uses),
                    list(terms.prohibited_uses),
                    terms.commercial_basis.value,
                    terms.credential_reference,
                    terms.recorded_by,
                    terms.recorded_at,
                    fingerprint,
                ),
            )
            if row is None:
                row = self._fetchone(
                    """SELECT * FROM public.activation_source_use_terms
                       WHERE request_fingerprint=%s""",
                    (fingerprint,),
                )
            assert row is not None
            return _terms_from_row(row)

    def append_activation_gate_evidence(
        self, request: ActivationGateEvidenceRequest
    ) -> ActivationGateEvidence:
        fingerprint = activation_request_fingerprint(request)
        with self._write(request.actor):
            row = self._fetchone(
                """INSERT INTO public.activation_gate_evidence
                       (evidence_id, event_seq, capability_kind, capability_instance,
                        gate_kind, satisfied, decision_ref, evidence_ref, actor,
                        request_fingerprint)
                   VALUES (%s, 0, %s::public.capability_kind, %s,
                           %s::public.activation_gate_kind,
                           %s, %s, %s, %s, %s)
                   RETURNING *""",
                (
                    f"activation-gate-{uuid4()}",
                    request.capability.kind.value,
                    request.capability.instance,
                    request.gate.value,
                    request.satisfied,
                    request.decision_ref,
                    request.evidence_ref,
                    request.actor,
                    fingerprint,
                ),
            )
            if row is None:
                row = self._fetchone(
                    """SELECT * FROM public.activation_gate_evidence
                       WHERE request_fingerprint=%s""",
                    (fingerprint,),
                )
            assert row is not None
            return _gate_from_row(row)

    def append_activation_transition(
        self, request: ActivationTransitionRequest
    ) -> ActivationTransition:
        fingerprint = activation_request_fingerprint(request)
        existing = self._fetchone(
            """SELECT * FROM public.activation_transition
               WHERE request_fingerprint=%s""",
            (fingerprint,),
        )
        if existing is not None:
            return _transition_from_row(existing)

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
                if (
                    (evidence := self.latest_requirement_observation(request.capability, predicate))
                    is None
                    or evidence.satisfied is not True
                    or evidence.observed_at > datetime.now(tz=UTC)
                )
            ]
            if missing:
                raise ActivationGateMissing(
                    "active transition requires satisfied latest predicates for: "
                    + ", ".join(missing)
                )

        with self._write(request.actor):
            row = self._fetchone(
                """INSERT INTO public.activation_transition
                       (transition_id, event_seq, capability_kind, capability_instance,
                        prior_state, new_state, actor, evidence_ref, config_checksum,
                        capability_fingerprint, trigger, observed_state, request_fingerprint)
                   VALUES (%s, 0, %s::public.capability_kind, %s,
                           %s::public.activation_state, %s::public.activation_state,
                           %s, %s, %s, %s, %s::public.activation_trigger,
                           %s::public.capability_state, %s)
                   RETURNING *""",
                (
                    f"activation-transition-{uuid4()}",
                    request.capability.kind.value,
                    request.capability.instance,
                    request.expected_prior_state.value,
                    request.new_state.value,
                    request.actor,
                    request.evidence_ref,
                    request.config_checksum,
                    request.capability_fingerprint,
                    request.trigger.value,
                    request.observed_state.value if request.observed_state is not None else None,
                    fingerprint,
                ),
            )
            if row is None:
                row = self._fetchone(
                    """SELECT * FROM public.activation_transition
                       WHERE request_fingerprint=%s""",
                    (fingerprint,),
                )
            assert row is not None
            return _transition_from_row(row)


__all__ = ["ActivationRepo"]
