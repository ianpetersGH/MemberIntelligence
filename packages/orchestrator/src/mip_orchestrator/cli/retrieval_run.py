"""O2-owned ``mip retrieval run`` dry-run/preflight command.

This diagnostic reports pricing and deployment identity. Execution authority belongs
to a persisted policy checked by the execute command. This command is always dry-run.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.errors import ConfigError

from ..config_io import resolve_config_path
from ..retrieval_preflight import RetrievalPreflightRequest, run_retrieval_preflight


def cmd_retrieval_run(args: argparse.Namespace, out: TextIO) -> int:
    config_path = resolve_config_path(args.config)
    if config_path is None:
        raise ConfigError("retrieval preflight requires a config file")
    report = run_retrieval_preflight(
        RetrievalPreflightRequest(
            config_path=Path(config_path),
            manifest_path=Path(args.manifest),
            manifest_checksum=args.manifest_checksum,
            pricing_version=args.pricing_version,
            pricing_checksum=args.pricing_checksum,
            database_name=args.database_name,
            cluster_fingerprint=args.cluster_fingerprint,
            runtime_role=args.runtime_role,
        )
    )
    print(json.dumps(report.as_dict(), sort_keys=True), file=out)
    return 0


def add_retrieval_run_parser(actions: Any) -> None:
    run = actions.add_parser(
        "run", help="price a sealed plan and preflight its dedicated evaluation environment"
    )
    run.add_argument("--manifest", required=True, help="encrypted manifest in retrieval vault")
    run.add_argument("--manifest-checksum", required=True, help="operator-sealed manifest SHA-256")
    run.add_argument("--pricing-version", required=True, help="operator-approved pricing version")
    run.add_argument("--pricing-checksum", required=True, help="operator-approved pricing SHA-256")
    run.add_argument("--database-name", required=True, help="sealed retrieval database name")
    run.add_argument(
        "--cluster-fingerprint", required=True, help="sealed retrieval cluster SHA-256"
    )
    run.add_argument("--runtime-role", required=True, help="sealed least-privilege runtime role")
    run.add_argument("--dry-run", action="store_true", help="price without provider dispatch")
    run.set_defaults(func=cmd_retrieval_run)


__all__ = ["add_retrieval_run_parser", "cmd_retrieval_run"]
