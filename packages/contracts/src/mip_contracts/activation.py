"""Typed, data-only contracts for Phase 8.1 external capability activation.

This module describes reviewed intent, durable evidence and readiness. It does not read config,
hash files, contact sources, inspect credentials or decide whether a transition may be applied.
Those operations belong to the orchestrator and store implementation slices.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from .enums import (
    ActivationGateKind,
    ActivationState,
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    FingerprintInputKind,
    ProductionEffect,
    RequirementPredicateKind,
    SourceStaleness,
    TransitionTrigger,
)
from .timeutil import require_aware

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ConfigChecksum = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]

PLURAL_CAPABILITY_KINDS: frozenset[CapabilityKind] = frozenset(
    {
        CapabilityKind.paid_vendor,
        CapabilityKind.watch_feed,
        CapabilityKind.incident_feed,
    }
)

# A missing dependency must remain distinguishable from every present value in a fingerprint.
ABSENT_FINGERPRINT_INPUT_DIGEST: ConfigChecksum = hashlib.sha256(b"<absent>").hexdigest()

# Complete observed-state machine. A transition absent from this set is a contract error.
CAPABILITY_STATE_TRANSITIONS: frozenset[
    tuple[CapabilityState, CapabilityState, TransitionTrigger]
] = frozenset(
    {
        (CapabilityState.unconfigured, CapabilityState.disabled, TransitionTrigger.config),
        (CapabilityState.unconfigured, CapabilityState.pending, TransitionTrigger.config),
        (CapabilityState.disabled, CapabilityState.pending, TransitionTrigger.config),
        (CapabilityState.disabled, CapabilityState.unconfigured, TransitionTrigger.config),
        (CapabilityState.pending, CapabilityState.active, TransitionTrigger.requirement),
        (CapabilityState.pending, CapabilityState.disabled, TransitionTrigger.config),
        (CapabilityState.pending, CapabilityState.unconfigured, TransitionTrigger.config),
        (CapabilityState.active, CapabilityState.suspended, TransitionTrigger.requirement),
        (CapabilityState.active, CapabilityState.degraded, TransitionTrigger.failure),
        (CapabilityState.active, CapabilityState.disabled, TransitionTrigger.config),
        (CapabilityState.suspended, CapabilityState.active, TransitionTrigger.requirement),
        (CapabilityState.suspended, CapabilityState.disabled, TransitionTrigger.config),
        (CapabilityState.suspended, CapabilityState.unconfigured, TransitionTrigger.config),
        (CapabilityState.degraded, CapabilityState.active, TransitionTrigger.recovery),
        (CapabilityState.degraded, CapabilityState.suspended, TransitionTrigger.requirement),
        (CapabilityState.degraded, CapabilityState.disabled, TransitionTrigger.config),
    }
)


class CapabilityKey(BaseModel):
    """One independently gated capability; plural families require a real instance name."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: CapabilityKind
    instance: NonEmptyText | None = None

    @model_validator(mode="after")
    def _instance_matches_kind_cardinality(self) -> CapabilityKey:
        if self.kind in PLURAL_CAPABILITY_KINDS and self.instance is None:
            raise ValueError(f"{self.kind.value} requires a non-empty instance")
        if self.kind not in PLURAL_CAPABILITY_KINDS and self.instance is not None:
            raise ValueError(f"{self.kind.value} is a singleton and forbids an instance")
        if self.instance is not None and self.instance.casefold() == "unconfigured":
            raise ValueError("capability instance 'unconfigured' is reserved")
        return self


# Gate requirements are contract-owned. Configuration cannot weaken them.
REQUIRED_ACTIVATION_GATES: dict[CapabilityKind, tuple[ActivationGateKind, ...]] = {
    CapabilityKind.patron_crm: (
        ActivationGateKind.source_contract,
        ActivationGateKind.identity_map,
    ),
    CapabilityKind.retail_ticketing: (
        ActivationGateKind.source_contract,
        ActivationGateKind.identity_map,
    ),
    CapabilityKind.pms: (
        ActivationGateKind.source_contract,
        ActivationGateKind.identity_map,
    ),
    CapabilityKind.paid_vendor: (
        ActivationGateKind.source_contract,
        ActivationGateKind.permitted_use,
        ActivationGateKind.commercial_classification,
    ),
    CapabilityKind.access_rfid: (
        ActivationGateKind.source_contract,
        ActivationGateKind.identity_map,
        ActivationGateKind.data_granularity_retention,
        ActivationGateKind.privacy_basis,
    ),
    CapabilityKind.watch_feed: (
        ActivationGateKind.source_contract,
        ActivationGateKind.permitted_use,
        ActivationGateKind.feed_approval,
    ),
    CapabilityKind.incident_feed: (
        ActivationGateKind.source_contract,
        ActivationGateKind.permitted_use,
        ActivationGateKind.feed_approval,
    ),
    CapabilityKind.new_flow_delivery: (ActivationGateKind.mailbox_ownership,),
}

# Migration 0014 retires only these two abstract veto rows while the legacy gate transition
# guard remains in service. The full vocabulary above stays available for historical readback;
# repositories use this exact projection until S5 replaces the guard with scoped predicates.
PERSISTED_ACTIVATION_GATES: dict[CapabilityKind, tuple[ActivationGateKind, ...]] = {
    kind: tuple(
        gate
        for gate in gates
        if (kind, gate)
        not in {
            (CapabilityKind.access_rfid, ActivationGateKind.privacy_basis),
            (CapabilityKind.paid_vendor, ActivationGateKind.commercial_classification),
        }
    )
    for kind, gates in REQUIRED_ACTIVATION_GATES.items()
}

_SOURCE_CONFIGURED_ONLY = (RequirementPredicateKind.source_configured,)

# Requirements are contract-owned for every capability family and every declared mode.
# The active-mode rows are the production requirements. Non-active runnable modes deliberately
# require only checked source configuration so fixture and shadow work can proceed independently.
# ``execution_receipt_recent`` is staged diagnostic vocabulary and is intentionally absent here;
# strict store applicability therefore refuses it until a later slice explicitly requires it.
CAPABILITY_REQUIREMENTS: dict[
    CapabilityKind, dict[ActivationState, tuple[RequirementPredicateKind, ...]]
] = {
    CapabilityKind.patron_crm: {
        ActivationState.disabled: (),
        ActivationState.capture_only: _SOURCE_CONFIGURED_ONLY,
        ActivationState.fixture: _SOURCE_CONFIGURED_ONLY,
        ActivationState.shadow: _SOURCE_CONFIGURED_ONLY,
        ActivationState.active: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.credential_present,
            RequirementPredicateKind.schema_version_supported,
        ),
    },
    CapabilityKind.retail_ticketing: {
        ActivationState.disabled: (),
        ActivationState.capture_only: _SOURCE_CONFIGURED_ONLY,
        ActivationState.fixture: _SOURCE_CONFIGURED_ONLY,
        ActivationState.shadow: _SOURCE_CONFIGURED_ONLY,
        ActivationState.active: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.credential_present,
            RequirementPredicateKind.schema_version_supported,
        ),
    },
    CapabilityKind.pms: {
        ActivationState.disabled: (),
        ActivationState.capture_only: _SOURCE_CONFIGURED_ONLY,
        ActivationState.fixture: _SOURCE_CONFIGURED_ONLY,
        ActivationState.shadow: _SOURCE_CONFIGURED_ONLY,
        ActivationState.active: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.credential_present,
            RequirementPredicateKind.schema_version_supported,
        ),
    },
    CapabilityKind.paid_vendor: {
        ActivationState.disabled: (),
        ActivationState.capture_only: _SOURCE_CONFIGURED_ONLY,
        ActivationState.fixture: _SOURCE_CONFIGURED_ONLY,
        ActivationState.shadow: _SOURCE_CONFIGURED_ONLY,
        ActivationState.active: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_use_terms_recorded,
            RequirementPredicateKind.credential_present,
        ),
    },
    CapabilityKind.access_rfid: {
        ActivationState.disabled: (),
        ActivationState.capture_only: _SOURCE_CONFIGURED_ONLY,
        ActivationState.fixture: _SOURCE_CONFIGURED_ONLY,
        ActivationState.shadow: _SOURCE_CONFIGURED_ONLY,
        ActivationState.active: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.source_use_terms_recorded,
            RequirementPredicateKind.schema_version_supported,
        ),
    },
    CapabilityKind.watch_feed: {
        ActivationState.disabled: (),
        ActivationState.capture_only: _SOURCE_CONFIGURED_ONLY,
        ActivationState.fixture: _SOURCE_CONFIGURED_ONLY,
        ActivationState.shadow: _SOURCE_CONFIGURED_ONLY,
        ActivationState.active: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_use_terms_recorded,
            RequirementPredicateKind.credential_present,
        ),
    },
    CapabilityKind.incident_feed: {
        ActivationState.disabled: (),
        ActivationState.capture_only: _SOURCE_CONFIGURED_ONLY,
        ActivationState.fixture: _SOURCE_CONFIGURED_ONLY,
        ActivationState.shadow: _SOURCE_CONFIGURED_ONLY,
        ActivationState.active: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_use_terms_recorded,
            RequirementPredicateKind.credential_present,
        ),
    },
    CapabilityKind.new_flow_delivery: {
        ActivationState.disabled: (),
        ActivationState.capture_only: _SOURCE_CONFIGURED_ONLY,
        ActivationState.fixture: _SOURCE_CONFIGURED_ONLY,
        ActivationState.shadow: _SOURCE_CONFIGURED_ONLY,
        ActivationState.active: (
            RequirementPredicateKind.recipient_allowed,
            RequirementPredicateKind.credential_present,
        ),
    },
}

# Maximum effects after active-state and gate authorization. Delivery never rides on a source.
CAPABILITY_PRODUCTION_EFFECTS: dict[CapabilityKind, tuple[ProductionEffect, ...]] = {
    CapabilityKind.patron_crm: (
        ProductionEffect.queue,
        ProductionEffect.slot_resolution,
        ProductionEffect.score,
        ProductionEffect.render,
    ),
    CapabilityKind.retail_ticketing: (
        ProductionEffect.queue,
        ProductionEffect.slot_resolution,
        ProductionEffect.score,
        ProductionEffect.render,
    ),
    CapabilityKind.pms: (
        ProductionEffect.queue,
        ProductionEffect.slot_resolution,
        ProductionEffect.score,
        ProductionEffect.render,
    ),
    CapabilityKind.paid_vendor: (
        ProductionEffect.slot_resolution,
        ProductionEffect.score,
        ProductionEffect.render,
    ),
    CapabilityKind.access_rfid: (
        ProductionEffect.slot_resolution,
        ProductionEffect.score,
        ProductionEffect.render,
    ),
    CapabilityKind.watch_feed: (
        ProductionEffect.queue,
        ProductionEffect.slot_resolution,
        ProductionEffect.score,
        ProductionEffect.render,
    ),
    CapabilityKind.incident_feed: (ProductionEffect.render,),
    CapabilityKind.new_flow_delivery: (ProductionEffect.delivery,),
}


def activation_request_fingerprint(
    request: ActivationGateEvidenceRequest | ActivationTransitionRequest,
) -> str:
    """Return the canonical identity of an exact activation append request."""

    document = request.model_dump(mode="json")
    if isinstance(request, ActivationTransitionRequest):
        # Omit only the additive transition defaults. A blanket ``exclude_defaults`` would also
        # drop legacy nested defaults such as ``CapabilityKey.instance=None`` and silently change
        # the request identity of every singleton capability.
        if request.capability_fingerprint is None:
            document.pop("capability_fingerprint")
        if request.trigger is TransitionTrigger.operator:
            document.pop("trigger")
        if request.observed_state is None:
            document.pop("observed_state")
    payload = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def capability_state_transition_allowed(
    prior: CapabilityState, new: CapabilityState, trigger: TransitionTrigger
) -> bool:
    """Return whether one observed-state transition is in the complete legal table."""

    return (prior, new, trigger) in CAPABILITY_STATE_TRANSITIONS


class FingerprintInput(BaseModel):
    """One named, pre-hashed dependency included even when its value is absent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: NonEmptyText
    kind: FingerprintInputKind
    value_digest: ConfigChecksum
    present: bool = True

    @model_validator(mode="after")
    def _absent_value_uses_fixed_sentinel(self) -> FingerprintInput:
        if not self.present and self.value_digest != ABSENT_FINGERPRINT_INPUT_DIGEST:
            raise ValueError("an absent fingerprint input must use the fixed sentinel digest")
        return self


def capability_fingerprint_digest(inputs: Iterable[FingerprintInput]) -> ConfigChecksum:
    """Hash the canonical, order-independent dependency-input representation."""

    ordered = sorted(inputs, key=lambda item: item.name)
    names = [item.name for item in ordered]
    if len(names) != len(set(names)):
        raise ValueError("capability fingerprint input names must be unique")
    payload = json.dumps(
        [(item.name, item.kind.value, item.value_digest, item.present) for item in ordered],
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


class CapabilityFingerprint(BaseModel):
    """Scoped dependency identity used as the capability authorization key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: CapabilityKey
    inputs: tuple[FingerprintInput, ...]
    digest: ConfigChecksum

    @model_validator(mode="after")
    def _digest_matches_inputs(self) -> CapabilityFingerprint:
        expected = capability_fingerprint_digest(self.inputs)
        if self.digest != expected:
            raise ValueError("capability fingerprint digest does not match its inputs")
        return self


class RequirementPredicateResult(BaseModel):
    """One deterministic requirement observation; uninspected is distinct from unsatisfied."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: CapabilityKey
    predicate: RequirementPredicateKind
    inspected: bool = True
    satisfied: bool | None
    subject: NonEmptyText
    observed: NonEmptyText
    observed_at: AwareDatetime

    @model_validator(mode="after")
    def _inspection_controls_satisfaction(self) -> RequirementPredicateResult:
        if (self.inspected and self.satisfied is None) or (
            not self.inspected and self.satisfied is not None
        ):
            raise ValueError("satisfied must be set exactly when the predicate was inspected")
        return self


class SourceUseTerms(BaseModel):
    """Recorded source-specific use facts, without an approval or signoff field."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: CapabilityKey
    terms_ref: NonEmptyText
    permitted_uses: tuple[NonEmptyText, ...] = ()
    prohibited_uses: tuple[NonEmptyText, ...] = ()
    commercial_basis: CommercialBasis = CommercialBasis.unknown
    credential_reference: NonEmptyText | None = None
    recorded_by: NonEmptyText
    recorded_at: AwareDatetime

    @property
    def is_affirmative(self) -> bool:
        """Whether these terms satisfy the terms-recorded requirement."""

        permitted = {use.strip().casefold() for use in self.permitted_uses}
        prohibited = {use.strip().casefold() for use in self.prohibited_uses}
        return (
            bool(permitted)
            and permitted.isdisjoint(prohibited)
            and self.commercial_basis is not CommercialBasis.unknown
        )


class CapabilityStatus(BaseModel):
    """Observable state and the facts supporting it for one capability instance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: CapabilityKey
    declared_mode: ActivationState | None = None
    state: CapabilityState
    fingerprint: CapabilityFingerprint | None = None
    predicates: tuple[RequirementPredicateResult, ...] = ()
    unsatisfied_predicates: tuple[RequirementPredicateKind, ...] = ()
    consecutive_failures: int = Field(default=0, ge=0)
    consecutive_successes: int = Field(default=0, ge=0)
    ready: bool = False
    reasons: tuple[NonEmptyText, ...] = ()

    @model_validator(mode="after")
    def _facts_belong_to_capability_and_state(self) -> CapabilityStatus:
        if self.fingerprint is not None and self.fingerprint.capability != self.capability:
            raise ValueError("capability status fingerprint belongs to another capability")
        if any(result.capability != self.capability for result in self.predicates):
            raise ValueError("capability status predicate belongs to another capability")
        kinds = [result.predicate for result in self.predicates]
        if len(kinds) != len(set(kinds)):
            raise ValueError("capability status predicate kinds must be unique")
        if self.declared_mode is None:
            if self.state is not CapabilityState.unconfigured:
                raise ValueError("an undeclared capability status must be unconfigured")
            required: tuple[RequirementPredicateKind, ...] = ()
        else:
            if self.state is CapabilityState.unconfigured:
                raise ValueError("an unconfigured capability status cannot have a declared mode")
            if (self.declared_mode is ActivationState.disabled) is not (
                self.state is CapabilityState.disabled
            ):
                raise ValueError("disabled declared mode and observed state must agree")
            required = CAPABILITY_REQUIREMENTS[self.capability.kind][self.declared_mode]
        if tuple(kinds) != required:
            raise ValueError("capability status predicates must exactly match its declared mode")
        unsatisfied = tuple(
            result.predicate for result in self.predicates if result.satisfied is not True
        )
        if self.unsatisfied_predicates != unsatisfied:
            raise ValueError("capability status unsatisfied predicates do not match its results")
        if self.state is CapabilityState.active and unsatisfied:
            raise ValueError("an active capability status cannot have an unsatisfied predicate")
        if self.ready is not (self.state is CapabilityState.active):
            raise ValueError("capability status is ready exactly when its state is active")
        if self.state is CapabilityState.active and self.fingerprint is None:
            raise ValueError("an active capability status requires a scoped fingerprint")
        return self


class ActivationGateEvidenceRequest(BaseModel):
    """Operator intent to append one affirmative or revoking gate-evidence event."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: CapabilityKey
    gate: ActivationGateKind
    satisfied: bool
    decision_ref: NonEmptyText
    evidence_ref: NonEmptyText
    actor: NonEmptyText

    @model_validator(mode="after")
    def _gate_applies_to_capability(self) -> ActivationGateEvidenceRequest:
        required = REQUIRED_ACTIVATION_GATES[self.capability.kind]
        if self.gate not in required:
            raise ValueError(
                f"{self.gate.value} is not an activation gate for {self.capability.kind.value}"
            )
        return self


class ActivationGateEvidence(ActivationGateEvidenceRequest):
    """Persisted append-only gate evidence; latest per capability/gate governs."""

    evidence_id: NonEmptyText
    sequence: int = Field(ge=1)
    request_fingerprint: ConfigChecksum
    at: AwareDatetime


class ActivationTransitionRequest(BaseModel):
    """Compare-and-append request applying reviewed state and its current config checksum.

    ``expected_prior_state == new_state`` is meaningful: it explicitly re-applies an unchanged
    state after full-AppConfig drift, leaving an audited checksum-refresh record.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: CapabilityKey
    expected_prior_state: ActivationState
    new_state: ActivationState
    actor: NonEmptyText
    evidence_ref: NonEmptyText
    config_checksum: ConfigChecksum
    capability_fingerprint: ConfigChecksum | None = None
    trigger: TransitionTrigger = TransitionTrigger.operator
    observed_state: CapabilityState | None = None


class ActivationTransition(BaseModel):
    """Persisted append-only state application and its reviewed config identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    transition_id: NonEmptyText
    sequence: int = Field(ge=1)
    request_fingerprint: ConfigChecksum
    capability: CapabilityKey
    prior_state: ActivationState
    new_state: ActivationState
    actor: NonEmptyText
    evidence_ref: NonEmptyText
    config_checksum: ConfigChecksum
    capability_fingerprint: ConfigChecksum | None = None
    trigger: TransitionTrigger = TransitionTrigger.operator
    observed_state: CapabilityState | None = None
    at: AwareDatetime


class GateReadiness(BaseModel):
    """Latest known disposition and references for one required independent gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate: ActivationGateKind
    inspected: bool = True
    satisfied: bool = False
    decision_ref: NonEmptyText | None = None
    evidence_ref: NonEmptyText | None = None


class CapabilityEffects(BaseModel):
    """Explicit production-effect projection used by CLI and later Workbench readers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    queue: bool = False
    slot_resolution: bool = False
    score: bool = False
    render: bool = False
    delivery: bool = False


class CapabilityReadiness(BaseModel):
    """Zero-probe readiness for one configured external capability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: CapabilityKey
    desired_state: ActivationState
    applied_state: ActivationState | None = None
    config_applied: bool = False
    gate_evidence: tuple[GateReadiness, ...] = ()
    missing_gates: tuple[ActivationGateKind, ...] = ()
    last_success_ref: NonEmptyText | None = None
    last_success_at: AwareDatetime | None = None
    staleness: SourceStaleness = SourceStaleness.unknown
    effects: CapabilityEffects = Field(default_factory=CapabilityEffects)
    ready: bool = False
    reasons: tuple[str, ...] = ()


class ReadinessReport(BaseModel):
    """Stable, typed input to ``mip readiness`` and the later read-only Workbench view."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    generated_at: AwareDatetime
    config_checksum: ConfigChecksum
    capabilities: tuple[CapabilityReadiness, ...] = ()


class ActivationPrincipalPosture(BaseModel):
    """Non-secret login identity and mutually exclusive activation/runtime authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    principal: NonEmptyText
    activation_authority_allowed: bool = False
    runtime_authority_allowed: bool = False


__all__ = [
    "ABSENT_FINGERPRINT_INPUT_DIGEST",
    "CAPABILITY_PRODUCTION_EFFECTS",
    "CAPABILITY_REQUIREMENTS",
    "CAPABILITY_STATE_TRANSITIONS",
    "PLURAL_CAPABILITY_KINDS",
    "PERSISTED_ACTIVATION_GATES",
    "REQUIRED_ACTIVATION_GATES",
    "ActivationGateEvidence",
    "ActivationGateEvidenceRequest",
    "ActivationPrincipalPosture",
    "ActivationTransition",
    "ActivationTransitionRequest",
    "CapabilityEffects",
    "CapabilityFingerprint",
    "CapabilityKey",
    "CapabilityReadiness",
    "CapabilityStatus",
    "ConfigChecksum",
    "FingerprintInput",
    "GateReadiness",
    "ReadinessReport",
    "RequirementPredicateResult",
    "SourceUseTerms",
    "activation_request_fingerprint",
    "capability_fingerprint_digest",
    "capability_state_transition_allowed",
]
