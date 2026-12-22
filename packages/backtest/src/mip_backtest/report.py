"""The backtest read-out: machine-readable result plus a plain-language report.

The honesty rules are structural, not editorial:

* origin class is part of report identity. A synthetic report cannot be relabelled into
  club evidence, because changing the origin changes the ``report_id`` and the model
  refuses the mismatch.
* a report whose origin is not ``live`` renders a fixed banner stating that no claim about
  real club lift is made or supportable, and is refused by
  :func:`assert_report_supports_club_evidence` — the single door readiness readers,
  phase-gate evidence, promotable model inputs, and production metrics must come through.
* the plain-language section naming cohort, cutoff, label gaps and synthetic/real status is
  rendered **before any metric**, so a reader cannot reach a number without first reading
  what it is a number about.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from mip_contracts.backtest import (
    BacktestLabelGaps,
    BacktestMetrics,
    BacktestVariant,
    backtest_checksum,
)
from mip_contracts.errors import MipError
from mip_contracts.first_party import OriginClass
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.timeutil import require_aware

AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]

#: Rendered verbatim at the top of every non-live report. Fixed text, not a template.
SYNTHETIC_BANNER = (
    "**This backtest ran on synthetic data.** No claim about real club lift is made or "
    "supportable here. The run proves the engine's mechanics and its leakage rails; it "
    "proves nothing about how the club's real prospects behave, and it cannot close a "
    "phase gate, feed a promotable model, or enter production metrics."
)

#: Metrics the harness reports. Never raw accuracy (Tech §7).
METRICS: tuple[str, ...] = (
    "joiner_vs_pool_separation",
    "joiner_vs_declined_separation",
    "joiner_mean_percentile",
    "lift_at_k",
    "top_decile_lift",
    "coverage",
    "abstention_rate",
    "tier_calibration",
    "match_rate_by_field",
    "cost_per_qualified_lead",
)


class SyntheticEvidenceRefused(MipError):
    """A synthetic or fixture-origin report was offered as club evidence."""


class BacktestReport(BaseModel):
    """``variants_included`` is not optional decoration.

    The out-of-time claim rests on the research-free variant only; a report that omitted
    which variants ran would let a reader assume the research contribution was measured and
    found small (Tech §7).

    Phase 8.4 extends the model additively: the step-0 fields keep their meaning and their
    defaults, and the new fields carry the cohort, cutoff, origin, label gaps, and the
    machine-readable list of claims this run cannot support.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    variants_included: list[str] = Field(default_factory=list)
    metrics: dict[str, float] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)

    report_id: str | None = None
    run_ref: str | None = None
    cohort_ref: str | None = None
    cutoff_at: AwareDatetime | None = None
    origin_class: OriginClass | None = None
    evidence_scope: EvidenceScope | None = None
    label_gaps: BacktestLabelGaps | None = None
    unsupportable_claims: tuple[str, ...] = ()
    variant_metrics: tuple[BacktestMetrics, ...] = ()

    @model_validator(mode="after")
    def _origin_is_identity(self) -> BacktestReport:
        if self.origin_class is None:
            # The step-0 shape: no cohort, no origin, nothing to relabel.
            if self.report_id is not None:
                raise ValueError("a report ID requires a recorded origin class")
            return self
        for name in ("run_ref", "cohort_ref", "cutoff_at", "evidence_scope"):
            if getattr(self, name) is None:
                raise ValueError(f"an origin-bearing report must record {name}")
        expected = report_identity(
            run_ref=str(self.run_ref),
            cohort_ref=str(self.cohort_ref),
            origin_class=self.origin_class,
            evidence_scope=self.evidence_scope,
            cutoff_at=self.cutoff_at,
        )
        if self.report_id != expected:
            raise ValueError(
                "backtest report identity mismatch — origin class is part of report "
                "identity and cannot be relabelled"
            )
        if self.origin_class is not OriginClass.live and not self.unsupportable_claims:
            raise ValueError("a non-live report must name the claims it cannot support")
        return self

    @property
    def supports_club_evidence(self) -> bool:
        """True only for a live-origin run. Read by every gate that consumes a report."""
        return self.origin_class is OriginClass.live

    @property
    def banner(self) -> str:
        return "" if self.supports_club_evidence else SYNTHETIC_BANNER


def report_identity(
    *,
    run_ref: str,
    cohort_ref: str,
    origin_class: OriginClass,
    evidence_scope: EvidenceScope | None,
    cutoff_at: datetime | None,
) -> str:
    checksum = backtest_checksum(
        {
            "run_ref": run_ref,
            "cohort_ref": cohort_ref,
            "origin_class": origin_class.value,
            "evidence_scope": None if evidence_scope is None else evidence_scope.value,
            "cutoff_at": None if cutoff_at is None else cutoff_at.isoformat(),
        }
    )
    return f"backtest-report-{checksum}"


def assert_report_supports_club_evidence(report: BacktestReport) -> None:
    """The one door readiness, phase-gate, promotion, and production metrics come through."""
    if not report.supports_club_evidence:
        raise SyntheticEvidenceRefused(
            "a backtest report with origin "
            f"{report.origin_class.value if report.origin_class else 'unset'} cannot be read "
            "as club evidence, close a phase gate, or feed a promotable model"
        )


def unsupportable_claims(
    *,
    origin_class: OriginClass,
    variants: tuple[BacktestVariant, ...],
    variant_metrics: tuple[BacktestMetrics, ...],
    label_gaps: BacktestLabelGaps,
) -> tuple[str, ...]:
    """Every standard claim this run cannot support, named machine-readably."""
    claims: list[str] = []
    if origin_class is not OriginClass.live:
        claims.append("real_club_lift")
    if BacktestVariant.research_free not in variants:
        claims.append("out_of_time_ranking")
    for metrics in variant_metrics:
        claims.extend(
            f"{metrics.variant.value}.{value.name}"
            for value in metrics.values
            if not value.supportable
        )
    claims.extend(
        f"empty_label_class.{label_class.value}" for label_class in label_gaps.empty_label_classes
    )
    return tuple(sorted(set(claims)))


def build_report(
    *,
    run_ref: str,
    cohort_ref: str,
    origin_class: OriginClass,
    evidence_scope: EvidenceScope,
    cutoff_at: datetime,
    variants: tuple[BacktestVariant, ...],
    variant_metrics: tuple[BacktestMetrics, ...],
    label_gaps: BacktestLabelGaps,
    notes: list[str] | None = None,
) -> BacktestReport:
    headline: dict[str, float] = {}
    for metrics in variant_metrics:
        for value in metrics.values:
            if value.value is not None:
                headline[f"{metrics.variant.value}.{value.name}"] = value.value
    return BacktestReport(
        variants_included=[variant.value for variant in variants],
        metrics=headline,
        notes=list(notes or []),
        report_id=report_identity(
            run_ref=run_ref,
            cohort_ref=cohort_ref,
            origin_class=origin_class,
            evidence_scope=evidence_scope,
            cutoff_at=cutoff_at,
        ),
        run_ref=run_ref,
        cohort_ref=cohort_ref,
        cutoff_at=cutoff_at,
        origin_class=origin_class,
        evidence_scope=evidence_scope,
        label_gaps=label_gaps,
        unsupportable_claims=unsupportable_claims(
            origin_class=origin_class,
            variants=variants,
            variant_metrics=variant_metrics,
            label_gaps=label_gaps,
        ),
        variant_metrics=variant_metrics,
    )


def render_markdown(report: BacktestReport) -> str:
    """The plain-language read-out. Context first, metrics second, always in that order."""

    lines: list[str] = ["# Backtest read-out", ""]
    if not report.supports_club_evidence:
        lines.extend([SYNTHETIC_BANNER, ""])
    lines.extend(
        [
            "## What this run was",
            "",
            f"- Cohort: `{report.cohort_ref or 'unrecorded'}`",
            f"- Cutoff: {report.cutoff_at.isoformat() if report.cutoff_at else 'unrecorded'}",
            f"- Origin: {report.origin_class.value if report.origin_class else 'unrecorded'}"
            f" (evidence scope "
            f"{report.evidence_scope.value if report.evidence_scope else 'unrecorded'})",
            "- Data status: "
            + (
                "real club data"
                if report.supports_club_evidence
                else "synthetic — not club evidence"
            ),
            f"- Variants run: {', '.join(report.variants_included) or 'none'}",
            "",
            "### Label gaps",
            "",
        ]
    )
    gaps = report.label_gaps
    if gaps is None:
        lines.append("- No label assembly was recorded for this report.")
    else:
        for reason, count in sorted(gaps.exclusions_by_reason.items()):
            lines.append(f"- `{reason}`: {count} subject(s) excluded")
        if gaps.empty_label_classes:
            names = ", ".join(row.value for row in gaps.empty_label_classes)
            lines.append(
                f"- Empty label class(es): {names}. The read-out narrows its claims rather "
                "than manufacturing a negative cohort."
            )
        else:
            lines.append("- Every admitted label class carried at least one subject.")
    lines.extend(["", "### Claims this run cannot support", ""])
    if report.unsupportable_claims:
        lines.extend(f"- `{claim}`" for claim in report.unsupportable_claims)
    else:
        lines.append("- None recorded.")

    lines.extend(["", "## Measurements", ""])
    if not report.variant_metrics:
        lines.append("No variant metrics were recorded.")
    for metrics in report.variant_metrics:
        lines.extend(
            [
                f"### Variant `{metrics.variant.value}`",
                "",
                (
                    "The out-of-time claim rests on this variant."
                    if metrics.variant is BacktestVariant.research_free
                    else "In-sample comparison only: the research corpus knows the "
                    "post-cutoff years."
                ),
                "",
                f"- Cohort size: {metrics.cohort_size} "
                f"(joiners {metrics.joiner_count}, declined {metrics.declined_count}, "
                f"general pool {metrics.general_pool_count})",
                f"- Identity holds: {metrics.identity_hold_count}",
                f"- Measured marginal cost: ${metrics.measured_cost_usd:.2f}",
                "",
                "| Metric | Value | 95% interval |",
                "|---|---|---|",
            ]
        )
        for value in metrics.values:
            if not value.supportable:
                lines.append(f"| `{value.name}` | not supportable | {value.note} |")
                continue
            interval = (
                f"{value.interval.low:.4f} – {value.interval.high:.4f}"
                if value.interval is not None
                else "not computed"
            )
            lines.append(f"| `{value.name}` | {value.value:.4f} | {interval} |")
        lines.append("")
        if metrics.tier_calibration:
            lines.append("Tier calibration (joiner share within tier):")
            lines.append("")
            for tier, rate in sorted(metrics.tier_calibration.items()):
                lines.append(f"- `{tier}`: {rate:.4f}")
            lines.append("")
        if metrics.per_source_fill_rate:
            lines.append("Per-source fill rate:")
            lines.append("")
            for source_id, rate in sorted(metrics.per_source_fill_rate.items()):
                lines.append(f"- `{source_id}`: {rate:.4f}")
            lines.append("")
    if report.notes:
        lines.extend(["## Notes", ""])
        lines.extend(f"- {note}" for note in report.notes)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "METRICS",
    "SYNTHETIC_BANNER",
    "BacktestReport",
    "SyntheticEvidenceRefused",
    "assert_report_supports_club_evidence",
    "build_report",
    "render_markdown",
    "report_identity",
    "unsupportable_claims",
]
