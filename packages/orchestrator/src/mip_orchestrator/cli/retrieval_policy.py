"""Mint, inspect, and supersede durable authority without composing a provider."""

from __future__ import annotations

import argparse
import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.errors import ConfigError
from mip_contracts.retrieval import RetrievalExecutionPolicy

from ..config_io import resolve_config_path
from ..entrypoints import load_entrypoint
from ..retrieval_plan import retrieval_config_checksum
from ..retrieval_preflight import (
    ENVIRONMENT_PREFLIGHT_ENTRYPOINT,
    PRICING_ENTRYPOINT,
    RETRIEVAL_CONFIG_ENTRYPOINT,
    _load_dedicated_manifest,
)

RETRIEVAL_STORE_ENTRYPOINT = "mip_store.retrieval_postgres:PostgresRetrievalStore"


def cmd_retrieval_policy(args: argparse.Namespace, out: TextIO) -> int:
    candidate = None
    if args.policy_action == "create":
        config_path = resolve_config_path(args.config)
        if config_path is None:
            raise ConfigError("retrieval policy requires a config file")
        config = load_entrypoint(RETRIEVAL_CONFIG_ENTRYPOINT)(config_path)
        manifest = _load_dedicated_manifest(Path(args.manifest))
        checksum = retrieval_config_checksum(config)
        if checksum != manifest.retrieval_config_checksum:
            raise ConfigError("retrieval policy config does not match the manifest")
        estimate = load_entrypoint(PRICING_ENTRYPOINT)(
            config, tuple(row.request for row in manifest.requests)
        )
        identity = load_entrypoint(ENVIRONMENT_PREFLIGHT_ENTRYPOINT)(
            expected_database_name=args.database_name,
            expected_cluster_fingerprint=args.cluster_fingerprint,
            expected_runtime_role=args.runtime_role,
        )
        candidate = RetrievalExecutionPolicy(
            policy_id=args.policy_id,
            policy_version=args.policy_version,
            created_at=datetime.now(UTC),
            budget_ceiling_money=config.limits.batch_ceiling_money,
            budget_ceiling_calls=config.limits.batch_call_ceiling,
            cohort_scope_checksum=manifest.cohort_checksum,
            cohort_scope_label=manifest.cohort_id,
            provider_set=(estimate.provider,),
            config_checksum=checksum,
            pricing_version=estimate.pricing_version,
            pricing_checksum=estimate.pricing_checksum,
            database_name=identity.database_name,
            cluster_fingerprint=identity.cluster_fingerprint,
            runtime_role=identity.runtime_role,
        )
    store = load_entrypoint(RETRIEVAL_STORE_ENTRYPOINT).connect()
    try:
        if candidate is not None:
            policy = store.create_policy(candidate)
        elif args.policy_action == "supersede":
            policy = store.supersede_policy(args.policy_id, args.superseded_by)
        else:
            policy = store.policy(args.policy_id)
        print(
            json.dumps(policy.model_dump(mode="json") if policy else None, sort_keys=True), file=out
        )
    except ValueError as exc:
        raise ConfigError("retrieval policy operation refused") from exc
    finally:
        with contextlib.suppress(Exception):
            store.close()
    return 0


def add_retrieval_policy_parser(actions: Any) -> None:
    policy = actions.add_parser("policy", help="manage durable retrieval execution authority")
    commands = policy.add_subparsers(dest="policy_action", required=True)
    for action in ("create", "show", "supersede"):
        command = commands.add_parser(action)
        command.add_argument("--policy-id", required=True)
        if action == "create":
            command.add_argument("--manifest", required=True)
            command.add_argument("--policy-version", type=int, required=True)
            command.add_argument("--database-name", required=True)
            command.add_argument("--cluster-fingerprint", required=True)
            command.add_argument("--runtime-role", required=True)
        elif action == "supersede":
            command.add_argument("--superseded-by", required=True)
        command.set_defaults(func=cmd_retrieval_policy)
