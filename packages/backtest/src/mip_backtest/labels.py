"""Label assembly (Phase 8.4 §2.1).

The one rule this module exists to enforce: **an unknown, missing, or incomplete label is
never coerced into ``pitched_and_declined`` or any other negative class.** Every subject
that cannot be labeled produces a durable exclusion with a closed reason and leaves every
cohort — including the general pool, which is a comparison base and not a dumping ground
for label evidence the engine could not read.

Label assembly is also the *only* place the engine reads outcome-bearing canonical events.
Feature assembly holds a reader that structurally cannot reach them.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from mip_contracts.backtest import (
    OUTCOME_EVENT_KINDS,
    BacktestCohortSpec,
    BacktestLabelClass,
    BacktestLabelExclusion,
    BacktestLabelGaps,
    BacktestLabelRecord,
    LabelExclusionReason,
)


@dataclass(frozen=True)
class LabelAssembly:
    records: tuple[BacktestLabelRecord, ...]
    exclusions: tuple[BacktestLabelExclusion, ...]
    #: Exact revision IDs the labels rest on — the input to the label-is-not-a-feature rail.
    label_source_refs: tuple[str, ...] = ()
    _by_household: dict[str, BacktestLabelClass] = field(default_factory=dict)

    def label_for(self, household_ref: str) -> BacktestLabelClass | None:
        return self._by_household.get(household_ref)

    def count_of(self, label_class: BacktestLabelClass) -> int:
        return sum(1 for row in self._by_household.values() if row is label_class)

    def labeled_households(self) -> dict[str, BacktestLabelClass]:
        return dict(self._by_household)

    def gaps(self, spec: BacktestCohortSpec) -> BacktestLabelGaps:
        counts = Counter(row.reason.value for row in self.exclusions)
        present = {row.label_class for row in self.records}
        empty = tuple(
            label_class
            for label_class in spec.label_classes
            if label_class is not BacktestLabelClass.general_pool and label_class not in present
        )
        return BacktestLabelGaps(
            exclusions_by_reason={
                reason.value: counts.get(reason.value, 0) for reason in LabelExclusionReason
            },
            empty_label_classes=empty,
        )


def assemble_labels(
    store: Any, spec: BacktestCohortSpec, household_refs: tuple[str, ...]
) -> LabelAssembly:
    """Read label sources through the label contract and nothing else."""

    records: list[BacktestLabelRecord] = []
    exclusions: list[BacktestLabelExclusion] = []
    by_household: dict[str, BacktestLabelClass] = {}
    label_refs: list[str] = []
    labeled_subjects: set[str] = set()

    for source_id in spec.label_source_ids:
        # The 8.3 as-of reader, asked for the label window rather than the cutoff: labels
        # are deliberately post-cutoff information, which is exactly why nothing in feature
        # assembly may call this.
        for revision in store.canonical_revisions_as_of(
            source_id, spec.evidence_scope, spec.label_window_end
        ):
            if revision.body.event_kind.value not in OUTCOME_EVENT_KINDS:
                continue
            subject = getattr(revision.body, "subject_node_id", None)
            if not subject:
                exclusions.append(
                    BacktestLabelExclusion(
                        cohort_id=spec.cohort_id,
                        subject_ref=revision.revision_id,
                        reason=LabelExclusionReason.subject_unresolvable,
                        detail="label event names no subject",
                    )
                )
                continue
            subject = str(subject)
            labeled_subjects.add(subject)
            assignment = store.first_party_assignment(subject)
            if assignment is None or assignment.product_household_id not in household_refs:
                exclusions.append(
                    BacktestLabelExclusion(
                        cohort_id=spec.cohort_id,
                        subject_ref=subject,
                        reason=LabelExclusionReason.subject_unresolvable,
                        detail="no product household assignment inside the cohort",
                    )
                )
                continue
            household_ref = str(assignment.product_household_id)

            pipeline_class = str(getattr(revision.body, "pipeline_class", ""))
            label_class = spec.label_state_map.get(pipeline_class)
            if label_class is None or label_class not in spec.label_classes:
                exclusions.append(
                    BacktestLabelExclusion(
                        cohort_id=spec.cohort_id,
                        subject_ref=subject,
                        reason=LabelExclusionReason.unknown_label,
                        detail=f"pipeline class {pipeline_class!r} is not an admitted label",
                    )
                )
                continue

            label_time = getattr(revision.body, "occurred_at", None)
            observed = revision.observed_at or revision.provenance.observed_at
            if label_time is None or observed is None:
                exclusions.append(
                    BacktestLabelExclusion(
                        cohort_id=spec.cohort_id,
                        subject_ref=subject,
                        reason=LabelExclusionReason.label_time_missing,
                        detail="label event has no usable occurrence or observation time",
                    )
                )
                continue
            if not spec.label_window_start <= label_time <= spec.label_window_end:
                exclusions.append(
                    BacktestLabelExclusion(
                        cohort_id=spec.cohort_id,
                        subject_ref=subject,
                        reason=LabelExclusionReason.label_after_window,
                        detail=f"label time {label_time.isoformat()} is outside the window",
                    )
                )
                continue

            declaration = spec.declaration_for(source_id, label_class)
            if (
                declaration is None
                or not declaration.complete
                or not declaration.window_start <= label_time <= declaration.window_end
            ):
                exclusions.append(
                    BacktestLabelExclusion(
                        cohort_id=spec.cohort_id,
                        subject_ref=subject,
                        reason=LabelExclusionReason.label_source_incomplete,
                        detail=f"{source_id} declares no complete coverage for {label_class.value}",
                    )
                )
                continue

            existing = by_household.get(household_ref)
            if existing is not None and existing is not label_class:
                # Two admitted labels disagreeing is not a tie-break the engine gets to
                # make; both readings leave the labeled cohorts.
                exclusions.append(
                    BacktestLabelExclusion(
                        cohort_id=spec.cohort_id,
                        subject_ref=subject,
                        reason=LabelExclusionReason.unknown_label,
                        detail="conflicting admitted labels for one household",
                    )
                )
                by_household.pop(household_ref, None)
                records = [row for row in records if row.household_ref != household_ref]
                continue

            by_household[household_ref] = label_class
            label_refs.append(revision.revision_id)
            records.append(
                BacktestLabelRecord(
                    cohort_id=spec.cohort_id,
                    household_ref=household_ref,
                    subject_node_id=subject,
                    label_class=label_class,
                    label_time=label_time,
                    label_source_ref=revision.revision_id,
                    completeness_ref=declaration.declaration_ref,
                )
            )

    # The general pool is households with no label evidence at all. A household whose label
    # evidence was excluded stays excluded: rolling it into the pool would be the same
    # coercion in a friendlier costume.
    excluded_households = {
        household_ref
        for household_ref in household_refs
        if household_ref not in by_household
        and _has_excluded_evidence(store, household_ref, exclusions)
    }
    if BacktestLabelClass.general_pool in spec.label_classes:
        for household_ref in household_refs:
            if household_ref in by_household or household_ref in excluded_households:
                continue
            by_household[household_ref] = BacktestLabelClass.general_pool

    return LabelAssembly(
        records=tuple(sorted(records, key=lambda row: (row.household_ref, row.label_source_ref))),
        exclusions=tuple(
            sorted(exclusions, key=lambda row: (row.reason.value, row.subject_ref, row.detail))
        ),
        label_source_refs=tuple(sorted(set(label_refs))),
        _by_household=by_household,
    )


def _has_excluded_evidence(
    store: Any, household_ref: str, exclusions: list[BacktestLabelExclusion]
) -> bool:
    for exclusion in exclusions:
        assignment = store.first_party_assignment(exclusion.subject_ref)
        if assignment is not None and str(assignment.product_household_id) == household_ref:
            return True
    return False


__all__ = ["LabelAssembly", "assemble_labels"]
