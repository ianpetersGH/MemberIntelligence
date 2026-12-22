"""Pure evaluation history projection shared by durable and in-memory stores."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal
from functools import cmp_to_key
from typing import Any

from .enums import FeedbackLabel
from .evaluation import (
    TERMINAL_EVALUATION_STATES,
    EvaluationComparison,
    EvaluationJob,
    EvaluationRun,
    EvaluationRunSummary,
    FeedbackRecord,
    ProviderCallAttempt,
)
from .ids import EvaluationRunId, EvaluationSubjectId, ModelRef, Money

HISTORY_SORT_KEYS = (
    "created_at",
    "duration",
    "known_cost",
    "possible_cost",
    "fit",
    "evidence_strength",
    "capacity",
    "completeness",
)

COMPARISON_ALLOWED_DIMENSIONS = {
    "profile": {"profile", "configuration", "resolved_routes"},
    "seed": {"seed_revision", "seed_hash"},
    "run_mode": {"run_mode"},
    "cache": {"cache_generation", "cache_policy", "reuse_lineage"},
    "prompts": {"prompt_versions", "prompt_hashes"},
    "configuration": {"configuration"},
    "scoring": {"score_version", "reason_registry_version"},
    "code": {"code_version"},
    "schema": {"schema_version", "slot_metadata_version"},
    "pricing": {"pricing"},
    "panel": {"resolved_routes"},
    "optional_stages": {"optional_stages"},
}


def classify_comparison_runs(
    runs: Sequence[EvaluationRun], *, varied_dimension: str
) -> tuple[bool, tuple[str, ...]]:
    """Classify snapshot differences for a comparison without touching either store."""
    baseline = runs[0]
    changed: set[str] = set()
    for candidate in runs[1:]:
        if candidate.seed_revision_id != baseline.seed_revision_id:
            changed.add("seed_revision")
        if candidate.mode != baseline.mode:
            changed.add("run_mode")
        if candidate.snapshot.cache_generation != baseline.snapshot.cache_generation:
            changed.add("cache_generation")
        if candidate.snapshot.config_hash != baseline.snapshot.config_hash:
            changed.add("configuration")
        if candidate.snapshot.prompt_versions != baseline.snapshot.prompt_versions:
            changed.add("prompt_versions")
        if candidate.snapshot.score_version != baseline.snapshot.score_version:
            changed.add("score_version")
        if candidate.snapshot.code_version != baseline.snapshot.code_version:
            changed.add("code_version")
        if candidate.snapshot.schema_version != baseline.snapshot.schema_version:
            changed.add("schema_version")
        if candidate.snapshot.slot_metadata_version != baseline.snapshot.slot_metadata_version:
            changed.add("slot_metadata_version")
        if (
            candidate.snapshot.price_snapshot != baseline.snapshot.price_snapshot
            or candidate.snapshot.pricing_version != baseline.snapshot.pricing_version
        ):
            changed.add("pricing")
        if candidate.snapshot.cache_policy != baseline.snapshot.cache_policy:
            changed.add("cache_policy")
        if candidate.snapshot.profile != baseline.snapshot.profile:
            changed.add("profile")
        if candidate.snapshot.routes != baseline.snapshot.routes:
            changed.add("resolved_routes")
        if candidate.snapshot.prompt_hashes != baseline.snapshot.prompt_hashes:
            changed.add("prompt_hashes")
        if candidate.snapshot.seed_hash != baseline.snapshot.seed_hash:
            changed.add("seed_hash")
        if candidate.snapshot.reason_registry_version != baseline.snapshot.reason_registry_version:
            changed.add("reason_registry_version")
        if (
            candidate.snapshot.mode_truth != baseline.snapshot.mode_truth
            or candidate.snapshot.mode_plan != baseline.snapshot.mode_plan
        ):
            changed.add("optional_stages")
        if (
            candidate.derived_from != baseline.derived_from
            or candidate.snapshot.eligible_reused_artifact_ids
            != baseline.snapshot.eligible_reused_artifact_ids
        ):
            changed.add("reuse_lineage")
    if varied_dimension not in COMPARISON_ALLOWED_DIMENSIONS:
        raise ValueError("unknown comparison varied dimension")
    return (
        bool(changed) and changed <= COMPARISON_ALLOWED_DIMENSIONS[varied_dimension],
        tuple(sorted(changed)),
    )


def is_terminal_evaluation_state(state: Any) -> bool:
    """Apply the canonical terminal-state policy shared by both stores."""
    return state in TERMINAL_EVALUATION_STATES


def history_order_direction(descending: bool) -> str:
    """Return the SQL direction corresponding to the shared history ordering policy."""
    return "DESC" if descending else "ASC"


def history_cursor_operator(descending: bool) -> str:
    """Return the strict cursor operator for the shared history ordering policy."""
    return "<" if descending else ">"


class QualityFeedbackProjection:
    """Shared current-feedback and preference counts for both stores."""

    def __init__(
        self,
        *,
        human_feedback_count: int,
        preferred_count: int,
        label_counts: dict[FeedbackLabel, int],
        preference_denominator: int,
        comparison_excluded_count: int,
    ) -> None:
        self.human_feedback_count = human_feedback_count
        self.preferred_count = preferred_count
        self.label_counts = label_counts
        self.preference_denominator = preference_denominator
        self.comparison_excluded_count = comparison_excluded_count


def current_feedback(records: Iterable[FeedbackRecord]) -> tuple[FeedbackRecord, ...]:
    rows = tuple(row for row in records if row.actor_type == "human")
    superseded = {row.supersedes for row in rows if row.supersedes is not None}
    return tuple(row for row in rows if row.feedback_id not in superseded)


def project_quality_feedback(
    cohort: Iterable[EvaluationRunId],
    *,
    comparisons: Iterable[EvaluationComparison],
    feedback: Iterable[FeedbackRecord],
) -> QualityFeedbackProjection:
    """Count direct feedback and exact, wholly-contained comparison responses."""

    cohort_ids = set(cohort)
    comparison_by_id = {row.comparison_id: row for row in comparisons}
    counts = {label: 0 for label in FeedbackLabel}
    human_count = preferred = preference_denominator = excluded = 0
    for row in current_feedback(feedback):
        if row.scope.value == "comparison":
            comparison = (
                comparison_by_id.get(row.comparison_id) if row.comparison_id is not None else None
            )
            if comparison is None or not set(comparison.run_ids) <= cohort_ids:
                excluded += 1
                continue
            human_count += 1
            counts[row.label] += 1
            preference_denominator += 1
            selected = row.response.get("preferred_run_id")
            if selected is not None and EvaluationRunId(str(selected)) in comparison.run_ids:
                preferred += 1
            continue
        if row.run_id in cohort_ids:
            human_count += 1
            counts[row.label] += 1
            if row.label in {FeedbackLabel.preferred, FeedbackLabel.not_preferred}:
                preference_denominator += 1
            if row.label is FeedbackLabel.preferred:
                preferred += 1
    return QualityFeedbackProjection(
        human_feedback_count=human_count,
        preferred_count=preferred,
        label_counts={key: value for key, value in counts.items() if value},
        preference_denominator=preference_denominator,
        comparison_excluded_count=excluded,
    )


def compare_history_values(left: Any, right: Any, *, descending: bool) -> int:
    """Postgres-compatible comparison with NULLS LAST in both directions."""

    left_null, right_null = left is None, right is None
    if left_null or right_null:
        if left_null and right_null:
            return 0
        return 1 if left_null else -1
    if left == right:
        return 0
    result = -1 if left < right else 1
    return -result if descending else result


def compare_history_rows(
    left: tuple[Any, EvaluationRunId], right: tuple[Any, EvaluationRunId], *, descending: bool
) -> int:
    value = compare_history_values(left[0], right[0], descending=descending)
    return value or compare_history_values(left[1], right[1], descending=descending)


def history_after_cursor(
    value: Any,
    run_id: EvaluationRunId,
    cursor: tuple[Any, EvaluationRunId] | None,
    *,
    descending: bool,
) -> bool:
    return (
        cursor is None or compare_history_rows((value, run_id), cursor, descending=descending) > 0
    )


def order_history_rows(
    rows: Iterable[tuple[Any, EvaluationRunId, Any]], *, descending: bool
) -> list[Any]:
    def compare(
        left: tuple[Any, EvaluationRunId, Any], right: tuple[Any, EvaluationRunId, Any]
    ) -> int:
        return compare_history_rows((left[0], left[1]), (right[0], right[1]), descending=descending)

    ordered = sorted(
        rows,
        key=cmp_to_key(compare),
    )
    return [row[2] for row in ordered]


def project_evaluation_run_summary(
    *,
    run: EvaluationRun,
    job: EvaluationJob | None,
    calls: Iterable[ProviderCallAttempt],
    subject_id: EvaluationSubjectId | None = None,
    subject_label: str | None = None,
    inherited_cost: Money = Money(0),
) -> EvaluationRunSummary:
    """Build exactly the fields consumed by the workbench history list."""
    calls = tuple(calls)
    actual = sum(
        (
            call.cost
            for call in calls
            if call.outcome.value not in {"intended", "provider_outcome_unknown"}
        ),
        Decimal(0),
    )
    possible = sum(
        (
            max(call.cost, call.possible_cost_high)
            for call in calls
            if call.outcome.value == "provider_outcome_unknown"
        ),
        Decimal(0),
    )
    models: list[ModelRef] = []
    for call in calls:
        if call.model is not None and call.outcome.value != "intended" and call.model not in models:
            models.append(call.model)
    return EvaluationRunSummary(
        run=run,
        job=job,
        actual_cost=Money(actual),
        inherited_cost=inherited_cost,
        possible_cost=Money(possible),
        actual_models=tuple(models),
        subject_id=subject_id,
        subject_label=subject_label,
    )


def project_evaluation_run_summary_values(
    *,
    run: EvaluationRun,
    job: EvaluationJob | None,
    actual_cost: Money,
    possible_cost: Money,
    actual_models: Iterable[ModelRef],
    inherited_cost: Money = Money(0),
    subject_id: EvaluationSubjectId | None = None,
    subject_label: str | None = None,
) -> EvaluationRunSummary:
    """Build a summary from already-projected SQL aggregate values."""

    return EvaluationRunSummary(
        run=run,
        job=job,
        actual_cost=actual_cost,
        inherited_cost=inherited_cost,
        possible_cost=possible_cost,
        actual_models=tuple(dict.fromkeys(actual_models)),
        subject_id=subject_id,
        subject_label=subject_label,
    )


__all__ = [
    "COMPARISON_ALLOWED_DIMENSIONS",
    "HISTORY_SORT_KEYS",
    "QualityFeedbackProjection",
    "compare_history_rows",
    "compare_history_values",
    "classify_comparison_runs",
    "current_feedback",
    "history_cursor_operator",
    "history_order_direction",
    "history_after_cursor",
    "order_history_rows",
    "project_evaluation_run_summary",
    "project_evaluation_run_summary_values",
    "project_quality_feedback",
    "is_terminal_evaluation_state",
]
