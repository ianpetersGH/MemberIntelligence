"""The O3-owned ``mip retrieval execute`` command surface.

O2's ``run`` stays preflight-only.  This isolated subcommand re-runs every verified
O2 gate, re-binds the sealed manifest from the dedicated vault, and only then
composes the G3 mandatory retrieval service with the dedicated retrieval store and
vault.  It is the only command in the system that can dispatch a provider
operation, and it resolves durable policy authority before any ledger write.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.errors import ConfigError

from ..config_io import resolve_config_path
from ..entrypoints import load_entrypoint
from ..retrieval_execution import (
    LIFECYCLE_EPOCH,
    RetrievalBatchBindings,
    execute_sealed_retrieval_plan,
)
from ..retrieval_plan import (
    RETRIEVAL_PLAN_VAULT_NAMESPACE,
    load_retrieval_plan,
)
from ..retrieval_preflight import (
    RETRIEVAL_CONFIG_ENTRYPOINT,
    RetrievalPreflightRequest,
    run_retrieval_preflight,
)

MANIFEST_VAULT_ENTRYPOINT = "mip_ingest.vault:Vault"
RETRIEVAL_VAULT_SINK_ENTRYPOINT = "mip_ingest.retrieval_vault:RetrievalVaultSink"
RETRIEVAL_ARTIFACT_EPOCH_ENTRYPOINT = "mip_ingest.retrieval_vault:RETRIEVAL_VAULT_EPOCH"
RETRIEVAL_ADMISSION_ENTRYPOINT = "mip_retrieval.admission:ContentAdmissionFilter"
PROVIDER_FACTORY_ENTRYPOINT = "mip_retrieval.providers.parallel:build_parallel_provider"
PROVIDER_CAPABILITIES_ENTRYPOINT = "mip_retrieval.providers.parallel:parallel_capabilities"
PROVIDER_RUN_ID_RECOVERY_ENTRYPOINT = (
    "mip_retrieval.providers.parallel:recover_parallel_task_run_id"
)
RETRIEVAL_STORE_ENTRYPOINT = "mip_store.retrieval_postgres:PostgresRetrievalStore"
SECRETS_ENTRYPOINT = "mip_retrieval.settings:load_retrieval_secrets"
MIP_RETRIEVAL_VAULT_ROOT = "MIP_RETRIEVAL_VAULT_ROOT"


def _load_dedicated_manifest(manifest_path: Path) -> Any:
    """Read the sealed plan from the dedicated vault with O2's containment rules."""
    root_value = os.environ.get(MIP_RETRIEVAL_VAULT_ROOT, "")
    if not root_value:
        raise ConfigError("dedicated retrieval evaluation vault is not configured")
    try:
        root = Path(root_value).resolve(strict=True)
        namespace = (root / RETRIEVAL_PLAN_VAULT_NAMESPACE).resolve(strict=True)
        candidate = manifest_path.resolve(strict=True)
        candidate.relative_to(namespace)
        if not candidate.is_file() or candidate.suffix != ".enc":
            raise ConfigError("retrieval plan artifact is not a sealed vault file")
        vault = load_entrypoint(MANIFEST_VAULT_ENTRYPOINT)(root)
        manifest = load_retrieval_plan(vault.read(candidate))
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(
            "retrieval plan could not be authenticated in the dedicated evaluation vault"
        ) from exc
    return manifest


def cmd_retrieval_execute(args: argparse.Namespace, out: TextIO) -> int:
    """Execute one sealed batch through the verified seams, or refuse fail-closed."""
    store = load_entrypoint(RETRIEVAL_STORE_ENTRYPOINT).connect()
    try:
        return _execute_with_store(args, out, store)
    finally:
        with contextlib.suppress(Exception):
            store.close()


def _execute_with_store(args: argparse.Namespace, out: TextIO, store: Any) -> int:
    config_path = resolve_config_path(args.config)
    if config_path is None:
        raise ConfigError("retrieval execution requires a config file")
    policy = store.active_policy(args.policy_id)
    if policy is None:
        raise ConfigError("retrieval execution policy is unavailable")
    manifest = _load_dedicated_manifest(Path(args.manifest))

    # The policy supplies stable pricing and deployment pins; the manifest
    # authenticates its own content. Preflight is read-only evidence.
    preflight = run_retrieval_preflight(
        RetrievalPreflightRequest(
            config_path=config_path,
            manifest_path=Path(args.manifest),
            manifest_checksum=manifest.manifest_checksum,
            pricing_version=policy.pricing_version,
            pricing_checksum=policy.pricing_checksum,
            database_name=policy.database_name,
            cluster_fingerprint=policy.cluster_fingerprint,
            runtime_role=policy.runtime_role,
        )
    )
    config = load_entrypoint(RETRIEVAL_CONFIG_ENTRYPOINT)(config_path)
    estimate = load_entrypoint("mip_retrieval.pricing:estimate_sealed_requests")(
        config, tuple(row.request for row in manifest.requests)
    )
    if (
        estimate.pricing_version != preflight.pricing_version
        or estimate.pricing_checksum != preflight.pricing_checksum
    ):
        raise ConfigError("retrieval pricing binding does not match the verified preflight")
    bindings = RetrievalBatchBindings(
        manifest=manifest,
        config=config,
        estimate=estimate,
        report=preflight,
        policy_id=policy.policy_id,
        policy_version=policy.policy_version,
    )
    from ..retrieval_execution import resolve_execution_authority

    resolve_execution_authority(bindings, store=store)
    if args.dry_run:
        print(json.dumps(preflight.as_dict(), sort_keys=True), file=out)
        return 0

    secrets = load_entrypoint(SECRETS_ENTRYPOINT)()
    api_key = secrets.parallel_api_key
    if api_key is None:
        raise ConfigError("retrieval execution requires the dedicated provider credential")
    capabilities = load_entrypoint(PROVIDER_CAPABILITIES_ENTRYPOINT)()

    def provider_factory(capture: Any) -> Any:
        return load_entrypoint(PROVIDER_FACTORY_ENTRYPOINT)(
            capabilities,
            api_key=api_key,
            pricing=config.pricing,
            raw_capture=capture,
            poll_interval_seconds=config.limits.poll_interval_seconds,
            call_timeout_seconds=config.limits.call_timeout_seconds,
            max_retry_attempts=config.limits.max_retry_attempts,
        )

    # Force every provider-construction failure before the first durable write:
    # the capture port is unused here, so construction cannot dispatch anything.
    try:
        provider_factory(lambda payload: None)
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError("retrieval provider could not be constructed for execution") from exc
    root = Path(os.environ.get(MIP_RETRIEVAL_VAULT_ROOT, "")).resolve(strict=True)
    vault = load_entrypoint(MANIFEST_VAULT_ENTRYPOINT)(root)
    raw_sink = load_entrypoint(RETRIEVAL_VAULT_SINK_ENTRYPOINT)(root)
    recover_run_id = load_entrypoint(PROVIDER_RUN_ID_RECOVERY_ENTRYPOINT)
    read_raw_artifact = getattr(raw_sink, "read_raw_artifact", None)
    if not callable(recover_run_id) or not callable(read_raw_artifact):
        raise ConfigError("retrieval replay recovery is unavailable")

    def provider_run_id_recovery(artifact_id: str) -> str:
        return recover_run_id(read_raw_artifact(artifact_id))

    content_admission = load_entrypoint(RETRIEVAL_ADMISSION_ENTRYPOINT)(now=LIFECYCLE_EPOCH)
    artifact_epoch = load_entrypoint(RETRIEVAL_ARTIFACT_EPOCH_ENTRYPOINT)
    admitted_namespace = load_entrypoint(
        "mip_contracts.retrieval_retention:RETRIEVAL_ADMITTED_NAMESPACE"
    )
    summary = execute_sealed_retrieval_plan(
        bindings,
        store=store,
        provider_factory=provider_factory,
        raw_sink=raw_sink,
        content_admission=content_admission,
        vault_store=vault.store,
        admitted_namespace=admitted_namespace,
        artifact_epoch=artifact_epoch,
        provider_run_id_recovery=provider_run_id_recovery,
    )
    print(json.dumps(summary, sort_keys=True), file=out)
    if summary["completed_calls"] == 0 and summary["failed_calls"] > 0:
        # Every dispatched call failed and none completed: this is not success.
        # Yesterday's 40-for-40 refusal exited 0; an operator must see it fail.
        reasons = ", ".join(dict.fromkeys(summary["refusal_reasons"]))
        detail = f" ({reasons})" if reasons else ""
        print(
            f"retrieval execute: 0 of {summary['total_calls']} calls completed; "
            f"{summary['failed_calls']} failed{detail}",
            file=out,
        )
        return 1
    return 0


def add_retrieval_execute_parser(actions: Any) -> None:
    execute = actions.add_parser(
        "execute",
        help="execute a sealed plan through the verified preflight and mandatory service",
    )
    execute.add_argument("--manifest", required=True, help="encrypted manifest in retrieval vault")
    execute.add_argument("--policy-id", required=True, help="durable execution authority")
    execute.add_argument("--dry-run", action="store_true", help="validate without dispatch")
    execute.set_defaults(func=cmd_retrieval_execute)


__all__ = ["add_retrieval_execute_parser", "cmd_retrieval_execute"]
