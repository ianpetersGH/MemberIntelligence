"""Phase 8.4 backtest operator commands.

Composed through ``build_foundation``: no LLM, no delivery, no connector. No flag here
skips the leakage rails, relabels a report's origin, or promotes a candidate — those
switches do not exist to be exposed.
"""

from __future__ import annotations

import argparse
import json
import secrets
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.backtest import (
    BacktestCohortSpec,
    BacktestVariant,
    build_backtest_cohort,
)
from mip_contracts.source_chassis import EvidenceScope

from ..composition import build_foundation
from ..entrypoints import load_entrypoint

#: The pure scoring engine the backtest replays history through, unmodified.
SCORING_ENGINE_ENTRYPOINT = "mip_scoring.engine:ScoringEngine"


def _json(value: object, out: TextIO) -> None:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    print(json.dumps(value, sort_keys=True, indent=2, default=str), file=out)


def load_cohort_spec(path: str | Path) -> BacktestCohortSpec:
    """Read a cohort document and derive its identity rather than trusting the file.

    ``cohort_id`` and ``content_checksum`` are computed here even when the file supplies
    them, so a hand-edited checksum cannot smuggle an altered cohort past the store.
    """
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    document.pop("cohort_id", None)
    document.pop("content_checksum", None)
    return build_backtest_cohort(**document)


def cmd_backtest(args: argparse.Namespace, out: TextIO) -> int:
    from mip_backtest import BacktestEngine, render_markdown
    from mip_backtest.engine import BacktestRunClaimed
    from mip_backtest.report import build_report
    from mip_backtest.tuning import tune_candidate

    foundation = build_foundation(config_path=getattr(args, "config", None))
    store = foundation.store
    # The composition root owns the cross-component edge: the backtest package itself
    # depends on contracts alone (Architecture E.1).
    scorer = load_entrypoint(SCORING_ENGINE_ENTRYPOINT)(foundation.config)
    engine = BacktestEngine(store, scorer)

    if args.backtest_action == "run":
        spec = load_cohort_spec(args.cohort)
        scope = EvidenceScope(args.store_scope)
        if spec.evidence_scope is not scope:
            print(
                f"{spec.cohort_id} declares evidence scope {spec.evidence_scope.value}, "
                f"not {scope.value}",
                file=out,
            )
            return 2
        try:
            result = engine.run(spec, claim_token=args.claim_token or secrets.token_hex(32))
        except BacktestRunClaimed as exc:
            print(str(exc), file=out)
            return 2
        _json(
            {
                "receipt": result.receipt.model_dump(mode="json"),
                "snapshot_manifest_checksum": result.manifest.content_checksum,
                "label_gaps": result.labels.gaps(result.spec).model_dump(mode="json"),
                "results": [row.model_dump(mode="json") for row in result.results],
            },
            out,
        )
        return 0

    receipt = store.backtest_run(args.run_id)
    if receipt is None:
        print("unknown backtest run", file=out)
        return 2
    spec = store.backtest_cohort(f"backtest-cohort-{receipt.key.cohort_checksum}")
    if spec is None:
        print("backtest run references a cohort this store does not hold", file=out)
        return 2

    if args.backtest_action == "report":
        results = store.backtest_results(receipt.run_id)
        labels = store.backtest_labels(spec.cohort_id)
        exclusions = store.backtest_label_exclusions(spec.cohort_id)
        report = build_report(
            run_ref=receipt.run_id,
            cohort_ref=spec.cohort_id,
            origin_class=spec.origin_class,
            evidence_scope=spec.evidence_scope,
            cutoff_at=spec.cutoff_at,
            variants=receipt.key.variants,
            variant_metrics=tuple(row.metrics for row in results),
            label_gaps=_gaps_from_store(spec, labels, exclusions),
        )
        if args.format == "markdown":
            print(render_markdown(report), file=out, end="")
        else:
            _json(report, out)
        return 0

    candidate = tune_candidate(
        store,
        run_id=receipt.run_id,
        cohort_id=spec.cohort_id,
        cutoff_at=spec.cutoff_at,
        rows=engine.scored_rows(spec, BacktestVariant.research_free),
        seed=spec.seed,
        resamples=spec.bootstrap_resamples,
    )
    _json(
        {
            "candidate_version_id": candidate.candidate_version_id,
            "content_checksum": candidate.content_checksum,
            "promoted": candidate.promoted,
            "promotion_surface": "none in Phase 8.4 — Phase 8.7 owns operator promotion",
        },
        out,
    )
    return 0


def _gaps_from_store(spec: Any, labels: Any, exclusions: Any) -> Any:
    from mip_contracts.backtest import (
        BacktestLabelClass,
        BacktestLabelGaps,
        LabelExclusionReason,
    )

    counts = {reason.value: 0 for reason in LabelExclusionReason}
    for row in exclusions:
        counts[row.reason.value] += 1
    present = {row.label_class for row in labels}
    return BacktestLabelGaps(
        exclusions_by_reason=counts,
        empty_label_classes=tuple(
            label_class
            for label_class in spec.label_classes
            if label_class is not BacktestLabelClass.general_pool and label_class not in present
        ),
    )


def add_backtest_parsers(sub: Any) -> None:
    backtest = sub.add_parser(
        "backtest", help="run, read out, or tune the historical backtest engine"
    )
    actions = backtest.add_subparsers(dest="backtest_action", required=True)

    run = actions.add_parser("run", help="materialize, score both variants, and persist")
    run.add_argument("--cohort", required=True, help="path to a cohort specification document")
    run.add_argument(
        "--store-scope",
        choices=[row.value for row in EvidenceScope],
        required=True,
        help="must match the cohort's own declared evidence scope",
    )
    run.add_argument("--claim-token", default=None, help="64 lowercase hex characters")
    run.set_defaults(func=cmd_backtest)

    report = actions.add_parser("report", help="render the honest read-out for a run")
    report.add_argument("run_id")
    report.add_argument("--format", choices=("json", "markdown"), default="json")
    report.set_defaults(func=cmd_backtest)

    tune = actions.add_parser("tune", help="write an unpromoted candidate version")
    tune.add_argument("run_id")
    tune.set_defaults(func=cmd_backtest)


__all__ = [
    "SCORING_ENGINE_ENTRYPOINT",
    "add_backtest_parsers",
    "cmd_backtest",
    "load_cohort_spec",
]
