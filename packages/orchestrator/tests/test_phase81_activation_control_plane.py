"""Frozen Phase 8.1 orchestration acceptance for fail-closed capability isolation."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event, RLock, Thread
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    REQUIRED_ACTIVATION_GATES,
    ActivationGateEvidence,
    ActivationGateEvidenceRequest,
    ActivationTransition,
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
    activation_request_fingerprint,
)
from mip_contracts.config import (
    ActivationRegistryConfig,
    AppConfig,
    CapabilityActivationConfig,
    DeliveryConfig,
    EmailConfig,
    FastlaneConfig,
    FastlaneFeedConfig,
    OperationalConfig,
    OperationalSourceConfig,
    WatchConfig,
    WatchFeedConfig,
)
from mip_contracts.enums import (
    ActivationGateKind,
    ActivationState,
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    ProductionEffect,
    RenderKind,
    RenderStatus,
    RequirementPredicateKind,
    SourceStaleness,
    TransitionTrigger,
)
from mip_contracts.feed_parsing import FeedTextTooLong
from mip_contracts.ids import EventId, HouseholdId, PersonId
from mip_contracts.render import AlertPayload, DeliveryManifest, RenderDoc
from mip_contracts.testing import InMemoryStore
from mip_delivery import EmailDelivery, RecordingSmtpTransport, recover_smtp_delivery_receipts
from mip_fastlane import FastlaneService
from mip_orchestrator import cadence
from mip_orchestrator.activation import (
    ActivationRefused,
    ActivationTransitionService,
    AuthorizedPoller,
    CapabilityContext,
    CapabilityScopedStore,
    ScopedDelivery,
    ScopedProductionEffects,
    canonical_config_checksum,
    canonical_config_json,
    capability_dependencies,
    capability_fingerprint,
    readiness_report,
)
from mip_orchestrator.composition import Foundation
from mip_orchestrator.config_io import ConfigPaths, RuntimeConfig

NOW = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)


def _key(kind: CapabilityKind, instance: str | None = None) -> CapabilityKey:
    return CapabilityKey(kind=kind, instance=instance)


def _config(
    capability: CapabilityKey, state: ActivationState, *others: CapabilityActivationConfig
) -> AppConfig:
    declarations = (
        CapabilityActivationConfig(capability=capability, desired_state=state),
        *others,
    )
    return AppConfig(
        activation=ActivationRegistryConfig(capabilities=declarations),
        operational=OperationalConfig(
            sources=tuple(
                OperationalSourceConfig(
                    source_id=f"test-{row.capability.kind.value}-{row.capability.instance or 'default'}",
                    capability=row.capability,
                )
                for row in declarations
                if row.capability.kind
                not in {
                    CapabilityKind.watch_feed,
                    CapabilityKind.incident_feed,
                    CapabilityKind.new_flow_delivery,
                }
            )
        ),
        delivery=DeliveryConfig(
            email=EmailConfig(recipient="operator@example.com"),
            alert_recipient_allowlist=("operator@example.com",),
        ),
    )


class ActivationMemory:
    """Small protocol fake; durable behavior belongs to the persistence acceptance slice."""

    def __init__(self) -> None:
        self.gates: list[ActivationGateEvidence] = []
        self.transitions: list[ActivationTransition] = []
        self.health_events: list[dict[str, Any]] = []
        self.requirements: list[RequirementPredicateResult] = []
        self.terms: list[SourceUseTerms] = []
        self._sequence = 0
        self._locks: dict[CapabilityKey, RLock] = {}

    def activation_target_identity(self) -> None:
        return None

    @contextmanager
    def activation_operation(self, capability: CapabilityKey):
        lock = self._locks.setdefault(capability, RLock())
        with lock:
            yield

    def _next(self, prefix: str) -> str:
        self._sequence += 1
        return f"{prefix}-{self._sequence}"

    def activation_gate_evidence(
        self, capability: CapabilityKey
    ) -> tuple[ActivationGateEvidence, ...]:
        return tuple(row for row in self.gates if row.capability == capability)

    def latest_activation_gate_evidence(
        self, capability: CapabilityKey, gate: ActivationGateKind
    ) -> ActivationGateEvidence | None:
        rows = [row for row in self.gates if row.capability == capability and row.gate is gate]
        return rows[-1] if rows else None

    def activation_transitions(self, capability: CapabilityKey) -> tuple[ActivationTransition, ...]:
        return tuple(row for row in self.transitions if row.capability == capability)

    def latest_activation_transition(
        self, capability: CapabilityKey
    ) -> ActivationTransition | None:
        rows = [row for row in self.transitions if row.capability == capability]
        return rows[-1] if rows else None

    def latest_requirement_observation(self, capability, predicate):
        rows = [
            row
            for row in self.requirements
            if row.capability == capability and row.predicate is predicate
        ]
        return rows[-1] if rows else None

    def append_requirement_observation(self, observation):
        self.requirements.append(observation)
        return observation

    def requirement_observations(self, capability):
        return tuple(row for row in self.requirements if row.capability == capability)

    def latest_source_use_terms(self, capability):
        rows = [row for row in self.terms if row.capability == capability]
        return rows[-1] if rows else None

    def append_source_use_terms(self, terms):
        self.terms.append(terms)
        return terms

    def source_use_terms_history(self, capability):
        return tuple(row for row in self.terms if row.capability == capability)

    def activation_history_durable(self) -> bool:
        return True

    def append_activation_gate_evidence(
        self, request: ActivationGateEvidenceRequest
    ) -> ActivationGateEvidence:
        with self.activation_operation(request.capability):
            row = ActivationGateEvidence(
                **request.model_dump(),
                evidence_id=self._next("gate"),
                sequence=self._sequence,
                request_fingerprint=activation_request_fingerprint(request),
                at=NOW + timedelta(seconds=self._sequence),
            )
            self.gates.append(row)
            return row

    def append_activation_transition(
        self, request: ActivationTransitionRequest
    ) -> ActivationTransition:
        with self.activation_operation(request.capability):
            latest = self.latest_activation_transition(request.capability)
            prior = latest.new_state if latest is not None else ActivationState.disabled
            if prior is not request.expected_prior_state:
                raise ValueError("stale compare-and-append")
            row = ActivationTransition(
                transition_id=self._next("transition"),
                sequence=self._sequence,
                request_fingerprint=activation_request_fingerprint(request),
                capability=request.capability,
                prior_state=prior,
                new_state=request.new_state,
                actor=request.actor,
                evidence_ref=request.evidence_ref,
                config_checksum=request.config_checksum,
                capability_fingerprint=request.capability_fingerprint,
                trigger=request.trigger,
                observed_state=request.observed_state,
                at=NOW + timedelta(seconds=self._sequence),
            )
            self.transitions.append(row)
            return row

    def record_health_event(self, **event: Any) -> None:
        self.health_events.append(event)


def _evidence(
    store: ActivationMemory,
    capability: CapabilityKey,
    gate: ActivationGateKind,
    *,
    satisfied: bool = True,
) -> ActivationGateEvidence:
    return store.append_activation_gate_evidence(
        ActivationGateEvidenceRequest(
            capability=capability,
            gate=gate,
            satisfied=satisfied,
            decision_ref=f"decision:{capability.kind.value}:{gate.value}",
            evidence_ref=f"evidence:{capability.kind.value}:{gate.value}",
            actor="operator@example.com",
        )
    )


def _apply(
    config: AppConfig,
    store: ActivationMemory,
    capability: CapabilityKey,
    prior: ActivationState,
    state: ActivationState,
) -> ActivationTransition:
    credentials = (
        {"MIP_SMTP_PASSWORD": True, "MIP_SMTP_USER": True}
        if capability.kind is CapabilityKind.new_flow_delivery
        else {}
    )
    predicates = tuple(
        RequirementPredicateResult(
            capability=capability,
            predicate=predicate,
            inspected=True,
            satisfied=True,
            subject=f"test:{predicate.value}",
            observed="satisfied",
            observed_at=NOW,
        )
        for predicate in CAPABILITY_REQUIREMENTS[capability.kind][state]
    )
    for predicate in predicates:
        store.append_requirement_observation(predicate)
    if capability.kind is not CapabilityKind.new_flow_delivery:
        store.append_source_use_terms(
            SourceUseTerms(
                capability=capability,
                terms_ref=f"terms:{capability.kind.value}",
                permitted_uses=("research",),
                commercial_basis=CommercialBasis.none_required,
                recorded_by="test",
                recorded_at=NOW,
            )
        )
    dependencies = capability_dependencies(config, store, capability)
    fingerprint = capability_fingerprint(
        config,
        capability,
        credentials=credentials,
        versions={capability: dependencies.versions},
    )
    observed_state = (
        CapabilityState.disabled
        if state is ActivationState.disabled
        else (
            CapabilityState.suspended
            if prior is ActivationState.active and state is not ActivationState.active
            else CapabilityState.active
        )
    )
    return ActivationTransitionService(
        config, store, predicates=predicates, fingerprint=fingerprint, now=NOW
    ).apply(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=prior,
            new_state=state,
            actor="operator@example.com",
            evidence_ref=f"decision:apply:{state.value}",
            config_checksum=canonical_config_checksum(config),
            capability_fingerprint=fingerprint.digest,
            observed_state=observed_state,
            trigger=(
                TransitionTrigger.config
                if observed_state is CapabilityState.disabled
                else TransitionTrigger.requirement
            ),
        )
    )


class EffectSpy:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def fire(self, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append("queue")
        return "queued"

    def resolve(self, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append("slot_resolution")
        return "resolved"

    def record_score(self, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append("score")
        return "scored"

    def create_draft(self, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append("create_draft")
        return "rendered"

    def transition(self, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append("transition")
        return "transitioned"

    def deliver(self, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append("delivery")
        return "delivered"

    def push_alert(self, *_args: Any, **_kwargs: Any) -> str:
        self.calls.append("push_alert")
        return "pushed"


def test_active_patron_crm_refuses_without_a_source_contract_and_identity_decision() -> None:
    capability = _key(CapabilityKind.patron_crm)
    config = _config(capability, ActivationState.active)
    store = ActivationMemory()
    service = ActivationTransitionService(config, store)
    request = ActivationTransitionRequest(
        capability=capability,
        expected_prior_state=ActivationState.disabled,
        new_state=ActivationState.active,
        actor="operator@example.com",
        evidence_ref="decision:patron_crm-active",
        config_checksum=canonical_config_checksum(config),
    )
    constructed: list[str] = []

    with pytest.raises(ActivationRefused, match="scoped fingerprint"):
        service.apply(request)
    context = CapabilityContext.build(config, store, capability)
    with pytest.raises(ActivationRefused):
        context.construct_active(lambda: constructed.append("external"))
    assert constructed == []

    _apply(config, store, capability, ActivationState.disabled, ActivationState.active)
    active = CapabilityContext.build(config, store, capability)
    assert active.construct_active(lambda: "constructed") == "constructed"
    active.authorize(ProductionEffect.queue)


def test_shadow_source_cannot_mutate_production_queue_score_render_or_delivery() -> None:
    source = _key(CapabilityKind.patron_crm)
    delivery = _key(CapabilityKind.new_flow_delivery)
    config = _config(
        source,
        ActivationState.shadow,
        CapabilityActivationConfig(capability=delivery, desired_state=ActivationState.active),
    )
    store = ActivationMemory()
    _apply(config, store, source, ActivationState.disabled, ActivationState.shadow)
    for gate in REQUIRED_ACTIVATION_GATES[delivery.kind]:
        _evidence(store, delivery, gate)
    _apply(config, store, delivery, ActivationState.disabled, ActivationState.active)
    spy = EffectSpy()
    effects = ScopedProductionEffects(
        CapabilityContext.build(config, store, source), spy, spy, spy, spy
    )

    for operation in (
        effects.fire,
        effects.resolve,
        effects.record_score,
        effects.create_draft,
        effects.transition,
    ):
        with pytest.raises(ActivationRefused):
            operation("production-row")
    delivery_factories: list[str] = []
    with pytest.raises(ActivationRefused):
        ScopedDelivery.construct(
            CapabilityContext.build(config, store, source),
            CapabilityContext.build(config, store, delivery),
            lambda: delivery_factories.append("smtp") or spy,
        )
    assert spy.calls == []
    assert delivery_factories == []


def test_delivery_rechecks_both_active_authorities_before_every_send() -> None:
    source = _key(CapabilityKind.patron_crm)
    delivery = _key(CapabilityKind.new_flow_delivery)
    config = _config(
        source,
        ActivationState.active,
        CapabilityActivationConfig(capability=delivery, desired_state=ActivationState.active),
    )
    store = ActivationMemory()
    for capability in (source, delivery):
        for gate in REQUIRED_ACTIVATION_GATES[capability.kind]:
            _evidence(store, capability, gate)
        _apply(config, store, capability, ActivationState.disabled, ActivationState.active)

    spy = EffectSpy()
    scoped = ScopedDelivery.construct(
        CapabilityContext.build(config, store, source),
        CapabilityContext.build(
            config,
            store,
            delivery,
            credentials={"MIP_SMTP_PASSWORD": True, "MIP_SMTP_USER": True},
        ),
        lambda: spy,
    )
    assert scoped.deliver("first") == "delivered"

    store.append_requirement_observation(
        RequirementPredicateResult(
            capability=source,
            predicate=RequirementPredicateKind.identity_map_available,
            inspected=True,
            satisfied=False,
            subject="identity map",
            observed="revoked",
            observed_at=NOW + timedelta(seconds=1),
        )
    )
    with pytest.raises(ActivationRefused, match="stale"):
        scoped.push_alert("second")
    assert spy.calls == ["delivery"]


def test_active_source_store_cannot_borrow_disabled_delivery_authority() -> None:
    source = _key(CapabilityKind.incident_feed, "incident-a")
    delivery = _key(CapabilityKind.new_flow_delivery)
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(capability=source, desired_state=ActivationState.active),
                CapabilityActivationConfig(
                    capability=delivery, desired_state=ActivationState.disabled
                ),
            )
        ),
        fastlane=FastlaneConfig(
            feeds=[FastlaneFeedConfig(feed_id="incident-a", url="https://incident.test")]
        ),
    )
    store = InMemoryStore()
    for gate in REQUIRED_ACTIVATION_GATES[source.kind]:
        _evidence(store, source, gate)
    _apply(config, store, source, ActivationState.disabled, ActivationState.active)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.alert), actor="assembler")
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")
    transport = RecordingSmtpTransport()
    email = EmailDelivery(
        CapabilityScopedStore(CapabilityContext.build(config, store, source), store),
        transport=transport,
        alert_recipient_allowlist=("operator@example.com",),
        recover_on_init=False,
    )

    with pytest.raises(ActivationRefused, match="does not expose operation 'render_status'"):
        email.push_alert(
            AlertPayload(
                event_id=EventId("event-no-delivery-authority"),
                person=PersonId("person-no-delivery-authority"),
                render_id=render_id,
                recipient="operator@example.com",
            )
        )

    assert transport.sent_messages == []
    assert store.delivery_receipt("alert:event-no-delivery-authority:email") is None


def test_paid_rfid_and_live_feed_capabilities_fail_closed_on_their_independent_gates() -> None:
    capabilities = (
        _key(CapabilityKind.paid_vendor, "vendor-a"),
        _key(CapabilityKind.access_rfid),
        _key(CapabilityKind.watch_feed, "watch-a"),
        _key(CapabilityKind.incident_feed, "incident-a"),
    )
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=tuple(
                CapabilityActivationConfig(
                    capability=capability, desired_state=ActivationState.active
                )
                for capability in capabilities
            )
        ),
        watch=WatchConfig(
            feeds=[WatchFeedConfig(feed_id="watch-a", url="https://watch.test/feed")]
        ),
        fastlane=FastlaneConfig(
            feeds=[FastlaneFeedConfig(feed_id="incident-a", url="https://incident.test/feed")]
        ),
    )
    store = ActivationMemory()

    report = readiness_report(config, store, generated_at=NOW)
    by_key = {row.capability: row for row in report.capabilities}
    for capability in capabilities:
        assert by_key[capability].missing_gates == ()
        assert not by_key[capability].ready

    for capability in capabilities:
        for gate in REQUIRED_ACTIVATION_GATES[capability.kind]:
            _evidence(store, capability, gate)
        _apply(config, store, capability, ActivationState.disabled, ActivationState.active)

    # Legacy gate history remains auditable but no longer changes live predicate authority.
    _evidence(store, capabilities[0], ActivationGateKind.permitted_use, satisfied=False)
    assert store.latest_requirement_observation(
        capabilities[0], RequirementPredicateKind.source_use_terms_recorded
    ).satisfied


def test_unapproved_feed_cannot_construct_a_live_poller_even_with_credentials_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MIP_FEED_TOKEN", "credential-present-but-not-authority")
    capability = _key(CapabilityKind.incident_feed, "unapproved-incident")
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=capability, desired_state=ActivationState.active
                ),
            )
        ),
        fastlane=FastlaneConfig(
            feeds=[
                FastlaneFeedConfig(
                    feed_id="unapproved-incident", url="https://fixture.invalid/feed"
                )
            ]
        ),
    )
    constructed: list[str] = []
    with pytest.raises(ActivationRefused):
        CapabilityContext.build(config, ActivationMemory(), capability).construct_active(
            lambda: constructed.append("live-poller")
        )
    assert constructed == []


def test_required_gates_block_new_flow_delivery_not_fixture_or_capture_only_work() -> None:
    fixture = _key(CapabilityKind.patron_crm)
    capture = _key(CapabilityKind.retail_ticketing)
    delivery = _key(CapabilityKind.new_flow_delivery)
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=fixture, desired_state=ActivationState.fixture
                ),
                CapabilityActivationConfig(
                    capability=capture, desired_state=ActivationState.capture_only
                ),
                CapabilityActivationConfig(
                    capability=delivery, desired_state=ActivationState.active
                ),
            )
        )
    )
    store = ActivationMemory()
    _apply(config, store, fixture, ActivationState.disabled, ActivationState.fixture)
    _apply(config, store, capture, ActivationState.disabled, ActivationState.capture_only)

    fixture_calls: list[str] = []
    fixture_context = CapabilityContext.build(config, store, fixture)
    capture_context = CapabilityContext.build(config, store, capture)
    fixture_context.construct_nonproduction(lambda: fixture_calls.append("fixture"))
    capture_context.construct_nonproduction(lambda: fixture_calls.append("capture"))
    assert fixture_calls == ["fixture", "capture"]

    delivery_spy: list[str] = []
    delivery_context = CapabilityContext.build(config, store, delivery)
    with pytest.raises(ActivationRefused, match="not authorized active"):
        delivery_context.construct_active(lambda: delivery_spy.append("smtp"))
    assert delivery_spy == []
    report = readiness_report(config, store, generated_at=NOW)
    row = next(row for row in report.capabilities if row.capability == delivery)
    assert row.missing_gates == ()
    assert RequirementPredicateKind.credential_present.value in " ".join(row.reasons)


def test_readiness_reports_every_missing_gate_without_network_or_secret_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capability = _key(CapabilityKind.access_rfid)
    config = _config(capability, ActivationState.active)
    store = ActivationMemory()
    _evidence(store, capability, ActivationGateKind.source_contract)

    # The projection has no reason to touch any of these seams. If a future implementation
    # starts probing readiness, this acceptance fails at the first forbidden access.
    monkeypatch.setattr(
        "mip_orchestrator.entrypoints.load_entrypoint",
        lambda *_args, **_kwargs: pytest.fail("readiness resolved an external entrypoint"),
    )
    monkeypatch.setattr(
        "os.getenv", lambda *_args, **_kwargs: pytest.fail("readiness read a secret/env value")
    )

    first = readiness_report(config, store, generated_at=NOW)
    second = readiness_report(config, store, generated_at=NOW)
    row = first.capabilities[0]
    assert row.missing_gates == ()
    assert row.ready is False
    assert row.staleness is SourceStaleness.unknown
    assert not any(row.effects.model_dump().values())
    assert first == second
    assert first.config_checksum == canonical_config_checksum(config)
    assert canonical_config_json(config) == canonical_config_json(config.model_copy(deep=True))


def test_feed_ids_are_nonempty_unique_and_active_instances_need_matching_config() -> None:
    with pytest.raises(ValidationError, match="at least 1 character"):
        WatchFeedConfig(feed_id="   ", url="https://watch.test/feed")
    with pytest.raises(ValidationError, match="must be unique"):
        WatchConfig(
            feeds=[
                WatchFeedConfig(feed_id="same", url="https://watch.test/one"),
                WatchFeedConfig(feed_id="same", url="https://watch.test/two"),
            ]
        )
    with pytest.raises(ValidationError, match="must be unique"):
        FastlaneConfig(
            feeds=[
                FastlaneFeedConfig(feed_id="same", url="https://incident.test/one"),
                FastlaneFeedConfig(feed_id="same", url="https://incident.test/two"),
            ]
        )

    capability = _key(CapabilityKind.watch_feed, "declared-but-not-configured")
    config = _config(capability, ActivationState.active)
    store = ActivationMemory()
    for gate in REQUIRED_ACTIVATION_GATES[capability.kind]:
        _evidence(store, capability, gate)
    with pytest.raises(ActivationRefused, match="matching checked source config"):
        _apply(config, store, capability, ActivationState.disabled, ActivationState.active)
    [row] = readiness_report(config, store, generated_at=NOW).capabilities
    assert row.ready is False
    assert "source_configured is not satisfied" in row.reasons[0]


def test_authorization_preserves_unrelated_config_and_rejects_transition_toctou() -> None:
    capability = _key(CapabilityKind.patron_crm)
    active_config = _config(capability, ActivationState.active)
    store = ActivationMemory()
    for gate in REQUIRED_ACTIVATION_GATES[capability.kind]:
        _evidence(store, capability, gate)
    _apply(active_config, store, capability, ActivationState.disabled, ActivationState.active)
    context = CapabilityContext.build(active_config, store, capability)

    changed = active_config.model_copy(
        update={
            "cut_points": active_config.cut_points.model_copy(update={"stage_1_keep_share": 0.21})
        }
    )
    context = CapabilityContext(
        capability=capability,
        _config=changed,
        _reader=store,
        _token=context._token,
    )
    context.authorize(ProductionEffect.queue)
    changed_context = CapabilityContext.build(changed, store, capability)
    changed_context.authorize(ProductionEffect.queue)

    fresh = CapabilityContext.build(active_config, store, capability)
    shadow_config = _config(capability, ActivationState.shadow)
    _apply(shadow_config, store, capability, ActivationState.active, ActivationState.shadow)
    with pytest.raises(ActivationRefused, match="stale"):
        fresh.authorize(ProductionEffect.queue)


def test_transition_service_refuses_bad_checksum_before_store_append() -> None:
    capability = _key(CapabilityKind.patron_crm)
    config = _config(capability, ActivationState.shadow)
    store = ActivationMemory()
    with pytest.raises(ActivationRefused, match="checksum"):
        ActivationTransitionService(config, store).apply(
            ActivationTransitionRequest(
                capability=capability,
                expected_prior_state=ActivationState.disabled,
                new_state=ActivationState.shadow,
                actor="operator@example.com",
                evidence_ref="decision:shadow",
                config_checksum="0" * 64,
            )
        )
    assert store.transitions == []


def test_unrelated_config_edit_does_not_require_capability_reapply() -> None:
    capability = _key(CapabilityKind.patron_crm)
    initial = _config(capability, ActivationState.active)
    store = ActivationMemory()
    for gate in REQUIRED_ACTIVATION_GATES[capability.kind]:
        _evidence(store, capability, gate)
    _apply(initial, store, capability, ActivationState.disabled, ActivationState.active)

    changed = initial.model_copy(
        update={"cut_points": initial.cut_points.model_copy(update={"stage_1_keep_share": 0.21})}
    )
    before_refresh = CapabilityContext.build(changed, store, capability)
    before_refresh.authorize(ProductionEffect.queue)
    assert len(store.activation_transitions(capability)) == 1


def test_operation_guard_linearizes_inflight_effect_before_deactivation() -> None:
    capability = _key(CapabilityKind.patron_crm)
    active = _config(capability, ActivationState.active)
    store = ActivationMemory()
    for gate in REQUIRED_ACTIVATION_GATES[capability.kind]:
        _evidence(store, capability, gate)
    _apply(active, store, capability, ActivationState.disabled, ActivationState.active)

    effect_started = Event()
    release_effect = Event()
    effect_done = Event()
    deactivation_done = Event()
    order: list[str] = []

    class BlockingQueue:
        def fire(self, *_args: Any, **_kwargs: Any) -> None:
            effect_started.set()
            assert release_effect.wait(timeout=2)
            order.append("effect")

    context = CapabilityContext.build(active, store, capability)
    effects = ScopedProductionEffects(context, BlockingQueue(), store, store, store)

    def run_effect() -> None:
        effects.fire("row")
        effect_done.set()

    disabled = _config(capability, ActivationState.disabled)

    def deactivate() -> None:
        _apply(
            disabled,
            store,
            capability,
            ActivationState.active,
            ActivationState.disabled,
        )
        order.append("deactivation")
        deactivation_done.set()

    effect_thread = Thread(target=run_effect)
    transition_thread = Thread(target=deactivate)
    effect_thread.start()
    assert effect_started.wait(timeout=2)
    transition_thread.start()
    assert not deactivation_done.wait(timeout=0.05)
    release_effect.set()
    effect_thread.join(timeout=2)
    transition_thread.join(timeout=2)

    assert effect_done.is_set() and deactivation_done.is_set()
    assert order == ["effect", "deactivation"]
    with pytest.raises(ActivationRefused, match="stale"):
        effects.fire("second-row")


def test_configured_disabled_watch_feed_skips_with_exact_health_and_no_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = AppConfig(
        watch=WatchConfig(
            feeds=[WatchFeedConfig(feed_id="watch-disabled", url="https://watch.test/feed")]
        )
    )
    store = ActivationMemory()
    constructed: list[str] = []
    monkeypatch.setattr(
        cadence,
        "load_entrypoint",
        lambda reference: constructed.append(reference) or pytest.fail("constructed externally"),
    )
    composition = SimpleNamespace(
        config=config,
        store=store,
        runtime=SimpleNamespace(
            feed_transport="transport",
            feed_ingest="ingest",
            stage_settings={"cadence": {}},
        ),
        capability_context=lambda capability: CapabilityContext.build(config, store, capability),
    )

    assert cadence._poll_feeds(composition) == (0, 0)
    assert constructed == []
    assert store.gates == [] and store.transitions == []
    assert store.health_events == [
        {
            "component": "watch",
            "event_type": "activation_refused",
            "source": "watch-disabled",
            "error_type": "ActivationRefused",
            "at": store.health_events[0]["at"],
        }
    ]


def test_configured_disabled_incident_feed_skips_without_transport_poller_or_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    config = AppConfig(
        fastlane=FastlaneConfig(
            feeds=[
                FastlaneFeedConfig(feed_id="incident-disabled", url="https://incident.test/feed")
            ]
        )
    )
    store = ActivationMemory()
    constructed: list[str] = []
    runtime = RuntimeConfig()

    def load(reference: str):
        constructed.append(reference)
        if reference == runtime.fastlane_delivery_recovery:
            return lambda *_args, **_kwargs: ()
        if reference == runtime.fastlane_service:
            return lambda **kwargs: SimpleNamespace(pollers=tuple(kwargs["pollers"]))
        if reference == runtime.fastlane_alert_gate:
            return lambda _doc: []
        pytest.fail("constructed a transport, poller, or delivery for a disabled feed")

    monkeypatch.setattr("mip_orchestrator.composition.load_entrypoint", load)
    foundation = Foundation(
        config=config,
        runtime=runtime,
        paths=ConfigPaths(
            state_dir=tmp_path / "state",
            vault_dir=tmp_path / "vault",
            out_dir=tmp_path / "out",
        ),
        store=store,
    )

    service = foundation.fastlane()
    assert service.pollers == ()
    assert constructed == [
        runtime.fastlane_delivery_recovery,
        runtime.fastlane_service,
        runtime.fastlane_alert_gate,
    ]
    assert store.gates == [] and store.transitions == []
    assert store.health_events[-1]["source"] == "incident-disabled"
    assert store.health_events[-1]["event_type"] == "activation_refused"


def test_disabled_watch_feed_does_not_block_active_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disabled = _key(CapabilityKind.watch_feed, "disabled")
    active = _key(CapabilityKind.watch_feed, "active")
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=disabled, desired_state=ActivationState.disabled
                ),
                CapabilityActivationConfig(capability=active, desired_state=ActivationState.active),
            )
        ),
        watch=WatchConfig(
            feeds=[
                WatchFeedConfig(feed_id="disabled", url="https://watch.test/disabled"),
                WatchFeedConfig(feed_id="active", url="https://watch.test/active"),
            ]
        ),
    )
    store = ActivationMemory()
    for gate in REQUIRED_ACTIVATION_GATES[CapabilityKind.watch_feed]:
        _evidence(store, active, gate)
    _apply(config, store, active, ActivationState.disabled, ActivationState.active)
    transports: list[str] = []
    pollers: list[str] = []
    polled: list[str] = []

    class Transport:
        def __init__(self, _responses: Any) -> None:
            transports.append("constructed")

    class Poller:
        def __init__(self, *, feed_id: str, **_kwargs: Any) -> None:
            self.feed_id = feed_id
            pollers.append(feed_id)

        def poll(self) -> list[Any]:
            polled.append(self.feed_id)
            return []

    def load(reference: str) -> Any:
        if reference == "transport":
            return Transport
        if reference == "ingest":
            return lambda *_args, **_kwargs: []
        return Poller

    monkeypatch.setattr(cadence, "load_entrypoint", load)
    composition = SimpleNamespace(
        config=config,
        store=store,
        runtime=SimpleNamespace(
            feed_transport="transport",
            feed_ingest="ingest",
            stage_settings={"cadence": {}},
        ),
        capability_context=lambda capability: CapabilityContext.build(config, store, capability),
    )

    assert cadence._poll_feeds(composition) == (0, 0)
    assert transports == ["constructed"]
    assert pollers == ["active"]
    assert polled == ["active"]
    assert store.health_events[-1]["source"] == "disabled"
    assert store.health_events[-1]["event_type"] == "activation_refused"


def test_disabled_incident_feed_does_not_construct_or_block_active_sibling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    disabled = _key(CapabilityKind.incident_feed, "disabled")
    active = _key(CapabilityKind.incident_feed, "active")
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=disabled, desired_state=ActivationState.disabled
                ),
                CapabilityActivationConfig(capability=active, desired_state=ActivationState.active),
            )
        ),
        fastlane=FastlaneConfig(
            feeds=[
                FastlaneFeedConfig(feed_id="disabled", url="https://incident.test/disabled"),
                FastlaneFeedConfig(feed_id="active", url="https://incident.test/active"),
            ]
        ),
    )
    store = ActivationMemory()
    for gate in REQUIRED_ACTIVATION_GATES[CapabilityKind.incident_feed]:
        _evidence(store, active, gate)
    _apply(config, store, active, ActivationState.disabled, ActivationState.active)
    runtime = RuntimeConfig()
    transports: list[str] = []
    built_for: list[str] = []

    def load(reference: str) -> Any:
        if reference == runtime.fastlane_delivery_recovery:
            return lambda *_args, **_kwargs: ()
        if reference == runtime.fastlane_transport:
            return lambda **_kwargs: transports.append("constructed") or object()
        if reference == runtime.fastlane_poller_builder:
            return lambda *, config, transport: (
                built_for.append(config.feeds[0].feed_id)
                or (SimpleNamespace(feed_id=config.feeds[0].feed_id, poll=lambda: []),)
            )
        if reference == runtime.fastlane_service:
            return lambda **kwargs: SimpleNamespace(pollers=tuple(kwargs["pollers"]))
        if reference == runtime.fastlane_alert_gate:
            return lambda _doc: []
        pytest.fail(f"unexpected entrypoint construction: {reference}")

    monkeypatch.setattr("mip_orchestrator.composition.load_entrypoint", load)
    service = Foundation(
        config=config,
        runtime=runtime,
        paths=ConfigPaths(
            state_dir=tmp_path / "state",
            vault_dir=tmp_path / "vault",
            out_dir=tmp_path / "out",
        ),
        store=store,
    ).fastlane()

    assert transports == ["constructed"]
    assert built_for == ["active"]
    assert [poller.feed_id for poller in service.pollers] == ["active"]
    assert store.health_events[-1]["source"] == "disabled"
    assert store.health_events[-1]["event_type"] == "activation_refused"


def test_fastlane_feed_error_uses_exact_instance_and_continues_active_sibling() -> None:
    first = _key(CapabilityKind.incident_feed, "first")
    second = _key(CapabilityKind.incident_feed, "second")
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=tuple(
                CapabilityActivationConfig(
                    capability=capability, desired_state=ActivationState.active
                )
                for capability in (first, second)
            )
        ),
        fastlane=FastlaneConfig(
            feeds=[
                FastlaneFeedConfig(feed_id="first", url="https://incident.test/first"),
                FastlaneFeedConfig(feed_id="second", url="https://incident.test/second"),
            ]
        ),
    )
    store = InMemoryStore()
    for capability in (first, second):
        for gate in REQUIRED_ACTIVATION_GATES[CapabilityKind.incident_feed]:
            _evidence(store, capability, gate)
        _apply(config, store, capability, ActivationState.disabled, ActivationState.active)
    polled: list[str] = []

    class Poller:
        def __init__(self, feed_id: str, *, fail: bool = False) -> None:
            self.feed_id = feed_id
            self.fail = fail

        def poll(self) -> list[Any]:
            polled.append(self.feed_id)
            if self.fail:
                raise FeedTextTooLong("bounded parser rejection")
            return []

    service = FastlaneService(
        store=store,
        pollers=[
            AuthorizedPoller(
                CapabilityContext.build(config, store, first), Poller("first", fail=True)
            ),
            AuthorizedPoller(CapabilityContext.build(config, store, second), Poller("second")),
        ],
        delivery_factory=lambda: None,
        recipient="operator@example.test",
        alert_gate=lambda _doc: [],
        config=config,
        clock=lambda: NOW,
    )

    service.run_once()
    assert polled == ["first", "second"]
    assert store.health_events[-1]["source"] == "first"
    assert store.health_events[-1]["event_type"] == "feed_degraded"
    assert store.health_events[-1]["error_type"] == "FeedTextTooLong"


def test_legacy_feed_gate_revocation_does_not_replace_predicate_authority() -> None:
    first = _key(CapabilityKind.incident_feed, "first")
    second = _key(CapabilityKind.incident_feed, "second")
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=tuple(
                CapabilityActivationConfig(
                    capability=capability, desired_state=ActivationState.active
                )
                for capability in (first, second)
            )
        ),
        fastlane=FastlaneConfig(
            feeds=[
                FastlaneFeedConfig(feed_id="first", url="https://incident.test/first"),
                FastlaneFeedConfig(feed_id="second", url="https://incident.test/second"),
            ]
        ),
    )
    store = InMemoryStore()
    contexts: dict[CapabilityKey, CapabilityContext] = {}
    for capability in (first, second):
        for gate in REQUIRED_ACTIVATION_GATES[CapabilityKind.incident_feed]:
            _evidence(store, capability, gate)
        _apply(config, store, capability, ActivationState.disabled, ActivationState.active)
        contexts[capability] = CapabilityContext.build(config, store, capability)
    polled: list[str] = []

    class Poller:
        def __init__(self, feed_id: str) -> None:
            self.feed_id = feed_id

        def poll(self) -> list[Any]:
            polled.append(self.feed_id)
            return []

    pollers = [
        AuthorizedPoller(contexts[first], Poller("first")),
        AuthorizedPoller(contexts[second], Poller("second")),
    ]
    _evidence(store, first, ActivationGateKind.feed_approval, satisfied=False)
    service = FastlaneService(
        store=store,
        pollers=pollers,
        delivery_factory=lambda: None,
        recipient="operator@example.test",
        alert_gate=lambda _doc: [],
        config=config,
        clock=lambda: NOW,
    )

    service.run_once()
    assert polled == ["first", "second"]


def test_empty_watch_feed_list_remains_a_noop_without_activation_store_access() -> None:
    composition = SimpleNamespace(config=AppConfig())
    assert cadence._poll_feeds(composition) == (0, 0)


def test_fastlane_restart_finalizes_only_accepted_smtp_truth_without_transport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    store = InMemoryStore()
    capability = _key(CapabilityKind.incident_feed, "now-disabled")
    active_config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=capability, desired_state=ActivationState.active
                ),
            )
        ),
        fastlane=FastlaneConfig(
            feeds=[FastlaneFeedConfig(feed_id="now-disabled", url="https://incident.test")]
        ),
    )
    for gate in REQUIRED_ACTIVATION_GATES[CapabilityKind.incident_feed]:
        _evidence(store, capability, gate)
    _apply(active_config, store, capability, ActivationState.disabled, ActivationState.active)

    recovery_household = HouseholdId("hh-recovery-attribution")

    def claimed(
        key: str,
        *,
        accepted: bool,
        kind: RenderKind = RenderKind.dossier,
        event_id: EventId | None = None,
    ) -> tuple[str, str]:
        render_id = store.create_draft(
            RenderDoc(kind=kind, household=recovery_household), actor="assembler"
        )
        store.transition(render_id, RenderStatus.review_pending, by="assembler")
        store.transition(render_id, RenderStatus.review_passed, by="gates")
        claim = store.claim_delivery(
            key,
            render_id=render_id,
            channel="email",
            event_id=event_id,
            now=NOW,
            lease_seconds=300,
        )
        assert claim is not None and claim.claim_token is not None
        store.prepare_delivery(
            key,
            claim.claim_token,
            DeliveryManifest(
                delivery_key=key,
                render_id=render_id,
                households=(recovery_household,),
            ),
        )
        if accepted:
            store.mark_delivery_accepted(
                key,
                claim.claim_token,
                transport_message_id=f"message:{key}",
                accepted_at=NOW,
            )
        return str(render_id), claim.claim_token

    accepted_render, _ = claimed("accepted", accepted=True)
    accepted_alert_render, _ = claimed(
        "accepted-alert",
        accepted=True,
        kind=RenderKind.alert,
        event_id=EventId("event-accepted-alert"),
    )
    unaccepted_render, _ = claimed("unaccepted", accepted=False)
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=capability, desired_state=ActivationState.disabled
                ),
            )
        ),
        fastlane=FastlaneConfig(
            feeds=[FastlaneFeedConfig(feed_id="now-disabled", url="https://incident.test")]
        ),
    )
    _apply(config, store, capability, ActivationState.active, ActivationState.disabled)
    runtime = RuntimeConfig()
    resolved: list[str] = []

    def load(reference: str):
        resolved.append(reference)
        if reference == runtime.fastlane_delivery_recovery:
            return recover_smtp_delivery_receipts
        if reference == runtime.fastlane_service:
            return lambda **kwargs: SimpleNamespace(pollers=tuple(kwargs["pollers"]))
        if reference == runtime.fastlane_alert_gate:
            return lambda _doc: []
        pytest.fail("recovery constructed a transport, poller, or delivery")

    monkeypatch.setattr("mip_orchestrator.composition.load_entrypoint", load)
    foundation = Foundation(
        config=config,
        runtime=runtime,
        paths=ConfigPaths(
            state_dir=tmp_path / "state",
            vault_dir=tmp_path / "vault",
            out_dir=tmp_path / "out",
        ),
        store=store,
    )

    service = foundation.fastlane()
    assert service.pollers == ()
    assert resolved == [
        runtime.fastlane_delivery_recovery,
        runtime.fastlane_service,
        runtime.fastlane_alert_gate,
    ]
    assert store.delivery_receipt("accepted") is not None
    assert store.render_status(accepted_render) is RenderStatus.delivered
    assert store.delivery_receipt("accepted-alert") is not None
    assert store.render_status(accepted_alert_render) is RenderStatus.delivered
    assert store.delivery_receipt("unaccepted") is None
    assert store.render_status(unaccepted_render) is RenderStatus.review_passed
    assert [(row[0], row[1]) for row in store.appearances] == [
        (recovery_household, accepted_render)
    ]


@pytest.mark.parametrize("kind", (CapabilityKind.watch_feed, CapabilityKind.incident_feed))
def test_authorized_poller_rejects_cross_feed_hits_before_any_store_effect(
    kind: CapabilityKind,
) -> None:
    capability = _key(kind, "feed-a")
    configured = (
        {"watch": WatchConfig(feeds=[WatchFeedConfig(feed_id="feed-a", url="https://a")])}
        if kind is CapabilityKind.watch_feed
        else {
            "fastlane": FastlaneConfig(
                feeds=[FastlaneFeedConfig(feed_id="feed-a", url="https://a")]
            )
        }
    )
    config = AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=capability, desired_state=ActivationState.active
                ),
            )
        ),
        **configured,
    )
    store = ActivationMemory()
    for gate in REQUIRED_ACTIVATION_GATES[kind]:
        _evidence(store, capability, gate)
    _apply(config, store, capability, ActivationState.disabled, ActivationState.active)
    poller = AuthorizedPoller(
        CapabilityContext.build(config, store, capability),
        SimpleNamespace(poll=lambda: [SimpleNamespace(feed_id="feed-b")]),
    )

    with pytest.raises(ActivationRefused, match="another activation instance"):
        poller.poll()


@pytest.mark.parametrize(
    ("kind", "forbidden"),
    (
        (CapabilityKind.watch_feed, ProductionEffect.delivery),
        (CapabilityKind.incident_feed, ProductionEffect.queue),
    ),
)
def test_active_fixture_source_cannot_borrow_another_effect(kind, forbidden) -> None:
    capability = _key(kind, "fixture-source")
    config = _config(capability, ActivationState.active)
    configured = (
        {
            "watch": WatchConfig(
                feeds=[WatchFeedConfig(feed_id="fixture-source", url="https://source.test/feed")]
            )
        }
        if kind is CapabilityKind.watch_feed
        else {
            "fastlane": FastlaneConfig(
                feeds=[FastlaneFeedConfig(feed_id="fixture-source", url="https://source.test/feed")]
            )
        }
    )
    config = config.model_copy(update=configured)
    store = ActivationMemory()
    _apply(config, store, capability, ActivationState.disabled, ActivationState.active)
    context = CapabilityContext.build(config, store, capability)
    context.authorize(ProductionEffect.render)
    with pytest.raises(ActivationRefused, match="never owns production effect"):
        context.authorize(forbidden)


def test_active_delivery_fixture_cannot_stand_in_for_an_originating_source() -> None:
    delivery = _key(CapabilityKind.new_flow_delivery)
    config = _config(delivery, ActivationState.active)
    store = ActivationMemory()
    _apply(config, store, delivery, ActivationState.disabled, ActivationState.active)
    context = CapabilityContext.build(
        config,
        store,
        delivery,
        credentials={"MIP_SMTP_PASSWORD": True, "MIP_SMTP_USER": True},
    )
    context.authorize(ProductionEffect.delivery)
    constructed = []
    with pytest.raises(ActivationRefused, match="cannot stand in for an originating source"):
        ScopedDelivery.construct(context, context, lambda: constructed.append("transport"))
    assert constructed == []
