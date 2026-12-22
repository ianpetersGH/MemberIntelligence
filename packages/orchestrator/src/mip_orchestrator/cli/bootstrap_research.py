"""Attended CLI for the immutable Issue #369 bootstrap-research pilot."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.bootstrap_research import BootstrapBatchKind
from mip_contracts.errors import ConfigError

from ..bootstrap_research import (
    batch_readiness,
    batch_status,
    build_selection,
    load_batch,
    load_selection,
    plan_batch,
    run_batch,
)
from ..composition import build, build_foundation
from ..entrypoints import load_entrypoint


def _write_new(path: str, model: Any) -> Path:
    destination = Path(path)
    if destination.exists():
        raise ValueError(f"output already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(model.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return destination.resolve()


def _manifest(path: str) -> Any:
    return load_entrypoint("mip_ingest.bootstrap_roster:load_manifest")(Path(path).read_bytes())


def _receipt(path: str) -> Any:
    model = load_entrypoint("mip_ingest.bootstrap_roster:ManifestApplyReceipt")
    return model.model_validate_json(Path(path).read_bytes())


def _require_durable_dsn() -> None:
    if not os.getenv("MIP_PG_DSN"):
        raise ConfigError(
            "bootstrap research requires durable least-privilege MIP_PG_DSN; "
            "legacy DSN names are ignored"
        )


def _require_local_subscription(args: argparse.Namespace) -> None:
    if args.llm_execution != "local":
        raise ConfigError(
            "bootstrap research run requires the explicit global flag "
            "--llm-execution local; remote metered execution is refused"
        )


def cmd_bootstrap_research(args: argparse.Namespace, out: TextIO) -> int:
    action = args.bootstrap_research_action
    manifest = _manifest(args.manifest) if hasattr(args, "manifest") else None
    if action == "selection":
        selection = build_selection(manifest)
        destination = _write_new(args.output, selection)
        print(
            json.dumps(
                {
                    "candidates": len(selection.candidates),
                    "manifest_checksum": selection.manifest_checksum,
                    "output": str(destination),
                    "selected": 0,
                },
                sort_keys=True,
            ),
            file=out,
        )
        return 0

    batch = None
    if action == "plan":
        selection = load_selection(Path(args.selection).read_bytes())
        expected = f"plan {args.size} profiles"
        if args.confirm != expected:
            raise ValueError(f"bootstrap research planning requires --confirm {expected!r}")
        batch = plan_batch(
            manifest,
            selection,
            planned_by=args.operator,
            decision_ref=args.decision_ref,
            size=args.size,
            kind=BootstrapBatchKind(args.kind),
        )
        destination = _write_new(args.output, batch)
        print(
            json.dumps(
                {
                    "batch_checksum": batch.batch_checksum,
                    "batch_id": batch.batch_id,
                    "output": str(destination),
                    "profiles": len(batch.profiles),
                },
                sort_keys=True,
            ),
            file=out,
        )
        return 0

    batch = load_batch(Path(args.batch).read_bytes())
    if action == "run":
        _require_local_subscription(args)
    _require_durable_dsn()
    if action == "readiness":
        foundation = build_foundation(config_path=args.config)
        report = batch_readiness(foundation.store, manifest, _receipt(args.receipt), batch)
        print(report.model_dump_json(indent=2), file=out)
        return 0 if report.ready else 2
    if action == "status":
        foundation = build_foundation(config_path=args.config)
        stored = foundation.store.bootstrap_research_batch(batch.batch_id)
        if stored is None:
            raise ValueError("bootstrap research batch has not been registered")
        # The durable ledger commits to the sealed manifest by checksum; the batch file
        # supplies the full manifest (including newer checksum-bound execution fields).
        if stored.batch_checksum != batch.batch_checksum:
            raise ValueError("batch file does not match the immutable stored batch")
        print(batch_status(foundation.store, batch).model_dump_json(indent=2), file=out)
        return 0
    if action == "run":
        composition = build(config_path=args.config)
        readiness = batch_readiness(composition.store, manifest, _receipt(args.receipt), batch)
        if not readiness.ready:
            print(readiness.model_dump_json(indent=2), file=out)
            return 2
        expected = f"run {batch.batch_id} / {len(batch.profiles)} profiles"
        if args.confirm != expected:
            raise ValueError(f"bootstrap research run requires --confirm {expected!r}")
        run_report = run_batch(
            composition,
            batch,
            retry_failed=args.retry_failed,
            max_profiles=args.max_profiles,
        )
        print(run_report.model_dump_json(indent=2), file=out)
        return 2 if run_report.outcomes.get("failed", 0) else 0
    raise ValueError(f"unknown bootstrap research action {action!r}")


def add_bootstrap_research_parser(sub: Any) -> None:
    parser = sub.add_parser(
        "bootstrap-research",
        help="select, seal, preflight, and run attended roster research batches",
    )
    actions = parser.add_subparsers(dest="bootstrap_research_action", required=True)

    selection = actions.add_parser(
        "selection", help="create the private candidate-selection worksheet"
    )
    selection.add_argument("--manifest", required=True)
    selection.add_argument("--output", required=True)
    selection.set_defaults(func=cmd_bootstrap_research)

    plan = actions.add_parser(
        "plan", help="seal 1-10 initial or 5/10 legacy rerun opaque profile IDs"
    )
    plan.add_argument("--manifest", required=True)
    plan.add_argument("--selection", required=True)
    plan.add_argument("--output", required=True)
    plan.add_argument("--operator", required=True)
    plan.add_argument("--decision-ref", required=True)
    plan.add_argument("--size", type=int, choices=range(1, 11), default=5)
    plan.add_argument("--kind", choices=("initial", "rerun"), default="initial")
    plan.add_argument("--confirm", required=True)
    plan.set_defaults(func=cmd_bootstrap_research)

    readiness = actions.add_parser(
        "readiness", help="read-only proof that the planned bootstrap batch can run"
    )
    readiness.add_argument("--manifest", required=True)
    readiness.add_argument("--receipt", required=True)
    readiness.add_argument("--batch", required=True)
    readiness.set_defaults(func=cmd_bootstrap_research)

    run = actions.add_parser("run", help="sequentially run and durably checkpoint the batch")
    run.add_argument("--manifest", required=True)
    run.add_argument("--receipt", required=True)
    run.add_argument("--batch", required=True)
    run.add_argument("--confirm", required=True)
    run.add_argument("--retry-failed", action="store_true")
    run.add_argument(
        "--max-profiles",
        type=int,
        default=None,
        help="attended canary limit; completed rows remain resumable",
    )
    run.set_defaults(func=cmd_bootstrap_research)

    status = actions.add_parser("status", help="show PII-safe outcomes, spend, and resume state")
    status.add_argument("--batch", required=True)
    status.set_defaults(func=cmd_bootstrap_research)


__all__ = [
    "_require_local_subscription",
    "add_bootstrap_research_parser",
    "cmd_bootstrap_research",
]
