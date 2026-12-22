"""Phase 8.1 activation policy and capability-scoped production-effect ports.

This module is deliberately pure over a checked :class:`AppConfig` and injected dependency
metadata. It never resolves entry points, reads secrets, checks the environment, or contacts a
source. The capability fingerprint inventory is fixed here:

===================  ===============================================================  ===============================  =========================
kind                 ``config_subtree`` inputs                                        ``credential_ref``               version inputs
===================  ===============================================================  ===============================  =========================
watch_feed:<id>      exact feed; anchor/R4 days; research entry point; monitor config  injected provider variable name  route policy
incident_feed:<id>   exact ``fastlane.feeds`` row; poll/radius/recipient reference    injected provider variable name  none
new_flow_delivery    alert allowlist; all four ``delivery.email`` fields              SMTP user and password names     sorted recipient set
patron_crm           associated cadence rows and binding IDs; operational rows        injected source variable name    identity map and schema
retail_ticketing        associated cadence rows and binding IDs; operational rows        injected source variable name    identity map and schema
pms                  associated cadence rows and binding IDs; operational rows        injected source variable name    identity map and schema
access_rfid           RFID TTL and the five co-presence knobs; matching operational     injected source variable name    identity map and schema
paid_vendor:<id>     matching operational rows                                        injected vendor variable name    source contract
===================  ===============================================================  ===============================  =========================

Exact config paths in the table (``<id>`` is the capability instance):

* watch_feed: ``watch.feeds[feed_id=<id>]``, ``watch.anchor_reconfirm_days``,
  ``watch.r4_ttl_days``, ``watch.research_pass_entrypoint``; and ``watch.monitor`` only
  when the exact feed uses the ``monitor:`` scheme.
* incident_feed: ``fastlane.feeds[feed_id=<id>]``, ``fastlane.poll_interval_seconds``,
  ``fastlane.incident_location_distance_meters``, ``fastlane.recipient_allowlist_ref``.
* new_flow_delivery: ``delivery.alert_recipient_allowlist``, ``delivery.email.host``,
  ``delivery.email.port``, ``delivery.email.from_address``, ``delivery.email.recipient``.
* patron_crm, retail_ticketing, pms: ``first_party.cadence_applies`` filtered by the injected
  binding IDs for that capability, and ``operational.sources[capability=<key>]``.
* access_rfid: ``graph.ttl_days[rfid_copresence]``, ``graph.copresence_window_seconds``,
  ``graph.copresence_min_distinct_days``, ``graph.copresence_min_lift``,
  ``graph.copresence_cross_season_multiplier``, ``graph.transferable_media_markers``,
  and ``operational.sources[capability=access_rfid]``.
* paid_vendor: ``operational.sources[capability=paid_vendor:<id>]``.
* score-owning source capabilities: ``runtime.phase85_effect_authorizer``.
* new_flow_delivery: ``runtime.phase85_delivery_authorizer``.
* all eight kinds: ``activation.capabilities[capability=<key>]``.

Every row also includes its exact ``activation.capabilities`` declaration. The first-party
cadence schema has no capability discriminator, so injected binding IDs scope its rows using the
existing canonical-binding-to-source-registration relationship; missing association metadata is
an explicit absent input. Credential names and recorded versions are supplied via
:class:`CapabilityFingerprintVersions` because neither routing nor operational config stores
those facts. Credential values cannot enter this API: callers provide only a name-to-presence
map. New Phase-8 flows opt into these ports explicitly; established MVP composition is unchanged.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, TypeVar, cast

from mip_contracts.activation import (
    ABSENT_FINGERPRINT_INPUT_DIGEST,
    CAPABILITY_PRODUCTION_EFFECTS,
    CAPABILITY_REQUIREMENTS,
    CAPABILITY_STATE_TRANSITIONS,
    REQUIRED_ACTIVATION_GATES,
    ActivationGateEvidence,
    ActivationTransition,
    ActivationTransitionRequest,
    CapabilityEffects,
    CapabilityFingerprint,
    CapabilityKey,
    CapabilityReadiness,
    CapabilityStatus,
    FingerprintInput,
    GateReadiness,
    ReadinessReport,
    RequirementPredicateResult,
    capability_fingerprint_digest,
)
from mip_contracts.config import AppConfig
from mip_contracts.enums import (
    ActivationGateKind,
    ActivationState,
    CapabilityKind,
    CapabilityState,
    FingerprintInputKind,
    ProductionEffect,
    RequirementPredicateKind,
    SourceStaleness,
    TransitionTrigger,
)
from mip_contracts.errors import ConfigError
from mip_contracts.feed_parsing import FeedUnavailable
from mip_contracts.graph_core import GraphSignalKind
from mip_contracts.store import (
    ActivationReader,
    ActivationRequirementReader,
    ActivationRequirementStore,
    ActivationStore,
)

from .activation_predicates import (
    evaluate_requirement_predicate,
    evaluate_requirement_predicates,
)

T = TypeVar("T")
CAPABILITY_CONTEXT_MAX_AGE = timedelta(minutes=5)


class ActivationRefused(ConfigError):
    """The reviewed activation state does not authorize the requested operation."""


class _Clock(Protocol):
    def __call__(self) -> datetime: ...


def inspect_credential_presence(
    references: tuple[str, ...] | None,
    inspector: Callable[[str], str | None],
) -> dict[str, bool]:
    """Inspect only exact dependency names and retain presence booleans, never values."""

    return {reference: bool(inspector(reference)) for reference in references or ()}


@dataclass(frozen=True)
class CapabilityHealth:
    """Already-observed source health supplied to the zero-probe readiness projection."""

    last_success_ref: str | None = None
    last_success_at: datetime | None = None
    staleness: SourceStaleness = SourceStaleness.unknown


@dataclass(frozen=True)
class CapabilityFingerprintVersions:
    """Non-config dependency references recorded for one capability.

    ``credential_reference`` is the name of a credential variable, never its value. The other
    fields are immutable version/reference strings read by later slices from their durable
    contract records and injected here. Empty strings and irrelevant populated fields are
    rejected so the mapping remains an auditable seam rather than an untyped evidence bag.
    """

    credential_reference: str | None = None
    route_policy_version: str | None = None
    identity_map_version: str | None = None
    schema_version: str | None = None
    source_contract_ref: str | None = None
    first_party_binding_ids: tuple[str, ...] | None = None
    phase85_effect_authorizer: str | None = None
    phase85_delivery_authorizer: str | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("credential_reference", self.credential_reference),
            ("route_policy_version", self.route_policy_version),
            ("identity_map_version", self.identity_map_version),
            ("schema_version", self.schema_version),
            ("source_contract_ref", self.source_contract_ref),
            ("phase85_effect_authorizer", self.phase85_effect_authorizer),
            ("phase85_delivery_authorizer", self.phase85_delivery_authorizer),
        ):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{name} must be a non-blank string when present")
        if self.first_party_binding_ids is not None:
            if not isinstance(self.first_party_binding_ids, tuple):
                raise TypeError("first_party_binding_ids must be an immutable tuple")
            if any(
                not isinstance(binding_id, str) or not binding_id.strip()
                for binding_id in self.first_party_binding_ids
            ):
                raise ValueError("first_party_binding_ids must contain only non-blank strings")
            if len(self.first_party_binding_ids) != len(set(self.first_party_binding_ids)):
                raise ValueError("first_party_binding_ids must be unique")


@dataclass(frozen=True)
class CapabilityDependencies:
    """Canonical, non-secret dependency metadata used by predicates and fingerprints."""

    versions: CapabilityFingerprintVersions = CapabilityFingerprintVersions()
    credential_references: tuple[str, ...] | None = None


def _latest_observed_value(
    reader: ActivationRequirementReader,
    capability: CapabilityKey,
    predicate: Any,
    *,
    now: datetime,
) -> str | None:
    latest = getattr(reader, "latest_requirement_observation", None)
    if not callable(latest):
        return None
    row = latest(capability, predicate)
    if (
        row is None
        or row.inspected is not True
        or row.satisfied is not True
        or row.observed_at > now
    ):
        return None
    return row.observed


def capability_dependencies(
    config: AppConfig,
    reader: Any,
    capability: CapabilityKey,
    *,
    now: datetime | None = None,
) -> CapabilityDependencies:
    """Resolve metadata from exact stored facts and canonical binding joins.

    First-party binding ids are selected only from configured cadence rows whose exact
    binding -> source registration join names ``capability``.  A source scope is never guessed,
    and unrelated cadence rows cannot enter another capability's fingerprint.
    """

    from mip_contracts.enums import RequirementPredicateKind

    observed_at = now or datetime.now(tz=UTC)
    latest_terms = getattr(reader, "latest_source_use_terms", None)
    terms = latest_terms(capability) if callable(latest_terms) else None
    if terms is not None and terms.recorded_at > observed_at:
        terms = None
    credential_references: tuple[str, ...] | None = None
    if capability.kind is CapabilityKind.new_flow_delivery:
        credential_references = ("MIP_SMTP_PASSWORD", "MIP_SMTP_USER")
    elif terms is not None:
        credential_references = (
            (terms.credential_reference,) if terms.credential_reference is not None else ()
        )
    else:
        latest_observation = getattr(reader, "latest_requirement_observation", None)
        credential_observation = (
            latest_observation(capability, RequirementPredicateKind.credential_present)
            if callable(latest_observation)
            else None
        )
        if (
            credential_observation is not None
            and credential_observation.inspected is True
            and credential_observation.satisfied is True
            and credential_observation.observed_at <= observed_at
        ):
            if credential_observation.observed == "not required":
                credential_references = ()
            else:
                references = tuple(
                    sorted(
                        value.strip()
                        for value in credential_observation.subject.split(",")
                        if value.strip()
                    )
                )
                credential_references = references or None

    binding_ids: tuple[str, ...] | None = None
    schema_versions: list[str] = []
    if capability.kind in _FIRST_PARTY_KINDS:
        selected: list[str] = []
        canonical_binding = getattr(reader, "canonical_binding", None)
        first_party_source = getattr(reader, "first_party_source", None)
        if callable(canonical_binding) and callable(first_party_source):
            for cadence_row in config.first_party.cadence_applies:
                binding = canonical_binding(cadence_row.binding_id)
                if binding is None:
                    continue
                registration = first_party_source(binding.source_id, binding.evidence_scope)
                if registration is None or registration.capability != capability:
                    continue
                selected.append(binding.binding_id)
                schema_versions.append(binding.canonical_schema_version)
        binding_ids = tuple(sorted(set(selected))) if selected else None

    schema_version = _latest_observed_value(
        reader,
        capability,
        RequirementPredicateKind.schema_version_supported,
        now=observed_at,
    )
    if schema_versions:
        schema_version = json.dumps(sorted(set(schema_versions)), separators=(",", ":"))
    identity_map_version = _latest_observed_value(
        reader,
        capability,
        RequirementPredicateKind.identity_map_available,
        now=observed_at,
    )
    source_contract_ref = _latest_observed_value(
        reader,
        capability,
        RequirementPredicateKind.source_contract_recorded,
        now=observed_at,
    )

    versions = CapabilityFingerprintVersions(
        credential_reference=(
            credential_references[0]
            if credential_references is not None and len(credential_references) == 1
            else None
        ),
        identity_map_version=(
            identity_map_version if capability.kind in _FIRST_PARTY_KINDS else None
        ),
        schema_version=(schema_version if capability.kind in _FIRST_PARTY_KINDS else None),
        source_contract_ref=(
            source_contract_ref if capability.kind is CapabilityKind.paid_vendor else None
        ),
        first_party_binding_ids=binding_ids,
    )
    return CapabilityDependencies(
        versions=versions,
        credential_references=credential_references,
    )


_FIRST_PARTY_KINDS = frozenset(
    {CapabilityKind.patron_crm, CapabilityKind.retail_ticketing, CapabilityKind.pms}
)


def _canonical_value_digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _fingerprint_input(
    name: str,
    kind: FingerprintInputKind,
    value: Any | None,
) -> FingerprintInput:
    if value is None:
        return FingerprintInput(
            name=name,
            kind=kind,
            value_digest=ABSENT_FINGERPRINT_INPUT_DIGEST,
            present=False,
        )
    return FingerprintInput(
        name=name,
        kind=kind,
        value_digest=_canonical_value_digest(value),
        present=True,
    )


def _credential_input(
    reference: str | None,
    credentials: Mapping[str, bool],
) -> FingerprintInput:
    if reference is None:
        return _fingerprint_input("credential:reference", FingerprintInputKind.credential_ref, None)
    present = credentials.get(reference, False)
    if type(present) is not bool:
        raise TypeError("credential presence values must be bool; secret values are forbidden")
    if not present:
        return _fingerprint_input(
            f"credential:{reference}", FingerprintInputKind.credential_ref, None
        )
    return _fingerprint_input(
        f"credential:{reference}", FingerprintInputKind.credential_ref, reference
    )


def _activation_input(config: AppConfig, capability: CapabilityKey) -> FingerprintInput:
    declaration = next(
        (row for row in config.activation.capabilities if row.capability == capability),
        None,
    )
    value = declaration.model_dump(mode="json") if declaration is not None else None
    return _fingerprint_input(
        f"activation.capabilities[capability={capability.kind.value}:{capability.instance or ''}]",
        FingerprintInputKind.config_subtree,
        value,
    )


def _operational_input(config: AppConfig, capability: CapabilityKey) -> FingerprintInput:
    rows = sorted(
        (
            row.model_dump(mode="json")
            for row in config.operational.sources
            if row.capability == capability
        ),
        key=lambda row: (row["source_id"], row["evidence_scope"]),
    )
    return _fingerprint_input(
        f"operational.sources[capability={capability.kind.value}:{capability.instance or ''}]",
        FingerprintInputKind.config_subtree,
        rows or None,
    )


def _version_input(name: str, kind: FingerprintInputKind, value: str | None) -> FingerprintInput:
    return _fingerprint_input(name, kind, value)


def _validate_version_fields(kind: CapabilityKind, metadata: CapabilityFingerprintVersions) -> None:
    populated = {
        name
        for name, value in (
            ("credential_reference", metadata.credential_reference),
            ("route_policy_version", metadata.route_policy_version),
            ("identity_map_version", metadata.identity_map_version),
            ("schema_version", metadata.schema_version),
            ("source_contract_ref", metadata.source_contract_ref),
            ("first_party_binding_ids", metadata.first_party_binding_ids),
            ("phase85_effect_authorizer", metadata.phase85_effect_authorizer),
            ("phase85_delivery_authorizer", metadata.phase85_delivery_authorizer),
        )
        if value is not None
    }
    allowed = {
        CapabilityKind.watch_feed: {
            "credential_reference",
            "route_policy_version",
            "phase85_effect_authorizer",
        },
        CapabilityKind.incident_feed: {"credential_reference"},
        CapabilityKind.new_flow_delivery: {"phase85_delivery_authorizer"},
        CapabilityKind.patron_crm: {
            "credential_reference",
            "identity_map_version",
            "schema_version",
            "first_party_binding_ids",
            "phase85_effect_authorizer",
        },
        CapabilityKind.retail_ticketing: {
            "credential_reference",
            "identity_map_version",
            "schema_version",
            "first_party_binding_ids",
            "phase85_effect_authorizer",
        },
        CapabilityKind.pms: {
            "credential_reference",
            "identity_map_version",
            "schema_version",
            "first_party_binding_ids",
            "phase85_effect_authorizer",
        },
        CapabilityKind.access_rfid: {
            "credential_reference",
            "identity_map_version",
            "schema_version",
            "phase85_effect_authorizer",
        },
        CapabilityKind.paid_vendor: {
            "credential_reference",
            "source_contract_ref",
            "phase85_effect_authorizer",
        },
    }[kind]
    unexpected = populated - allowed
    if unexpected:
        raise ValueError(
            f"{kind.value} fingerprint metadata has irrelevant field(s): "
            + ", ".join(sorted(unexpected))
        )


def capability_fingerprint(
    config: AppConfig,
    capability: CapabilityKey,
    *,
    credentials: Mapping[str, bool],
    versions: Mapping[CapabilityKey, CapabilityFingerprintVersions],
) -> CapabilityFingerprint:
    """Resolve the sorted, capability-scoped dependency identity without external I/O."""

    metadata = versions.get(capability, CapabilityFingerprintVersions())
    if not isinstance(metadata, CapabilityFingerprintVersions):
        raise TypeError("versions values must be CapabilityFingerprintVersions")
    _validate_version_fields(capability.kind, metadata)

    inputs = [_activation_input(config, capability)]
    kind = capability.kind
    if kind is CapabilityKind.watch_feed:
        watch_feed = next(
            (row for row in config.watch.feeds if row.feed_id == capability.instance), None
        )
        inputs.extend(
            (
                _fingerprint_input(
                    f"watch.feeds[feed_id={capability.instance}]",
                    FingerprintInputKind.config_subtree,
                    watch_feed.model_dump(mode="json") if watch_feed is not None else None,
                ),
                _fingerprint_input(
                    "watch.anchor_reconfirm_days",
                    FingerprintInputKind.config_subtree,
                    config.watch.anchor_reconfirm_days,
                ),
                _fingerprint_input(
                    "watch.r4_ttl_days",
                    FingerprintInputKind.config_subtree,
                    config.watch.r4_ttl_days,
                ),
                _fingerprint_input(
                    "watch.research_pass_entrypoint",
                    FingerprintInputKind.config_subtree,
                    config.watch.research_pass_entrypoint,
                ),
                _credential_input(metadata.credential_reference, credentials),
                _version_input(
                    "route_policy_version",
                    FingerprintInputKind.route_policy_version,
                    metadata.route_policy_version,
                ),
            )
        )
        if watch_feed is not None and watch_feed.url.casefold().startswith("monitor:"):
            inputs.append(
                _fingerprint_input(
                    "watch.monitor",
                    FingerprintInputKind.config_subtree,
                    config.watch.monitor.model_dump(mode="json"),
                )
            )
    elif kind is CapabilityKind.incident_feed:
        incident_feed = next(
            (row for row in config.fastlane.feeds if row.feed_id == capability.instance), None
        )
        inputs.extend(
            (
                _fingerprint_input(
                    f"fastlane.feeds[feed_id={capability.instance}]",
                    FingerprintInputKind.config_subtree,
                    incident_feed.model_dump(mode="json") if incident_feed is not None else None,
                ),
                _fingerprint_input(
                    "fastlane.poll_interval_seconds",
                    FingerprintInputKind.config_subtree,
                    config.fastlane.poll_interval_seconds,
                ),
                _fingerprint_input(
                    "fastlane.incident_location_distance_meters",
                    FingerprintInputKind.config_subtree,
                    float(config.fastlane.incident_location_distance_meters),
                ),
                _fingerprint_input(
                    "fastlane.recipient_allowlist_ref",
                    FingerprintInputKind.config_subtree,
                    config.fastlane.recipient_allowlist_ref,
                ),
                _credential_input(metadata.credential_reference, credentials),
            )
        )
    elif kind is CapabilityKind.new_flow_delivery:
        recipients = sorted(config.delivery.alert_recipient_allowlist)
        inputs.extend(
            (
                _fingerprint_input(
                    "delivery.alert_recipient_allowlist",
                    FingerprintInputKind.config_subtree,
                    recipients,
                ),
                _fingerprint_input(
                    "delivery.email.host",
                    FingerprintInputKind.config_subtree,
                    config.delivery.email.host,
                ),
                _fingerprint_input(
                    "delivery.email.port",
                    FingerprintInputKind.config_subtree,
                    config.delivery.email.port,
                ),
                _fingerprint_input(
                    "delivery.email.from_address",
                    FingerprintInputKind.config_subtree,
                    config.delivery.email.from_address,
                ),
                _fingerprint_input(
                    "delivery.email.recipient",
                    FingerprintInputKind.config_subtree,
                    config.delivery.email.recipient,
                ),
                _credential_input("MIP_SMTP_USER", credentials),
                _credential_input("MIP_SMTP_PASSWORD", credentials),
                _fingerprint_input(
                    "delivery.alert_recipient_allowlist.sorted",
                    FingerprintInputKind.recipient_set,
                    recipients,
                ),
            )
        )
    elif kind in _FIRST_PARTY_KINDS:
        binding_ids = metadata.first_party_binding_ids
        cadence = None
        if binding_ids is not None:
            selected = sorted(
                (
                    row.model_dump(mode="json")
                    for row in config.first_party.cadence_applies
                    if row.binding_id in binding_ids
                ),
                key=lambda row: (
                    row["replay_id"],
                    row["binding_id"],
                    row["origin_class"],
                    row["effective_cutoff"],
                ),
            )
            cadence = {"binding_ids": sorted(binding_ids), "rows": selected}
        inputs.extend(
            (
                _fingerprint_input(
                    f"first_party.cadence_applies[capability={kind.value}]",
                    FingerprintInputKind.config_subtree,
                    cadence,
                ),
                _operational_input(config, capability),
                _credential_input(metadata.credential_reference, credentials),
                _version_input(
                    "identity_map_version",
                    FingerprintInputKind.identity_map_version,
                    metadata.identity_map_version,
                ),
                _version_input(
                    "schema_version",
                    FingerprintInputKind.schema_version,
                    metadata.schema_version,
                ),
            )
        )
    elif kind is CapabilityKind.access_rfid:
        inputs.extend(
            (
                _fingerprint_input(
                    "graph.ttl_days[rfid_copresence]",
                    FingerprintInputKind.config_subtree,
                    config.graph.ttl_days[GraphSignalKind.rfid_copresence],
                ),
                _fingerprint_input(
                    "graph.copresence_window_seconds",
                    FingerprintInputKind.config_subtree,
                    config.graph.copresence_window_seconds,
                ),
                _fingerprint_input(
                    "graph.copresence_min_distinct_days",
                    FingerprintInputKind.config_subtree,
                    config.graph.copresence_min_distinct_days,
                ),
                _fingerprint_input(
                    "graph.copresence_min_lift",
                    FingerprintInputKind.config_subtree,
                    config.graph.copresence_min_lift,
                ),
                _fingerprint_input(
                    "graph.copresence_cross_season_multiplier",
                    FingerprintInputKind.config_subtree,
                    config.graph.copresence_cross_season_multiplier,
                ),
                _fingerprint_input(
                    "graph.transferable_media_markers",
                    FingerprintInputKind.config_subtree,
                    sorted(config.graph.transferable_media_markers),
                ),
                _operational_input(config, capability),
                _credential_input(metadata.credential_reference, credentials),
                _version_input(
                    "identity_map_version",
                    FingerprintInputKind.identity_map_version,
                    metadata.identity_map_version,
                ),
                _version_input(
                    "schema_version",
                    FingerprintInputKind.schema_version,
                    metadata.schema_version,
                ),
            )
        )
    elif kind is CapabilityKind.paid_vendor:
        inputs.extend(
            (
                _operational_input(config, capability),
                _credential_input(metadata.credential_reference, credentials),
                _version_input(
                    "source_contract_ref",
                    FingerprintInputKind.source_contract_ref,
                    metadata.source_contract_ref,
                ),
            )
        )
    else:  # pragma: no cover - closed CapabilityKind exhaustiveness guard
        raise ValueError(f"unsupported capability kind {kind.value}")

    effects = CAPABILITY_PRODUCTION_EFFECTS[capability.kind]
    if ProductionEffect.score in effects:
        inputs.append(
            _fingerprint_input(
                "runtime.phase85_effect_authorizer",
                FingerprintInputKind.config_subtree,
                metadata.phase85_effect_authorizer,
            )
        )
    if ProductionEffect.delivery in effects:
        inputs.append(
            _fingerprint_input(
                "runtime.phase85_delivery_authorizer",
                FingerprintInputKind.config_subtree,
                metadata.phase85_delivery_authorizer,
            )
        )

    ordered = tuple(sorted(inputs, key=lambda item: item.name))
    return CapabilityFingerprint(
        capability=capability,
        inputs=ordered,
        digest=capability_fingerprint_digest(ordered),
    )


def _declared_capability(config: AppConfig, capability: CapabilityKey) -> Any | None:
    return next(
        (row for row in config.activation.capabilities if row.capability == capability),
        None,
    )


def _observed_state(
    config: AppConfig,
    capability: CapabilityKey,
    transition: ActivationTransition | None,
) -> CapabilityState:
    declaration = _declared_capability(config, capability)
    if declaration is None:
        return CapabilityState.unconfigured
    if declaration.desired_state is ActivationState.disabled:
        return CapabilityState.disabled
    if transition is None or transition.observed_state is None:
        return CapabilityState.pending
    return transition.observed_state


def _receipt_streaks(
    reader: ActivationReader, capability: CapabilityKey, *, now: datetime
) -> tuple[int, int]:
    from mip_contracts.enums import RequirementPredicateKind

    observations = getattr(reader, "requirement_observations", lambda _capability: ())(capability)
    receipts = sorted(
        (
            row
            for row in observations
            if row.predicate is RequirementPredicateKind.execution_receipt_recent
            and row.inspected
            and row.observed_at <= now
        ),
        key=lambda row: row.observed_at,
    )
    failures = 0
    successes = 0
    for row in reversed(receipts):
        if row.satisfied is False and successes == 0:
            failures += 1
        elif row.satisfied is True and failures == 0:
            successes += 1
        else:
            break
    return failures, successes


def evaluate_capability(
    config: AppConfig,
    reader: ActivationReader,
    capability: CapabilityKey,
    *,
    predicates: tuple[RequirementPredicateResult, ...],
    fingerprint: CapabilityFingerprint,
    now: datetime,
) -> CapabilityStatus:
    """Evaluate one capability from checked dependencies and recorded facts, without mutation."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("capability evaluation time must be timezone-aware")
    if fingerprint.capability != capability:
        raise ValueError("capability fingerprint belongs to another capability")
    declaration = _declared_capability(config, capability)
    if declaration is None:
        return CapabilityStatus(
            capability=capability,
            state=CapabilityState.unconfigured,
            reasons=("capability instance is not declared",),
        )

    required = CAPABILITY_REQUIREMENTS[capability.kind][declaration.desired_state]
    by_kind = {row.predicate: row for row in predicates}
    selected = tuple(by_kind[kind] for kind in required if kind in by_kind)
    if tuple(row.predicate for row in selected) != required:
        missing = [kind.value for kind in required if kind not in by_kind]
        raise ValueError("predicate evaluation is incomplete: " + ", ".join(missing))
    unsatisfied = tuple(row.predicate for row in selected if row.satisfied is not True)
    failures, successes = _receipt_streaks(reader, capability, now=now)
    transition = reader.latest_activation_transition(capability)
    current = _observed_state(config, capability, transition)
    fingerprint_changed = (
        transition is not None and transition.capability_fingerprint != fingerprint.digest
    )

    reasons = [
        f"predicate {row.predicate.value} is not satisfied: {row.observed}"
        for row in selected
        if row.satisfied is not True
    ]
    if fingerprint_changed:
        assert transition is not None
        previous = transition.capability_fingerprint or "absent"
        reasons.append(f"capability fingerprint changed from {previous} to {fingerprint.digest}")

    if declaration.desired_state is ActivationState.disabled:
        state = CapabilityState.disabled
    elif (
        current is CapabilityState.active
        and failures >= declaration.failure_policy.consecutive_failure_threshold
    ):
        state = CapabilityState.degraded
        reasons.append(f"{failures} consecutive recorded failures")
    elif unsatisfied:
        state = (
            CapabilityState.suspended
            if current
            in {CapabilityState.active, CapabilityState.suspended, CapabilityState.degraded}
            else CapabilityState.pending
        )
    elif fingerprint_changed and current in {
        CapabilityState.active,
        CapabilityState.suspended,
        CapabilityState.degraded,
    }:
        state = CapabilityState.suspended
    elif (
        current is CapabilityState.degraded
        and successes < declaration.failure_policy.consecutive_success_threshold
    ):
        state = CapabilityState.degraded
        reasons.append("recorded recovery threshold has not been reached")
    else:
        state = CapabilityState.active

    return CapabilityStatus(
        capability=capability,
        declared_mode=declaration.desired_state,
        state=state,
        fingerprint=fingerprint,
        predicates=selected,
        unsatisfied_predicates=unsatisfied,
        consecutive_failures=failures,
        consecutive_successes=successes,
        ready=state is CapabilityState.active,
        reasons=tuple(reasons),
    )


def _transition_trigger(prior: CapabilityState, target: CapabilityState) -> TransitionTrigger:
    if target in {CapabilityState.disabled, CapabilityState.unconfigured} or prior in {
        CapabilityState.disabled,
        CapabilityState.unconfigured,
    }:
        return TransitionTrigger.config
    if target is CapabilityState.degraded:
        return TransitionTrigger.failure
    if prior is CapabilityState.degraded and target is CapabilityState.active:
        return TransitionTrigger.recovery
    return TransitionTrigger.requirement


def reconcile_capability(
    config: AppConfig,
    store: ActivationStore,
    capability: CapabilityKey,
    *,
    credentials: Mapping[str, bool],
    versions: Mapping[CapabilityKey, CapabilityFingerprintVersions] | None = None,
    credential_references: tuple[str, ...] | None = None,
    now: datetime,
    actor: str = "activation-reconciler",
    dependency_reader: ActivationRequirementReader | None = None,
) -> CapabilityStatus:
    """Persist current predicate observations and one compare-and-append state change."""

    requirement_store = cast(ActivationRequirementStore, store)
    dependencies = capability_dependencies(
        config, dependency_reader or requirement_store, capability, now=now
    )
    version_map = versions or {capability: dependencies.versions}
    if credential_references is None:
        credential_references = dependencies.credential_references
    fingerprint = capability_fingerprint(
        config, capability, credentials=credentials, versions=version_map
    )
    evaluated_predicates = evaluate_requirement_predicates(
        config,
        capability,
        requirement_store,
        credentials=credentials,
        credential_references=credential_references,
        clock=lambda: now,
    )
    predicates = evaluated_predicates
    with _activation_operation(store, capability):
        append_observation = getattr(store, "append_requirement_observation", None)
        if append_observation is None:
            raise ActivationRefused("activation store lacks requirement observation writes")
        for result in predicates:
            append_observation(result)
        status = evaluate_capability(
            config,
            store,
            capability,
            predicates=predicates,
            fingerprint=fingerprint,
            now=now,
        )
        latest = store.latest_activation_transition(capability)
        prior_observed = _observed_state(config, capability, latest)
        fingerprint_current = (
            latest is not None and latest.capability_fingerprint == fingerprint.digest
        )
        if status.state is prior_observed and fingerprint_current:
            return status

        prior_mode = latest.new_state if latest is not None else ActivationState.disabled
        declaration = _declared_capability(config, capability)
        target_mode = (
            declaration.desired_state if declaration is not None else ActivationState.disabled
        )
        trigger = _transition_trigger(prior_observed, status.state)
        request = ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=prior_mode,
            new_state=target_mode,
            actor=actor,
            evidence_ref=f"automatic:{trigger.value}:{now.isoformat()}",
            config_checksum=canonical_config_checksum(config),
            capability_fingerprint=fingerprint.digest,
            trigger=trigger,
            observed_state=status.state,
        )
        ActivationTransitionService(
            config,
            store,
            predicates=predicates,
            fingerprint=fingerprint,
            now=now,
        ).apply(request)
        return status


@dataclass(frozen=True)
class _Evaluation:
    capability: CapabilityKey
    desired_state: ActivationState
    applied_state: ActivationState
    config_checksum: str
    transition: ActivationTransition | None
    evidence: tuple[ActivationGateEvidence | None, ...]
    gate_rows: tuple[GateReadiness, ...]
    missing_gates: tuple[ActivationGateKind, ...]
    capability_configured: bool
    config_applied: bool
    effects: frozenset[ProductionEffect]
    ready: bool
    reasons: tuple[str, ...]
    status: CapabilityStatus

    @property
    def token(self) -> tuple[str, str | None, tuple[str | None, ...]]:
        return (
            self.status.fingerprint.digest
            if self.status.fingerprint is not None
            else "unconfigured",
            self.transition.transition_id if self.transition is not None else None,
            tuple(
                hashlib.sha256(
                    json.dumps(
                        row.model_dump(mode="json", exclude={"observed_at"}),
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                for row in self.status.predicates
            ),
        )


def canonical_config_json(config: AppConfig) -> str:
    """Return the frozen compact, key-sorted materialization used for activation review."""

    return json.dumps(
        config.model_dump(mode="json", exclude_none=False),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def canonical_config_checksum(config: AppConfig) -> str:
    """SHA-256 of :func:`canonical_config_json`, independent of YAML spelling/order."""

    return hashlib.sha256(canonical_config_json(config).encode("utf-8")).hexdigest()


def _evaluate(
    config: AppConfig,
    reader: ActivationReader,
    capability: CapabilityKey,
    *,
    credentials: Mapping[str, bool] | None = None,
    versions: Mapping[CapabilityKey, CapabilityFingerprintVersions] | None = None,
    credential_references: tuple[str, ...] | None = None,
    now: datetime | None = None,
) -> _Evaluation:
    checksum = canonical_config_checksum(config)
    desired = config.activation.desired_state_for(capability)
    transition = reader.latest_activation_transition(capability)
    applied = transition.new_state if transition is not None else ActivationState.disabled
    dependency_reader = cast(ActivationRequirementReader, reader)
    observed_at = now or datetime.now(tz=UTC)
    dependencies = capability_dependencies(config, dependency_reader, capability, now=observed_at)
    version_map = versions or {capability: dependencies.versions}
    credential_names = (
        credential_references
        if credential_references is not None
        else dependencies.credential_references
    )
    fingerprint = capability_fingerprint(
        config,
        capability,
        credentials=credentials or {},
        versions=version_map,
    )
    evaluated_predicates = evaluate_requirement_predicates(
        config,
        capability,
        dependency_reader,
        credentials=credentials or {},
        credential_references=credential_names,
        clock=lambda: observed_at,
    )
    predicates = evaluated_predicates
    status = evaluate_capability(
        config,
        reader,
        capability,
        predicates=predicates,
        fingerprint=fingerprint,
        now=observed_at,
    )
    required = REQUIRED_ACTIVATION_GATES[capability.kind]
    evidence = tuple(None for _ in required)
    gate_rows: tuple[GateReadiness, ...] = ()
    missing: tuple[ActivationGateKind, ...] = ()
    capability_configured = not any(
        row.predicate.value == "source_configured" and row.satisfied is not True
        for row in predicates
    )
    config_applied = (
        transition is not None
        and applied is desired
        and transition.capability_fingerprint == fingerprint.digest
    )
    reasons = list(status.reasons)
    if applied is not desired:
        reasons.append(
            f"desired state {desired.value} does not match applied state {applied.value}"
        )
    recorded_active = transition is not None and transition.observed_state is CapabilityState.active
    ready = (
        status.ready and config_applied and recorded_active and desired is ActivationState.active
    )
    effects = frozenset(CAPABILITY_PRODUCTION_EFFECTS[capability.kind]) if ready else frozenset()
    return _Evaluation(
        capability=capability,
        desired_state=desired,
        applied_state=applied,
        config_checksum=checksum,
        transition=transition,
        evidence=evidence,
        gate_rows=gate_rows,
        missing_gates=missing,
        capability_configured=capability_configured,
        config_applied=config_applied,
        effects=effects,
        ready=ready,
        reasons=tuple(reasons),
        status=status,
    )


def _capability_has_checked_source_config(config: AppConfig, capability: CapabilityKey) -> bool:
    if capability.kind is CapabilityKind.watch_feed:
        return any(feed.feed_id == capability.instance for feed in config.watch.feeds)
    if capability.kind is CapabilityKind.incident_feed:
        return any(feed.feed_id == capability.instance for feed in config.fastlane.feeds)
    return True


def readiness_report(
    config: AppConfig,
    reader: ActivationReader,
    *,
    generated_at: datetime | None = None,
    health: Mapping[CapabilityKey, CapabilityHealth] | None = None,
    blocking_alerts: Mapping[CapabilityKey, tuple[str, ...]] | None = None,
    credentials: Mapping[str, bool] | None = None,
    versions: Mapping[CapabilityKey, CapabilityFingerprintVersions] | None = None,
) -> ReadinessReport:
    """Project all declared capabilities without constructing or probing collaborators."""

    observed = health or {}
    operational_blocks = blocking_alerts or {}
    rows: list[CapabilityReadiness] = []
    declarations = sorted(
        config.activation.capabilities,
        key=lambda row: (row.capability.kind.value, row.capability.instance or ""),
    )
    for declaration in declarations:
        result = _evaluate(
            config,
            reader,
            declaration.capability,
            credentials=credentials,
            versions=versions,
            now=generated_at,
        )
        source_health = observed.get(declaration.capability, CapabilityHealth())
        alert_blocks = operational_blocks.get(declaration.capability, ())
        rows.append(
            CapabilityReadiness(
                capability=declaration.capability,
                desired_state=result.desired_state,
                applied_state=result.applied_state,
                config_applied=result.config_applied,
                gate_evidence=result.gate_rows,
                missing_gates=result.missing_gates,
                last_success_ref=source_health.last_success_ref,
                last_success_at=source_health.last_success_at,
                staleness=source_health.staleness,
                effects=CapabilityEffects(
                    **{effect.value: effect in result.effects for effect in ProductionEffect}
                ),
                ready=result.ready and not alert_blocks,
                reasons=result.reasons
                + tuple(f"blocking operational alert: {alert}" for alert in alert_blocks),
            )
        )
    return ReadinessReport(
        generated_at=generated_at or datetime.now(tz=UTC),
        config_checksum=canonical_config_checksum(config),
        capabilities=tuple(rows),
    )


class ActivationTransitionService:
    """Validate reviewed intent before asking the store to compare-and-append a transition."""

    def __init__(
        self,
        config: AppConfig,
        store: ActivationStore,
        *,
        predicates: tuple[RequirementPredicateResult, ...] | None = None,
        fingerprint: CapabilityFingerprint | None = None,
        now: datetime | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.predicates = predicates
        self.fingerprint = fingerprint
        self.now = now or datetime.now(tz=UTC)

    def apply(self, request: ActivationTransitionRequest) -> ActivationTransition:
        with _activation_operation(self.store, request.capability):
            checksum = canonical_config_checksum(self.config)
            if request.config_checksum != checksum:
                raise ActivationRefused("transition checksum does not match checked configuration")
            desired = self.config.activation.desired_state_for(request.capability)
            if request.new_state is not desired:
                raise ActivationRefused(
                    f"requested state {request.new_state.value} is not checked desired state "
                    f"{desired.value}"
                )
            latest = self.store.latest_activation_transition(request.capability)
            applied = latest.new_state if latest is not None else ActivationState.disabled
            if request.expected_prior_state is not applied:
                raise ActivationRefused(
                    f"expected prior state {request.expected_prior_state.value} is stale; "
                    f"latest is {applied.value}"
                )
            if request.observed_state is not None:
                if self.predicates is None or self.fingerprint is None:
                    raise ActivationRefused(
                        "observed-state transitions require checked predicates and fingerprint"
                    )
                if request.capability_fingerprint != self.fingerprint.digest:
                    raise ActivationRefused(
                        "transition fingerprint does not match checked capability dependencies"
                    )
                if (
                    request.observed_state is CapabilityState.active
                    and not _capability_has_checked_source_config(self.config, request.capability)
                ):
                    raise ActivationRefused("capability has no matching checked source config")
                prior_observed = _observed_state(self.config, request.capability, latest)
                if (
                    (
                        prior_observed,
                        request.observed_state,
                        request.trigger,
                    )
                    not in CAPABILITY_STATE_TRANSITIONS
                    and prior_observed is not request.observed_state
                ):
                    raise ActivationRefused(
                        f"illegal capability state transition {prior_observed.value} -> "
                        f"{request.observed_state.value} via {request.trigger.value}"
                    )
                status = evaluate_capability(
                    self.config,
                    self.store,
                    request.capability,
                    predicates=self.predicates,
                    fingerprint=self.fingerprint,
                    now=self.now,
                )
                if status.state is not request.observed_state:
                    raise ActivationRefused(
                        f"requested observed state {request.observed_state.value} does not match "
                        f"evaluated state {status.state.value}"
                    )
            elif request.new_state is ActivationState.active:
                raise ActivationRefused(
                    "active transitions require a scoped fingerprint and observed state"
                )
            return self.store.append_activation_transition(request)


@contextmanager
def _activation_operation(reader: ActivationReader, capability: CapabilityKey) -> Iterator[None]:
    operation = getattr(reader, "activation_operation", None)
    if operation is None:
        raise ActivationRefused("activation store lacks the required operation guard")
    with operation(capability):
        yield


@dataclass(frozen=True)
class CapabilityContext:
    """Short-lived authorization snapshot that detects transition/evidence/config drift."""

    capability: CapabilityKey
    _config: AppConfig
    _reader: ActivationReader
    _token: tuple[str, str | None, tuple[str | None, ...]]
    _credentials: Mapping[str, bool] = field(default_factory=dict)
    _versions: Mapping[CapabilityKey, CapabilityFingerprintVersions] = field(default_factory=dict)
    _credential_references: tuple[str, ...] | None = None
    _built_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    _clock: _Clock = field(default_factory=lambda: lambda: datetime.now(tz=UTC))

    @classmethod
    def build(
        cls,
        config: AppConfig,
        reader: ActivationReader,
        capability: CapabilityKey,
        *,
        credentials: Mapping[str, bool] | None = None,
        versions: Mapping[CapabilityKey, CapabilityFingerprintVersions] | None = None,
        credential_references: tuple[str, ...] | None = None,
        now: datetime | None = None,
        clock: _Clock | None = None,
        auto_reconcile: bool = True,
    ) -> CapabilityContext:
        if now is not None and clock is not None:
            raise ValueError("pass either now or clock, not both")
        effective_clock: _Clock = (
            clock
            if clock is not None
            else (lambda: now)
            if now is not None
            else (lambda: datetime.now(tz=UTC))
        )
        observed_at = effective_clock()
        credential_presence = dict(credentials or {})
        version_map = dict(versions or {})
        if (
            auto_reconcile
            and isinstance(reader, ActivationStore)
            and isinstance(reader, ActivationRequirementStore)
            and getattr(reader, "activation_history_durable", lambda: False)() is not True
        ):
            reconcile_capability(
                config,
                reader,
                capability,
                credentials=credential_presence,
                versions=version_map,
                credential_references=credential_references,
                now=observed_at,
            )
        result = _evaluate(
            config,
            reader,
            capability,
            credentials=credential_presence,
            versions=version_map,
            credential_references=credential_references,
            now=observed_at,
        )
        return cls(
            capability=capability,
            _config=config,
            _reader=reader,
            _token=result.token,
            _credentials=credential_presence,
            _versions=version_map,
            _credential_references=credential_references,
            _built_at=observed_at,
            _clock=effective_clock,
        )

    def _current(self) -> _Evaluation:
        checked_at = self._clock()
        if checked_at < self._built_at or checked_at - self._built_at > CAPABILITY_CONTEXT_MAX_AGE:
            raise ActivationRefused(
                f"activation context for {self.capability.kind.value} expired; rebuild it"
            )
        current = _evaluate(
            self._config,
            self._reader,
            self.capability,
            credentials=self._credentials,
            versions=self._versions,
            credential_references=self._credential_references,
            now=checked_at,
        )
        if current.token != self._token:
            raise ActivationRefused(
                f"activation context for {self.capability.kind.value} is stale; rebuild it"
            )
        return current

    def authorize(self, effect: ProductionEffect) -> None:
        """Fail closed unless this exact current context authorizes ``effect``."""

        with self.effect_operation(effect):
            return

    def _authorize_effect_unlocked(self, effect: ProductionEffect) -> None:
        current = self._current()
        if effect not in CAPABILITY_PRODUCTION_EFFECTS[self.capability.kind]:
            raise ActivationRefused(
                f"{self.capability.kind.value} never owns production effect {effect.value}"
            )
        if effect not in current.effects:
            detail = "; ".join(current.reasons) or f"state is {current.applied_state.value}"
            raise ActivationRefused(
                f"{self.capability.kind.value} cannot affect production {effect.value}: {detail}"
            )

    def authorize_active(self) -> None:
        """Authorize active collaborator construction before entrypoint/secret/network access."""

        with self.active_operation():
            return

    def authorized_fingerprint(self) -> str:
        """Return the exact active fingerprint while a caller holds its effect guard."""

        current = self._current()
        if current.status.state is not CapabilityState.active or not current.ready:
            detail = "; ".join(current.reasons) or f"state is {current.applied_state.value}"
            raise ActivationRefused(
                f"{self.capability.kind.value} is not authorized active: {detail}"
            )
        assert current.status.fingerprint is not None
        return current.status.fingerprint.digest

    @contextmanager
    def checked_effect_operation(
        self, effect: ProductionEffect
    ) -> Iterator[tuple[bool, str | None]]:
        """Hold serialization through an effect even when current authority refuses it.

        Phase-8.5 must persist held outcomes when a source or delivery capability is disabled.
        The ordinary ``effect_operation`` raises before yielding in that case, so this variant
        returns the checked result while retaining the same lock until the caller commits.
        """

        with _activation_operation(self._reader, self.capability):
            try:
                self._authorize_effect_unlocked(effect)
                fingerprint = self.authorized_fingerprint()
            except ActivationRefused:
                yield False, None
            else:
                yield True, fingerprint

    def _authorize_active_unlocked(self) -> None:
        current = self._current()
        if current.status.state is not CapabilityState.active or not current.ready:
            detail = "; ".join(current.reasons) or f"state is {current.applied_state.value}"
            raise ActivationRefused(
                f"{self.capability.kind.value} is not authorized active: {detail}"
            )

    def construct_active(self, factory: Callable[[], T]) -> T:
        """Authorize first, then invoke a potentially external collaborator factory."""

        with self.active_operation():
            return factory()

    @contextmanager
    def effect_operation(self, effect: ProductionEffect) -> Iterator[None]:
        """Hold capability serialization across authorization and one protected effect."""

        with _activation_operation(self._reader, self.capability):
            self._authorize_effect_unlocked(effect)
            yield

    @contextmanager
    def active_operation(self) -> Iterator[None]:
        """Hold capability serialization across authorization and one external operation."""

        with _activation_operation(self._reader, self.capability):
            self._authorize_active_unlocked()
            yield

    def construct_nonproduction(self, factory: Callable[[], T]) -> T:
        """Construct capture/fixture/shadow work without treating production gates as relevant."""

        with _activation_operation(self._reader, self.capability):
            current = self._current()
            allowed = {
                ActivationState.capture_only,
                ActivationState.fixture,
                ActivationState.shadow,
            }
            if not current.config_applied or current.applied_state not in allowed:
                detail = "; ".join(current.reasons) or f"state is {current.applied_state.value}"
                raise ActivationRefused(
                    f"{self.capability.kind.value} is not authorized for non-production work: "
                    f"{detail}"
                )
            return factory()


@dataclass(frozen=True)
class ScopedProductionEffects:
    """Narrow write port for a new capability flow; no unguarded store escape hatch."""

    context: CapabilityContext
    _queue: Any
    _slots: Any
    _scores: Any
    _renders: Any

    def fire(self, *args: Any, **kwargs: Any) -> Any:
        with self.context.effect_operation(ProductionEffect.queue):
            return self._queue.fire(*args, **kwargs)

    def resolve(self, *args: Any, **kwargs: Any) -> Any:
        with self.context.effect_operation(ProductionEffect.slot_resolution):
            return self._slots.resolve(*args, **kwargs)

    def record_score(self, *args: Any, **kwargs: Any) -> Any:
        with self.context.effect_operation(ProductionEffect.score):
            return self._scores.record_score(*args, **kwargs)

    def create_draft(self, *args: Any, **kwargs: Any) -> Any:
        with self.context.effect_operation(ProductionEffect.render):
            return self._renders.create_draft(*args, **kwargs)

    def transition(self, *args: Any, **kwargs: Any) -> Any:
        with self.context.effect_operation(ProductionEffect.render):
            return self._renders.transition(*args, **kwargs)


@dataclass(frozen=True)
class ScopedDelivery:
    """Delivery requires an active source *and* independent new-flow delivery authority."""

    source_context: CapabilityContext
    delivery_context: CapabilityContext
    _delivery: Any

    @classmethod
    def construct(
        cls,
        source_context: CapabilityContext,
        delivery_context: CapabilityContext,
        factory: Callable[[], Any],
    ) -> ScopedDelivery:
        with cls._operation(source_context, delivery_context):
            return cls(
                source_context=source_context,
                delivery_context=delivery_context,
                _delivery=factory(),
            )

    @staticmethod
    @contextmanager
    def _operation(
        source_context: CapabilityContext, delivery_context: CapabilityContext
    ) -> Iterator[None]:
        if source_context.capability.kind is CapabilityKind.new_flow_delivery:
            raise ActivationRefused("new_flow_delivery cannot stand in for an originating source")
        if delivery_context.capability.kind is not CapabilityKind.new_flow_delivery:
            raise ActivationRefused("delivery context must be new_flow_delivery")
        # Every delivery operation acquires locks in source-then-delivery order. No caller
        # takes the reverse order, so concurrent deactivation cannot introduce a deadlock.
        with (
            source_context.active_operation(),
            delivery_context.effect_operation(ProductionEffect.delivery),
        ):
            yield

    def deliver(self, *args: Any, **kwargs: Any) -> Any:
        with self._operation(self.source_context, self.delivery_context):
            return self._delivery.deliver(*args, **kwargs)

    def push_alert(self, *args: Any, **kwargs: Any) -> Any:
        with self._operation(self.source_context, self.delivery_context):
            return self._delivery.push_alert(*args, **kwargs)


@dataclass(frozen=True)
class CapabilityScopedStore:
    """Narrow source facade; unknown store surfaces are never delegated.

    The underlying store also owns activation, delivery, outcomes, retention, transactions,
    and process lifecycle.  Forwarding arbitrary attributes here would let an active source
    borrow authority it does not own (most critically, SMTP delivery).  Keep this inventory
    explicit and limited to the watch/incident source operations that consume this facade.
    """

    context: CapabilityContext
    _store: Any

    _SOURCE_OPERATIONS_BY_KIND = {
        CapabilityKind.watch_feed: frozenset(
            {
                "effective_household_for_person",
                "events_for_digest",
                "list_households",
                "latest_profile_run",
                "monitor_cycles",
                "monitor_subject_results",
                "monitor_due",
                "monitor_schedule",
                "profiles_for_household",
                "read_anchor_index",
                "record",
                "record_match",
                "record_monitor_cycle",
                "record_raw_hit",
                "snapshot",
                "supersessions_for_household",
                "transaction",
                "upsert_monitor_schedule",
                "checkpoint_monitor_subject",
                "complete_monitor_cycle",
            }
        ),
        CapabilityKind.incident_feed: frozenset(
            {
                "append_feed_timing_sample",
                "claim_fastlane_hit",
                "effective_household_for_person",
                "ensure_fastlane_pending",
                "finish_fastlane_hit",
                "read_anchor_index",
                "record",
                "record_fastlane_latency",
                "record_fastlane_sla_breach",
                "record_match",
                "record_raw_hit",
                "record_render_rejection",
            }
        ),
    }

    def _effects(self) -> ScopedProductionEffects:
        return ScopedProductionEffects(
            self.context, self._store, self._store, self._store, self._store
        )

    def fire(self, *args: Any, **kwargs: Any) -> Any:
        return self._effects().fire(*args, **kwargs)

    def resolve(self, *args: Any, **kwargs: Any) -> Any:
        return self._effects().resolve(*args, **kwargs)

    def record_score(self, *args: Any, **kwargs: Any) -> Any:
        return self._effects().record_score(*args, **kwargs)

    def create_draft(self, *args: Any, **kwargs: Any) -> Any:
        return self._effects().create_draft(*args, **kwargs)

    def transition(self, *args: Any, **kwargs: Any) -> Any:
        return self._effects().transition(*args, **kwargs)

    def record_health_event(self, **event: Any) -> None:
        """Record only this watch instance's stable provider-health classification."""

        capability = self.context.capability
        if (
            capability.kind is not CapabilityKind.watch_feed
            or event.get("component") != "watch"
            or event.get("source") != capability.instance
        ):
            raise ActivationRefused("source health record does not belong to this capability")
        with self.context.active_operation():
            self._store.record_health_event(**event)

    def append_requirement_observation(
        self, observation: RequirementPredicateResult
    ) -> RequirementPredicateResult:
        """Append only this source's execution receipt to the activation ledger."""

        if (
            observation.capability != self.context.capability
            or observation.predicate is not RequirementPredicateKind.execution_receipt_recent
        ):
            raise ActivationRefused("source receipt does not belong to this capability")
        with self.context.active_operation():
            return self._store.append_requirement_observation(observation)

    def __getattr__(self, name: str) -> Any:
        allowed = self._SOURCE_OPERATIONS_BY_KIND.get(self.context.capability.kind, frozenset())
        if name not in allowed:
            raise ActivationRefused(
                f"capability-scoped source store does not expose operation {name!r}"
            )
        value = getattr(self._store, name)
        if not callable(value):
            raise ActivationRefused(
                f"capability-scoped source store exposes callables only; {name!r} is data"
            )

        def guarded(*args: Any, **kwargs: Any) -> Any:
            with self.context.active_operation():
                return value(*args, **kwargs)

        return guarded


@dataclass(frozen=True)
class AuthorizedPoller:
    """Recheck source authorization while the poller's external request is in flight."""

    context: CapabilityContext
    _poller: Any

    @property
    def feed_id(self) -> str:
        """The exact independently activated feed instance represented by this poller."""

        instance = self.context.capability.instance
        if instance is None:
            raise ValueError("an authorized feed poller requires a capability instance")
        return instance

    @contextmanager
    def operation(self) -> Iterator[None]:
        """Hold source authorization across a complete per-feed service operation.

        Only refusal while entering the guard is translated. An activation error raised by
        another capability inside the operation (for example delivery) retains its own type.
        """

        entered = False
        try:
            with self.context.active_operation():
                entered = True
                yield
        except ActivationRefused as exc:
            if entered:
                raise
            raise FeedUnavailable(self.feed_id, "activation refused or changed") from exc

    def poll(self) -> Any:
        with self.operation():
            hits = self._poller.poll()
        if any(getattr(hit, "feed_id", None) != self.feed_id for hit in hits):
            raise ActivationRefused(
                f"poller for {self.feed_id!r} returned a hit for another activation instance"
            )
        return hits


__all__ = [
    "ActivationRefused",
    "ActivationTransitionService",
    "AuthorizedPoller",
    "CapabilityContext",
    "CapabilityDependencies",
    "CapabilityFingerprintVersions",
    "CapabilityHealth",
    "CapabilityScopedStore",
    "ScopedDelivery",
    "ScopedProductionEffects",
    "canonical_config_checksum",
    "canonical_config_json",
    "capability_dependencies",
    "capability_fingerprint",
    "evaluate_capability",
    "evaluate_requirement_predicate",
    "evaluate_requirement_predicates",
    "readiness_report",
    "reconcile_capability",
]
