"""Provider registry for the retrieval seam (issue #465, slices S1 and A3).

The registry stays empty while retrieval is disabled and fails closed for unknown
names. A3 wires the thin composed Parallel provider only when enabled configuration,
the allowlisted secret, and versioned pricing are all present. Construction performs
no network I/O.
"""

from __future__ import annotations

from typing import Callable

import httpx

from mip_contracts.errors import ConfigError
from mip_contracts.retrieval import (
    RetrievalProvider,
    RetrievalProviderCapabilities,
)

from ..settings import RetrievalConfig, RetrievalSecrets
from ._shared import Clock, RawCapturePort, Sleeper
from .parallel import PROVIDER_NAME, build_parallel_provider, parallel_capabilities
from .parallel_task import TaskTransport

#: The explicit construction contract for a registered provider: called with the
#: provider's declared capabilities, returns a :class:`RetrievalProvider`. Kept
#: explicit so A1/A2 construct providers without untyped ``Any`` factories or
#: hidden global secrets — every dependency a factory needs travels through it.
ProviderResultFactory = Callable[[RetrievalProviderCapabilities], RetrievalProvider]


class ProviderRegistry:
    """Name → provider factory, populated only by slices that own real adapters.

    ``provider_for`` fails closed: an unregistered name raises :class:`ConfigError`
    rather than guessing, and building a provider is impossible while the owning
    adapter slice has not registered one. The default disabled configuration still
    yields an empty registry and therefore exposes no network path.
    """

    def __init__(self) -> None:
        self._factories: dict[str, tuple[ProviderResultFactory, RetrievalProviderCapabilities]] = {}

    def register(
        self,
        name: str,
        factory: ProviderResultFactory,
        capabilities: RetrievalProviderCapabilities,
    ) -> None:
        if not name.strip():
            raise ValueError("provider name must be a non-empty string")
        if name in self._factories:
            raise ValueError(f"provider {name!r} is already registered")
        self._factories[name] = (factory, capabilities)

    def provider_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def provider_for(self, name: str) -> RetrievalProvider:
        if name not in self._factories:
            raise ConfigError(
                f"no retrieval provider registered under {name!r}; "
                f"registered providers: {list(self.provider_names()) or 'none'}"
            )
        factory, capabilities = self._factories[name]
        return factory(capabilities)


def build_provider_registry(
    config: RetrievalConfig,
    secrets: RetrievalSecrets,
    *,
    raw_capture: RawCapturePort | None = None,
    clock: Clock | None = None,
    sleeper: Sleeper | None = None,
    search_transport: httpx.BaseTransport | None = None,
    search_client: httpx.Client | None = None,
    task_transport: TaskTransport | None = None,
) -> ProviderRegistry:
    """Wire the composed Parallel provider only when retrieval is enabled."""

    registry = ProviderRegistry()
    if not config.enabled:
        return registry
    if config.default_provider != PROVIDER_NAME:
        raise ConfigError(f"enabled retrieval provider {config.default_provider!r} is not shipped")
    if secrets.parallel_api_key is None:
        raise ConfigError("enabled Parallel retrieval requires its allowlisted API key")
    if config.pricing is None:
        raise ConfigError("enabled Parallel retrieval requires a versioned pricing table")
    api_key = secrets.parallel_api_key
    pricing = config.pricing

    def factory(capabilities: RetrievalProviderCapabilities) -> RetrievalProvider:
        return build_parallel_provider(
            capabilities,
            api_key=api_key,
            pricing=pricing,
            raw_capture=raw_capture,
            clock=clock,
            sleeper=sleeper,
            search_transport=search_transport,
            search_client=search_client,
            task_transport=task_transport,
            poll_interval_seconds=config.limits.poll_interval_seconds,
            call_timeout_seconds=config.limits.call_timeout_seconds,
            max_retry_attempts=config.limits.max_retry_attempts,
        )

    registry.register(PROVIDER_NAME, factory, parallel_capabilities())
    return registry


__all__ = [
    "ProviderRegistry",
    "ProviderResultFactory",
    "RawCapturePort",
    "build_provider_registry",
]
