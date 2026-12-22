"""``backtest`` — the validation harness (Architecture B.18, Phase 8.4).

The step-0 stub is gone: ``run`` is a real cutoff engine with a frozen cohort and label
contract, as-of snapshot materialization, leakage rails that fail the run rather than warn,
two scoring variants, deterministic metrics with seeded bootstrap intervals, deterministic
tuning that writes a structurally unpromoted candidate, and an origin-labelled read-out.

What it deliberately still does not do: produce a real club read-out. Every Phase 8 run
consumes ``synthetic`` origin data, and the report machinery structurally refuses to
present synthetic results as club evidence (see
:func:`~mip_backtest.report.assert_report_supports_club_evidence`). Real labels, vendor
history, and the promotion surface belong to Phase 9 and Phase 8.7 respectively.

The leakage assertion has been real and running in CI since day one (MVP §2, Tech §7); 8.4
extends it, and never replaces it.
"""

from __future__ import annotations

from typing import Any

from mip_contracts.backtest import (
    BACKTEST_ENGINE_VERSION,
    BacktestCohortSpec,
    BacktestVariant,
)

from .engine import (
    BacktestEngine,
    BacktestRefused,
    BacktestRun,
    BacktestRunClaimed,
)
from .labels import LabelAssembly, assemble_labels
from .leakage import (
    AsOfFeatureReader,
    FeatureAsOf,
    LeakageDetected,
    assert_admitted_provenance_existed,
    assert_availability_established,
    assert_features_precede_cutoff,
    assert_household_time_separation,
    assert_labels_are_not_features,
    assert_no_leakage,
    assert_no_post_cutoff_supersession,
    assert_no_post_decision_artifacts,
    assert_research_free_variant_excludes_research,
    assert_snapshots_are_leakage_clean,
    features_from_snapshot,
)
from .metrics import (
    HouseholdResample,
    PredictionScoredHousehold,
    ScoredHousehold,
    calculate_metrics,
    household_bootstrap,
    readiness_separation,
    useful_top_k_yield,
)
from .prediction import (
    BaselineOfferReport,
    BaselineRanking,
    behavioral_recency_frequency_rank,
    current_source_rule_rank,
    eligible_examples,
    household_time_split,
    offered_baselines,
    preregistration_inputs,
)
from .report import (
    METRICS,
    SYNTHETIC_BANNER,
    BacktestReport,
    SyntheticEvidenceRefused,
    assert_report_supports_club_evidence,
    build_report,
    render_markdown,
)
from .snapshot import AsOfSnapshotSet, materialize_as_of
from .tuning import tune_candidate

#: The two variants, in the canonical order run identity records them in.
DEFAULT_VARIANTS: tuple[BacktestVariant, ...] = (
    BacktestVariant.research_free,
    BacktestVariant.research_inclusive,
)


def run(
    store: Any,
    spec: BacktestCohortSpec,
    scorer: Any,
    *,
    claim_token: str,
    variants: tuple[BacktestVariant, ...] = DEFAULT_VARIANTS,
) -> BacktestRun:
    """Materialize, score both variants, and persist — deterministic for a recorded seed.

    ``scorer`` is the pure scoring engine, injected by the composition root: this package
    depends on ``contracts`` and nothing else (Architecture E.1).
    """
    return BacktestEngine(store, scorer).run(spec, variants=variants, claim_token=claim_token)


def report_for(run_result: BacktestRun) -> BacktestReport:
    """Render the honest read-out for a completed run."""
    return build_report(
        run_ref=run_result.receipt.run_id,
        cohort_ref=run_result.spec.cohort_id,
        origin_class=run_result.spec.origin_class,
        evidence_scope=run_result.spec.evidence_scope,
        cutoff_at=run_result.spec.cutoff_at,
        variants=run_result.receipt.key.variants,
        variant_metrics=tuple(row.metrics for row in run_result.results),
        label_gaps=run_result.labels.gaps(run_result.spec),
    )


__all__ = [
    "BACKTEST_ENGINE_VERSION",
    "DEFAULT_VARIANTS",
    "METRICS",
    "SYNTHETIC_BANNER",
    "AsOfFeatureReader",
    "AsOfSnapshotSet",
    "BaselineOfferReport",
    "BaselineRanking",
    "BacktestCohortSpec",
    "BacktestEngine",
    "BacktestRefused",
    "BacktestReport",
    "BacktestRun",
    "BacktestRunClaimed",
    "BacktestVariant",
    "FeatureAsOf",
    "HouseholdResample",
    "LabelAssembly",
    "LeakageDetected",
    "ScoredHousehold",
    "PredictionScoredHousehold",
    "SyntheticEvidenceRefused",
    "assemble_labels",
    "behavioral_recency_frequency_rank",
    "assert_admitted_provenance_existed",
    "assert_availability_established",
    "assert_features_precede_cutoff",
    "assert_household_time_separation",
    "assert_labels_are_not_features",
    "assert_no_leakage",
    "assert_no_post_decision_artifacts",
    "assert_no_post_cutoff_supersession",
    "assert_report_supports_club_evidence",
    "assert_research_free_variant_excludes_research",
    "assert_snapshots_are_leakage_clean",
    "build_report",
    "calculate_metrics",
    "current_source_rule_rank",
    "eligible_examples",
    "features_from_snapshot",
    "household_bootstrap",
    "household_time_split",
    "materialize_as_of",
    "render_markdown",
    "offered_baselines",
    "preregistration_inputs",
    "readiness_separation",
    "report_for",
    "run",
    "tune_candidate",
    "useful_top_k_yield",
]
