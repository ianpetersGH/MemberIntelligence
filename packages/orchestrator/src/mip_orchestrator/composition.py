"""The composition root.

This is the one place in the system that knows every component's name, and it knows them
as *strings* from config. Nothing here is imported: the store, the seed adapter and the
queue writer all arrive through :func:`~mip_orchestrator.entrypoints.load_entrypoint`, so
``mip-orchestrator``'s declared dependencies stay ``mip-contracts`` and PyYAML while the
``mip`` command drives six components.

Why a composition root at all: every component is written against protocols and fakes, and
something has to choose the concretions. Doing it here — once, from config — is what keeps
that choice out of the components, which is the difference between "the ladder is config"
being a claim and being a fact.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from mip_contracts.activation import CAPABILITY_PRODUCTION_EFFECTS, CapabilityKey
from mip_contracts.adoption import (
    AcceptanceEvidenceProducer,
    CandidateArtifactResolver,
    CandidateCanaryExecutor,
    CandidateIntegrityExecutor,
    CandidateSubjectKind,
    ReleaseClass,
    RequiredCheck,
    ServiceRegressionMonitor,
)
from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.enums import CapabilityKind, MonitorRoute, ProductionEffect, TaskKind
from mip_contracts.errors import ConfigError
from mip_contracts.evaluation import EvaluationExecutionSnapshot
from mip_contracts.first_party import CandidateExecutionStore, FirstPartySourceRegistration
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, DIMENSION_OF_SLOT
from mip_contracts.stages import PRE_RESERVATION_ADMISSION
from mip_contracts.testing.integrity_cases import FutureDataLeakageFixture

from .activation import (
    ActivationRefused,
    AuthorizedPoller,
    CapabilityContext,
    CapabilityDependencies,
    CapabilityScopedStore,
    ScopedDelivery,
    ScopedProductionEffects,
    capability_dependencies,
    inspect_credential_presence,
    reconcile_capability,
)
from .assessment_version import assessment_lifecycle_components, build_assessment_engine
from .bridges import (
    SETTING_CONFIG,
    SETTING_CONNECTORS,
    SETTING_LLM,
    SETTING_OUT_DIR,
    SETTING_PROFILE_SCORE_ADAPTER,
    SETTING_STORE,
    make_result_sink,
    profile_score_adapter,
)
from .budget import BudgetBook
from .config_io import (
    DEFAULT_QUEUE_READER_ENTRYPOINT,
    ConfigPaths,
    RuntimeConfig,
    ladder_with_estimates,
    load_config,
    resolve_config_path,
)
from .entrypoints import load_entrypoint, try_load_entrypoint
from .registry import StageRegistry
from .run_state import JsonFileRunStateStore, RunStateStore, StoreRunStateStore
from .runner import Runner

PHASE88_WRITER_ROLES = {
    "watch": "phase88_watch_writer",
    "timing": "phase88_timing_writer",
    "smtp": "phase88_smtp_writer",
}

_PRE_601_SLOT_FAMILIES = {spec.slot_name: spec.family.value for spec in DEFAULT_SLOT_INVENTORY}


def _project_pre_601_slot_dimensions(app_document: Any) -> Any:
    """Project dimensions onto previously valid canonical slot rows at replay only.

    Evaluation snapshots are hash-checked before this in-memory projection.  Known
    canonical names with their canonical family are safe to project even when an old
    profile selected or reordered them.  Any unknown name or changed family remains
    untouched and therefore fails the now-required ``SlotSpec.dimension`` validation.
    """
    if not isinstance(app_document, dict):
        return app_document
    inventory = app_document.get("slot_inventory")
    if not isinstance(inventory, list):
        return app_document
    projected_inventory: list[Any] = []
    changed = False
    for raw_slot in inventory:
        if not isinstance(raw_slot, dict) or "dimension" in raw_slot:
            projected_inventory.append(raw_slot)
            continue
        name = raw_slot.get("slot_name")
        family = raw_slot.get("family")
        if (
            isinstance(name, str)
            and name in _PRE_601_SLOT_FAMILIES
            and family == _PRE_601_SLOT_FAMILIES[name]
        ):
            projected_inventory.append({**raw_slot, "dimension": DIMENSION_OF_SLOT[name].value})
            changed = True
        else:
            projected_inventory.append(raw_slot)
    if not changed:
        return app_document
    return {**app_document, "slot_inventory": projected_inventory}


def _phase88_writer_store(store: Any, kind: str, *, actor: str) -> tuple[Any, bool]:
    opener = getattr(store, "open_phase88_writer", None)
    if not callable(opener):
        return store, False
    try:
        role = PHASE88_WRITER_ROLES[kind]
    except KeyError as exc:
        raise ValueError(f"unknown Phase 8.8 writer kind {kind!r}") from exc
    env_name, dsn = {
        "watch": ("MIP_FEED_CERT_PG_DSN", os.environ.get("MIP_FEED_CERT_PG_DSN", "")),
        "timing": ("MIP_FEED_TIMING_PG_DSN", os.environ.get("MIP_FEED_TIMING_PG_DSN", "")),
        "smtp": ("MIP_SMTP_AUDIT_PG_DSN", os.environ.get("MIP_SMTP_AUDIT_PG_DSN", "")),
    }[kind]
    dsn = dsn.strip()
    if not dsn:
        raise ConfigError(f"{env_name} is required for the isolated Phase 8.8 {kind} writer")
    return opener(dsn, expected_role=role, actor=actor), True


def runtime_capability_dependencies(
    owner: Any,
    capability: CapabilityKey,
    dependencies: CapabilityDependencies | None = None,
) -> CapabilityDependencies:
    """Add effect entrypoints to only the capability fingerprints that execute them."""
    dependencies = dependencies or capability_dependencies(owner.config, owner.store, capability)
    if capability.kind is CapabilityKind.watch_feed:
        feed = next(
            (row for row in owner.config.watch.feeds if row.feed_id == capability.instance), None
        )
        if feed is not None and feed.url.casefold().startswith("monitor:"):
            policy = Composition.monitor_route_policy(owner)
            route = policy.route
            references = _monitor_credential_references(owner, route)
            dependencies = replace(
                dependencies,
                credential_references=references,
                versions=replace(
                    dependencies.versions,
                    credential_reference=(references[0] if len(references) == 1 else None),
                    route_policy_version=(policy.policy_version if policy is not None else None),
                ),
            )
    effects = CAPABILITY_PRODUCTION_EFFECTS[capability.kind]
    if ProductionEffect.score in effects:
        capability_versions = replace(
            dependencies.versions,
            phase85_effect_authorizer=owner.runtime.phase85_effect_authorizer,
        )
    elif ProductionEffect.delivery in effects:
        capability_versions = replace(
            dependencies.versions,
            phase85_delivery_authorizer=owner.runtime.phase85_delivery_authorizer,
        )
    else:
        capability_versions = dependencies.versions
    return replace(dependencies, versions=capability_versions)


def _monitor_credential_references(owner: Any, route: MonitorRoute) -> tuple[str, ...]:
    """Resolve every configured route key name without inspecting or retaining its value."""

    if route is MonitorRoute.RETRIEVAL:
        return (str(load_entrypoint("mip_retrieval.settings:PARALLEL_API_KEY_ENV_VAR")),)
    if route is MonitorRoute.R4_THEN_RETRIEVAL:
        return tuple(
            dict.fromkeys(
                (
                    *_monitor_credential_references(owner, MonitorRoute.R4),
                    *_monitor_credential_references(owner, MonitorRoute.RETRIEVAL),
                )
            )
        )
    entry = next(
        (row for row in owner.config.routing.entries if row.task is TaskKind.research_r4), None
    )
    if entry is None:
        return ()
    config_path = getattr(owner, "config_path", None)
    if config_path is not None:
        inventory = load_entrypoint("mip_orchestrator.route_inventory:build_route_inventory")(
            config_path
        )
        selected = next(
            (
                row
                for row in inventory.profiles
                if row.task == TaskKind.research_r4.value
                and tuple(row.chain) == tuple(str(model) for model in entry.chain)
                and row.search_backend == (entry.search_backend or "unknown")
            ),
            None,
        )
        if selected is not None:
            return () if selected.credential_env_var is None else (selected.credential_env_var,)
    # A local Codex route has no application credential.  The shipped remote R4 route is
    # the gateway-web route represented by #430's inventory; its credential name is the
    # inventory's stable provider key, never a credential value.
    if entry.search_backend == "codex_web_search":
        return ()
    if entry.search_backend == "gateway_web_plugin":
        return ("OPENROUTER_API_KEY",)
    return ()


def _scoped_capability_context(owner: Any, capability: CapabilityKey) -> CapabilityContext:
    """Resolve exact dependencies and opportunistically reconcile through the writer DSN."""

    dependencies = runtime_capability_dependencies(owner, capability)
    credentials = inspect_credential_presence(dependencies.credential_references, os.getenv)
    versions = {capability: dependencies.versions}
    activation_dsn = os.getenv("MIP_ACTIVATION_PG_DSN", "").strip()
    durable = getattr(owner.store, "activation_history_durable", lambda: False)() is True
    if activation_dsn and durable:
        writer = load_entrypoint("mip_store:open_store")(activation_dsn, migrate=False)
        try:
            if owner.store.activation_target_identity() != writer.activation_target_identity():
                raise ConfigError(
                    "activation reconciliation database does not match the runtime database"
                )
            runtime_posture = owner.store.activation_principal_posture()
            writer_posture = writer.activation_principal_posture()
            if (
                runtime_posture.principal == writer_posture.principal
                or not runtime_posture.runtime_authority_allowed
                or runtime_posture.activation_authority_allowed
                or not writer_posture.activation_authority_allowed
                or writer_posture.runtime_authority_allowed
            ):
                raise ConfigError("activation reconciliation principal separation is unsafe")
            writer.require_activation_operator()
            reconcile_capability(
                owner.config,
                writer,
                capability,
                credentials=credentials,
                versions=versions,
                credential_references=dependencies.credential_references,
                now=datetime.now(tz=UTC),
                dependency_reader=owner.store,
            )
        finally:
            writer.close()
    return CapabilityContext.build(
        owner.config,
        owner.store,
        capability,
        credentials=credentials,
        versions=versions,
        credential_references=dependencies.credential_references,
        auto_reconcile=not durable,
    )


@dataclass
class Composition:
    """Everything the CLI needs, wired."""

    config: AppConfig
    runtime: RuntimeConfig
    paths: ConfigPaths
    store: Any
    run_state: RunStateStore
    registry: StageRegistry
    ladder: tuple[StageSpec, ...]
    budgets: BudgetBook
    runner: Runner
    llm: Any = None
    gates: Any = None
    entity_resolver: Any = None
    #: Component config blocks lifted out of ``config.yaml`` (``llm:`` today).
    components: dict[str, Any] = field(default_factory=dict)
    #: The config file actually loaded, or ``None`` when built-in defaults were used.
    config_path: Path | None = None
    # -- the component surfaces the CLI reaches, all by name ----------------------------

    def seed_adapter(self, **kwargs: Any) -> Any:
        return load_entrypoint(self.runtime.seed_adapter)(**kwargs)

    def phase88_writer_store(self, kind: str, *, actor: str) -> tuple[Any, bool]:
        return _phase88_writer_store(self.store, kind, actor=actor)

    def vault(self) -> Any:
        """The immutable raw store. Rooted where ``runtime.vault_dir`` says."""
        return load_entrypoint(self.runtime.vault)(self.paths.vault_dir)

    def queue_writer(self) -> Any:
        """``entry``'s fire function — ``candidate_queue``'s single writer (C.2)."""
        return load_entrypoint(self.runtime.queue_writer)

    def queue_reader(self) -> Any:
        return load_entrypoint(self.runtime.queue_reader)

    def monitor_probe(self, route: MonitorRoute) -> Any:
        """Construct exactly the current recorded monitor route at the composition root."""

        if route is MonitorRoute.R4:
            factory = load_entrypoint(self.runtime.monitor_r4_probe)
            return factory(composition=self)
        if route is MonitorRoute.RETRIEVAL:
            factory = load_entrypoint(self.runtime.monitor_retrieval_probe)
            return factory(composition=self)
        if route is MonitorRoute.R4_THEN_RETRIEVAL:
            factory = load_entrypoint("mip_orchestrator.monitor:CascadingMonitorProbe")
            return factory(
                primary=self.monitor_probe(MonitorRoute.R4),
                fallback=self.monitor_probe(MonitorRoute.RETRIEVAL),
            )
        raise ValueError(f"unknown monitor route {route!r}")

    def monitor_route_policy(self) -> Any:
        """Resolve #430's adopted route before falling back to the M4 config record."""

        reference = getattr(
            self.runtime,
            "monitor_route_policy_resolver",
            "mip_orchestrator.monitor:resolve_monitor_route_policy",
        )
        resolver = load_entrypoint(reference)
        return resolver(
            store=self.store,
            fallback=self.config.watch.monitor.route_policy,
            config_path=getattr(self, "config_path", None),
        )

    def queued_executions(self) -> list[tuple[Any, str | None]]:
        """Read guarded queue work without discarding an exact first-party effect."""

        if self.runtime.queue_reader == DEFAULT_QUEUE_READER_ENTRYPOINT:
            return list(load_entrypoint("mip_entry.queue:queued_executions")(self.store))
        return [
            (household, None)
            for household in load_entrypoint(self.runtime.queue_reader)(self.store)
        ]

    def entry_detectors(self) -> list[Any]:
        """Instantiate config-named detectors at the sole cross-component boundary."""
        return [
            load_entrypoint(reference)(
                store=self.store, config=self.config, resolver=self.entity_resolver
            )
            for reference in self.runtime.entry_detectors
        ]

    def detect_entries(self, since: Any) -> list[Any]:
        """Run the entry component's pure detector registry through its public seam."""
        return list(load_entrypoint(self.runtime.detector_runner)(since, self.entry_detectors()))

    def capability_context(self, capability: CapabilityKey) -> CapabilityContext:
        """Open an explicit Phase-8 context without changing established MVP flows."""

        return _scoped_capability_context(self, capability)

    def capability_effects(self, capability: CapabilityKey) -> ScopedProductionEffects:
        """Give a new capability only guarded production mutation methods."""

        context = self.capability_context(capability)
        return ScopedProductionEffects(context, self.store, self.store, self.store, self.store)

    def capability_delivery(
        self, capability: CapabilityKey, factory: Callable[[], Any]
    ) -> ScopedDelivery:
        """Require both the originating source and the separate delivery authority."""

        return ScopedDelivery.construct(
            self.capability_context(capability),
            self.capability_context(CapabilityKey(kind=CapabilityKind.new_flow_delivery)),
            factory,
        )

    def phase85_effect_authorizer(self, registration: FirstPartySourceRegistration) -> Any:
        """Build the source-bound Phase-8.5 score authorizer from current authority."""

        persisted = self.store.first_party_source(
            registration.source_id, registration.evidence_scope
        )
        if persisted != registration:
            raise ConfigError("Phase 8.5 source registration is missing or does not match")
        context = self.capability_context(registration.capability)
        factory = load_entrypoint(self.runtime.phase85_effect_authorizer)
        return factory(context, registration)

    def phase85_delivery_authorizer(self) -> Any:
        """Build the independent Phase-8.5 delivery authorizer."""

        capability = CapabilityKey(kind=CapabilityKind.new_flow_delivery)
        context = self.capability_context(capability)
        factory = load_entrypoint(self.runtime.phase85_delivery_authorizer)
        return factory(context)

    def first_party_sources(self) -> Any:
        """Build the production Phase-8.3 materializer/detector application seam."""
        return load_entrypoint("mip_orchestrator.first_party:FirstPartySourceService")(self)

    def integrity_floor_runner(self, candidate_executor: CandidateIntegrityExecutor) -> Any:
        """Compose S2's runner for the candidate executor supplied by S7's adoption service.

        S2 intentionally has no adoption caller yet.  S7 must pass its resolved artifact
        executor here and call ``run``; keeping that dependency explicit prevents this
        composition root from claiming that an arbitrary candidate checksum was executed.
        """

        return build_integrity_floor_runner(candidate_executor)

    def adoption_service(
        self,
        *,
        artifact_readers: Mapping[CandidateSubjectKind, Callable[[str], Any]] | None = None,
        measurement_executors: Mapping[Any, Callable[..., Any]] | None = None,
        evidence_producers: Mapping[ReleaseClass, AcceptanceEvidenceProducer] | None = None,
        integrity_processors: Mapping[CandidateSubjectKind, Callable[..., Any]] | None = None,
        canary_unit_providers: Mapping[CandidateSubjectKind, Callable[..., Sequence[str]]]
        | None = None,
        regression_monitor: ServiceRegressionMonitor | None = None,
        canary_executor: CandidateCanaryExecutor | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> Any:
        """Build the production adoption service with the native scoring runtime enabled."""
        return build_adoption_service(
            self.store,
            config=self.config,
            artifact_readers=artifact_readers,
            measurement_executors=measurement_executors,
            evidence_producers=evidence_producers,
            integrity_processors=integrity_processors,
            canary_unit_providers=canary_unit_providers,
            regression_monitor=regression_monitor,
            canary_executor=canary_executor,
            clock=clock,
        )


@dataclass
class Foundation:
    """The non-model foundation needed by ingest and other data-in commands.

    ``mip ingest`` is upstream of every model-calling stage. Giving it a deliberately
    smaller composition object makes that boundary structural: loading a deed feed can
    never construct an LLM, review gate, stage configurator, connector, budget, or runner.
    """

    config: AppConfig
    runtime: RuntimeConfig
    paths: ConfigPaths
    store: Any
    #: Retained for future non-model data-in components whose config is lifted separately.
    components: dict[str, Any] = field(default_factory=dict)
    #: The config file actually loaded, or ``None`` when built-in defaults were used.
    config_path: Path | None = None

    def vault(self) -> Any:
        return load_entrypoint(self.runtime.vault)(self.paths.vault_dir)

    def phase88_writer_store(self, kind: str, *, actor: str) -> tuple[Any, bool]:
        return _phase88_writer_store(self.store, kind, actor=actor)

    def capability_context(self, capability: CapabilityKey) -> CapabilityContext:
        """Authorize a source before resolving its external adapter or transport."""

        return _scoped_capability_context(self, capability)

    def capability_effects(self, capability: CapabilityKey) -> ScopedProductionEffects:
        """Give a foundation-built Phase-8 source only guarded production write ports."""

        context = self.capability_context(capability)
        return ScopedProductionEffects(context, self.store, self.store, self.store, self.store)

    def phase85_effect_authorizer(self, registration: FirstPartySourceRegistration) -> Any:
        """Build the source-bound Phase-8.5 score authorizer from current authority."""

        persisted = self.store.first_party_source(
            registration.source_id, registration.evidence_scope
        )
        if persisted != registration:
            raise ConfigError("Phase 8.5 source registration is missing or does not match")
        context = self.capability_context(registration.capability)
        factory = load_entrypoint(self.runtime.phase85_effect_authorizer)
        return factory(context, registration)

    def phase85_delivery_authorizer(self) -> Any:
        """Build the independent Phase-8.5 delivery authorizer."""

        capability = CapabilityKey(kind=CapabilityKind.new_flow_delivery)
        context = self.capability_context(capability)
        factory = load_entrypoint(self.runtime.phase85_delivery_authorizer)
        return factory(context)

    def first_party_sources(self) -> Any:
        """Build the no-model canonical source application seam."""
        return load_entrypoint("mip_orchestrator.first_party:FirstPartySourceService")(self)

    def run_state(self) -> RunStateStore:
        """Open cadence state without constructing a model-capable composition."""
        return _run_state_for(self.store, self.paths)

    def fastlane(self) -> Any:
        """Build the no-model priority Member Follower Signal rail from config-named seams.

        An empty feed list does not create SMTP state.  The delivery factory stays lazy in
        fastlane, so an operator can run a cron health cycle without credentials until a
        confirmed, approved incident source is configured.
        """
        # Reconcile only messages SMTP had already accepted before a crash. This is durable
        # truth repair, not a send attempt: no SMTP transport is constructed and source
        # deactivation/checksum drift must not turn an accepted message back into unsent.
        recovery = load_entrypoint(self.runtime.fastlane_delivery_recovery)
        recovery(self.store, now=datetime.now(tz=UTC), outcomes=self.store)

        feeds = tuple(self.config.fastlane.feeds)
        if not feeds:
            return self._build_empty_fastlane()

        contexts = {
            feed.feed_id: self.capability_context(
                CapabilityKey(kind=CapabilityKind.incident_feed, instance=feed.feed_id)
            )
            for feed in feeds
        }
        pollers: list[AuthorizedPoller] = []
        active_contexts: dict[str, CapabilityContext] = {}
        for feed in feeds:
            context = contexts[feed.feed_id]
            try:
                # Construct an independent transport/poller pair only while this exact
                # instance is active. A disabled sibling has no construction side effect.
                with context.active_operation():
                    transport = load_entrypoint(self.runtime.fastlane_transport)(responses={})
                    feed_config = self.config.fastlane.model_copy(update={"feeds": [feed]})
                    built = tuple(
                        load_entrypoint(self.runtime.fastlane_poller_builder)(
                            config=feed_config,
                            transport=transport,
                        )
                    )
                    if len(built) != 1:
                        raise ValueError(
                            "fastlane poller builder must return exactly one poller per feed"
                        )
                    pollers.append(AuthorizedPoller(context, built[0]))
                    active_contexts[feed.feed_id] = context
            except ActivationRefused as exc:
                self.store.record_health_event(
                    component="fastlane",
                    event_type="activation_refused",
                    source=feed.feed_id,
                    error_type=type(exc).__name__,
                    at=datetime.now(tz=UTC),
                )

        service_cls = load_entrypoint(self.runtime.fastlane_service)
        alert_gate = load_entrypoint(self.runtime.fastlane_alert_gate)

        recipients = _resolve_fastlane_recipients(self.config)
        # ASSUMPTION(Phase 5.1): this operator-owned allowlist is ordered, and its first
        # entry is the default fast-lane recipient. Delivery independently enforces the
        # entire list before transport, so an empty list still refuses a push loudly.
        recipient = recipients[0] if recipients else ""
        delivery_context = self.capability_context(
            CapabilityKey(kind=CapabilityKind.new_flow_delivery)
        )
        timing_store, owns_timing_store = self.phase88_writer_store("timing", actor="fastlane")
        try:
            return service_cls(
                store=self.store,
                pollers=pollers,
                delivery_factory=_configured_fastlane_requires_origin,
                delivery_factory_for_feed=lambda feed_id: ScopedDelivery.construct(
                    active_contexts[feed_id],
                    delivery_context,
                    lambda: load_entrypoint(self.runtime.fastlane_alert_delivery)(
                        store=self.store,
                        config=self.config,
                        recover_on_init=False,
                    ),
                ),
                effect_store_for_feed=lambda feed_id: CapabilityScopedStore(
                    active_contexts[feed_id], self.store
                ),
                recipient=recipient,
                alert_gate=alert_gate,
                config=self.config,
                timing_store=timing_store,
                owns_timing_store=owns_timing_store,
                timing_scope="live",
            )
        except BaseException:
            if owns_timing_store:
                close = getattr(timing_store, "close", None)
                if callable(close):
                    close()
            raise

    def _build_empty_fastlane(self) -> Any:
        """Preserve the credential-free legacy health loop when no source is configured."""

        transport = load_entrypoint(self.runtime.fastlane_transport)(responses={})
        pollers = load_entrypoint(self.runtime.fastlane_poller_builder)(
            config=self.config.fastlane,
            transport=transport,
        )
        recipients = _resolve_fastlane_recipients(self.config)
        recipient = recipients[0] if recipients else ""
        return load_entrypoint(self.runtime.fastlane_service)(
            store=self.store,
            pollers=pollers,
            delivery_factory=lambda: load_entrypoint(self.runtime.fastlane_alert_delivery)(
                store=self.store,
                config=self.config,
            ),
            recipient=recipient,
            alert_gate=load_entrypoint(self.runtime.fastlane_alert_gate),
            config=self.config,
        )


def _configured_candidate_execution_store(store: object) -> CandidateExecutionStore:
    """Configured runtimes must expose the canonical exact-effect execution boundary."""

    if not isinstance(store, CandidateExecutionStore):
        raise TypeError(
            "configured store must implement CandidateExecutionStore; "
            "legacy/manual Runner use requires the explicit compatibility adapter"
        )
    return store


def _resolve_fastlane_recipients(config: AppConfig) -> tuple[str, ...]:
    """Resolve the one supported config reference instead of silently ignoring it."""
    if config.fastlane.recipient_allowlist_ref != "delivery.alert_recipient_allowlist":
        raise ValueError("unsupported fastlane recipient allowlist reference")
    return config.delivery.alert_recipient_allowlist


def _configured_fastlane_requires_origin() -> Any:
    raise RuntimeError("configured incident feeds require their originating feed id")


def build_foundation(
    *,
    config_path: str | Path | None = None,
    root: Path | None = None,
    store: Any | None = None,
    llm_cost_profile: str | None = None,
) -> Foundation:
    """Build only config, paths, and persistence; never construct model services.

    This is intentionally not a mode flag on :func:`build`: a caller of the foundation
    path receives no ``llm``/``gates``/``runner`` attributes to reach by accident, while
    config-named ingest entry points remain resolved by the CLI.
    """
    resolved_config_path = resolve_config_path(config_path, root=root)
    app_config, runtime, components = load_config(
        resolved_config_path, llm_cost_profile=llm_cost_profile
    )
    paths = ConfigPaths.from_runtime(runtime, root=root)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    resolved_store = store if store is not None else load_entrypoint(runtime.store_entrypoint())()
    return Foundation(
        config=app_config,
        runtime=runtime,
        paths=paths,
        store=resolved_store,
        components=components,
        config_path=resolved_config_path,
    )


def build(
    *,
    config_path: str | Path | None = None,
    root: Path | None = None,
    store: Any | None = None,
    run_state: RunStateStore | None = None,
    overrides: dict[str, Any] | None = None,
    log: Any = None,
    llm_cost_profile: str | None = None,
) -> Composition:
    """Build the whole runtime from config.

    ``store``, ``run_state`` and ``overrides`` exist for tests and for callers that already
    hold a store: passing one skips its entry point, and nothing else changes.
    """
    resolved_config_path = resolve_config_path(config_path, root=root)
    app_config, runtime, components = load_config(
        resolved_config_path, llm_cost_profile=llm_cost_profile
    )
    paths = ConfigPaths.from_runtime(runtime, root=root)
    paths.state_dir.mkdir(parents=True, exist_ok=True)

    resolved_store = store if store is not None else load_entrypoint(runtime.store_entrypoint())()
    resolved_run_state = run_state or _run_state_for(resolved_store, paths)
    registry = StageRegistry(overrides=overrides, strict=runtime.strict_stages)
    ladder = ladder_with_estimates(app_config, runtime)
    llm = _build_llm(runtime, components, resolved_store)
    gates = _build_gates(
        load_entrypoint(runtime.gates), llm, app_config, adoption_store=resolved_store
    )
    entity_source = load_entrypoint(runtime.entity_record_source)(
        resolved_store,
        vault_reader=load_entrypoint(runtime.vault)(paths.vault_dir).read,
    )
    hypothesis_source = load_entrypoint(runtime.entity_hypothesis_source)(
        runs=resolved_store, llm=llm, config=app_config
    )
    entity_resolver = load_entrypoint(runtime.entity_resolver)(
        store=resolved_store,
        config=app_config,
        source=entity_source,
        research=hypothesis_source,
    )
    budgets = BudgetBook.from_run_state(
        resolved_run_state.rows(),
        per_record_ceiling=app_config.budgets.per_record_ceiling,
        per_stage_monthly_ceiling=app_config.budgets.per_stage_monthly_ceiling,
    )
    runner = Runner(
        store=resolved_store,
        candidate_execution_store=_configured_candidate_execution_store(resolved_store),
        run_state=resolved_run_state,
        registry=registry,
        ladder=ladder,
        budgets=budgets,
        stage_settings=_stage_settings(
            app_config, runtime, paths, resolved_store, ladder, llm, gates, budgets
        ),
        on_result=make_result_sink(resolved_store),
        log=log,
    )
    return Composition(
        config=app_config,
        runtime=runtime,
        paths=paths,
        store=resolved_store,
        run_state=resolved_run_state,
        registry=registry,
        ladder=ladder,
        budgets=budgets,
        runner=runner,
        llm=llm,
        gates=gates,
        entity_resolver=entity_resolver,
        components=components,
        config_path=resolved_config_path,
    )


def build_from_evaluation_snapshot(
    snapshot: EvaluationExecutionSnapshot,
    *,
    store: Any,
    call_context: Any,
    cancellation_check: Any,
    root: Path | None = None,
) -> Composition:
    """Build a fresh, local-only ladder using only the persisted execution snapshot.

    No config file or profile environment is read here.  The envelope was validated and
    hashed before queueing; a worker that cannot reproduce it refuses the job.
    """
    if hashlib.sha256(snapshot.config_json.encode()).hexdigest() != snapshot.config_hash:
        raise ValueError("persisted evaluation config hash does not match its exact JSON")
    document = json.loads(snapshot.config_json)
    if not isinstance(document, dict) or "app" not in document:
        raise ValueError("evaluation snapshot lacks its materialized config envelope")
    app_config = AppConfig.model_validate(_project_pre_601_slot_dimensions(document["app"]))
    runtime = RuntimeConfig.model_validate(document.get("runtime", {}))
    components = document.get("components", {})
    if not isinstance(components, dict):
        raise ValueError("evaluation snapshot component config must be a mapping")
    resolved_routes = tuple(
        (entry.task, tuple(entry.chain), entry.gateway, entry.search_backend)
        for entry in app_config.routing.entries
    )
    frozen_routes = tuple(
        (entry.task, entry.chain, entry.gateway, entry.search_backend) for entry in snapshot.routes
    )
    # Gateway defaults are materialized onto the frozen route, so compare task and chain
    # strictly here and let the LLM block validation below own transport detail.
    if tuple((row[0], row[1]) for row in resolved_routes) != tuple(
        (row[0], row[1]) for row in frozen_routes
    ):
        raise ValueError("persisted evaluation routes disagree with materialized AppConfig")

    paths = ConfigPaths.from_runtime(runtime, root=root)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    registry = StageRegistry(overrides=None, strict=runtime.strict_stages)
    ladder = ladder_with_estimates(app_config, runtime)
    from .evaluation import EvaluationCallLogSink

    llm = _build_llm(
        runtime,
        components,
        store,
        call_log=EvaluationCallLogSink(store=store),
        call_context=call_context,
        cancellation_check=cancellation_check,
    )
    gates = _build_gates(load_entrypoint(runtime.gates), llm, app_config, adoption_store=store)
    entity_source = load_entrypoint(runtime.entity_record_source)(
        store,
        vault_reader=load_entrypoint(runtime.vault)(paths.vault_dir).read,
    )
    hypothesis_source = load_entrypoint(runtime.entity_hypothesis_source)(
        runs=store, llm=llm, config=app_config
    )
    entity_resolver = load_entrypoint(runtime.entity_resolver)(
        store=store,
        config=app_config,
        source=entity_source,
        research=hypothesis_source,
    )
    resolved_run_state = _run_state_for(store, paths)
    budgets = BudgetBook.from_run_state(
        resolved_run_state.rows(),
        per_record_ceiling=app_config.budgets.per_record_ceiling,
        per_stage_monthly_ceiling=app_config.budgets.per_stage_monthly_ceiling,
    )
    stage_settings = _stage_settings(app_config, runtime, paths, store, ladder, llm, gates, budgets)
    for spec in ladder:
        if "research" in spec.name or "research" in spec.stage_fn_entrypoint:
            stage_settings.setdefault(spec.name, {})["ttl_window"] = snapshot.cache_generation
    runner = Runner(
        store=store,
        candidate_execution_store=_configured_candidate_execution_store(store),
        run_state=resolved_run_state,
        registry=registry,
        ladder=ladder,
        budgets=budgets,
        stage_settings=stage_settings,
        on_result=make_result_sink(store),
    )
    return Composition(
        config=app_config,
        runtime=runtime,
        paths=paths,
        store=store,
        run_state=runner.run_state,
        registry=registry,
        ladder=ladder,
        budgets=budgets,
        runner=runner,
        llm=llm,
        gates=gates,
        entity_resolver=entity_resolver,
        components=components,
    )


def _build_llm(
    runtime: RuntimeConfig,
    components: dict[str, Any],
    store: Any,
    *,
    call_log: Any = None,
    call_context: Any = None,
    cancellation_check: Any = None,
) -> Any:
    """A real ``LLMService`` when config describes one, the stub otherwise.

    The stub is not a fallback that hides a problem: it raises ``NotInMVP`` on every call,
    so a ladder run without an ``llm:`` block fails loudly at the research stage rather than
    quietly producing an unresearched dossier.
    """
    block = components.get("llm")
    if not block:
        return load_entrypoint(runtime.llm_stub)()
    llm_config = load_entrypoint(runtime.llm_config_builder)(block)
    sink = call_log if call_log is not None else load_entrypoint(runtime.call_log_sink)(store)
    kwargs = {"call_log": sink}
    if call_context is not None:
        kwargs["call_context"] = call_context
    if cancellation_check is not None:
        kwargs["cancellation_check"] = cancellation_check
    return load_entrypoint(runtime.llm)(llm_config, **kwargs)


def _reviewer_routes(config: AppConfig) -> dict[TaskKind, tuple[Any, ...]]:
    """Inject only configured reviewer routes; gates never derive alternate rungs."""
    return {
        task: tuple(config.routing.chain_for(task))
        for task in (TaskKind.research_review, TaskKind.render_review)
    }


def _build_gates(
    gates_cls: Any,
    llm: Any,
    config: AppConfig,
    *,
    adoption_store: Any = None,
) -> Any:
    """Inject only configured reviewer routes; the gate never derives alternate rungs."""
    try:
        return gates_cls(
            llm,
            config=config,
            reviewer_routes=_reviewer_routes(config),
            adoption_store=adoption_store,
        )
    except TypeError as exc:
        # Older configured test doubles preserve the frozen constructor shape.  A real
        # route-aware gate's own TypeError must still surface to its caller.
        unsupported = str(exc)
        if "adoption_store" not in unsupported and "reviewer_routes" not in unsupported:
            raise
        if "reviewer_routes" in unsupported:
            return gates_cls(llm, config=config)
        try:
            return gates_cls(llm, config=config, reviewer_routes=_reviewer_routes(config))
        except TypeError as legacy_exc:
            if "reviewer_routes" not in str(legacy_exc):
                raise
            return gates_cls(llm, config=config)


def build_connector_registry(runtime: RuntimeConfig) -> dict[str, Any]:
    """Instantiate ``runtime.connectors`` — the waterfall, as config-named entry points.

    A connector whose module is not present in this deployment is *skipped*, not fatal,
    unless ``strict_stages`` is set. During Phase 2 the six connectors land in parallel, so
    a config that names one before its agent merges must still start; a production config
    sets ``strict_stages`` and gets the loud failure instead.
    """
    registry: dict[str, Any] = {}
    for name, reference in runtime.connectors.items():
        if runtime.strict_stages:
            registry[name] = load_entrypoint(reference)()
            continue
        factory, _error = try_load_entrypoint(reference)
        if factory is not None:
            registry[name] = factory()
    return registry


def _future_data_leakage_assertion() -> Callable[[FutureDataLeakageFixture], str | None]:
    feature_type = load_entrypoint("mip_backtest.leakage:FeatureAsOf")
    leakage_error = load_entrypoint("mip_backtest.leakage:LeakageDetected")
    assert_features_precede_cutoff = load_entrypoint(
        "mip_backtest.leakage:assert_features_precede_cutoff"
    )

    def assert_future_data_leakage(fixture: FutureDataLeakageFixture) -> str | None:
        rows = tuple(
            feature_type(
                household_id=row.household_id,
                feature=row.feature,
                as_of=row.as_of,
                retrieved_at=row.retrieved_at,
            )
            for row in fixture.features
        )
        try:
            assert_features_precede_cutoff(rows, fixture.cutoff)
        except leakage_error as exc:
            return str(exc)
        return None

    return assert_future_data_leakage


def build_integrity_floor_runner(
    candidate_executor: CandidateIntegrityExecutor,
    *,
    clock: Callable[[], datetime] | None = None,
) -> Any:
    """Inject the real backtest leakage rail without a gates→backtest dependency."""

    runner_type = load_entrypoint("mip_gates.integrity_floor:ExecutableIntegrityFloorRunner")
    return runner_type(
        candidate_executor=candidate_executor,
        future_data_leakage_assertion=_future_data_leakage_assertion(),
        clock=clock,
    )


def build_adoption_service(
    store: Any,
    *,
    config: AppConfig | None = None,
    artifact_readers: Mapping[CandidateSubjectKind, Callable[[str], Any]] | None = None,
    measurement_executors: Mapping[Any, Callable[..., Any]] | None = None,
    evidence_producers: Mapping[ReleaseClass, AcceptanceEvidenceProducer] | None = None,
    integrity_processors: Mapping[CandidateSubjectKind, Callable[..., Any]] | None = None,
    canary_unit_providers: Mapping[CandidateSubjectKind, Callable[..., Sequence[str]]]
    | None = None,
    regression_monitor: ServiceRegressionMonitor | None = None,
    canary_executor: CandidateCanaryExecutor | None = None,
    clock: Callable[[], datetime] | None = None,
) -> Any:
    """Compose native scoring execution plus explicit seams for later subject producers."""

    module = __import__("mip_orchestrator.adoption_service", fromlist=["AdoptionService"])
    engine = assessment_lifecycle_components(store, config or AppConfig(), clock=clock)
    readers = dict(artifact_readers or {})
    readers.setdefault(CandidateSubjectKind.engine_version, engine["artifact_reader"])
    resolver: CandidateArtifactResolver = module.StoreCandidateArtifactResolver(
        store, readers=readers, clock=clock
    )
    scoring_runtime = module.StoredScoringCandidateRuntime(store)
    processors = dict(integrity_processors or {})
    processors.setdefault(CandidateSubjectKind.engine_version, engine["integrity_processor"])
    candidate_pipeline = module.RegisteredCandidateIntegrityPipeline(processors)
    integrity_executor = module.StoredCandidateIntegrityExecutor(
        resolver=resolver,
        fixture_pipeline=candidate_pipeline,
    )
    functional_replay = module.ScoringFunctionalReplay(store, scoring_runtime, clock=clock)
    check_executors = dict(measurement_executors or {})
    for check, executor in engine["checks"].items():
        check_executors.setdefault(
            (
                CandidateSubjectKind.engine_version,
                engine["subject_key"],
                check,
            ),
            executor,
        )
    check_executors.setdefault(RequiredCheck.functional_replay, functional_replay.semantic_check)
    check_executor = module.StoredCandidateSemanticCheckExecutor(
        scoring_runtime=scoring_runtime,
        measurement_executors=check_executors,
        clock=clock,
    )
    providers = dict(canary_unit_providers or {})
    providers.setdefault(CandidateSubjectKind.engine_version, engine["canary_units"])
    canary_unit_provider = module.StoreCanaryUnitProvider(scoring_runtime, providers=providers)
    producers: dict[Any, AcceptanceEvidenceProducer] = dict(evidence_producers or {})
    producers.setdefault(
        (
            CandidateSubjectKind.engine_version,
            engine["subject_key"],
            ReleaseClass.functional_measurement,
        ),
        engine["evidence_producer"],
    )
    producers.setdefault(
        ReleaseClass.functional_measurement,
        module.ScoringFunctionalEvidenceProducer(functional_replay),
    )
    return module.AdoptionService(
        store=store,
        artifact_resolver=resolver,
        integrity_runner=build_integrity_floor_runner(integrity_executor, clock=clock),
        check_executor=check_executor,
        evidence_producer=module.StoreAcceptanceEvidenceProducer(producers=producers),
        regression_monitor=regression_monitor or module.MissingServiceRegressionMonitor(),
        canary_executor=canary_executor
        or module.DispatchingCanaryExecutor(
            module.ScoringModelCanaryExecutor(store, scoring_runtime),
            {CandidateSubjectKind.engine_version: engine["canary_executor"]},
        ),
        canary_unit_provider=canary_unit_provider,
        evaluator=load_entrypoint("mip_learning.acceptance:evaluate"),
        model_promoter=load_entrypoint("mip_learning.promotion:promote_automatically"),
        model_rollback=load_entrypoint("mip_learning.promotion:rollback_automatically"),
        clock=clock,
    )


def _run_state_for(store: Any, paths: ConfigPaths) -> RunStateStore:
    """Prefer the store's own ``run_state`` table; fall back to a JSON file.

    ``run_state`` is the orchestrator's table (Architecture C.2), and the Postgres store
    owns its persistence. Without a database there is still no reason for resumability to
    be fictional, so the file-backed store carries it — the fallback is durable, not a
    pretend one.
    """
    if callable(getattr(store, "record_run_state", None)) and callable(
        getattr(store, "run_state_for", None)
    ):
        return StoreRunStateStore(store)
    return JsonFileRunStateStore(paths.run_state_file)


def _stage_settings(
    config: AppConfig,
    runtime: RuntimeConfig,
    paths: ConfigPaths,
    store: Any,
    ladder: tuple[StageSpec, ...],
    llm: Any = None,
    gates: Any = None,
    budgets: BudgetBook | None = None,
) -> dict[str, dict[str, Any]]:
    """Config-declared settings plus the handles only the composition root can supply.

    A stage may call store APIs (Architecture C.3) but ``StageContext`` carries no store, so
    the composition root puts one on every stage's settings. Declared here, in one place,
    rather than discovered by each stage.
    """
    injected = {
        SETTING_STORE: store,
        SETTING_OUT_DIR: paths.out_dir,
        SETTING_CONFIG: config,
        SETTING_CONNECTORS: build_connector_registry(runtime),
        SETTING_LLM: llm,
        "gates": gates,
        # Research's N-profile ladder has a declared per-record admission exception, but
        # its monthly ceiling remains the ordinary BudgetBook rail.  The stage receives
        # this duck-typed seam instead of importing the orchestrator implementation.
        "budget_book": budgets,
    }
    settings = {
        spec.name: {**injected, **runtime.stage_settings.get(spec.name, {})} for spec in ladder
    }
    # The runner sees this only as the generic protocol hook from contracts.  Loading its
    # research implementation by name keeps the package dependency boundary closed while
    # allowing a profile ladder to expand *before* Runner takes its temporary outer lease.
    if "research_deep" in settings:
        settings["research_deep"].setdefault(
            PRE_RESERVATION_ADMISSION,
            load_entrypoint(runtime.profile_ladder_reservation_admission),
        )
    if "features" in settings:
        settings["features"].setdefault(
            "feature_builders", load_entrypoint("mip_features:DEFAULT_BUILDERS")
        )
    measurement_loader = load_entrypoint("mip_features.stages:load_scoring_measurements")
    for score_stage in ("score", "score_final"):
        if score_stage in settings:
            settings[score_stage].setdefault(
                "assessment_engine_resolver", partial(build_assessment_engine, store, config)
            )
            settings[score_stage].setdefault(SETTING_PROFILE_SCORE_ADAPTER, profile_score_adapter)
            settings[score_stage].setdefault(
                "feature_measurement_loader", partial(measurement_loader, store)
            )
    return settings


__all__ = [
    "Composition",
    "Foundation",
    "build",
    "build_connector_registry",
    "build_adoption_service",
    "build_integrity_floor_runner",
    "build_foundation",
    "build_from_evaluation_snapshot",
]
