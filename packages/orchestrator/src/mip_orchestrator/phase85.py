"""Production composition adapters for scoped Phase 8.5 effects."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from contextlib import contextmanager
from threading import local
from typing import Iterator

from mip_contracts.enums import CapabilityKind, ProductionEffect
from mip_contracts.first_party import (
    CanonicalEventRevision,
    FirstPartySourceRegistration,
    OriginClass,
)
from mip_contracts.source_chassis import EvidenceScope

from .activation import ActivationRefused, CapabilityContext

_UNAUTHORIZED_FINGERPRINT = hashlib.sha256(b"phase85:unauthorized").hexdigest()


class _BoundCapabilityAuthorization:
    """One re-entrant checked authority held through the protected operation."""

    def __init__(self, context: CapabilityContext, effect: ProductionEffect) -> None:
        self.context = context
        self.effect = effect
        self._local = local()

    @contextmanager
    def effect_operation(self) -> Iterator[None]:
        stack = getattr(self._local, "results", [])
        with self.context.checked_effect_operation(self.effect) as result:
            self._local.results = [*stack, result]
            try:
                yield
            finally:
                self._local.results = stack

    def checked(self) -> tuple[bool, str]:
        stack = getattr(self._local, "results", [])
        if stack:
            authorized, _fingerprint = stack[-1]
            if authorized:
                try:
                    return True, self.context.authorized_fingerprint()
                except ActivationRefused:
                    return False, _UNAUTHORIZED_FINGERPRINT
        else:
            with self.effect_operation():
                return self.checked()
        return False, _UNAUTHORIZED_FINGERPRINT


class _SourceEffectAuthorizer(_BoundCapabilityAuthorization):
    def __init__(
        self, context: CapabilityContext, registration: FirstPartySourceRegistration
    ) -> None:
        super().__init__(context, ProductionEffect.score)
        self.registration = registration

    def __call__(self, revision: CanonicalEventRevision) -> tuple[bool, str]:
        provenance = revision.provenance
        if (
            provenance.source_id != self.registration.source_id
            or provenance.evidence_scope is not self.registration.evidence_scope
            or provenance.origin_class is not self.registration.origin_class
            or provenance.evidence_scope is not EvidenceScope.production
            or provenance.origin_class is not OriginClass.live
        ):
            return False, _UNAUTHORIZED_FINGERPRINT
        return self.checked()


class _DeliveryEffectAuthorizer(_BoundCapabilityAuthorization):
    def __call__(self) -> tuple[bool, str]:
        return self.checked()


def capability_effect_authorizer(
    context: CapabilityContext,
    registration: FirstPartySourceRegistration,
) -> Callable[[CanonicalEventRevision], tuple[bool, str]]:
    """Bind score authority to one exact registered production source.

    The returned callable matches ``mip_outcomes.phase85.EffectAuthorizer`` without importing
    that component. A refusal becomes an explicit false safety result so the outcomes engine
    holds the row. Authorized results carry the exact current capability fingerprint.
    """

    if context.capability != registration.capability:
        raise ValueError("Phase 8.5 context and source registration capability must match")

    return _SourceEffectAuthorizer(context, registration)


def capability_delivery_authorizer(
    context: CapabilityContext,
) -> Callable[[], tuple[bool, str]]:
    """Bind delivery to the separate ``new_flow_delivery`` capability."""

    if context.capability.kind is not CapabilityKind.new_flow_delivery:
        raise ValueError("Phase 8.5 delivery requires the new_flow_delivery capability")

    return _DeliveryEffectAuthorizer(context, ProductionEffect.delivery)


__all__ = ["capability_delivery_authorizer", "capability_effect_authorizer"]
