"""Acceptance proofs for automatic scoped capability reconciliation."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mip_contracts.activation import CapabilityKey, RequirementPredicateResult, SourceUseTerms
from mip_contracts.config import (
    ActivationRegistryConfig,
    AppConfig,
    CapabilityActivationConfig,
    DeliveryConfig,
    EmailConfig,
)
from mip_contracts.enums import (
    ActivationState,
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    RequirementPredicateKind,
)
from mip_contracts.testing import InMemoryStore
from mip_orchestrator.activation import (
    ActivationRefused,
    CapabilityContext,
    capability_dependencies,
    readiness_report,
    reconcile_capability,
)
from mip_orchestrator.phase85 import capability_delivery_authorizer

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
DELIVERY = CapabilityKey(kind=CapabilityKind.new_flow_delivery)


def _config(*, recipient: str = "operator@example.com", unrelated_days: int = 60) -> AppConfig:
    return AppConfig(
        activation=ActivationRegistryConfig(
            capabilities=(
                CapabilityActivationConfig(
                    capability=DELIVERY,
                    desired_state=ActivationState.active,
                ),
            )
        ),
        delivery=DeliveryConfig(
            email=EmailConfig(recipient=recipient),
            alert_recipient_allowlist=(recipient,),
        ),
        cadence={"resweep_days": unrelated_days},
    )


def _reconcile(config: AppConfig, store: InMemoryStore, *, now: datetime = NOW):
    return reconcile_capability(
        config,
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        now=now,
    )


def _receipt(store: InMemoryStore, satisfied: bool, at: datetime) -> None:
    store.append_requirement_observation(
        RequirementPredicateResult(
            capability=DELIVERY,
            predicate=RequirementPredicateKind.execution_receipt_recent,
            inspected=True,
            satisfied=satisfied,
            subject="smtp delivery",
            observed="success" if satisfied else "failure",
            observed_at=at,
        )
    )


def test_reconcile_activates_idempotently_and_ignores_unrelated_config() -> None:
    store = InMemoryStore()
    first = _reconcile(_config(), store)
    assert first.state is CapabilityState.active
    assert len(store.activation_transitions(DELIVERY)) == 1

    second = _reconcile(_config(unrelated_days=90), store, now=NOW + timedelta(minutes=1))
    assert second.state is CapabilityState.active
    assert len(store.activation_transitions(DELIVERY)) == 1


def test_matching_disabled_transition_is_applied_but_never_ready() -> None:
    store = InMemoryStore()
    config = _config().model_copy(
        update={
            "activation": ActivationRegistryConfig(
                capabilities=(CapabilityActivationConfig(capability=DELIVERY),)
            )
        }
    )
    reconcile_capability(
        config,
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        now=NOW,
    )

    [row] = readiness_report(
        config,
        store,
        generated_at=NOW,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
    ).capabilities
    assert row.config_applied is True
    assert row.ready is False
    assert not any(row.effects.model_dump().values())


def test_material_source_or_recipient_change_is_detected_and_suspends() -> None:
    store = InMemoryStore()
    _reconcile(_config(), store)
    original = store.latest_activation_transition(DELIVERY)
    assert original is not None

    changed = _config(recipient="alerts@example.com")
    [drifted_readiness] = readiness_report(changed, store, generated_at=NOW).capabilities
    assert drifted_readiness.config_applied is False
    suspended = _reconcile(changed, store, now=NOW + timedelta(minutes=1))
    assert suspended.state is CapabilityState.suspended
    suspension = store.latest_activation_transition(DELIVERY)
    assert suspension is not None
    assert suspension.capability_fingerprint != original.capability_fingerprint
    suspended_context = CapabilityContext.build(
        changed,
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        now=NOW + timedelta(minutes=1),
        auto_reconcile=False,
    )
    with pytest.raises(ActivationRefused):
        suspended_context.authorize_active()

    recovered = _reconcile(changed, store, now=NOW + timedelta(minutes=2))
    assert recovered.state is CapabilityState.active
    assert len(store.activation_transitions(DELIVERY)) == 3
    CapabilityContext.build(
        changed,
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        now=NOW + timedelta(minutes=2),
        auto_reconcile=False,
    ).authorize_active()


def test_recorded_failures_degrade_and_success_recovers() -> None:
    store = InMemoryStore()
    config = _config()
    _reconcile(config, store)
    for index in range(3):
        _receipt(store, False, NOW + timedelta(minutes=index + 1))
    degraded = _reconcile(config, store, now=NOW + timedelta(minutes=4))
    assert degraded.state is CapabilityState.degraded

    _receipt(store, True, NOW + timedelta(minutes=5))
    projected_recovery = CapabilityContext.build(
        config,
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        now=NOW + timedelta(minutes=6),
        auto_reconcile=False,
    )
    with pytest.raises(ActivationRefused):
        projected_recovery.authorize_active()
    recovered = _reconcile(config, store, now=NOW + timedelta(minutes=6))
    assert recovered.state is CapabilityState.active
    CapabilityContext.build(
        config,
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        now=NOW + timedelta(minutes=6),
        auto_reconcile=False,
    ).authorize_active()


def test_future_execution_receipts_cannot_degrade_or_recover_current_state() -> None:
    store = InMemoryStore()
    config = _config()
    _reconcile(config, store)
    for index in range(3):
        _receipt(store, False, NOW + timedelta(days=1, minutes=index))
    status = _reconcile(config, store, now=NOW + timedelta(minutes=1))
    assert status.state is CapabilityState.active
    assert status.consecutive_failures == 0


def test_future_or_uninspected_observation_cannot_supply_fingerprint_metadata() -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    for inspected, offset in ((True, timedelta(days=1)), (False, timedelta())):
        for predicate, subject, observed in (
            (RequirementPredicateKind.identity_map_available, "identity map", "v2"),
            (RequirementPredicateKind.credential_present, "MIP_SOURCE_TOKEN", "set"),
        ):
            store = InMemoryStore()
            store.append_requirement_observation(
                RequirementPredicateResult(
                    capability=capability,
                    predicate=predicate,
                    inspected=inspected,
                    satisfied=True if inspected else None,
                    subject=subject,
                    observed=observed,
                    observed_at=NOW + offset,
                )
            )
            dependencies = capability_dependencies(AppConfig(), store, capability, now=NOW)
            if predicate is RequirementPredicateKind.identity_map_available:
                assert dependencies.versions.identity_map_version is None
            else:
                assert dependencies.credential_references is None


def test_source_permission_cannot_enable_delivery_without_its_two_smtp_credentials() -> None:
    store = InMemoryStore()
    source = CapabilityKey(kind=CapabilityKind.paid_vendor, instance="vendor")
    store.append_source_use_terms(
        SourceUseTerms(
            capability=source,
            terms_ref="terms:vendor",
            permitted_uses=("research",),
            commercial_basis=CommercialBasis.subscription,
            recorded_by="test",
            recorded_at=NOW,
        )
    )
    status = reconcile_capability(
        _config(),
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": False},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        now=NOW,
    )
    assert status.state is CapabilityState.pending
    assert status.unsatisfied_predicates == (RequirementPredicateKind.credential_present,)


def test_context_build_opportunistically_reconciles_memory_store() -> None:
    store = InMemoryStore()
    context = CapabilityContext.build(
        _config(),
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        now=NOW,
    )
    context.authorize_active()
    assert store.latest_activation_transition(DELIVERY) is not None


def test_capability_context_expires_under_an_advanced_injected_clock() -> None:
    store = InMemoryStore()
    config = _config()
    _reconcile(config, store)
    instant = [NOW]
    context = CapabilityContext.build(
        config,
        store,
        DELIVERY,
        credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
        credential_references=("MIP_SMTP_PASSWORD", "MIP_SMTP_USER"),
        clock=lambda: instant[0],
        auto_reconcile=False,
    )
    context.authorize_active()
    authorizer = capability_delivery_authorizer(context)
    assert authorizer() == (True, context.authorized_fingerprint())
    instant[0] += timedelta(seconds=1)
    context.authorize_active()
    with authorizer.effect_operation():
        assert authorizer()[0] is True
        instant[0] += timedelta(minutes=6)
        assert authorizer()[0] is False
    with pytest.raises(ActivationRefused, match="expired"):
        context.authorize_active()
    authorized, fingerprint = authorizer()
    assert authorized is False
    assert fingerprint != context._token[1]


def test_only_the_reconciler_and_cli_append_activation_transitions() -> None:
    root = Path(__file__).resolve().parents[3]
    callers: set[str] = set()
    for path in root.glob("packages/*/src/**/*.py"):
        if "testing" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            direct_append = node.func.attr == "append_activation_transition"
            service_apply = (
                node.func.attr == "apply"
                and isinstance(node.func.value, ast.Call)
                and isinstance(node.func.value.func, ast.Name)
                and node.func.value.func.id == "ActivationTransitionService"
            )
            if direct_append or service_apply:
                callers.add(str(path.relative_to(root)))
    assert callers == {
        "packages/orchestrator/src/mip_orchestrator/activation.py",
        "packages/orchestrator/src/mip_orchestrator/cli/activation.py",
    }
