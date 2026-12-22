"""The O1-owned ``mip retrieval plan`` command surface."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.errors import ConfigError
from mip_contracts.research import ResearchSeed
from mip_contracts.retrieval import RetrievalRequest

from ..config_io import resolve_config_path
from ..entrypoints import load_entrypoint
from ..retrieval_plan import (
    RETRIEVAL_PLAN_VAULT_NAMESPACE,
    build_retrieval_plan,
    load_retrieval_cohort,
)
from .retrieval_execute import add_retrieval_execute_parser
from .retrieval_policy import add_retrieval_policy_parser
from .retrieval_run import add_retrieval_run_parser
from .retrieval_status import (
    add_retrieval_abandon_parser,
    add_retrieval_reconcile_parser,
    add_retrieval_replay_report_parser,
    add_retrieval_status_parser,
)

PROFILE_SOURCE_ENTRYPOINT = "mip_store.retrieval_profile_source:open_read_only_research_seed_source"
REQUEST_FACTORY_ENTRYPOINT = "mip_research:build_person_research_request"
TIERED_REQUEST_FACTORY_ENTRYPOINT = "mip_research:build_person_research_request_for_tier"
REQUEST_FACTORY_VERSION_ENTRYPOINT = "mip_research:PERSON_RESEARCH_REQUEST_VERSION"
RETRIEVAL_CONFIG_ENTRYPOINT = "mip_retrieval.settings:load_retrieval_config"
MANIFEST_VAULT_ENTRYPOINT = "mip_ingest.vault:Vault"

# A content-addressed plan is dateless. Pinning the Vault stamp means identical planning
# inputs resolve to one immutable ciphertext artifact instead of creating date variants.
_PLAN_VAULT_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def cmd_retrieval(args: argparse.Namespace, out: TextIO) -> int:
    """Build and encrypt one plan; no provider or retrieval-result store is reachable."""
    if args.retrieval_action != "plan":
        raise ValueError(f"unknown retrieval action {args.retrieval_action!r}")
    config_path = resolve_config_path(args.config)
    if config_path is None:
        raise ConfigError("retrieval planning requires a config file to bind its checksum")
    try:
        cohort_payload = Path(args.cohort).read_bytes()
    except OSError as exc:
        raise ConfigError("retrieval planning cohort could not be read") from exc
    cohort = load_retrieval_cohort(cohort_payload)
    try:
        config = load_entrypoint(RETRIEVAL_CONFIG_ENTRYPOINT)(config_path)
    except Exception as exc:
        raise ConfigError("retrieval planning configuration could not be loaded") from exc
    try:
        request_factory = load_entrypoint(REQUEST_FACTORY_ENTRYPOINT)
        tiered_request_factory = load_entrypoint(TIERED_REQUEST_FACTORY_ENTRYPOINT)
        request_factory_version = load_entrypoint(REQUEST_FACTORY_VERSION_ENTRYPOINT)
        source_factory = load_entrypoint(PROFILE_SOURCE_ENTRYPOINT)
        source = source_factory()
    except Exception as exc:
        raise ConfigError("retrieval planning read-only profile source is unavailable") from exc
    try:
        try:

            def configured_request_factory(
                seed: ResearchSeed,
                *,
                repeat_ordinal: int,
                version: str = request_factory_version,
            ) -> RetrievalRequest:
                if getattr(config.default_tier, "value", config.default_tier) == "standard":
                    return request_factory(
                        seed,
                        repeat_ordinal=repeat_ordinal,
                        version=version,
                    )
                return tiered_request_factory(
                    seed,
                    repeat_ordinal=repeat_ordinal,
                    version=version,
                    tier=config.default_tier,
                )

            manifest = build_retrieval_plan(
                cohort,
                source=source,
                request_factory=configured_request_factory,
                request_factory_version=request_factory_version,
                retrieval_config=config,
            )
        except Exception as exc:
            raise ConfigError(
                "retrieval plan could not be built from the requested cohort"
            ) from exc
        try:
            vault = load_entrypoint(MANIFEST_VAULT_ENTRYPOINT)(args.output)
            destination = vault.store(
                manifest.canonical_bytes(),
                source_id=RETRIEVAL_PLAN_VAULT_NAMESPACE,
                filename="manifest.enc",
                at=_PLAN_VAULT_EPOCH,
            )
            resolved_destination = str(Path(destination).resolve())
        except Exception as exc:
            raise ConfigError(
                "retrieval plan manifest could not be encrypted and published"
            ) from exc
    finally:
        try:
            source.close()
        except Exception as exc:
            raise ConfigError(
                "retrieval planning read-only profile source could not close"
            ) from exc
    print(
        json.dumps(
            {
                "cohort_checksum": manifest.cohort_checksum,
                "manifest_checksum": manifest.manifest_checksum,
                "output": resolved_destination,
                "profiles": len(cohort.profile_ids),
                "requests": len(manifest.requests),
                "requests_checksum": manifest.requests_checksum,
                "schema_checksum": manifest.request_schema_checksum,
            },
            sort_keys=True,
        ),
        file=out,
    )
    return 0


def add_retrieval_parser(sub: Any) -> None:
    parser = sub.add_parser(
        "retrieval", help="plan encrypted provider-neutral retrieval evaluation batches"
    )
    actions = parser.add_subparsers(dest="retrieval_action", required=True)
    plan = actions.add_parser(
        "plan", help="read profiles through read-only authority and seal retrieval requests"
    )
    plan.add_argument("--cohort", required=True, help="versioned JSON cohort of opaque profile IDs")
    plan.add_argument(
        "--output", required=True, help="dedicated encrypted retrieval-plan vault root"
    )
    # Runbook §23.1 documents ``--config`` with the plan arguments. Keep the global
    # option working too: SUPPRESS prevents an omitted local alias from replacing a
    # value parsed by the root parser.
    plan.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to config.yaml (accepted here to match the retrieval runbook)",
    )
    plan.set_defaults(func=cmd_retrieval)
    add_retrieval_run_parser(actions)
    add_retrieval_execute_parser(actions)
    add_retrieval_policy_parser(actions)
    add_retrieval_status_parser(actions)
    add_retrieval_reconcile_parser(actions)
    add_retrieval_abandon_parser(actions)
    add_retrieval_replay_report_parser(actions)


__all__ = ["add_retrieval_parser", "cmd_retrieval"]
