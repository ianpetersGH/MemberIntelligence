#!/usr/bin/env python3
"""Issue #257 §S7 — read-only pass over stored evidence, writing organization alias
*candidates* for a human or the `same_source_page` pipeline to adjudicate.

No network, no external list, no write to the store: this script only reads
``EvidenceRecord`` rows already on file and proposes candidates via
:func:`mip_orchestrator.affiliation_aliases.derive_alias_candidates`. Apply a candidate file
with ``mip affiliation alias apply <file>`` through S4's durable store surface.

Usage::

    uv run python scripts/seed_organization_aliases.py \\
        --config config.yaml --output out/affiliation-alias-candidates.json

Omit ``--household`` to scan every household the configured store holds; pass it (repeatable)
to scope a run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TextIO

from mip_contracts.ids import HouseholdId
from mip_orchestrator.affiliation_aliases import AliasCandidate, derive_alias_candidates
from mip_orchestrator.composition import build_foundation

DEFAULT_OUTPUT = Path("out/affiliation-alias-candidates.json")


def _households(args: argparse.Namespace, store: object) -> list[HouseholdId]:
    if args.household:
        return [HouseholdId(value) for value in args.household]
    list_households = getattr(store, "list_households", None)
    if list_households is None:
        raise ValueError("configured store cannot enumerate households; pass --household")
    return list(list_households())


def _candidates_json(candidates: list[AliasCandidate]) -> str:
    payload = [
        {
            "alias_key": c.alias_key,
            "canonical_key": c.canonical_key,
            "organization_kind": c.organization_kind.value,
            "source_refs": list(c.source_refs),
        }
        for c in candidates
    ]
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def run(argv: list[str] | None, out: TextIO) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument(
        "--household",
        action="append",
        default=[],
        help="scope the scan to this household id (repeatable); default is every household",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"where to write the candidate JSON (default {DEFAULT_OUTPUT})",
    )
    args = parser.parse_args(argv)

    foundation = build_foundation(config_path=args.config)
    try:
        store = foundation.store
        households = _households(args, store)
        records = [
            record
            for household in households
            for record in store.evidence_records_for(household)  # type: ignore[attr-defined]
        ]
    finally:
        close = getattr(foundation.store, "close", None)
        if close is not None:
            close()

    candidates = derive_alias_candidates(records)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(_candidates_json(candidates), encoding="utf-8")

    print(f"households scanned   {len(households)}", file=out)
    print(f"evidence records     {len(records)}", file=out)
    print(f"alias candidates     {len(candidates)}", file=out)
    print(f"written to           {args.output}", file=out)
    for candidate in candidates:
        print(
            f"  {candidate.alias_key!r} -> {candidate.canonical_key!r} "
            f"({candidate.organization_kind}, {len(candidate.source_refs)} source refs)",
            file=out,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    return run(argv, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
