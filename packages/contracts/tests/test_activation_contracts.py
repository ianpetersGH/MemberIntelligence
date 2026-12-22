"""Phase 8.1 activation contracts and checked fail-closed configuration."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from itertools import product
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from mip_contracts.activation import (
    ABSENT_FINGERPRINT_INPUT_DIGEST,
    CAPABILITY_PRODUCTION_EFFECTS,
    CAPABILITY_REQUIREMENTS,
    CAPABILITY_STATE_TRANSITIONS,
    PLURAL_CAPABILITY_KINDS,
    REQUIRED_ACTIVATION_GATES,
    ActivationGateEvidence,
    ActivationGateEvidenceRequest,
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
    SourceUseTerms,
    activation_request_fingerprint,
    capability_fingerprint_digest,
    capability_state_transition_allowed,
)
from mip_contracts.config import (
    ActivationRegistryConfig,
    AppConfig,
    CapabilityActivationConfig,
    CapabilityFailurePolicy,
)
from mip_contracts.enums import (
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
from mip_contracts.store import (
    ActivationReader,
    ActivationRequirementReader,
    ActivationRequirementStore,
    ActivationRequirementWriter,
    ActivationStore,
    ActivationWriter,
)

NOW = datetime(2026, 8, 8, 12, 0, tzinfo=UTC)
CHECKSUM = "a" * 64


def key(kind: CapabilityKind, instance: str | None = None) -> CapabilityKey:
    return CapabilityKey(kind=kind, instance=instance)


def test_activation_enums_are_the_frozen_closed_vocabulary() -> None:
    assert [state.value for state in ActivationState] == [
        "disabled",
        "capture_only",
        "fixture",
        "shadow",
        "active",
    ]
    assert [kind.value for kind in CapabilityKind] == [
        "patron_crm",
        "retail_ticketing",
        "pms",
        "paid_vendor",
        "access_rfid",
        "watch_feed",
        "incident_feed",
        "new_flow_delivery",
    ]
    assert {gate.value for gate in ActivationGateKind} == {
        "source_contract",
        "identity_map",
        "permitted_use",
        "commercial_classification",
        "data_granularity_retention",
        "privacy_basis",
        "feed_approval",
        "mailbox_ownership",
    }
    assert [state.value for state in CapabilityState] == [
        "unconfigured",
        "disabled",
        "pending",
        "active",
        "suspended",
        "degraded",
    ]
    assert [trigger.value for trigger in TransitionTrigger] == [
        "operator",
        "config",
        "requirement",
        "failure",
        "recovery",
    ]
    assert [kind.value for kind in FingerprintInputKind] == [
        "config_subtree",
        "credential_ref",
        "identity_map_version",
        "schema_version",
        "source_contract_ref",
        "recipient_set",
        "route_policy_version",
        "dependency_version",
    ]
    assert [kind.value for kind in RequirementPredicateKind] == [
        "source_configured",
        "credential_present",
        "source_contract_recorded",
        "identity_map_available",
        "schema_version_supported",
        "recipient_allowed",
        "source_use_terms_recorded",
        "execution_receipt_recent",
    ]
    assert [basis.value for basis in CommercialBasis] == [
        "subscription",
        "per_call",
        "included",
        "none_required",
        "unknown",
    ]


def test_capability_state_transition_table_is_exact_and_closed() -> None:
    expected = {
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
    assert expected == CAPABILITY_STATE_TRANSITIONS
    for prior, new, trigger in product(CapabilityState, CapabilityState, TransitionTrigger):
        assert capability_state_transition_allowed(prior, new, trigger) is (
            (prior, new, trigger) in expected
        )

    status = CapabilityStatus(
        capability=key(CapabilityKind.watch_feed, "absent"),
        state=CapabilityState.unconfigured,
    )
    assert status.declared_mode is None
    assert status.ready is False
    with pytest.raises(ValidationError, match="ready exactly"):
        CapabilityStatus(
            capability=status.capability,
            state=CapabilityState.unconfigured,
            ready=True,
        )


def test_requirement_matrix_is_exact_per_capability_and_mode() -> None:
    source_only = (RequirementPredicateKind.source_configured,)
    active = {
        CapabilityKind.patron_crm: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.credential_present,
            RequirementPredicateKind.schema_version_supported,
        ),
        CapabilityKind.retail_ticketing: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.credential_present,
            RequirementPredicateKind.schema_version_supported,
        ),
        CapabilityKind.pms: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.credential_present,
            RequirementPredicateKind.schema_version_supported,
        ),
        CapabilityKind.paid_vendor: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_use_terms_recorded,
            RequirementPredicateKind.credential_present,
        ),
        CapabilityKind.access_rfid: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_contract_recorded,
            RequirementPredicateKind.identity_map_available,
            RequirementPredicateKind.source_use_terms_recorded,
            RequirementPredicateKind.schema_version_supported,
        ),
        CapabilityKind.watch_feed: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_use_terms_recorded,
            RequirementPredicateKind.credential_present,
        ),
        CapabilityKind.incident_feed: (
            RequirementPredicateKind.source_configured,
            RequirementPredicateKind.source_use_terms_recorded,
            RequirementPredicateKind.credential_present,
        ),
        CapabilityKind.new_flow_delivery: (
            RequirementPredicateKind.recipient_allowed,
            RequirementPredicateKind.credential_present,
        ),
    }
    assert set(CAPABILITY_REQUIREMENTS) == set(CapabilityKind)
    for kind in CapabilityKind:
        assert set(CAPABILITY_REQUIREMENTS[kind]) == set(ActivationState)
        assert CAPABILITY_REQUIREMENTS[kind][ActivationState.disabled] == ()
        for mode in (
            ActivationState.capture_only,
            ActivationState.fixture,
            ActivationState.shadow,
        ):
            assert CAPABILITY_REQUIREMENTS[kind][mode] == source_only
        assert CAPABILITY_REQUIREMENTS[kind][ActivationState.active] == active[kind]


def test_fingerprint_is_order_independent_and_records_absent_inputs() -> None:
    present = FingerprintInput(
        name="watch.feed:news",
        kind=FingerprintInputKind.config_subtree,
        value_digest=sha256(b"configured").hexdigest(),
    )
    absent = FingerprintInput(
        name="credential:MIP_NEWS_KEY",
        kind=FingerprintInputKind.credential_ref,
        value_digest=ABSENT_FINGERPRINT_INPUT_DIGEST,
        present=False,
    )
    digest = capability_fingerprint_digest((present, absent))
    assert digest == capability_fingerprint_digest((absent, present))
    fingerprint = CapabilityFingerprint(
        capability=key(CapabilityKind.watch_feed, "news"),
        inputs=(present, absent),
        digest=digest,
    )
    assert fingerprint.inputs[1].present is False
    with pytest.raises(ValidationError, match="fixed sentinel"):
        FingerprintInput(
            name="credential:MIP_NEWS_KEY",
            kind=FingerprintInputKind.credential_ref,
            value_digest="0" * 64,
            present=False,
        )
    with pytest.raises(ValidationError, match="does not match"):
        CapabilityFingerprint(
            capability=fingerprint.capability,
            inputs=fingerprint.inputs,
            digest="0" * 64,
        )
    predicates = tuple(
        RequirementPredicateResult(
            capability=fingerprint.capability,
            predicate=kind,
            satisfied=True,
            subject=f"subject:{kind.value}",
            observed="satisfied",
            observed_at=NOW,
        )
        for kind in CAPABILITY_REQUIREMENTS[CapabilityKind.watch_feed][ActivationState.active]
    )
    active = CapabilityStatus(
        capability=fingerprint.capability,
        declared_mode=ActivationState.active,
        state=CapabilityState.active,
        fingerprint=fingerprint,
        predicates=predicates,
        ready=True,
    )
    assert active.ready is True
    for replacement in (
        predicates[0].model_copy(update={"satisfied": False}),
        predicates[0].model_copy(update={"inspected": False, "satisfied": None}),
    ):
        failing_predicates = (replacement, *predicates[1:])
        with pytest.raises(ValidationError, match="cannot have an unsatisfied predicate"):
            CapabilityStatus(
                capability=fingerprint.capability,
                declared_mode=ActivationState.active,
                state=CapabilityState.active,
                fingerprint=fingerprint,
                predicates=failing_predicates,
                unsatisfied_predicates=(replacement.predicate,),
                ready=True,
            )
    with pytest.raises(ValidationError, match="another capability"):
        CapabilityStatus(
            capability=key(CapabilityKind.watch_feed, "sibling"),
            declared_mode=ActivationState.active,
            state=CapabilityState.active,
            fingerprint=fingerprint,
            predicates=predicates,
            ready=True,
        )
    with pytest.raises(ValidationError, match="requires a scoped fingerprint"):
        CapabilityStatus(
            capability=fingerprint.capability,
            declared_mode=ActivationState.active,
            state=CapabilityState.active,
            predicates=predicates,
            ready=True,
        )


def test_source_use_terms_unknown_basis_is_storable_and_not_affirmative() -> None:
    unknown = SourceUseTerms(
        capability=key(CapabilityKind.paid_vendor, "candidate"),
        terms_ref="terms:candidate:v1",
        permitted_uses=("member research",),
        commercial_basis=CommercialBasis.unknown,
        credential_reference="MIP_CANDIDATE_KEY",
        recorded_by="operator@example.com",
        recorded_at=NOW,
    )
    empty = unknown.model_copy(
        update={"commercial_basis": CommercialBasis.subscription, "permitted_uses": ()}
    )
    affirmative = unknown.model_copy(update={"commercial_basis": CommercialBasis.none_required})
    assert unknown.is_affirmative is False
    assert empty.is_affirmative is False
    assert affirmative.is_affirmative is True
    with pytest.raises(ValidationError):
        SourceUseTerms.model_validate({**unknown.model_dump(), "approved": True})

    uninspected = RequirementPredicateResult(
        capability=unknown.capability,
        predicate=RequirementPredicateKind.credential_present,
        inspected=False,
        satisfied=None,
        subject="MIP_CANDIDATE_KEY",
        observed="not inspected",
        observed_at=NOW,
    )
    assert uninspected.satisfied is None
    with pytest.raises(ValidationError, match="exactly when"):
        RequirementPredicateResult.model_validate({**uninspected.model_dump(), "satisfied": False})


@pytest.mark.parametrize("kind", sorted(PLURAL_CAPABILITY_KINDS, key=lambda row: row.value))
def test_plural_capability_kinds_require_an_instance(kind: CapabilityKind) -> None:
    with pytest.raises(ValidationError, match="requires a non-empty instance"):
        CapabilityKey(kind=kind)
    with pytest.raises(ValidationError):
        CapabilityKey(kind=kind, instance="   ")
    assert CapabilityKey(kind=kind, instance="source-a").instance == "source-a"


@pytest.mark.parametrize("instance", ("unconfigured", "UNCONFIGURED", " Unconfigured "))
def test_plural_capability_instances_reject_the_reserved_placeholder(instance: str) -> None:
    with pytest.raises(ValidationError, match="'unconfigured' is reserved"):
        CapabilityKey(kind=CapabilityKind.paid_vendor, instance=instance)


@pytest.mark.parametrize("kind", sorted(set(CapabilityKind) - PLURAL_CAPABILITY_KINDS))
def test_singleton_capability_kinds_forbid_an_instance(kind: CapabilityKind) -> None:
    assert CapabilityKey(kind=kind).instance is None
    with pytest.raises(ValidationError, match="singleton and forbids an instance"):
        CapabilityKey(kind=kind, instance="second")


def test_gate_matrix_is_exact_and_independent_by_capability() -> None:
    assert {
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
    } == REQUIRED_ACTIVATION_GATES
    assert set(REQUIRED_ACTIVATION_GATES) == set(CapabilityKind)


def test_effect_matrix_keeps_delivery_separate_and_non_source_owned() -> None:
    assert set(CAPABILITY_PRODUCTION_EFFECTS) == set(CapabilityKind)
    assert CAPABILITY_PRODUCTION_EFFECTS[CapabilityKind.new_flow_delivery] == (
        ProductionEffect.delivery,
    )
    assert all(
        ProductionEffect.delivery not in effects
        for kind, effects in CAPABILITY_PRODUCTION_EFFECTS.items()
        if kind is not CapabilityKind.new_flow_delivery
    )
    assert ProductionEffect.queue not in CAPABILITY_PRODUCTION_EFFECTS[CapabilityKind.paid_vendor]
    assert CAPABILITY_PRODUCTION_EFFECTS[CapabilityKind.incident_feed] == (ProductionEffect.render,)


def test_gate_evidence_is_typed_immutable_aware_and_applicable() -> None:
    request = ActivationGateEvidenceRequest(
        capability=key(CapabilityKind.paid_vendor, "wealth-source"),
        gate=ActivationGateKind.commercial_classification,
        satisfied=True,
        decision_ref="decision:paid-1",
        evidence_ref="evidence:license-1",
        actor="operator@example.com",
    )
    record = ActivationGateEvidence(
        **request.model_dump(),
        evidence_id="gate-1",
        sequence=1,
        request_fingerprint=CHECKSUM,
        at=NOW,
    )
    assert record.satisfied is True
    with pytest.raises(ValidationError, match="Input should be"):
        ActivationGateEvidenceRequest(**{**request.model_dump(), "gate": "human_h1"})
    with pytest.raises(ValidationError, match="timezone-aware"):
        ActivationGateEvidence(
            **request.model_dump(),
            evidence_id="gate-2",
            sequence=2,
            request_fingerprint=CHECKSUM,
            at=NOW.replace(tzinfo=None),
        )
    with pytest.raises(ValidationError):
        ActivationGateEvidenceRequest(**request.model_dump(), credential="secret")


def test_transition_request_and_record_freeze_explicit_apply_checksum_semantics() -> None:
    request = ActivationTransitionRequest(
        capability=key(CapabilityKind.patron_crm),
        expected_prior_state=ActivationState.disabled,
        new_state=ActivationState.capture_only,
        actor="operator@example.com",
        evidence_ref="decision:patron_crm-capture",
        config_checksum=CHECKSUM,
    )
    record = ActivationTransition(
        transition_id="transition-1",
        sequence=1,
        request_fingerprint=CHECKSUM,
        capability=request.capability,
        prior_state=request.expected_prior_state,
        new_state=request.new_state,
        actor=request.actor,
        evidence_ref=request.evidence_ref,
        config_checksum=request.config_checksum,
        at=NOW,
    )
    assert record.config_checksum == CHECKSUM
    with pytest.raises(ValidationError):
        ActivationTransitionRequest(**{**request.model_dump(), "config_checksum": "bad"})
    refresh = ActivationTransitionRequest(
        **{**request.model_dump(), "new_state": ActivationState.disabled}
    )
    assert refresh.expected_prior_state is refresh.new_state
    refreshed_record = ActivationTransition(
        **{
            **record.model_dump(),
            "prior_state": ActivationState.disabled,
            "new_state": ActivationState.disabled,
        }
    )
    assert refreshed_record.prior_state is refreshed_record.new_state
    with pytest.raises(ValidationError, match="timezone-aware"):
        ActivationTransition(**{**record.model_dump(), "at": NOW.replace(tzinfo=None)})


def test_transition_record_accepts_absent_fingerprint_for_historical_rows() -> None:
    singleton_request = ActivationTransitionRequest(
        capability=key(CapabilityKind.patron_crm),
        expected_prior_state=ActivationState.disabled,
        new_state=ActivationState.capture_only,
        actor="operator@example.com",
        evidence_ref="decision:patron_crm-capture",
        config_checksum=CHECKSUM,
    )
    plural_request = ActivationTransitionRequest(
        capability=key(CapabilityKind.paid_vendor, "wealth-source"),
        expected_prior_state=ActivationState.disabled,
        new_state=ActivationState.shadow,
        actor="operator@example.com",
        evidence_ref="decision:vendor-shadow",
        config_checksum="b" * 64,
    )
    assert singleton_request.capability_fingerprint is None
    assert singleton_request.trigger is TransitionTrigger.operator
    assert singleton_request.observed_state is None
    assert activation_request_fingerprint(singleton_request) == (
        "4d4d2c0fa0e29450d37aa2e18ffcb008dc14e6faa542120918bff2ab7bf2bb36"
    )
    assert activation_request_fingerprint(plural_request) == (
        "f400dbbe632b923bcc776098ac49ce47a139eab6d78bc9115538aaf7612f775e"
    )

    historical = ActivationTransition.model_validate(
        {
            "transition_id": "transition-historical",
            "sequence": 1,
            "request_fingerprint": activation_request_fingerprint(singleton_request),
            "capability": singleton_request.capability,
            "prior_state": singleton_request.expected_prior_state,
            "new_state": singleton_request.new_state,
            "actor": singleton_request.actor,
            "evidence_ref": singleton_request.evidence_ref,
            "config_checksum": singleton_request.config_checksum,
            "at": NOW,
        }
    )
    assert historical.capability_fingerprint is None
    assert historical.trigger is TransitionTrigger.operator
    assert historical.observed_state is None
    scoped = singleton_request.model_copy(
        update={
            "capability_fingerprint": "c" * 64,
            "trigger": TransitionTrigger.config,
            "observed_state": CapabilityState.pending,
        }
    )
    assert activation_request_fingerprint(scoped) != activation_request_fingerprint(
        singleton_request
    )
    persisted = historical.model_copy(update={"observed_state": CapabilityState.pending})
    assert persisted.observed_state is CapabilityState.pending


def test_readiness_models_represent_unknown_health_and_every_missing_gate() -> None:
    row = CapabilityReadiness(
        capability=key(CapabilityKind.patron_crm),
        desired_state=ActivationState.active,
        applied_state=ActivationState.disabled,
        config_applied=False,
        gate_evidence=(
            GateReadiness(gate=ActivationGateKind.source_contract),
            GateReadiness(gate=ActivationGateKind.identity_map),
        ),
        missing_gates=(
            ActivationGateKind.source_contract,
            ActivationGateKind.identity_map,
        ),
        staleness=SourceStaleness.unknown,
        effects=CapabilityEffects(),
        ready=False,
        reasons=("desired state is not explicitly applied",),
    )
    report = ReadinessReport(generated_at=NOW, config_checksum=CHECKSUM, capabilities=(row,))
    assert report.capabilities[0].missing_gates == (
        ActivationGateKind.source_contract,
        ActivationGateKind.identity_map,
    )
    assert report.capabilities[0].last_success_ref is None
    assert report.capabilities[0].last_success_at is None
    assert report.capabilities[0].effects == CapabilityEffects()


def test_activation_config_is_unique_and_absence_is_disabled() -> None:
    patron_crm = CapabilityActivationConfig(
        capability=key(CapabilityKind.patron_crm), desired_state=ActivationState.shadow
    )
    registry = ActivationRegistryConfig(capabilities=(patron_crm,))
    assert registry.desired_state_for(patron_crm.capability) is ActivationState.shadow
    assert patron_crm.failure_policy == CapabilityFailurePolicy(
        consecutive_failure_threshold=3,
        consecutive_success_threshold=1,
    )
    assert "failure_policy" not in patron_crm.model_dump(mode="json")
    tuned = patron_crm.model_copy(
        update={"failure_policy": CapabilityFailurePolicy(consecutive_failure_threshold=4)}
    )
    assert tuned.model_dump(mode="json")["failure_policy"] == {
        "consecutive_failure_threshold": 4,
        "consecutive_success_threshold": 1,
    }
    assert registry.desired_state_for(key(CapabilityKind.paid_vendor, "absent")) is (
        ActivationState.disabled
    )
    with pytest.raises(ValidationError, match="must be unique"):
        ActivationRegistryConfig(capabilities=(patron_crm, patron_crm))
    with pytest.raises(ValidationError):
        CapabilityActivationConfig(
            capability=key(CapabilityKind.patron_crm),
            desired_state=ActivationState.disabled,
            required_gates=[],
        )


def test_builtin_config_disables_plural_capabilities_and_checked_config_declares_monitor() -> None:
    singleton_kinds = set(CapabilityKind) - PLURAL_CAPABILITY_KINDS
    built_in = AppConfig().activation
    assert {row.capability.kind for row in built_in.capabilities} == singleton_kinds
    assert all(row.desired_state is ActivationState.disabled for row in built_in.capabilities)

    root = Path(__file__).parents[3]
    document = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    checked = ActivationRegistryConfig.model_validate(document["activation"])
    declarations = {row.capability: row.desired_state for row in checked.capabilities}
    assert all(declarations[key(kind)] is ActivationState.disabled for kind in singleton_kinds)
    assert (
        declarations[key(CapabilityKind.watch_feed, "current-provider-monitor")]
        is ActivationState.active
    )
    assert {
        capability.kind for capability in declarations if capability.kind in PLURAL_CAPABILITY_KINDS
    } == {CapabilityKind.watch_feed}


def test_activation_store_protocols_are_additive_separate_capabilities() -> None:
    class Reader:
        def activation_target_identity(self):
            return ("mip", "127.0.0.1", 5432)

        def activation_principal_posture(self):
            return None

        def activation_history_durable(self):
            return True

        @contextmanager
        def activation_operation(self, capability: CapabilityKey):
            yield

        def activation_gate_evidence(self, capability: CapabilityKey):
            return ()

        def latest_activation_gate_evidence(
            self, capability: CapabilityKey, gate: ActivationGateKind
        ):
            return None

        def activation_transitions(self, capability: CapabilityKey):
            return ()

        def latest_activation_transition(self, capability: CapabilityKey):
            return None

    class Writer:
        def require_activation_operator(self):
            return None

        def append_activation_gate_evidence(self, request: ActivationGateEvidenceRequest):
            raise NotImplementedError

        def append_activation_transition(self, request: ActivationTransitionRequest):
            raise NotImplementedError

    class Both(Reader, Writer):
        pass

    class RequirementReader:
        def requirement_observations(self, capability: CapabilityKey):
            return ()

        def latest_requirement_observation(
            self, capability: CapabilityKey, kind: RequirementPredicateKind
        ):
            return None

        def source_use_terms(self, capability: CapabilityKey):
            return ()

        def latest_source_use_terms(self, capability: CapabilityKey):
            return None

    class RequirementWriter:
        def append_requirement_observation(self, result: RequirementPredicateResult):
            return result

        def append_source_use_terms(self, terms: SourceUseTerms):
            return terms

    class RequirementBoth(RequirementReader, RequirementWriter):
        pass

    assert isinstance(Reader(), ActivationReader)
    assert isinstance(Writer(), ActivationWriter)
    assert isinstance(Both(), ActivationStore)
    assert isinstance(RequirementReader(), ActivationRequirementReader)
    assert isinstance(RequirementWriter(), ActivationRequirementWriter)
    assert isinstance(RequirementBoth(), ActivationRequirementStore)
