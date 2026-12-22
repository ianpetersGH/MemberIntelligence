"""``mip affiliation ...`` — temporal path rebuild/read and sourced aliases."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.ids import HouseholdId
from mip_contracts.store import AffiliationPathReader

from ..affiliation_aliases import (
    BASIS_OPERATOR,
    BASIS_SAME_SOURCE_PAGE,
    AliasApplyReport,
    AliasCandidate,
    OrganizationAliasStore,
    apply_alias_candidates,
)
from ..composition import build_foundation
from ..entrypoints import load_entrypoint


def _load_candidates(path: Path) -> list[AliasCandidate]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError(
            f"{path}: candidate file must be a JSON list of candidate objects, got "
            f"{type(payload).__name__}"
        )
    return [AliasCandidate.model_validate(row) for row in payload]


def _print_report(report: AliasApplyReport, out: TextIO) -> None:
    print(f"  applied           {len(report.applied)}", file=out)
    for row in report.applied:
        state = "created" if row.created else "already existed (idempotent)"
        print(f"    {row.alias_key!r} -> {row.canonical_key!r} ({state})", file=out)
    if report.missing_evidence:
        print(f"  refused, no evidence  {len(report.missing_evidence)}", file=out)
        for message in report.missing_evidence:
            print(f"    {message}", file=out)
    if report.conflicts:
        print(f"  refused, conflict     {len(report.conflicts)}", file=out)
        for message in report.conflicts:
            print(f"    {message}", file=out)
    if report.chains:
        print(f"  refused, chain        {len(report.chains)}", file=out)
        for message in report.chains:
            print(f"    {message}", file=out)


def cmd_affiliation_alias_apply(args: argparse.Namespace, out: TextIO) -> int:
    """Apply one candidate file. Exit 0 if every candidate applied clean, 3 if some were
    refused (conflict, chain, or missing evidence) alongside others that applied, 1 if a
    configured store does not provide the required alias-append surface."""
    candidates = _load_candidates(Path(args.file))
    if args.basis == BASIS_OPERATOR and not args.decision_ref:
        print(
            "mip: basis='operator' requires --decision-ref: an operator addition names why",
            file=out,
        )
        return 1

    foundation = build_foundation(config_path=args.config)
    try:
        store = foundation.store
        if not isinstance(store, OrganizationAliasStore):
            print(
                "mip: the configured store does not implement append_organization_alias; "
                "nothing was applied",
                file=out,
            )
            return 1
        report = apply_alias_candidates(
            store, candidates, basis=args.basis, decision_ref=args.decision_ref
        )
    finally:
        close = getattr(foundation.store, "close", None)
        if close is not None:
            close()

    _print_report(report, out)
    if report.conflicts or report.chains or report.missing_evidence:
        return 3
    return 0


def cmd_affiliation_rebuild(args: argparse.Namespace, out: TextIO) -> int:
    """Run the configured leased rebuild and print its durable receipt."""

    foundation = build_foundation(config_path=args.config)
    try:
        rebuild = load_entrypoint(foundation.runtime.affiliation_rebuild)
        receipt = rebuild(store=foundation.store, config=foundation.config)
        print(receipt.model_dump_json(indent=2), file=out)
        return 0
    finally:
        close = getattr(foundation.store, "close", None)
        if close is not None:
            close()


def cmd_affiliation_paths(args: argparse.Namespace, out: TextIO) -> int:
    """Print current paths for one subject household without rebuilding."""

    foundation = build_foundation(config_path=args.config)
    try:
        store = foundation.store
        if not isinstance(store, AffiliationPathReader):
            print(
                "mip: the configured store does not implement affiliation_paths_for",
                file=out,
            )
            return 1
        rows = store.affiliation_paths_for(HouseholdId(args.household))
        print(
            json.dumps(
                [row.model_dump(mode="json") for row in rows],
                indent=2,
                sort_keys=True,
            ),
            file=out,
        )
        return 0
    finally:
        close = getattr(foundation.store, "close", None)
        if close is not None:
            close()


def add_affiliation_parser(sub: argparse._SubParsersAction[Any]) -> None:
    parser = sub.add_parser("affiliation", help="temporal affiliation paths (issue #257)")
    actions = parser.add_subparsers(dest="affiliation_action", required=True)

    rebuild = actions.add_parser("rebuild", help="rebuild sourced temporal paths")
    rebuild.set_defaults(func=cmd_affiliation_rebuild)

    paths = actions.add_parser("paths", help="show current paths for one household")
    paths.add_argument("household", help="subject household id")
    paths.set_defaults(func=cmd_affiliation_paths)

    alias = actions.add_parser("alias", help="organization alias candidates and application")
    alias_actions = alias.add_subparsers(dest="alias_action", required=True)

    apply_cmd = alias_actions.add_parser(
        "apply",
        help=(
            "apply a candidate file (from scripts/seed_organization_aliases.py, or a hand-"
            "written operator file) via append_organization_alias"
        ),
    )
    apply_cmd.add_argument("file", help="path to a candidate JSON file")
    apply_cmd.add_argument(
        "--basis",
        choices=(BASIS_SAME_SOURCE_PAGE, BASIS_OPERATOR),
        default=BASIS_SAME_SOURCE_PAGE,
        help="same_source_page for a seeded candidate file; operator for a hand-added one",
    )
    apply_cmd.add_argument(
        "--decision-ref",
        default=None,
        help="required with --basis operator: what decision authorizes this addition",
    )
    apply_cmd.set_defaults(func=cmd_affiliation_alias_apply)


__all__ = [
    "add_affiliation_parser",
    "cmd_affiliation_alias_apply",
    "cmd_affiliation_paths",
    "cmd_affiliation_rebuild",
]
