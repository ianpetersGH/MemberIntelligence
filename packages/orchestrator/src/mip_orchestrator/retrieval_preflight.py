"""O2 dry-run pricing and sealed evaluation-environment preflight.

The composition surface intentionally has no provider, retrieval service, secrets,
runtime store, or dispatch entry point.  It returns the immutable bindings O3 will need
to construct a batch, but cannot persist or execute one.
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from mip_contracts.errors import ConfigError

from .entrypoints import load_entrypoint
from .retrieval_plan import load_retrieval_plan, retrieval_config_checksum

RETRIEVAL_CONFIG_ENTRYPOINT = "mip_retrieval.settings:load_retrieval_config"
PRICING_ENTRYPOINT = "mip_retrieval.pricing:estimate_sealed_requests"
ENVIRONMENT_PREFLIGHT_ENTRYPOINT = "mip_store.retrieval_preflight:preflight_retrieval_environment"
MANIFEST_VAULT_ENTRYPOINT = "mip_ingest.vault:Vault"
RETRIEVAL_VAULT_ROOT_ENV = "MIP_RETRIEVAL_VAULT_ROOT"
RETRIEVAL_PLAN_VAULT_NAMESPACE = "retrieval-plans"
_MAX_BIGINT = 9_223_372_036_854_775_807


@dataclass(frozen=True)
class RetrievalPreflightRequest:
    """Operator-pinned deployment identity and authorization inputs."""

    config_path: Path
    manifest_path: Path
    manifest_checksum: str
    pricing_version: str
    pricing_checksum: str
    database_name: str
    cluster_fingerprint: str
    runtime_role: str


@dataclass(frozen=True)
class RetrievalPreflightReport:
    """JSON-safe O2 result; it is evidence, not a persisted or executable batch."""

    mode: str
    dispatch_available: bool
    manifest_checksum: str
    config_version: str
    config_checksum: str
    schema_version: str
    schema_checksum: str
    pricing_version: str
    pricing_checksum: str
    provider: str
    profiles: int
    repeats: int
    total_calls: int
    total_billable_units: int
    estimated_cost: str
    per_call_ceiling_money: str
    batch_ceiling_money: str
    configured_per_profile_call_ceiling: int
    configured_batch_call_ceiling: int
    batch_initial_computed_cost: str
    provider_reported_cost: None
    database_name: str
    cluster_fingerprint: str
    runtime_role: str
    database_schema_marker: str
    database_schema_version: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _sha256(value: str, *, label: str) -> str:
    normalized = value.strip()
    if len(normalized) != 64 or any(
        character not in "0123456789abcdef" for character in normalized
    ):
        raise ConfigError(f"{label} must be a lowercase SHA-256 checksum")
    return normalized


def _load_dedicated_manifest(path: Path) -> Any:
    """Read a plan only from the dedicated retrieval vault's plan namespace."""

    try:
        root_value = os.environ.get(RETRIEVAL_VAULT_ROOT_ENV)
        if not root_value:
            raise ConfigError("dedicated retrieval evaluation vault is not configured")
        root = Path(root_value).resolve(strict=True)
        namespace = (root / RETRIEVAL_PLAN_VAULT_NAMESPACE).resolve(strict=True)
        candidate = path.resolve(strict=True)
        candidate.relative_to(namespace)
        if not candidate.is_file() or candidate.suffix != ".enc":
            raise ConfigError("retrieval plan artifact is not a sealed vault file")
        vault = load_entrypoint(MANIFEST_VAULT_ENTRYPOINT)(root)
        return load_retrieval_plan(vault.read(candidate))
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(
            "retrieval plan could not be authenticated in the dedicated evaluation vault"
        ) from exc


def run_retrieval_preflight(request: RetrievalPreflightRequest) -> RetrievalPreflightReport:
    """Run all O2 checks and return exact O3 batch bindings without dispatching."""

    expected_manifest_checksum = _sha256(request.manifest_checksum, label="manifest checksum")
    expected_pricing_checksum = _sha256(request.pricing_checksum, label="pricing checksum")
    if not request.pricing_version.strip():
        raise ConfigError("pricing version must be non-empty")

    try:
        config = load_entrypoint(RETRIEVAL_CONFIG_ENTRYPOINT)(request.config_path)
    except Exception as exc:
        raise ConfigError("retrieval preflight configuration could not be loaded") from exc
    manifest = _load_dedicated_manifest(request.manifest_path)
    if manifest.manifest_checksum != expected_manifest_checksum:
        raise ConfigError("retrieval manifest checksum does not match the operator seal")
    exact_config_checksum = retrieval_config_checksum(config)
    if manifest.retrieval_config_checksum != exact_config_checksum:
        raise ConfigError("retrieval configuration checksum does not match the sealed manifest")

    try:
        estimate = load_entrypoint(PRICING_ENTRYPOINT)(
            config, tuple(row.request for row in manifest.requests)
        )
    except Exception as exc:
        raise ConfigError("retrieval dry-run pricing failed closed") from exc
    if (
        estimate.pricing_version != request.pricing_version.strip()
        or estimate.pricing_checksum != expected_pricing_checksum
    ):
        raise ConfigError("retrieval pricing version or checksum does not match the operator seal")

    limits = config.limits
    calls_by_profile = Counter(str(row.profile_id) for row in manifest.requests)
    total_calls = len(manifest.requests)
    if total_calls > _MAX_BIGINT:
        raise ConfigError("sealed call count exceeds the durable batch range")

    try:
        identity = load_entrypoint(ENVIRONMENT_PREFLIGHT_ENTRYPOINT)(
            expected_database_name=request.database_name,
            expected_cluster_fingerprint=request.cluster_fingerprint,
            expected_runtime_role=request.runtime_role,
        )
    except Exception as exc:
        raise ConfigError("retrieval evaluation environment preflight failed closed") from exc

    return RetrievalPreflightReport(
        mode="dry-run",
        dispatch_available=False,
        manifest_checksum=manifest.manifest_checksum,
        config_version=manifest.retrieval_config_format_version,
        config_checksum=exact_config_checksum,
        schema_version=manifest.request_schema_version,
        schema_checksum=manifest.request_schema_checksum,
        pricing_version=estimate.pricing_version,
        pricing_checksum=estimate.pricing_checksum,
        provider=estimate.provider,
        profiles=len(calls_by_profile),
        repeats=manifest.repeat_count,
        total_calls=total_calls,
        total_billable_units=estimate.billable_units,
        estimated_cost=str(estimate.computed_cost),
        per_call_ceiling_money=str(limits.call_ceiling_money),
        batch_ceiling_money=str(limits.batch_ceiling_money),
        configured_per_profile_call_ceiling=limits.call_ceiling,
        configured_batch_call_ceiling=limits.batch_call_ceiling,
        batch_initial_computed_cost=str(Decimal(0)),
        provider_reported_cost=None,
        database_name=identity.database_name,
        cluster_fingerprint=identity.cluster_fingerprint,
        runtime_role=identity.runtime_role,
        database_schema_marker=identity.schema_marker,
        database_schema_version=identity.schema_version,
    )


__all__ = [
    "RetrievalPreflightReport",
    "RetrievalPreflightRequest",
    "run_retrieval_preflight",
]
