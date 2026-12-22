"""Reading ``config.yaml``, and the runtime half of it.

:class:`~mip_contracts.config.AppConfig` is frozen and describes the *system*: the ladder,
tier bounds, budgets, the slot inventory, the blocklist. It deliberately says nothing about
which concrete class implements the store, because that is a deployment fact rather than a
system rule.

So the composition root reads a second, separate top-level key — ``runtime:`` — into
:class:`RuntimeConfig`. Everything in it is an entry-point name or a directory, and every
entry point is loaded by string. That is what keeps ``orchestrator``'s ``pyproject``
dependencies at ``mip-contracts`` alone while the CLI happily composes six components.

A component's own config block (``llm:``) is lifted out and handed back untouched, so one
``config.yaml`` serves the whole system without ``AppConfig`` having to know about it.

::

    runtime:
      store: "mip_store:open_store"             # or the in-memory default; a DSN picks this
      seed_adapter: "mip_ingest.seed:ManualSeedAdapter"
      queue_writer: "mip_entry.queue:fire_manual_seed"
      queue_reader: "mip_entry.queue:queued_households"
      stage_estimates: {research_deep: "0.75"}
      strict_stages: true
    llm:                                         # `llm`'s own block, passed through
      routing: [...]
    ladder:                                      # AppConfig from here down
      - {name: score, stage_fn_entrypoint: "mip_scoring.stages:score"}
      - {name: dossier, stage_fn_entrypoint: "mip_orchestrator.bridges:dossier_stage"}
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from mip_contracts.config import MVP_LADDER, AppConfig, StageSpec
from mip_contracts.errors import ConfigError
from mip_contracts.ids import Money

#: The store the MVP runs on until ``store`` lands its Postgres implementation. It is the
#: conformance-locked ``InMemoryStore`` from ``contracts``, so every invariant the real
#: store enforces is enforced here too — it is a fake in durability only.
DEFAULT_STORE_ENTRYPOINT = "mip_contracts.testing.memory_store:InMemoryStore"

#: Chosen when a DSN is present, unless ``runtime.store`` names something else. ``store``'s
#: ``open_store()`` applies migrations idempotently and raises a typed ``StoreNotConfigured``
#: rather than falling back to memory — a silent in-memory fallback is how an operator loses
#: a night's work believing it was saved.
POSTGRES_STORE_ENTRYPOINT = "mip_store:open_store"

#: The sole environment switch from ephemeral to durable storage (Phase 4 §7.2 V5).
DSN_ENV_VAR = "MIP_PG_DSN"

#: Explicit opt-in for ephemeral in-memory storage (Issue #816).
STORE_ENV_VAR = "MIP_STORE"

#: Selects one named model-cost profile from ``llm_profiles`` in ``config.yaml``.  It is
#: intentionally separate from the LLM gateway credential: a profile changes model routing,
#: not an account's authorization to spend.
LLM_COST_PROFILE_ENV_VAR = "MIP_LLM_COST_PROFILE"
LLM_EXECUTION_ENV_VAR = "MIP_LLM_EXECUTION"
DEFAULT_LLM_COST_PROFILE = "mid"
DEFAULT_CONFIG_FILENAME = "config.yaml"
_LLM_PROFILE_KEYS = frozenset({"routing", "review", "panel", "bench", "llm"})
_llm_cost_profile_override: ContextVar[str | None] = ContextVar(
    "llm_cost_profile_override", default=None
)
_llm_execution_override: ContextVar[str | None] = ContextVar("llm_execution_override", default=None)
_llm_cost_alias_reporter: ContextVar[Callable[[str, str], None] | None] = ContextVar(
    "llm_cost_alias_reporter", default=None
)
_reported_llm_cost_aliases: set[tuple[str, str]] = set()
_logger = logging.getLogger(__name__)


@contextmanager
def use_llm_cost_profile(
    profile: str | None, *, alias_reporter: Callable[[str, str], None] | None = None
):
    """Temporarily override the environment-selected profile within one CLI invocation."""
    token = _llm_cost_profile_override.set(profile)
    reporter_token = _llm_cost_alias_reporter.set(alias_reporter)
    try:
        yield
    finally:
        _llm_cost_alias_reporter.reset(reporter_token)
        _llm_cost_profile_override.reset(token)


@contextmanager
def use_llm_execution(execution: str | None):
    """Temporarily select the remote OpenRouter lane or local Codex CLI lane."""
    if execution not in {None, "remote", "local"}:
        raise ConfigError("LLM execution must be 'remote' or 'local'")
    token = _llm_execution_override.set(execution)
    try:
        yield
    finally:
        _llm_execution_override.reset(token)


DEFAULT_SEED_ADAPTER_ENTRYPOINT = "mip_ingest.seed:ManualSeedAdapter"
DEFAULT_VAULT_ENTRYPOINT = "mip_ingest.vault:Vault"
DEFAULT_QUEUE_WRITER_ENTRYPOINT = "mip_entry.queue:fire_manual_seed"
DEFAULT_QUEUE_READER_ENTRYPOINT = "mip_entry.queue:queued_households"
DEFAULT_DETECTOR_RUNNER_ENTRYPOINT = "mip_entry:run_detectors"
DEFAULT_ENTITY_RESOLVER_ENTRYPOINT = "mip_entity_resolution:build_resolver"

#: The AI services the ladder's stages need. All by name; none imported.
DEFAULT_LLM_ENTRYPOINT = "mip_llm.service:MipLLMService"
DEFAULT_LLM_CONFIG_ENTRYPOINT = "mip_llm.settings:build_llm_config"
DEFAULT_LLM_STUB_ENTRYPOINT = "mip_llm:StubLLMService"
DEFAULT_CALL_LOG_ENTRYPOINT = "mip_llm.calllog:sink_for_store"
DEFAULT_GATES_ENTRYPOINT = "mip_gates:ReviewGates"
DEFAULT_BENCH_HARNESS_ENTRYPOINT = "mip_gates.bench:run_live_bench"
DEFAULT_BENCH_RUNNER_ENTRYPOINT = "mip_research.bench:run_r2_case"
#: Generic Runner hook used only by the self-metered, profile-aware R2 lane.  It is
#: loaded by name so ``mip-orchestrator`` retains no static dependency on research.
DEFAULT_PROFILE_LADDER_RESERVATION_ADMISSION_ENTRYPOINT = (
    "mip_research:profile_ladder_reservation_admission"
)
#: The retrieval seam (issue #465), composed the same way — by name, never imported.
#: S1 ships the package scaffold with no service behind this string yet; G3 owns the
#: service that will make it loadable, which is why nothing here imports ``mip_retrieval``.
DEFAULT_RETRIEVAL_ENTRYPOINT = "mip_retrieval.service:ConfiguredRetrievalService"

#: Stages that must be handed their collaborators before the ladder runs. The runner does
#: not do this — the composition root does, once, at build time.
DEFAULT_STAGE_CONFIGURATORS: dict[str, str] = {
    "research_deep": "mip_research.stages:configure",
    # The Stage-1 screen needs an ``LLMService``, and the root injects a store, an out dir,
    # the AppConfig and the connector registry onto stage settings — but not an llm. So the
    # rung takes the configurator route, exactly as ``research_deep`` does (Phase 2 §3 2.7).
    "light_score": "mip_enrichment.stages:configure",
    # Stage 1.5's triage shares the research component's wiring: one ``configure`` call,
    # both rungs. Listed anyway, so a ladder carrying R1 but not the deep pass still works.
    "research_r1": "mip_research.stages:configure",
}

#: Top-level config keys that belong to a component rather than to :class:`AppConfig`.
#: They are carried through untouched so one ``config.yaml`` serves the whole system.
#: ``retrieval`` (issue #465) is data-only for now: the orchestrator has no static
#: ``mip_retrieval`` import and composes it later through entry-point strings.
COMPONENT_CONFIG_KEYS: tuple[str, ...] = ("runtime", "llm", "retrieval")

#: The MVP's one metered stage. Named as data, so metering a second one is a config edit.
DEFAULT_METERED_STAGE = "research_deep"

#: Optional stage replacements applied after parsing. The checked-in and default dossier
#: configs now name their real bridge directly, so executable truth needs no silent rewrite.
DEFAULT_STAGE_OVERRIDES: dict[str, str] = {}


class RuntimeConfig(BaseModel):
    """Deployment facts: what implements what, and where state lives."""

    model_config = ConfigDict(extra="forbid")

    store: str | None = None
    seed_adapter: str = DEFAULT_SEED_ADAPTER_ENTRYPOINT
    vault: str = DEFAULT_VAULT_ENTRYPOINT
    queue_writer: str = DEFAULT_QUEUE_WRITER_ENTRYPOINT
    queue_reader: str = DEFAULT_QUEUE_READER_ENTRYPOINT
    detector_runner: str = DEFAULT_DETECTOR_RUNNER_ENTRYPOINT
    llm: str = DEFAULT_LLM_ENTRYPOINT
    llm_config_builder: str = DEFAULT_LLM_CONFIG_ENTRYPOINT
    llm_stub: str = DEFAULT_LLM_STUB_ENTRYPOINT
    call_log_sink: str = DEFAULT_CALL_LOG_ENTRYPOINT
    gates: str = DEFAULT_GATES_ENTRYPOINT
    entity_record_source: str = "mip_entity_resolution:StoreEntityRecordSource"
    entity_hypothesis_source: str = "mip_research.hypotheses:build_hypothesis_source"
    entity_resolver: str = DEFAULT_ENTITY_RESOLVER_ENTRYPOINT
    entity_report: str = "mip_entity_resolution:stored_resolution_report"
    entity_report_renderer: str = "mip_entity_resolution:render_resolution_report"
    #: Phase 4.8 keeps orchestration honest about package boundaries: the CLI loads the
    #: gate-owned matrix and research-owned R2 callback by name, exactly like every stage.
    bench_harness: str = DEFAULT_BENCH_HARNESS_ENTRYPOINT
    bench_runner: str = DEFAULT_BENCH_RUNNER_ENTRYPOINT
    #: A context factory opened immediately before Runner's temporary R2 outer lease.
    #: The default is the #283 N-profile admission shim; deployments can name a compatible
    #: factory without making the Runner know research policy.
    profile_ladder_reservation_admission: str = (
        DEFAULT_PROFILE_LADDER_RESERVATION_ADMISSION_ENTRYPOINT
    )
    #: Stage name → a ``configure(store=, llm=, gates=, config=)`` entry point. ``None``
    #: means the MVP default (research). ``{}`` wires nothing.
    stage_configurators: dict[str, str] | None = None
    state_dir: str = ".mip"
    vault_dir: str = "vault"
    out_dir: str = "out"
    #: Per-stage reservation ceilings. ``None`` means "the MVP default", which meters the
    #: research stage and nothing else.
    stage_estimates: dict[str, str] | None = None
    #: Stage name → entry point, replacing what the ladder config names. ``None`` means no
    #: default rewrites; overrides are explicit deployment/test choices only.
    stage_overrides: dict[str, str] | None = None
    #: Connector name → ``"module:Class"``, the waterfall as config (Architecture G.1,
    #: Phase 2 §3). Each free connector is one row here; the composition root instantiates
    #: them and hands the registry to ``enrich_free`` on its stage settings, so adding a
    #: connector is a config edit and the ladder change at step 2.9 stays code-free.
    connectors: dict[str, str] = Field(default_factory=dict)
    deed_feed: str = "mip_ingest.feeds.deeds:DeedFeedAdapter"
    parcel_feed: str = "mip_ingest.feeds.parcel:ParcelFeedAdapter"
    territorial_ingest: str = "mip_ingest.feeds.territorial:TerritorialIngest"
    #: ADR-0023's profile scheduler is a real nightly effect.  The orchestrator resolves
    #: it by name so it does not import research while a due profile still receives its
    #: own R1+R2 ladder without a queue/operator event.
    profile_refresh: str = "mip_research:run_due_profile_refreshes"
    #: Config-named entry detector factories. Each is constructed by the composition root
    #: with the store and AppConfig; detectors themselves remain pure over store reads.
    entry_detectors: list[str] = Field(default_factory=list)
    anchor_rebuild: str = "mip_watch:rebuild_anchor_index"
    #: Phase 8.6. The nightly graph substrate job, loaded by name like every other
    #: standing job, so orchestrator keeps its contracts-only dependency boundary.
    graph_rebuild: str = "mip_graph:rebuild_graph"
    #: Issue #257. Runs immediately after the graph rebuild so coincidence annotation
    #: reads the graph set produced by this same nightly cycle.
    affiliation_rebuild: str = "mip_graph:rebuild_affiliations"
    feed_transport: str = "mip_watch.feeds:RecordedFeedTransport"
    feed_ingest: str = "mip_watch:ingest_hit"
    watch_anchor_reader: str = "mip_watch:read_anchor_index"
    #: The precision command resolves these by name so its production matcher/classifier
    #: imports remain inside the watch component (Phase 5.3).
    watch_precision_loader: str = "mip_watch.precision:load_precision_corpus"
    watch_precision_measure: str = "mip_watch.precision:measure_precision"
    watch_precision_renderer: str = "mip_watch.precision:render_precision_report"
    #: The priority Member Follower Signal rail is assembled entirely by name so orchestrator keeps its
    #: contracts-only dependency boundary.  The shipped transport is recorded and the
    #: live incident-feed list is empty (Phase 5.1).
    fastlane_service: str = "mip_fastlane:FastlaneService"
    fastlane_poller_builder: str = "mip_fastlane.feeds:build_configured_pollers"
    fastlane_transport: str = "mip_fastlane.feeds:RecordedIncidentTransport"
    fastlane_alert_gate: str = "mip_gates.assertions:check_alert_render"
    fastlane_alert_delivery: str = "mip_delivery:build_alert_delivery"
    #: Persistence-only SMTP crash-window reconciliation. It never constructs a transport.
    fastlane_delivery_recovery: str = "mip_delivery:recover_smtp_delivery_receipts"
    fastlane_healthcheck: str = "mip_fastlane:healthcheck"
    queue_rows: str = "mip_entry.queue:read_queue"
    digest_render: str = "mip_orchestrator.bridges:render_digest"
    threshold_check: str = "mip_outcomes:check_thresholds"
    phase85_effect_authorizer: str = "mip_orchestrator.phase85:capability_effect_authorizer"
    phase85_delivery_authorizer: str = "mip_orchestrator.phase85:capability_delivery_authorizer"
    rejection_report: str = "mip_outcomes:rejection_report"
    watch_sweep: str = "mip_watch:run_sweep"
    #: Issue #93 current-provider monitor factories.  These stay as entry-point strings
    #: so the orchestrator retains its contracts-only package dependency boundary.
    monitor_r4_probe: str = "mip_orchestrator.monitor:R4MonitorProbe"
    monitor_retrieval_probe: str = "mip_orchestrator.monitor:RetrievalMonitorProbe"
    monitor_route_policy_resolver: str = "mip_orchestrator.monitor:resolve_monitor_route_policy"
    #: Per-stage ``StageConfig.settings``, as plain data from the config file. The
    #: composition root merges its injected handles (the store, the output directory) on top.
    stage_settings: dict[str, dict[str, Any]] = Field(default_factory=dict)
    #: ``True`` refuses to start when a ladder entry point is not importable. The shipped
    #: config enables it; minimal development/test configs may opt into deferred stubs.
    strict_stages: bool = False

    def store_entrypoint(self, env: dict[str, str] | None = None) -> str:
        """Explicit config wins; otherwise MIP_PG_DSN chooses Postgres, MIP_STORE=memory chooses in-memory."""
        if self.store:
            return self.store
        dsn = os.getenv(DSN_ENV_VAR) if env is None else env.get(DSN_ENV_VAR)
        if dsn:
            return POSTGRES_STORE_ENTRYPOINT
        store_mode = os.getenv(STORE_ENV_VAR) if env is None else env.get(STORE_ENV_VAR)
        if store_mode == "memory":
            return DEFAULT_STORE_ENTRYPOINT
        raise ConfigError(
            "No database configured. Set MIP_PG_DSN, or set MIP_STORE=memory for a throwaway run."
        )


def parse_config_document(payload: bytes, *, filename: str = "config.yaml") -> dict[str, Any]:
    text = payload.decode("utf-8")
    if Path(filename).suffix.lower() == ".json":
        return json.loads(text)
    import yaml

    loaded = yaml.safe_load(text)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{filename}: config is a mapping, not {type(loaded).__name__}")
    return loaded


def split_config(
    document: dict[str, Any],
    *,
    llm_cost_profile: str | None = None,
) -> tuple[AppConfig, RuntimeConfig, dict[str, Any]]:
    """One ``config.yaml``, three audiences.

    ``AppConfig`` is frozen and forbids unknown keys, so a component's own block (``llm:``)
    would otherwise make the operator keep two config files. The component blocks are
    lifted out and returned as-is for whoever owns them.
    """
    body = _with_llm_cost_profile(document, llm_cost_profile=llm_cost_profile)
    runtime = RuntimeConfig.model_validate(body.pop("runtime", {}) or {})
    components = {key: body.pop(key) for key in COMPONENT_CONFIG_KEYS if key in body}
    app = AppConfig.model_validate(body)
    _prose_is_routable(app, components)
    _pricing_is_total(app, components)
    return app, runtime, components


def resolve_config_path(path: str | Path | None, *, root: Path | None = None) -> Path | None:
    """Resolve an optional composition config without changing ``load_config`` semantics.

    ``load_config(None)`` remains the library-level built-in configuration.  The composition
    root, however, needs the normal CLI behavior: when no explicit path is supplied, use the
    repository/workspace's ``config.yaml`` if it exists, and otherwise keep the built-in
    defaults.  ``root`` makes that lookup deterministic for isolated callers and tests.
    """
    if path is not None:
        return Path(path)
    candidate = (root or Path.cwd()) / DEFAULT_CONFIG_FILENAME
    return candidate if candidate.is_file() else None


def _with_llm_cost_profile(
    document: dict[str, Any], *, llm_cost_profile: str | None
) -> dict[str, Any]:
    """Materialize the selected ``high``/``mid``/``low`` model profile.

    The profile owns both app-level routing (including panel roles) and the matching LLM
    service block.  Applying it before either schema is validated makes every consumer see
    one coherent routing table.  ``MIP_LLM_COST_PROFILE`` is deliberately an operator switch
    so the same checked-in file can be used for a conservative run or a cost-saving run.
    """
    body = deepcopy(document)
    raw_profiles = body.pop("llm_profiles", None)
    if raw_profiles is None:
        if llm_cost_profile is not None:
            raise ConfigError(
                "an LLM cost profile was selected but this config has no 'llm_profiles' block"
            )
        return body
    if not isinstance(raw_profiles, dict):
        raise ConfigError("llm_profiles must be a mapping")

    allowed = {"default", "profiles"}
    unknown = set(raw_profiles) - allowed
    if unknown:
        raise ConfigError(f"llm_profiles has unknown key(s): {sorted(unknown)}")
    profiles = raw_profiles.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ConfigError("llm_profiles.profiles must be a non-empty mapping")

    execution = _llm_execution_override.get()
    if execution is None:
        # Config-only and immutable-snapshot callers pass an explicit profile precisely so
        # process environment cannot alter what they validate or hydrate.
        execution = (
            "remote" if llm_cost_profile is not None else os.getenv(LLM_EXECUTION_ENV_VAR, "remote")
        )
    if execution not in {"remote", "local"}:
        raise ConfigError("MIP_LLM_EXECUTION must be 'remote' or 'local'")
    selected = (
        "local"
        if execution == "local"
        else (
            llm_cost_profile
            or _llm_cost_profile_override.get()
            or os.getenv(LLM_COST_PROFILE_ENV_VAR)
            or raw_profiles.get("default", DEFAULT_LLM_COST_PROFILE)
        )
    )
    if not isinstance(selected, str) or not selected:
        raise ConfigError("llm cost profile must be a non-empty string")
    profile = profiles.get(selected)
    if profile is None:
        raise ConfigError(
            f"unknown LLM cost profile {selected!r}; available profiles: {sorted(profiles)}"
        )
    if not isinstance(profile, dict):
        raise ConfigError(f"llm cost profile {selected!r} must be a mapping")
    resolved = selected
    seen = {selected}
    while set(profile) == {"alias_of"}:
        target = profile["alias_of"]
        if not isinstance(target, str) or not target:
            raise ConfigError(f"llm cost profile alias {resolved!r} must name a profile")
        if target in seen:
            raise ConfigError(f"llm cost profile alias cycle: {sorted(seen | {target})}")
        seen.add(target)
        target_profile = profiles.get(target)
        if not isinstance(target_profile, dict):
            raise ConfigError(
                f"llm cost profile alias {resolved!r} names unknown profile {target!r}"
            )
        _report_llm_cost_alias(resolved, target)
        resolved = target
        profile = target_profile
    unexpected = set(profile) - _LLM_PROFILE_KEYS
    if unexpected:
        raise ConfigError(
            f"LLM cost profile {selected!r} has unsupported key(s): {sorted(unexpected)}"
        )

    # A local execution profile may replace only the bench's routing tiers while retaining
    # the operator-owned roster and ceilings from the root document.
    conflict = (set(profile) & _LLM_PROFILE_KEYS & set(body)) - {"bench"}
    if conflict:
        raise ConfigError(
            "model-routing keys must live either at the config root or inside llm_profiles, "
            f"not both: {sorted(conflict)}"
        )
    profile_body = deepcopy(profile)
    profile_bench = profile_body.get("bench")
    if isinstance(profile_bench, dict) and isinstance(body.get("bench"), dict):
        profile_body["bench"] = {**deepcopy(body["bench"]), **profile_bench}
    llm_block = profile_body.get("llm")
    if isinstance(llm_block, dict) and "routing" in llm_block:
        raise ConfigError(
            f"LLM cost profile {selected!r} still declares dead key 'llm.routing'; "
            "remove it because the service routing is derived from 'routing.entries'"
        )
    app_routing = profile_body.get("routing")
    if isinstance(app_routing, dict) and "entries" in app_routing:
        if isinstance(llm_block, dict):
            llm_block["routing"] = deepcopy(app_routing["entries"])
    if isinstance(llm_block, dict) and "review" in profile_body:
        llm_block["review"] = deepcopy(profile_body["review"])
    body.update(profile_body)
    return body


def _report_llm_cost_alias(alias: str, target: str) -> None:
    key = (alias, target)
    if key not in _reported_llm_cost_aliases:
        _logger.warning("LLM cost profile %r resolves to %r", alias, target)
        _reported_llm_cost_aliases.add(key)
    reporter = _llm_cost_alias_reporter.get()
    if reporter is not None:
        reporter(alias, target)


#: Task kinds ``dossier_prose: on`` cannot run without. The review-policy validator owns
#: qualification; this split owns the route-existence half because it sees both the
#: ``AppConfig`` flag and the ``llm:`` block at the same time.
_PROSE_REQUIRES = ("dossier_prose", "render_review")


def _prose_is_routable(app: AppConfig, components: dict[str, Any]) -> None:
    """``prose: on`` with the render review off *or unroutable* is a load-time error.

    ``AppConfig`` already refuses prose with the review flag off, but a flag pointing at a
    task kind nothing routes is the same configuration wearing a different hat: the gate
    would be enabled, the reviewer unreachable, and the failure would arrive at the first
    dossier of the run rather than at load. Phase 3 §3.1 names both halves; this is the
    second.
    """
    if not app.dossier_prose_enabled:
        return
    routed = {
        entry.get("task")
        for entry in (components.get("llm") or {}).get("routing") or []
        if isinstance(entry, dict)
    }
    missing = [task for task in _PROSE_REQUIRES if task not in routed]
    if missing:
        raise ConfigError(
            f"dossier_prose is enabled but the llm routing table has no chain for "
            f"{missing}: prose on with an unroutable reviewer is prose with no gate "
            "(MVP §6, F8.2b)"
        )


def _pricing_is_total(app: AppConfig, components: dict[str, Any]) -> None:
    """Every selectable route has a pre-dispatch estimate before it can spend.

    The LLM component can validate its production routing, but only the composition root
    can see panel and bench routes. Bench-only models are especially important: pinning a
    model must not turn missing pricing into a zero-dollar reservation.
    """
    if "llm" not in components:
        return
    llm = components.get("llm") or {}
    if not isinstance(llm, dict):
        return
    pricing = llm.get("pricing") or {}
    if not isinstance(pricing, dict):
        return
    routes = [entry for entry in llm.get("routing", ()) if isinstance(entry, dict)]
    configured = {str(model) for entry in routes for model in entry.get("chain", ())}
    if not configured:
        return
    routed_tasks = {str(entry.get("task")) for entry in routes}
    if app.research.panel_enabled or "research_r2_panel" in routed_tasks:
        configured.update(str(model) for model in app.panel.members)
        configured.add(str(app.panel.synthesis_model))
    configured.update(str(model) for tier in app.bench.tiers for model in tier.chain)
    missing = sorted(configured - set(pricing))
    if missing:
        raise ConfigError(f"configured model(s) have no pricing row: {missing}")


def load_config(
    path: str | Path | None,
    *,
    llm_cost_profile: str | None = None,
) -> tuple[AppConfig, RuntimeConfig, dict[str, Any]]:
    """No file is a valid configuration: the MVP defaults are the MVP config."""
    if path is None:
        execution = _llm_execution_override.get() or os.getenv(LLM_EXECUTION_ENV_VAR)
        if llm_cost_profile is not None or execution == "local":
            raise ConfigError(
                "an LLM profile/execution was selected but no config file supplies llm_profiles"
            )
        return AppConfig(), RuntimeConfig(), {}
    file = Path(path)
    return split_config(
        parse_config_document(file.read_bytes(), filename=file.name),
        llm_cost_profile=llm_cost_profile,
    )


def ladder_with_estimates(config: AppConfig, runtime: RuntimeConfig) -> tuple[StageSpec, ...]:
    """Apply the configured reservation ceilings to the configured ladder.

    A stage that already declares a ``budget`` keeps it. Otherwise the runtime's
    ``stage_estimates`` supply one — by default just one full profile ladder. The
    co-primary stage separately preflights and settles one named sub-lease for every
    admitted profile, while a legacy one-profile household retains its one-profile shape.
    """
    estimates: dict[str, Money] = {}
    if runtime.stage_estimates is None:
        estimates[DEFAULT_METERED_STAGE] = config.budgets.profile_research_ceiling
    else:
        estimates = {name: Money(value) for name, value in runtime.stage_estimates.items()}

    overrides = (
        DEFAULT_STAGE_OVERRIDES if runtime.stage_overrides is None else runtime.stage_overrides
    )

    rungs: list[StageSpec] = []
    for spec in config.ladder or list(MVP_LADDER):
        update: dict[str, Any] = {}
        if spec.budget is None and spec.name in estimates:
            update["budget"] = estimates[spec.name]
        if spec.name in overrides:
            update["stage_fn_entrypoint"] = overrides[spec.name]
        rungs.append(spec.model_copy(update=update) if update else spec)
    return tuple(rungs)


class ConfigPaths(BaseModel):
    """Where the runtime keeps what it writes."""

    model_config = ConfigDict(extra="forbid")

    state_dir: Path = Field(default=Path(".mip"))
    vault_dir: Path = Field(default=Path("vault"))
    out_dir: Path = Field(default=Path("out"))

    @property
    def run_state_file(self) -> Path:
        return self.state_dir / "run_state.json"

    @classmethod
    def from_runtime(cls, runtime: RuntimeConfig, *, root: Path | None = None) -> ConfigPaths:
        base = root or Path.cwd()
        return cls(
            state_dir=base / runtime.state_dir,
            vault_dir=base / runtime.vault_dir,
            out_dir=base / runtime.out_dir,
        )


__all__ = [
    "COMPONENT_CONFIG_KEYS",
    "DEFAULT_CALL_LOG_ENTRYPOINT",
    "DEFAULT_CONFIG_FILENAME",
    "DEFAULT_LLM_COST_PROFILE",
    "DEFAULT_DETECTOR_RUNNER_ENTRYPOINT",
    "DEFAULT_GATES_ENTRYPOINT",
    "DEFAULT_ENTITY_RESOLVER_ENTRYPOINT",
    "DEFAULT_BENCH_HARNESS_ENTRYPOINT",
    "DEFAULT_BENCH_RUNNER_ENTRYPOINT",
    "DEFAULT_LLM_CONFIG_ENTRYPOINT",
    "DEFAULT_LLM_ENTRYPOINT",
    "DEFAULT_LLM_STUB_ENTRYPOINT",
    "DEFAULT_PROFILE_LADDER_RESERVATION_ADMISSION_ENTRYPOINT",
    "DEFAULT_METERED_STAGE",
    "DEFAULT_STAGE_CONFIGURATORS",
    "DEFAULT_STAGE_OVERRIDES",
    "DSN_ENV_VAR",
    "STORE_ENV_VAR",
    "LLM_COST_PROFILE_ENV_VAR",
    "LLM_EXECUTION_ENV_VAR",
    "use_llm_cost_profile",
    "use_llm_execution",
    "DEFAULT_QUEUE_READER_ENTRYPOINT",
    "DEFAULT_QUEUE_WRITER_ENTRYPOINT",
    "DEFAULT_SEED_ADAPTER_ENTRYPOINT",
    "DEFAULT_STORE_ENTRYPOINT",
    "DEFAULT_VAULT_ENTRYPOINT",
    "POSTGRES_STORE_ENTRYPOINT",
    "ConfigPaths",
    "RuntimeConfig",
    "ladder_with_estimates",
    "load_config",
    "parse_config_document",
    "resolve_config_path",
    "split_config",
]
