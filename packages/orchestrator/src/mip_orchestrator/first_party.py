"""Production composition for Phase-8.3 canonical materialization and detectors."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any, Iterator

from mip_contracts.config import AppConfig, FirstPartyApplyConfig
from mip_contracts.errors import ConfigError
from mip_contracts.first_party import (
    CanonicalApplyKey,
    DetectorPolicyVersion,
    OriginClass,
    detector_policy_checksum,
)
from mip_contracts.source_chassis import EvidenceScope

from .activation import canonical_config_checksum
from .entrypoints import load_entrypoint

FIRST_PARTY_DSN_ENV_VAR = "MIP_FIRST_PARTY_PG_DSN"


@contextmanager
def first_party_mutation_foundation(foundation: Any) -> Iterator[Any]:
    """Use a distinct same-database writer for durable semantic mutation."""
    target = getattr(foundation.store, "first_party_target_identity", None)
    if not callable(target):
        yield foundation
        return
    dsn = os.getenv(FIRST_PARTY_DSN_ENV_VAR)
    if not dsn:
        raise ConfigError(
            f"canonical source apply requires {FIRST_PARTY_DSN_ENV_VAR}; ordinary "
            "MIP_PG_DSN is intentionally unable to write first-party semantics"
        )
    writer = load_entrypoint("mip_store:open_store")(dsn, migrate=False)
    try:
        if target() != writer.first_party_target_identity():
            raise ConfigError("runtime and first-party writer database targets do not match")
        runtime_posture = foundation.store.first_party_principal_posture()
        writer_posture = writer.first_party_principal_posture()
        if runtime_posture.principal == writer_posture.principal:
            raise ConfigError("runtime and first-party writer principals must be distinct")
        if (
            not runtime_posture.runtime_authority_allowed
            or runtime_posture.first_party_authority_allowed
        ):
            raise ConfigError("MIP_PG_DSN has unsafe first-party mutation authority")
        if (
            not writer_posture.first_party_authority_allowed
            or writer_posture.runtime_authority_allowed
        ):
            raise ConfigError(
                "MIP_FIRST_PARTY_PG_DSN lacks isolated first-party mutation authority"
            )
        writer.require_first_party_mutation_authority()
        yield replace(foundation, store=writer)
    finally:
        writer.close()


def build_first_party_policy(config: AppConfig) -> DetectorPolicyVersion:
    """Build the exact configured policy, bound to the full reviewed config document."""
    policy_config = config.first_party
    if not policy_config.rules or policy_config.policy_created_at is None:
        raise ValueError(
            "first_party rules and policy_created_at must be configured before source apply"
        )
    policy = DetectorPolicyVersion(
        version=policy_config.policy_version,
        policy_checksum="0" * 64,
        applied_config_checksum=canonical_config_checksum(config),
        rules=policy_config.rules,
        stronger_entry_order=policy_config.stronger_entry_order,
        created_at=policy_config.policy_created_at,
    )
    return policy.model_copy(update={"policy_checksum": detector_policy_checksum(policy)})


class FirstPartySourceService:
    """Non-test application seam joining materialization, detection, and activation."""

    def __init__(self, foundation: Any) -> None:
        self.foundation = foundation
        self.store = foundation.store

    def apply(self, request: FirstPartyApplyConfig):
        with first_party_mutation_foundation(self.foundation) as foundation:
            return self._apply(foundation, request)

    def _apply(self, foundation: Any, request: FirstPartyApplyConfig):
        store = foundation.store
        binding = store.canonical_binding(request.binding_id)
        if binding is None:
            raise ValueError("unknown canonical binding")
        registration = store.first_party_source(binding.source_id, binding.evidence_scope)
        if registration is None:
            raise ValueError("canonical source registration is absent")
        policy = build_first_party_policy(foundation.config)
        configured_persist = getattr(store, "persist_configured_detector_policy", None)
        if callable(configured_persist):
            configured_persist(
                policy,
                foundation.config.model_dump(mode="json", exclude_none=False),
            )
        else:
            store.persist_detector_policy(policy)
        engine = load_entrypoint("mip_entry.first_party:FirstPartyDetectorEngine")(policy)

        def decide(revisions, cutoff, provisional_households):
            subjects = {
                str(value)
                for revision in revisions
                for field in (
                    "subject_node_id",
                    "purchaser_subject_node_id",
                    "beneficiary_subject_node_id",
                    "booker_subject_node_id",
                )
                if (value := getattr(revision.body, field, None))
            }
            prior = tuple(
                row for subject in sorted(subjects) for row in store.detector_decisions_for(subject)
            )
            production = bool(revisions) and all(
                row.provenance.evidence_scope is EvidenceScope.production
                and row.provenance.origin_class is OriginClass.live
                for row in revisions
            )
            return engine.evaluate(
                revisions,
                cutoff=cutoff,
                decided_at=datetime.now(tz=cutoff.tzinfo),
                prior_decisions=prior,
                provisional_households=provisional_households,
                admit_production=production,
            )

        materializer = load_entrypoint("mip_ingest.first_party:CanonicalFirstPartyMaterializer")(
            store
        )
        return materializer.apply(
            replay_id=request.replay_id,
            binding_id=request.binding_id,
            origin_class=OriginClass(request.origin_class),
            effective_cutoff=request.effective_cutoff,
            decision_builder=decide,
            activation_context=foundation.capability_context(registration.capability),
        )

    def status(self, request: FirstPartyApplyConfig):
        binding = self.store.canonical_binding(request.binding_id)
        if binding is None:
            return None
        return self.store.canonical_apply(
            CanonicalApplyKey(
                replay_id=request.replay_id,
                binding_id=request.binding_id,
                binding_checksum=binding.binding_checksum,
                canonical_schema_version=binding.canonical_schema_version,
                effective_cutoff=request.effective_cutoff,
                origin_class=OriginClass(request.origin_class),
            )
        )


__all__ = [
    "FIRST_PARTY_DSN_ENV_VAR",
    "FirstPartySourceService",
    "build_first_party_policy",
    "first_party_mutation_foundation",
]
