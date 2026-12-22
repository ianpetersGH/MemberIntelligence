"""Pure requirement-predicate evaluation for scoped capability activation.

The evaluators consume checked configuration, append-only requirement facts and an injected
credential-presence mapping.  They do not read the environment, resolve an entry point, contact a
source or mutate activation history.  Source configuration is deliberately narrower than cadence:
first-party sources are configured by an exact ``OperationalSourceConfig.capability`` match, while
scheduled replay rows remain fingerprint inputs rather than an additional activation prerequisite.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import TypeAlias

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    CapabilityKey,
    RequirementPredicateResult,
)
from mip_contracts.config import AppConfig
from mip_contracts.enums import CapabilityKind, RequirementPredicateKind
from mip_contracts.store import ActivationRequirementReader
from mip_contracts.timeutil import require_aware

Clock: TypeAlias = Callable[[], datetime]

_CONFIGURED_SOURCE_KINDS = frozenset(
    {
        CapabilityKind.patron_crm,
        CapabilityKind.retail_ticketing,
        CapabilityKind.pms,
        CapabilityKind.paid_vendor,
        CapabilityKind.access_rfid,
    }
)
_DELIVERY_CREDENTIAL_REFERENCES = ("MIP_SMTP_PASSWORD", "MIP_SMTP_USER")
_RECORDED_PREDICATES = frozenset(
    {
        RequirementPredicateKind.source_contract_recorded,
        RequirementPredicateKind.identity_map_available,
        RequirementPredicateKind.schema_version_supported,
    }
)


def _result(
    capability: CapabilityKey,
    predicate: RequirementPredicateKind,
    *,
    satisfied: bool | None,
    subject: str,
    observed: str,
    observed_at: datetime,
) -> RequirementPredicateResult:
    return RequirementPredicateResult(
        capability=capability,
        predicate=predicate,
        inspected=satisfied is not None,
        satisfied=satisfied,
        subject=subject,
        observed=observed,
        observed_at=observed_at,
    )


def _source_configured(
    config: AppConfig,
    capability: CapabilityKey,
    *,
    observed_at: datetime,
) -> RequirementPredicateResult:
    predicate = RequirementPredicateKind.source_configured
    if capability.kind is CapabilityKind.watch_feed:
        subject = f"watch.feeds[feed_id={capability.instance}]"
        configured = any(row.feed_id == capability.instance for row in config.watch.feeds)
    elif capability.kind is CapabilityKind.incident_feed:
        subject = f"fastlane.feeds[feed_id={capability.instance}]"
        configured = any(row.feed_id == capability.instance for row in config.fastlane.feeds)
    elif capability.kind in _CONFIGURED_SOURCE_KINDS:
        subject = (
            f"operational.sources[capability={capability.kind.value}:{capability.instance or ''}]"
        )
        configured = any(row.capability == capability for row in config.operational.sources)
    else:
        # Delivery has no originating source.  Its non-active modes still use the frozen
        # source-configured-only matrix, so its concrete configuration fact is its exact
        # activation declaration.  Active delivery separately checks recipients and credentials.
        subject = "activation.capabilities[capability=new_flow_delivery:]"
        configured = any(row.capability == capability for row in config.activation.capabilities)
    return _result(
        capability,
        predicate,
        satisfied=configured,
        subject=subject,
        observed="configured" if configured else "not configured",
        observed_at=observed_at,
    )


def _credential_present(
    capability: CapabilityKey,
    credentials: Mapping[str, bool],
    credential_references: Sequence[str] | None,
    *,
    observed_at: datetime,
) -> RequirementPredicateResult:
    predicate = RequirementPredicateKind.credential_present
    references: Sequence[str] | None = credential_references
    if capability.kind is CapabilityKind.new_flow_delivery:
        references = _DELIVERY_CREDENTIAL_REFERENCES
    if references is None:
        return _result(
            capability,
            predicate,
            satisfied=None,
            subject="credential reference",
            observed="unknown",
            observed_at=observed_at,
        )

    normalized = tuple(sorted(set(references)))
    if any(not isinstance(reference, str) or not reference.strip() for reference in normalized):
        raise ValueError("credential references must be non-blank variable names")
    for value in credentials.values():
        if type(value) is not bool:
            raise TypeError("credential presence values must be bool; secret values are forbidden")
    if not normalized:
        return _result(
            capability,
            predicate,
            satisfied=True,
            subject="credential requirement",
            observed="not required",
            observed_at=observed_at,
        )
    satisfied = all(credentials.get(reference, False) for reference in normalized)
    return _result(
        capability,
        predicate,
        satisfied=satisfied,
        subject=",".join(normalized) if normalized else "credential reference",
        observed="set" if satisfied else "unset",
        observed_at=observed_at,
    )


def _recorded_predicate(
    capability: CapabilityKey,
    predicate: RequirementPredicateKind,
    reader: ActivationRequirementReader,
    *,
    observed_at: datetime,
) -> RequirementPredicateResult:
    recorded = reader.latest_requirement_observation(capability, predicate)
    if recorded is None:
        return _result(
            capability,
            predicate,
            satisfied=False,
            subject=f"requirement:{predicate.value}",
            observed="not recorded",
            observed_at=observed_at,
        )
    if recorded.capability != capability or recorded.predicate is not predicate:
        return _result(
            capability,
            predicate,
            satisfied=None,
            subject=f"requirement:{predicate.value}",
            observed="reader returned a mismatched observation",
            observed_at=observed_at,
        )
    if recorded.observed_at > observed_at:
        return _result(
            capability,
            predicate,
            satisfied=False,
            subject=recorded.subject,
            observed="recorded in the future",
            observed_at=recorded.observed_at,
        )
    return recorded


def _execution_receipt_recent(
    capability: CapabilityKey,
    reader: ActivationRequirementReader,
    max_age: timedelta | None,
    *,
    observed_at: datetime,
) -> RequirementPredicateResult:
    predicate = RequirementPredicateKind.execution_receipt_recent
    recorded = reader.latest_requirement_observation(capability, predicate)
    if recorded is None:
        return _result(
            capability,
            predicate,
            satisfied=False,
            subject="execution receipt",
            observed="not recorded",
            observed_at=observed_at,
        )
    if recorded.capability != capability or recorded.predicate is not predicate:
        return _result(
            capability,
            predicate,
            satisfied=None,
            subject="execution receipt",
            observed="reader returned a mismatched observation",
            observed_at=recorded.observed_at,
        )
    if recorded.observed_at > observed_at:
        return _result(
            capability,
            predicate,
            satisfied=False,
            subject=recorded.subject,
            observed="recorded in the future",
            observed_at=recorded.observed_at,
        )
    if max_age is None:
        return _result(
            capability,
            predicate,
            satisfied=None,
            subject=recorded.subject,
            observed="freshness policy unavailable",
            observed_at=recorded.observed_at,
        )
    if max_age < timedelta(0):
        raise ValueError("execution_receipt_max_age cannot be negative")
    if not recorded.inspected and observed_at - recorded.observed_at <= max_age:
        return _result(
            capability,
            predicate,
            satisfied=None,
            subject=recorded.subject,
            observed="receipt outcome uninspected",
            observed_at=recorded.observed_at,
        )
    satisfied = recorded.satisfied is True and observed_at - recorded.observed_at <= max_age
    return _result(
        capability,
        predicate,
        satisfied=satisfied,
        subject=recorded.subject,
        observed="recent" if satisfied else "expired or unsuccessful",
        observed_at=recorded.observed_at,
    )


def _recipient_allowed(
    config: AppConfig,
    capability: CapabilityKey,
    *,
    observed_at: datetime,
) -> RequirementPredicateResult:
    predicate = RequirementPredicateKind.recipient_allowed
    reference = config.fastlane.recipient_allowlist_ref
    recipients = config.delivery.alert_recipient_allowlist
    satisfied = reference == "delivery.alert_recipient_allowlist" and bool(recipients)
    return _result(
        capability,
        predicate,
        satisfied=satisfied,
        subject=reference,
        observed=f"{len(recipients)} configured" if satisfied else "empty",
        observed_at=observed_at,
    )


def _source_use_terms_recorded(
    capability: CapabilityKey,
    reader: ActivationRequirementReader,
    *,
    observed_at: datetime,
) -> RequirementPredicateResult:
    predicate = RequirementPredicateKind.source_use_terms_recorded
    terms = reader.latest_source_use_terms(capability)
    if terms is None:
        return _result(
            capability,
            predicate,
            satisfied=False,
            subject="source use terms",
            observed="not recorded",
            observed_at=observed_at,
        )
    if terms.capability != capability:
        return _result(
            capability,
            predicate,
            satisfied=None,
            subject="source use terms",
            observed="reader returned mismatched terms",
            observed_at=observed_at,
        )
    if terms.recorded_at > observed_at:
        return _result(
            capability,
            predicate,
            satisfied=False,
            subject=terms.terms_ref,
            observed="recorded in the future",
            observed_at=terms.recorded_at,
        )
    return _result(
        capability,
        predicate,
        satisfied=terms.is_affirmative,
        subject=terms.terms_ref,
        observed=(
            f"commercial_basis={terms.commercial_basis.value};"
            f"permitted_uses={len(terms.permitted_uses)}"
        ),
        observed_at=terms.recorded_at,
    )


def evaluate_requirement_predicate(
    config: AppConfig,
    capability: CapabilityKey,
    reader: ActivationRequirementReader,
    predicate: RequirementPredicateKind,
    *,
    credentials: Mapping[str, bool],
    credential_references: Sequence[str] | None = None,
    execution_receipt_max_age: timedelta | None = None,
    clock: Clock,
) -> RequirementPredicateResult:
    """Evaluate one closed-vocabulary requirement without I/O or hidden global state.

    ``credential_references=None`` means the caller could not inspect which variable names the
    capability uses and therefore produces an uninspected result.  An empty sequence explicitly
    records a credential-free source and satisfies the predicate.  Delivery's two fixed SMTP
    variable names are contract-owned and do not use this argument.

    ``execution_receipt_max_age`` is explicit because the contracts do not define a global
    receipt TTL.  A recorded receipt with no supplied policy is unknown, and a receipt exactly
    on the supplied boundary remains recent.
    """

    observed_at = require_aware(clock())
    if execution_receipt_max_age is not None and execution_receipt_max_age < timedelta(0):
        raise ValueError("execution_receipt_max_age cannot be negative")
    if predicate is RequirementPredicateKind.source_configured:
        return _source_configured(config, capability, observed_at=observed_at)
    if predicate is RequirementPredicateKind.credential_present:
        return _credential_present(
            capability,
            credentials,
            credential_references,
            observed_at=observed_at,
        )
    if predicate in _RECORDED_PREDICATES:
        return _recorded_predicate(
            capability,
            predicate,
            reader,
            observed_at=observed_at,
        )
    if predicate is RequirementPredicateKind.execution_receipt_recent:
        return _execution_receipt_recent(
            capability,
            reader,
            execution_receipt_max_age,
            observed_at=observed_at,
        )
    if predicate is RequirementPredicateKind.recipient_allowed:
        return _recipient_allowed(config, capability, observed_at=observed_at)
    if predicate is RequirementPredicateKind.source_use_terms_recorded:
        return _source_use_terms_recorded(capability, reader, observed_at=observed_at)
    raise AssertionError(f"unhandled requirement predicate {predicate.value}")


def evaluate_requirement_predicates(
    config: AppConfig,
    capability: CapabilityKey,
    reader: ActivationRequirementReader,
    *,
    credentials: Mapping[str, bool],
    credential_references: Sequence[str] | None = None,
    execution_receipt_max_age: timedelta | None = None,
    clock: Clock,
    predicates: Sequence[RequirementPredicateKind] | None = None,
) -> tuple[RequirementPredicateResult, ...]:
    """Evaluate the capability's declared-mode matrix row, or an explicitly supplied row."""

    selected = predicates
    if selected is None:
        mode = config.activation.desired_state_for(capability)
        selected = CAPABILITY_REQUIREMENTS[capability.kind][mode]
    observed_at = require_aware(clock())

    def fixed_clock() -> datetime:
        return observed_at

    return tuple(
        evaluate_requirement_predicate(
            config,
            capability,
            reader,
            predicate,
            credentials=credentials,
            credential_references=credential_references,
            execution_receipt_max_age=execution_receipt_max_age,
            clock=fixed_clock,
        )
        for predicate in selected
    )


__all__ = [
    "Clock",
    "evaluate_requirement_predicate",
    "evaluate_requirement_predicates",
]
