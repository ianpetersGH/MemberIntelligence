"""Outcome batch assembly, counted row exclusions, and batch-level guards.

The important property of this module is what it does *not* have: a way to train on a batch
that failed a guard. Row defects are excluded once and reported; the surviving sample is
then evaluated by every existing batch-level guard. There is no ``force=`` argument and no
config key that turns a guard off.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from mip_contracts.adoption import (
    AdmittedBatchRow,
    BatchAssemblyReport,
    BatchInput,
    RowExclusion,
    RowExclusionReason,
    adoption_checksum,
    batch_lineage_error,
    build_batch_assembly_report,
)
from mip_contracts.learning import (
    GuardEvaluation,
    OutcomeBatchSpec,
    TrainingBatch,
    TrainingExample,
    TrainingGuard,
    TrainingRefusal,
    build_training_batch,
    build_training_refusal,
)
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorTransition,
    OutcomeAppearance,
    RateDecision,
)


@dataclass(frozen=True)
class LabelCandidate:
    """One ledger outcome joined to the digest row it is attributed to.

    Assembly consumes these and the exploration rows — never raw CRM state. The join is
    made by the caller because the appearance is the only admissible attribution target
    (Phase 8.5), and a transition with no appearance is not a training example.
    """

    transition: BehaviorTransition
    appearance: OutcomeAppearance | None
    rate_decision: RateDecision | None = None
    features: tuple = ()
    label_time_available: bool = True
    subject_resolved: bool = True


def _example(candidate: LabelCandidate) -> TrainingExample | None:
    transition = candidate.transition
    appearance = candidate.appearance
    if appearance is None:
        return None
    return TrainingExample(
        household_ref=str(transition.product_household_id),
        label=transition.behavior_class,
        label_time=transition.source_event_at,
        transition_ref=transition.transition_id,
        appearance_ref=appearance.appearance_id,
        features=tuple(candidate.features),
    )


def _input_ref(candidate: LabelCandidate, ordinal: int) -> str:
    return adoption_checksum(
        {
            "ordinal": ordinal,
            "transition": candidate.transition.model_dump(mode="json"),
            "appearance": (
                candidate.appearance.model_dump(mode="json")
                if candidate.appearance is not None
                else None
            ),
            "rate_decision": (
                candidate.rate_decision.model_dump(mode="json")
                if candidate.rate_decision is not None
                else None
            ),
            "features": [row.model_dump(mode="json") for row in candidate.features],
            "label_time_available": candidate.label_time_available,
            "subject_resolved": candidate.subject_resolved,
        }
    )


def _lineage_complete(candidate: LabelCandidate, spec: OutcomeBatchSpec) -> bool:
    return (
        batch_lineage_error(
            spec=spec,
            transition=candidate.transition,
            appearance=candidate.appearance,
            rate_decision=candidate.rate_decision,
        )
        is None
    )


def _admitted(
    candidates: Sequence[LabelCandidate], spec: OutcomeBatchSpec
) -> tuple[list[TrainingExample], list[BatchInput], list[AdmittedBatchRow], list[RowExclusion]]:
    """Partition every stable input occurrence into one admission or exclusion."""
    examples: list[TrainingExample] = []
    inputs: list[BatchInput] = []
    admitted: list[AdmittedBatchRow] = []
    excluded: list[RowExclusion] = []
    seen: set[str] = set()
    for ordinal, candidate in enumerate(candidates):
        transition = candidate.transition
        input_row = BatchInput(
            input_ref=_input_ref(candidate, ordinal), transition_ref=transition.transition_id
        )
        inputs.append(input_row)
        reason: RowExclusionReason | None = None
        detail = ""
        if not candidate.subject_resolved:
            reason = RowExclusionReason.subject_unresolvable
            detail = "the candidate has no resolved product household subject"
        elif not candidate.label_time_available:
            reason = RowExclusionReason.label_time_missing
            detail = "the outcome label has no usable event time"
        elif transition.behavior_class not in spec.label_classes:
            reason = RowExclusionReason.label_class_not_admitted
            detail = f"label class {transition.behavior_class.value} is outside the specification"
        elif not (spec.window_start <= transition.source_event_at < spec.window_end):
            reason = RowExclusionReason.label_outside_window
            detail = "the label time falls outside the declared half-open window"
        appearance = candidate.appearance
        if reason is None and appearance is None:
            reason = RowExclusionReason.no_appearance
            detail = "the outcome names no appearance attributable to the ranked surface"
        if reason is None and not _lineage_complete(candidate, spec):
            reason = RowExclusionReason.appearance_lineage_incomplete
            detail = "appearance, Rate decision, lead revision, owner, scope, or chronology differs"
        example = _example(candidate) if reason is None else None
        if reason is None and example is not None and example.household_ref in seen:
            reason = RowExclusionReason.duplicate_household
            detail = "an earlier valid input occurrence already admitted this household"
        if reason is not None:
            excluded.append(
                RowExclusion(
                    input_ref=input_row.input_ref,
                    transition_ref=input_row.transition_ref,
                    reason=reason,
                    detail=detail,
                )
            )
            continue
        assert (
            example is not None and appearance is not None and candidate.rate_decision is not None
        )
        seen.add(example.household_ref)
        examples.append(example)
        admitted.append(
            AdmittedBatchRow(
                input_ref=input_row.input_ref,
                transition_ref=example.transition_ref,
                appearance_ref=example.appearance_ref,
                rate_decision_ref=candidate.rate_decision.decision_id,
                evidence_scope=candidate.transition.evidence_scope,
                origin_class=candidate.transition.origin_class,
                attribution_eligible=appearance.attribution_eligible,
            )
        )
    return examples, inputs, admitted, excluded


def evaluate_guards(
    *,
    spec: OutcomeBatchSpec,
    examples: Sequence[TrainingExample],
    label_gaps: int,
    source_gaps: int,
    now: datetime,
) -> tuple[GuardEvaluation, ...]:
    """Every guard, evaluated on every attempt, in the enum's order."""
    counts = {label: 0 for label in spec.label_classes}
    for example in examples:
        counts[example.label] = counts.get(example.label, 0) + 1
    total = len(examples)
    smallest = min(counts.values(), default=0)
    balance = (smallest / total) if total else 0.0
    latest = max((example.label_time for example in examples), default=spec.window_start)

    window_closed = now >= spec.window_end
    labels_inside = latest < spec.window_end
    temporal_ok = window_closed and labels_inside

    return (
        GuardEvaluation(
            guard=TrainingGuard.minimum_sample_size,
            satisfied=total >= spec.min_sample_size,
            observed=str(total),
            required=f">={spec.min_sample_size}",
            detail=(
                "" if total >= spec.min_sample_size else f"{total} admitted examples is too few"
            ),
        ),
        GuardEvaluation(
            guard=TrainingGuard.minimum_per_class,
            satisfied=bool(counts) and smallest >= spec.min_per_class,
            observed=str(smallest),
            required=f">={spec.min_per_class}",
            detail=(
                ""
                if counts and smallest >= spec.min_per_class
                else f"the thinnest admitted class holds {smallest}"
            ),
        ),
        GuardEvaluation(
            guard=TrainingGuard.class_balance,
            satisfied=spec.class_balance_min <= balance <= spec.class_balance_max,
            observed=f"{balance:.4f}",
            required=f"[{spec.class_balance_min}, {spec.class_balance_max}]",
            detail=(
                ""
                if spec.class_balance_min <= balance <= spec.class_balance_max
                else f"minority share {balance:.4f} is outside the declared bounds"
            ),
        ),
        GuardEvaluation(
            guard=TrainingGuard.temporal_validity,
            satisfied=temporal_ok,
            observed=f"now={now.isoformat()} latest_label={latest.isoformat()}",
            required=f"window closed at {spec.window_end.isoformat()}",
            detail=(
                ""
                if temporal_ok
                else (
                    "the outcome window has not closed"
                    if not window_closed
                    else "a label is dated after the window it is claimed for"
                )
            ),
        ),
        GuardEvaluation(
            guard=TrainingGuard.label_completeness,
            satisfied=label_gaps == 0,
            observed=str(label_gaps),
            required="0",
            detail=(
                ""
                if label_gaps == 0
                else f"{label_gaps} in-window outcomes have no attributable appearance"
            ),
        ),
        GuardEvaluation(
            guard=TrainingGuard.source_completeness,
            satisfied=source_gaps == 0,
            observed=str(source_gaps),
            required="0",
            detail=(
                ""
                if source_gaps == 0
                else f"{source_gaps} appearances do not name their exact Rate lineage"
            ),
        ),
    )


def assemble(
    *,
    spec: OutcomeBatchSpec,
    candidates: Sequence[LabelCandidate],
    now: datetime,
) -> tuple[TrainingBatch | TrainingRefusal, BatchAssemblyReport]:
    """Assemble one terminal record and its exact counted input report."""
    examples, inputs, admitted, excluded = _admitted(candidates, spec)
    guards = evaluate_guards(
        spec=spec,
        examples=examples,
        label_gaps=0,
        source_gaps=0,
        now=now,
    )
    if any(not guard.satisfied for guard in guards):
        terminal: TrainingBatch | TrainingRefusal = build_training_refusal(
            spec_ref=spec.content_checksum,
            refused_at=now,
            guards=guards,
            sample_size=len(examples),
        )
    else:
        terminal = build_training_batch(
            spec_ref=spec.content_checksum,
            assembled_at=now,
            examples=tuple(examples),
            guards=guards,
        )
    report = build_batch_assembly_report(
        spec=spec,
        terminal=terminal,
        inputs=tuple(inputs),
        admitted=tuple(admitted),
        excluded=tuple(excluded),
    )
    return terminal, report


def label_counts(examples: Sequence[TrainingExample]) -> dict[BehaviorClass, int]:
    counts: dict[BehaviorClass, int] = {}
    for example in examples:
        counts[example.label] = counts.get(example.label, 0) + 1
    return counts


__all__ = ["LabelCandidate", "assemble", "evaluate_guards", "label_counts"]
