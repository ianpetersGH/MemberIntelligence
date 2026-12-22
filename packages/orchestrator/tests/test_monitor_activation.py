from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from mip_contracts.activation import CapabilityKey, RequirementPredicateResult, SourceUseTerms
from mip_contracts.config import AppConfig
from mip_contracts.enums import (
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    MonitorRoute,
    RequirementPredicateKind,
)
from mip_contracts.testing import InMemoryStore
from mip_orchestrator.activation import CapabilityContext
from mip_orchestrator.cadence import _poll_feeds
from mip_orchestrator.composition import runtime_capability_dependencies

NOW = datetime(2026, 9, 10, 3, tzinfo=UTC)
CAPABILITY = CapabilityKey(kind=CapabilityKind.watch_feed, instance="current-provider-monitor")


def _config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "activation": {
                "capabilities": [{"capability": CAPABILITY.model_dump(), "desired_state": "active"}]
            },
            "routing": {
                "entries": [
                    {
                        "task": "research_r4",
                        "chain": ["deepseek/deepseek-v4-flash-0731"],
                        "search_backend": "gateway_web_plugin",
                    }
                ]
            },
            "watch": {
                "feeds": [
                    {
                        "feed_id": "current-provider-monitor",
                        "url": "monitor:r4",
                        "poller_entrypoint": (
                            "mip_orchestrator.monitor:CurrentProviderMonitorPoller"
                        ),
                    }
                ],
                "monitor": {
                    "route_policy": {
                        "route": "R4",
                        "policy_version": "incumbent-2026-09",
                        "recorded_by": "agent for #93",
                        "evidence_ref": "fixture:monitor-policy",
                    }
                },
            },
        }
    )


def test_unset_route_credential_names_predicate_and_constructs_no_probe() -> None:
    store = InMemoryStore()
    config = _config()
    store.append_source_use_terms(
        SourceUseTerms(
            capability=CAPABILITY,
            terms_ref="terms:openrouter-business-api-no-training",
            permitted_uses=("business API research", "no-training account use"),
            commercial_basis=CommercialBasis.subscription,
            credential_reference="OPENROUTER_API_KEY",
            recorded_by="agent for #93",
            recorded_at=NOW,
        )
    )
    owner = SimpleNamespace(
        config=config,
        store=store,
        config_path=None,
        runtime=SimpleNamespace(phase85_effect_authorizer="fixture:effect-authorizer"),
    )
    dependencies = runtime_capability_dependencies(owner, CAPABILITY)
    assert dependencies.credential_references == ("OPENROUTER_API_KEY",)
    context = CapabilityContext.build(
        config,
        store,
        CAPABILITY,
        credentials={"OPENROUTER_API_KEY": False},
        versions={CAPABILITY: dependencies.versions},
        credential_references=dependencies.credential_references,
        now=NOW,
    )
    status = context._current().status
    assert status.state is CapabilityState.pending
    assert status.unsatisfied_predicates == (RequirementPredicateKind.credential_present,)
    assert status.predicates[-1].subject == "OPENROUTER_API_KEY"

    constructions: list[str] = []
    composition = SimpleNamespace(
        config=config,
        store=store,
        runtime=SimpleNamespace(stage_settings={}),
        capability_context=lambda _capability: context,
        monitor_probe=lambda _route: constructions.append("probe"),
    )
    assert _poll_feeds(composition, now=NOW) == (0, 0)
    assert constructions == []
    assert store.health_events[-1]["event_type"] == "activation_refused"


def test_monitor_subtree_changes_the_watch_feed_fingerprint() -> None:
    store = InMemoryStore()
    config = _config()
    owner = SimpleNamespace(
        config=config,
        store=store,
        config_path=None,
        runtime=SimpleNamespace(phase85_effect_authorizer="fixture:effect-authorizer"),
    )
    dependencies = runtime_capability_dependencies(owner, CAPABILITY)
    first = (
        CapabilityContext.build(
            config,
            store,
            CAPABILITY,
            credentials={"OPENROUTER_API_KEY": False},
            versions={CAPABILITY: dependencies.versions},
            credential_references=dependencies.credential_references,
            now=NOW,
        )
        ._current()
        .status.fingerprint
    )
    changed = config.model_copy(
        update={
            "watch": config.watch.model_copy(
                update={"monitor": config.watch.monitor.model_copy(update={"cadence_days": 21})}
            )
        }
    )
    owner.config = changed
    changed_dependencies = runtime_capability_dependencies(owner, CAPABILITY)
    second = (
        CapabilityContext.build(
            changed,
            InMemoryStore(),
            CAPABILITY,
            credentials={"OPENROUTER_API_KEY": False},
            versions={CAPABILITY: changed_dependencies.versions},
            credential_references=changed_dependencies.credential_references,
            now=NOW,
        )
        ._current()
        .status.fingerprint
    )
    assert first is not None and second is not None
    assert first.digest != second.digest


def test_cascade_activation_requires_both_current_provider_credentials(monkeypatch) -> None:
    store = InMemoryStore()
    config = _config()
    owner = SimpleNamespace(
        config=config,
        store=store,
        config_path=None,
        runtime=SimpleNamespace(phase85_effect_authorizer="fixture:effect-authorizer"),
    )
    monkeypatch.setattr(
        "mip_orchestrator.composition.Composition.monitor_route_policy",
        lambda _owner: SimpleNamespace(
            route=MonitorRoute.R4_THEN_RETRIEVAL,
            policy_version="research-route-policy-1.0.0",
        ),
    )

    dependencies = runtime_capability_dependencies(owner, CAPABILITY)

    assert dependencies.credential_references == (
        "OPENROUTER_API_KEY",
        "MIP_RETRIEVAL_PARALLEL_API_KEY",
    )
    context = CapabilityContext.build(
        config,
        store,
        CAPABILITY,
        credentials={"OPENROUTER_API_KEY": True, "MIP_RETRIEVAL_PARALLEL_API_KEY": False},
        versions={CAPABILITY: dependencies.versions},
        credential_references=dependencies.credential_references,
        now=NOW,
    )
    status = context._current().status
    assert status.state is CapabilityState.pending
    credential = next(
        row
        for row in status.predicates
        if row.predicate is RequirementPredicateKind.credential_present
    )
    assert credential.satisfied is False
    assert "MIP_RETRIEVAL_PARALLEL_API_KEY" in credential.subject


def test_three_recorded_outage_receipts_degrade_monitor_activation() -> None:
    store = InMemoryStore()
    config = _config()
    store.append_source_use_terms(
        SourceUseTerms(
            capability=CAPABILITY,
            terms_ref="terms:openrouter-business-api-no-training",
            permitted_uses=("business API research", "no-training account use"),
            commercial_basis=CommercialBasis.subscription,
            credential_reference="OPENROUTER_API_KEY",
            recorded_by="agent for #93",
            recorded_at=NOW,
        )
    )
    owner = SimpleNamespace(
        config=config,
        store=store,
        config_path=None,
        runtime=SimpleNamespace(phase85_effect_authorizer="fixture:effect-authorizer"),
    )
    dependencies = runtime_capability_dependencies(owner, CAPABILITY)
    active = CapabilityContext.build(
        config,
        store,
        CAPABILITY,
        credentials={"OPENROUTER_API_KEY": True},
        versions={CAPABILITY: dependencies.versions},
        credential_references=dependencies.credential_references,
        now=NOW,
    )
    assert active._current().status.state is CapabilityState.active
    for day in range(1, 4):
        store.append_requirement_observation(
            RequirementPredicateResult(
                capability=CAPABILITY,
                predicate=RequirementPredicateKind.execution_receipt_recent,
                satisfied=False,
                subject=f"monitor cycle outage {day}",
                observed="provider outage",
                observed_at=NOW.replace(day=NOW.day + day),
            )
        )

    degraded = CapabilityContext.build(
        config,
        store,
        CAPABILITY,
        credentials={"OPENROUTER_API_KEY": True},
        versions={CAPABILITY: dependencies.versions},
        credential_references=dependencies.credential_references,
        now=NOW.replace(day=NOW.day + 3),
    )

    assert degraded._current().status.state is CapabilityState.degraded
    assert degraded._current().status.consecutive_failures == 3
