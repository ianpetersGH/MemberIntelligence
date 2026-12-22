"""Production-shaped tests for the Phase 8.5 capability authorizers."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread, current_thread
from types import SimpleNamespace

import pytest

from mip_contracts.activation import CapabilityKey, SourceUseTerms
from mip_contracts.config import (
    ActivationRegistryConfig,
    AppConfig,
    CapabilityActivationConfig,
    WatchConfig,
    WatchFeedConfig,
)
from mip_contracts.enums import (
    ActivationState,
    CapabilityKind,
    CommercialBasis,
    ProductionEffect,
)
from mip_contracts.errors import ConfigError
from mip_contracts.first_party import (
    CanonicalCRMLead,
    CanonicalEventRevision,
    FirstPartyProvenance,
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    FirstPartySubjectAssignment,
    OriginClass,
    PipelineClass,
)
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorMappingVersion,
    RateProcessResult,
    behavior_mapping_checksum,
)
from mip_contracts.source_chassis import EvidenceScope, canonical_json
from mip_contracts.testing import InMemoryStore
from mip_orchestrator.activation import (
    ActivationRefused,
    CapabilityContext,
    CapabilityFingerprintVersions,
    reconcile_capability,
)
from mip_orchestrator.composition import Foundation
from mip_orchestrator.config_io import ConfigPaths, RuntimeConfig, load_config
from mip_orchestrator.phase85 import (
    capability_delivery_authorizer,
    capability_effect_authorizer,
)
from mip_outcomes.phase85 import RateOutcomeEngine, build_safety_reader

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
FINGERPRINT = "a" * 64


def _registration(
    capability: CapabilityKey,
    *,
    source_id: str = "isolated-production-shaped-source",
    scope: EvidenceScope = EvidenceScope.production,
    origin: OriginClass = OriginClass.live,
) -> FirstPartySourceRegistration:
    return FirstPartySourceRegistration(
        source_id=source_id,
        evidence_scope=scope,
        origin_class=origin,
        source_class=FirstPartySourceClass.crm,
        capability=capability,
        registered_at=NOW,
    )


def _revision(registration: FirstPartySourceRegistration) -> CanonicalEventRevision:
    body = CanonicalCRMLead(
        logical_source_event_key="lead",
        effective_at=NOW,
        subject_node_id="subject",
        lead_key="lead",
        received_at=NOW,
    )
    provenance = FirstPartyProvenance(
        source_id=registration.source_id,
        evidence_scope=registration.evidence_scope,
        origin_class=registration.origin_class,
        replay_id="replay",
        observation_id="observation",
        artifact_checksum="1" * 64,
        row_ordinal=0,
        source_record_id="record",
        mapping_id="mapping",
        mapping_version="v1",
        approved_mapping_checksum="2" * 64,
        binding_id="binding",
        binding_version="v1",
        binding_checksum="3" * 64,
        canonical_schema_version="v1",
        history_complete=True,
        mapping_approved_at=NOW - timedelta(days=1),
        binding_approved_at=NOW - timedelta(days=1),
        observed_at=NOW,
        effective_at=NOW,
        applied_at=NOW,
        content_checksum="4" * 64,
    )
    return CanonicalEventRevision(
        revision_id="revision",
        event_id="event",
        body=body,
        provenance=provenance,
        effective_at=NOW,
        observed_at=NOW,
        applied_at=NOW,
        content_checksum=hashlib.sha256(
            canonical_json(body.model_dump(mode="json")).encode()
        ).hexdigest(),
    )


class _Context:
    def __init__(self, capability: CapabilityKey, *, authorized: bool = True) -> None:
        self.capability = capability
        self.authorized = authorized
        self.effects: list[ProductionEffect] = []

    @contextmanager
    def effect_operation(self, effect: ProductionEffect):
        self.effects.append(effect)
        if not self.authorized:
            raise ActivationRefused("disabled")
        yield

    @contextmanager
    def checked_effect_operation(self, effect: ProductionEffect):
        self.effects.append(effect)
        yield (self.authorized, FINGERPRINT if self.authorized else None)

    def authorized_fingerprint(self) -> str:
        return FINGERPRINT


def test_source_authorizer_binds_registration_shape_effect_and_fingerprint() -> None:
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance="test-source")
    registration = _registration(capability)
    context = _Context(capability)
    authorizer = capability_effect_authorizer(context, registration)  # type: ignore[arg-type]

    assert authorizer(_revision(registration)) == (True, FINGERPRINT)
    assert context.effects == [ProductionEffect.score]

    wrong_registration = _registration(capability, source_id="different-source")
    authorized, denied_fingerprint = authorizer(_revision(wrong_registration))
    assert authorized is False
    assert denied_fingerprint != FINGERPRINT
    assert context.effects == [ProductionEffect.score]


def test_fixture_evidence_scope_cannot_authorize_a_production_effect() -> None:
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance="test-source")
    registration = _registration(
        capability,
        scope=EvidenceScope.fixture,
        origin=OriginClass.recorded_fixture,
    )
    context = _Context(capability)

    authorized, _fingerprint = capability_effect_authorizer(  # type: ignore[arg-type]
        context, registration
    )(_revision(registration))

    assert authorized is False
    assert context.effects == []


def test_delivery_authorizer_accepts_only_the_independent_delivery_capability() -> None:
    source = _Context(CapabilityKey(kind=CapabilityKind.patron_crm))
    with pytest.raises(ValueError, match="new_flow_delivery"):
        capability_delivery_authorizer(source)  # type: ignore[arg-type]

    delivery = _Context(CapabilityKey(kind=CapabilityKind.new_flow_delivery))
    assert capability_delivery_authorizer(delivery)() == (True, FINGERPRINT)  # type: ignore[arg-type]
    assert delivery.effects == [ProductionEffect.delivery]


def test_checked_in_config_authorizes_no_first_party_production_effects(tmp_path: Path) -> None:
    config, runtime, components = load_config(Path(__file__).resolve().parents[3] / "config.yaml")
    foundation = Foundation(
        config=config,
        runtime=runtime,
        paths=ConfigPaths(
            state_dir=tmp_path / "state",
            vault_dir=tmp_path / "vault",
            out_dir=tmp_path / "out",
        ),
        store=InMemoryStore(),
        components=components,
    )
    capabilities = (
        CapabilityKey(kind=CapabilityKind.patron_crm),
        CapabilityKey(kind=CapabilityKind.retail_ticketing),
        CapabilityKey(kind=CapabilityKind.pms),
        CapabilityKey(kind=CapabilityKind.access_rfid),
    )

    for capability in capabilities:
        registration = _registration(capability, source_id=capability.kind.value)
        foundation.store.register_first_party_source(registration)
        authorized, fingerprint = foundation.phase85_effect_authorizer(registration)(
            _revision(registration)
        )
        assert authorized is False
        assert len(fingerprint) == 64


def test_composition_resolves_configured_authorizer_entrypoints(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = CapabilityKey(kind=CapabilityKind.patron_crm)
    delivery = CapabilityKey(kind=CapabilityKind.new_flow_delivery)
    registration = _registration(source)
    source_context = _Context(source)
    delivery_context = _Context(delivery)
    runtime = RuntimeConfig()
    loaded: list[str] = []
    owner = Foundation(
        config=AppConfig(),
        runtime=runtime,
        paths=ConfigPaths(
            state_dir=tmp_path / "state",
            vault_dir=tmp_path / "vault",
            out_dir=tmp_path / "out",
        ),
        store=SimpleNamespace(first_party_source=lambda _source, _scope: registration),
    )
    monkeypatch.setattr(
        owner,
        "capability_context",
        lambda capability: source_context if capability == source else delivery_context,
    )

    def load(reference: str):
        loaded.append(reference)
        if reference == runtime.phase85_effect_authorizer:
            return capability_effect_authorizer
        return capability_delivery_authorizer

    monkeypatch.setattr("mip_orchestrator.composition.load_entrypoint", load)

    owner.phase85_effect_authorizer(registration)
    owner.phase85_delivery_authorizer()
    assert loaded == [
        runtime.phase85_effect_authorizer,
        runtime.phase85_delivery_authorizer,
    ]


def test_composition_refuses_an_unregistered_source_identity(tmp_path: Path) -> None:
    registration = _registration(CapabilityKey(kind=CapabilityKind.patron_crm))
    owner = Foundation(
        config=AppConfig(),
        runtime=RuntimeConfig(),
        paths=ConfigPaths(
            state_dir=tmp_path / "state",
            vault_dir=tmp_path / "vault",
            out_dir=tmp_path / "out",
        ),
        store=InMemoryStore(),
    )

    with pytest.raises(ConfigError, match="registration is missing or does not match"):
        owner.phase85_effect_authorizer(registration)


def _active_source_context(
    store: InMemoryStore,
    capability: CapabilityKey,
) -> tuple[AppConfig, CapabilityFingerprintVersions, CapabilityContext]:
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=capability,
                    desired_state=ActivationState.active,
                ),
            )
        ),
        watch=WatchConfig(
            feeds=[WatchFeedConfig(feed_id=capability.instance or "", url="https://source.test")]
        ),
    )
    versions = CapabilityFingerprintVersions(
        credential_reference="MIP_TEST_SOURCE_TOKEN",
        route_policy_version="route-v1",
        phase85_effect_authorizer=RuntimeConfig().phase85_effect_authorizer,
    )
    store.append_source_use_terms(
        SourceUseTerms(
            capability=capability,
            terms_ref="terms:test-source:v1",
            permitted_uses=("score",),
            commercial_basis=CommercialBasis.none_required,
            credential_reference="MIP_TEST_SOURCE_TOKEN",
            recorded_by="test",
            recorded_at=NOW,
        )
    )
    reconcile_capability(
        config,
        store,
        capability,
        credentials={"MIP_TEST_SOURCE_TOKEN": True},
        versions={capability: versions},
        credential_references=("MIP_TEST_SOURCE_TOKEN",),
        now=NOW,
    )
    context = CapabilityContext.build(
        config,
        store,
        capability,
        credentials={"MIP_TEST_SOURCE_TOKEN": True},
        versions={capability: versions},
        credential_references=("MIP_TEST_SOURCE_TOKEN",),
        now=NOW,
        auto_reconcile=False,
    )
    return config, versions, context


def test_changed_effect_authorizer_entrypoint_invalidates_only_the_source_context() -> None:
    store = InMemoryStore()
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance="test-source")
    config, versions, context = _active_source_context(store, capability)
    assert context.authorized_fingerprint()

    changed = versions.__class__(
        credential_reference=versions.credential_reference,
        route_policy_version=versions.route_policy_version,
        phase85_effect_authorizer="example.authorizers:replacement",
    )
    stale_context = CapabilityContext.build(
        config,
        store,
        capability,
        credentials={"MIP_TEST_SOURCE_TOKEN": True},
        versions={capability: changed},
        credential_references=("MIP_TEST_SOURCE_TOKEN",),
        now=NOW,
        auto_reconcile=False,
    )
    with pytest.raises(ActivationRefused, match="capability fingerprint changed"):
        stale_context.authorized_fingerprint()


def _mapping() -> BehaviorMappingVersion:
    mapping = BehaviorMappingVersion(
        version="behavior-v1",
        mapping_checksum="0" * 64,
        admitted_binding_ids=("binding",),
        pipeline_map={PipelineClass.contacted: BehaviorClass.contacted},
        omitted_pipeline_classes=tuple(
            state for state in PipelineClass if state is not PipelineClass.contacted
        ),
        created_at=NOW,
    )
    return mapping.model_copy(update={"mapping_checksum": behavior_mapping_checksum(mapping)})


def test_source_authority_lock_spans_rate_processing_and_atomic_persistence() -> None:
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance="test-source")
    registration = _registration(capability)
    store = InMemoryStore()
    store.register_first_party_source(registration)
    active_config, versions, context = _active_source_context(store, capability)
    expected_fingerprint = context.authorized_fingerprint()
    assignment = FirstPartySubjectAssignment(
        assignment_id="assignment",
        subject_node_id="subject",
        assignment_method="source_local_provisional",
        product_person_id="person",
        product_household_id="household",
        evidence_scope=EvidenceScope.production,
        evidence_ref="registered:test-source",
        assigned_at=NOW,
    )
    store._first_party_assignments[assignment.assignment_id] = assignment
    revision = _revision(registration)
    entered_processor = Event()
    release_processor = Event()
    mutation_lock_acquire_started = Event()
    mutation_finished = Event()
    sync_finished = Event()
    failures: list[BaseException] = []
    original_activation_operation = store.activation_operation

    @contextmanager
    def observed_activation_operation(capability_key: CapabilityKey):
        if current_thread().name == "deactivate-capability":
            mutation_lock_acquire_started.set()
        with original_activation_operation(capability_key):
            yield

    store.activation_operation = observed_activation_operation  # type: ignore[method-assign]

    class Source:
        source_id = registration.source_id
        evidence_scope = registration.evidence_scope
        origin_class = registration.origin_class

        def read_canonical_crm_revisions(
            self, *, cutoff: datetime
        ) -> tuple[CanonicalEventRevision, ...]:
            return (revision,)

    class Processor:
        def process_rate_lead(self, household: str, *, lead_revision_id: str) -> RateProcessResult:
            assert household == "household"
            assert lead_revision_id == revision.revision_id
            entered_processor.set()
            assert release_processor.wait(5), "test did not release the protected Rate effect"
            return RateProcessResult(
                score_id="score",
                model_version="rate-v1",
                reason_input_checksum="5" * 64,
            )

    authorizer = capability_effect_authorizer(context, registration)
    engine = RateOutcomeEngine(
        _mapping(),
        store=store,
        source=Source(),
        rate_processor=Processor(),
        safety_reader=build_safety_reader(
            {"subject": assignment},
            effect_authorizer=authorizer,
            evaluated_at=NOW,
        ),
    )
    disabled_config = active_config.model_copy(
        update={
            "activation": ActivationRegistryConfig(
                capabilities=(CapabilityActivationConfig(capability=capability),)
            )
        }
    )

    def sync() -> None:
        try:
            engine.sync(cutoff=NOW, interpreted_at=NOW)
        except BaseException as exc:  # pragma: no cover - surfaced in the parent assertion
            failures.append(exc)
        finally:
            sync_finished.set()

    def deactivate() -> None:
        try:
            reconcile_capability(
                disabled_config,
                store,
                capability,
                credentials={"MIP_TEST_SOURCE_TOKEN": True},
                versions={capability: versions},
                credential_references=("MIP_TEST_SOURCE_TOKEN",),
                now=NOW + timedelta(seconds=1),
            )
        except BaseException as exc:  # pragma: no cover - surfaced in the parent assertion
            failures.append(exc)
        finally:
            mutation_finished.set()

    sync_thread = Thread(target=sync)
    sync_thread.start()
    assert entered_processor.wait(5)
    mutation_thread = Thread(target=deactivate, name="deactivate-capability")
    mutation_thread.start()
    assert mutation_lock_acquire_started.wait(5)
    assert mutation_finished.wait(0.05) is False

    release_processor.set()
    sync_thread.join(5)
    mutation_thread.join(5)

    assert failures == []
    assert sync_finished.is_set() and mutation_finished.is_set()
    [decision] = store.rate_decisions()
    assert decision.production_effect is True
    assert decision.capability_fingerprint == expected_fingerprint
    assert store.latest_activation_transition(capability).new_state is ActivationState.disabled
