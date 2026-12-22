"""Composition entry point for the local-only Phase 6 workbench.

Imports of the browser package remain dynamic: orchestration owns composition, while the
HTTP adapter retains its contracts-only dependency boundary.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from mip_contracts.config import AppConfig
from mip_contracts.enums import EvaluationProfile, LLMExecutionKind

from .composition import _build_gates, build
from .config_io import RuntimeConfig, load_config
from .entrypoints import load_entrypoint
from .evaluation import EvaluationApplicationService

WORKBENCH_TOKEN_ENV_VAR = "MIP_WORKBENCH_TOKEN"

PROFILE_CONFIG_KEYS: dict[EvaluationProfile, str] = {
    EvaluationProfile.low: "low",
    EvaluationProfile.medium: "mid",
    EvaluationProfile.high: "high",
}


@dataclass(frozen=True)
class MaterializedEvaluationProfile:
    """Validated config pieces frozen before queueing."""

    profile: EvaluationProfile
    config_key: str
    app: AppConfig
    runtime: RuntimeConfig
    components: dict[str, Any]


class EvaluationProfileCatalog:
    """Resolve Low/Medium/High without consulting process profile environment."""

    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path)

    def resolve(
        self,
        profile: str | EvaluationProfile,
        execution: str | LLMExecutionKind = LLMExecutionKind.remote,
    ) -> MaterializedEvaluationProfile:
        selected = EvaluationProfile(profile)
        kind = LLMExecutionKind(execution)
        key = "local" if kind is LLMExecutionKind.local else PROFILE_CONFIG_KEYS[selected]
        app, runtime, components = load_config(self.config_path, llm_cost_profile=key)
        return MaterializedEvaluationProfile(selected, key, app, runtime, components)


class GoldenBenchExecutor:
    """Invoke the configured production bench runner; no workbench-owned scoring fork."""

    def __init__(self, composition: Any, *, store: Any | None = None) -> None:
        self.composition = composition
        self.store = store or composition.store

    def for_store(self, store: Any) -> GoldenBenchExecutor:
        return GoldenBenchExecutor(self.composition, store=store)

    def __call__(self, link: Any) -> Any:
        detail = self.store.run_detail(link.source_run_id)
        if detail is None or detail.run.sandbox is None:
            raise ValueError("golden source run needs its immutable evaluation sandbox")
        runner = load_entrypoint(self.composition.runtime.bench_runner)
        gates_cls = load_entrypoint(self.composition.runtime.gates)
        gates = _build_gates(
            gates_cls,
            self.composition.llm,
            self.composition.config,
            adoption_store=self.store,
        )
        return runner(
            household_id=detail.run.sandbox.household_id,
            config=self.composition.config,
            store=self.store,
            llm=self.composition.llm,
            gates=gates,
            ttl_window=f"golden:{link.golden_case_id}",
        )


class InMemoryRequestStoreFactory:
    """Request-store shape for tests: one store, context-local actor, no pool."""

    def __init__(self, store: Any) -> None:
        self.store = store

    @contextmanager
    def store_for_request(self, *, actor: str) -> Iterator[Any]:
        request_context = getattr(self.store, "request_context", None)
        if callable(request_context):
            with request_context(actor):
                yield self.store
        else:
            yield self.store

    def close(self) -> None:
        return


class PostgresRequestStoreFactory:
    """Acquire one Postgres connection and transaction for each HTTP request."""

    def __init__(
        self,
        *,
        dsn: str,
        store_type: type[Any],
        inventory: Any,
        max_size: int = 4,
        acquire_timeout: float = 1.0,
    ) -> None:
        try:
            from psycopg_pool import ConnectionPool, PoolTimeout
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "Postgres workbench pooling requires the mip-store psycopg pool dependency"
            ) from exc
        self.store_type = store_type
        self.inventory = inventory
        self.acquire_timeout = acquire_timeout
        self._pool_timeout_error = PoolTimeout
        self.pool = ConnectionPool(
            conninfo=dsn,
            min_size=0,
            max_size=max_size,
            timeout=acquire_timeout,
            open=False,
        )
        self.pool.open(wait=True)

    @contextmanager
    def store_for_request(self, *, actor: str) -> Iterator[Any]:
        try:
            with self.pool.connection(timeout=self.acquire_timeout) as connection:
                store = self.store_type(
                    connection,
                    inventory=self.inventory,
                    actor="workbench",
                    request_actor=actor,
                )
                with connection.transaction():
                    yield store
        except Exception as exc:
            if isinstance(exc, self._pool_timeout_error):
                raise TimeoutError("workbench request store pool is exhausted") from exc
            raise

    def close(self) -> None:
        self.pool.close()


def build_workbench_application(
    *,
    config_path: str | None = None,
    composition_factory: Callable[..., Any] = build,
) -> Any:
    """Build the ASGI app from normal composition, never from browser request fields."""
    if config_path is None:
        config_path = os.environ.get("MIP_CONFIG_PATH", "config.yaml")
    # The HTTP composition itself is not an execution profile.  Use an explicit catalog
    # key merely to open the durable store and render metadata; each submitted run freezes
    # its independently selected profile below.
    composition = composition_factory(config_path=config_path, llm_cost_profile="low")
    config = composition.config
    if type(composition.store).__name__ == "InMemoryStore":
        raise RuntimeError("workbench runtime requires Postgres; configure MIP_PG_DSN")
    token = os.environ.get(WORKBENCH_TOKEN_ENV_VAR)
    if not token:
        raise RuntimeError(f"{WORKBENCH_TOKEN_ENV_VAR} must be supplied outside configuration")
    if not config.workbench.local_only:  # defensive; config validation already enforces this.
        raise RuntimeError("evaluation workbench must remain local-only")
    app_factory = load_entrypoint("mip_workbench:create_app")
    commands_factory = load_entrypoint("mip_workbench:WorkbenchCommands")
    learning_factory = load_entrypoint("mip_workbench:WorkbenchLearningService")
    settings_factory = load_entrypoint("mip_workbench:WorkbenchSettings")
    catalog = EvaluationProfileCatalog(config_path)
    if any(base.__name__ == "InMemoryStore" for base in type(composition.store).__mro__):
        request_store_factory: Any = InMemoryRequestStoreFactory(composition.store)
    else:
        dsn = os.environ.get("MIP_PG_DSN")
        if not dsn:
            raise RuntimeError("workbench request pool requires MIP_PG_DSN")
        request_store_factory = PostgresRequestStoreFactory(
            dsn=dsn,
            store_type=type(composition.store),
            inventory=composition.store.inventory,
            max_size=config.workbench.request_pool_size,
            acquire_timeout=config.workbench.request_pool_timeout_seconds,
        )
    service = EvaluationApplicationService(
        store=composition.store,
        config=config,
        profile_resolver=catalog.resolve,
        max_preflight_entries=config.workbench.max_preflight_entries,
        preflight_ttl_seconds=config.workbench.preflight_ttl_seconds,
    )
    return app_factory(
        service=service,
        reader=composition.store,
        commands=commands_factory(store=composition.store),
        learning=learning_factory(
            store=composition.store,
            evaluation_service=service,
            correction_owner=load_entrypoint("mip_outcomes:apply_correction"),
            bench_executor=GoldenBenchExecutor(composition),
        ),
        settings=settings_factory(
            auth_token=token,
            session_ttl_seconds=config.workbench.session_ttl_seconds,
            bind_host=config.workbench.bind_host,
            artifact_root=config.workbench.artifact_root,
            history_page_size=config.workbench.history_page_size,
            max_request_bytes=config.workbench.max_request_bytes,
            max_session_entries=config.workbench.max_session_entries,
            max_preflight_entries=config.workbench.max_preflight_entries,
            preflight_ttl_seconds=config.workbench.preflight_ttl_seconds,
        ),
        store_for_request=request_store_factory.store_for_request,
    )


__all__ = [
    "EvaluationProfileCatalog",
    "GoldenBenchExecutor",
    "InMemoryRequestStoreFactory",
    "MaterializedEvaluationProfile",
    "PostgresRequestStoreFactory",
    "PROFILE_CONFIG_KEYS",
    "WORKBENCH_TOKEN_ENV_VAR",
    "build_workbench_application",
]
