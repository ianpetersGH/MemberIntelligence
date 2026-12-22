"""``mip_retrieval`` — the provider-neutral retrieval seam (issue #465).

The package remains disabled and network-off by default. A1/A2/A3 provide the Parallel
Search/Task adapter and thin provider registry composition; G3 provides the mandatory
admitted-only service boundary. No retrieval store (D3) is introduced here.

Import discipline: this package may import ``mip_contracts`` and ``httpx`` only — never
research, store, ingest, orchestrator, llm, or another sibling implementation package.
The orchestrator composes retrieval later through entry-point strings, exactly as it
does for ``mip_llm``.

While ``enabled`` is ``False`` (the default) the provider registry returns no providers
and performs no network call. There is no code path in this slice that can reach the
network.
"""

from __future__ import annotations

from .pricing import (
    RetrievalBatchPriceEstimate,
    RetrievalPriceEstimate,
    estimate_sealed_requests,
)
from .service import ConfiguredRetrievalService
from .settings import (
    PARALLEL_API_KEY_ENV_VAR,
    RetrievalConfig,
    RetrievalLimits,
    RetrievalSecrets,
    load_retrieval_config,
    load_retrieval_secrets,
)

__all__ = [
    "ConfiguredRetrievalService",
    "PARALLEL_API_KEY_ENV_VAR",
    "RetrievalConfig",
    "RetrievalBatchPriceEstimate",
    "RetrievalLimits",
    "RetrievalPriceEstimate",
    "RetrievalSecrets",
    "load_retrieval_config",
    "load_retrieval_secrets",
    "estimate_sealed_requests",
]
