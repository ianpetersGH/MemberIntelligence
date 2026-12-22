"""Read-only Phase 8.5 Rate, outcome, folio, and pre-tour projections."""

from __future__ import annotations

import argparse
import json
from typing import Any, TextIO

from mip_contracts.source_chassis import EvidenceScope

from ..composition import build_foundation


def cmd_outcomes(args: argparse.Namespace, out: TextIO) -> int:
    store = build_foundation(config_path=args.config).store
    scope = EvidenceScope(args.scope) if args.scope else None
    decisions = store.rate_decisions(
        source_id=args.source,
        evidence_scope=scope,
        mapping_version=args.mapping_version,
    )
    transitions = store.behavior_transitions(
        source_id=args.source,
        evidence_scope=scope,
        mapping_version=args.mapping_version,
    )
    quarantines = store.outcome_quarantines(
        source_id=args.source,
        evidence_scope=scope,
        mapping_version=args.mapping_version,
    )
    folios = tuple(
        row
        for row in store.folios()
        if (args.source is None or row.source_id == args.source)
        and (scope is None or row.evidence_scope is scope)
        and (args.mapping_version is None or row.mapping_version == args.mapping_version)
    )
    requests = tuple(
        row
        for row in store.pretour_requests()
        if (args.source is None or row.source_id == args.source)
        and (scope is None or row.evidence_scope is scope)
    )
    print(
        json.dumps(
            {
                "counts": {
                    "rate_decisions": len(decisions),
                    "transitions": len(transitions),
                    "quarantines": len(quarantines),
                    "folios": len(folios),
                    "pretour_requests": len(requests),
                },
                "rate_decisions": [row.model_dump(mode="json") for row in decisions],
                "transitions": [row.model_dump(mode="json") for row in transitions],
                "quarantines": [row.model_dump(mode="json") for row in quarantines],
                "folios": [row.model_dump(mode="json") for row in folios],
                "pretour_requests": [row.model_dump(mode="json") for row in requests],
            },
            indent=2,
            sort_keys=True,
        ),
        file=out,
    )
    return 0


def add_outcomes_parser(sub: argparse._SubParsersAction[Any]) -> None:
    parser = sub.add_parser(
        "outcomes", help="inspect current Rate, outcome, folio, and pre-tour projections"
    )
    parser.add_argument("--source", default=None)
    parser.add_argument("--scope", choices=[scope.value for scope in EvidenceScope], default=None)
    parser.add_argument("--mapping-version", default=None)
    parser.set_defaults(func=cmd_outcomes)


__all__ = ["add_outcomes_parser", "cmd_outcomes"]
