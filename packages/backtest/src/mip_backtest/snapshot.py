"""As-of snapshot materialization (Phase 8.4 §2.2).

Five rules, restated as code rather than as comments:

1. a revision is admitted only when its effective time **and** its observed time both
   precede the cutoff;
2. post-cutoff supersessions are invisible — the snapshot picks the latest *admitted*
   revision, so a later correction cannot reach back;
3. mapping and binding approvals recorded after the cutoff are rejected, not admitted;
4. outcome rows, digest appearances, corrections and Stage-5 state are unreachable —
   feature assembly holds an :class:`~mip_backtest.leakage.AsOfFeatureReader` and nothing
   else; and
5. UNKNOWN stays UNKNOWN. An absent source period lowers completeness; it never becomes
   ABSENT, zero, or false (F3.11/F4.5 restated as a snapshot rule).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from mip_contracts.backtest import (
    OUTCOME_EVENT_KINDS,
    AsOfSnapshotManifest,
    BacktestCohortSpec,
    build_snapshot_manifest,
)
from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import ResolvedBy, SlotState
from mip_contracts.ids import HouseholdId
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

from .leakage import (
    AsOfFeatureReader,
    FeatureAsOf,
    assert_admitted_provenance_existed,
    assert_features_precede_cutoff,
    assert_no_post_cutoff_supersession,
)

#: Exclusion reasons the manifest counts. Closed, so a new reason cannot arrive unnamed.
SNAPSHOT_EXCLUSION_REASONS: tuple[str, ...] = (
    "post_cutoff_effective",
    "late_observed_fact",
    "observed_time_missing",
    "post_cutoff_mapping_approval",
    "post_cutoff_binding_approval",
    "outcome_event_kind",
    "unbound_event_kind",
    "subject_unresolvable",
    "undated_product_slot",
)


@dataclass(frozen=True)
class AsOfSnapshotSet:
    """Everything the cutoff produced: the snapshots, the manifest, and the audit trail."""

    manifest: AsOfSnapshotManifest
    snapshots: tuple[HouseholdSnapshot, ...]
    features: tuple[FeatureAsOf, ...]
    admitted_revision_ids: tuple[str, ...]
    subject_to_household: dict[str, str]
    #: Which feature sources actually contributed a slot to each household.
    sources_by_household: dict[str, frozenset[str]]

    def snapshot_for(self, household_ref: str) -> HouseholdSnapshot | None:
        for snapshot in self.snapshots:
            if str(snapshot.household_id) == household_ref:
                return snapshot
        return None


def _inventory_by_name() -> dict[str, SlotSpec]:
    return {spec.slot_name: spec for spec in DEFAULT_SLOT_INVENTORY}


def _body_subject(revision: Any) -> str | None:
    for field in (
        "subject_node_id",
        "purchaser_subject_node_id",
        "beneficiary_subject_node_id",
        "booker_subject_node_id",
    ):
        value = getattr(revision.body, field, None)
        if value:
            return str(value)
    return None


def _observed(revision: Any) -> datetime | None:
    return revision.observed_at or revision.provenance.observed_at


def materialize_as_of(
    store: Any, spec: BacktestCohortSpec, *, reader: AsOfFeatureReader | None = None
) -> AsOfSnapshotSet:
    """Build the cutoff snapshot set for ``spec``.

    ``store`` is wrapped in an :class:`AsOfFeatureReader` before any read happens, so this
    function cannot reach an outcome, appearance, or correction surface even by accident.
    """

    feature_reader = reader if reader is not None else AsOfFeatureReader(store)
    cutoff = spec.cutoff_at
    inventory = _inventory_by_name()
    excluded: Counter[str] = Counter({reason: 0 for reason in SNAPSHOT_EXCLUSION_REASONS})

    every_revision: list[Any] = []
    admitted: list[Any] = []
    for source_id in spec.feature_source_ids:
        for revision in feature_reader.canonical_revisions_as_of(
            source_id, spec.evidence_scope, cutoff
        ):
            every_revision.append(revision)
            kind = revision.body.event_kind.value
            if kind in OUTCOME_EVENT_KINDS:
                # Rule 4: outcome state is label-assembly's alone.
                excluded["outcome_event_kind"] += 1
                continue
            if kind not in spec.feature_binding.slot_map:
                # Rule 5: an unbound kind lowers completeness; it never becomes a zero.
                excluded["unbound_event_kind"] += 1
                continue
            observed = _observed(revision)
            if revision.effective_at > cutoff:
                excluded["post_cutoff_effective"] += 1
                continue
            if observed is None:
                excluded["observed_time_missing"] += 1
                continue
            if observed > cutoff:
                excluded["late_observed_fact"] += 1
                continue
            if revision.provenance.mapping_approved_at > cutoff:
                excluded["post_cutoff_mapping_approval"] += 1
                continue
            if revision.provenance.binding_approved_at > cutoff:
                excluded["post_cutoff_binding_approval"] += 1
                continue
            admitted.append(revision)

    assert_admitted_provenance_existed(admitted, cutoff)

    # Rule 2: latest *admitted* revision per (subject, slot) — a later correction that the
    # cutoff refused is not a candidate here at all.
    chosen: dict[tuple[str, str], Any] = {}
    subject_to_household: dict[str, str] = {}
    for revision in admitted:
        subject = _body_subject(revision)
        if subject is None:
            excluded["subject_unresolvable"] += 1
            continue
        assignment = feature_reader.first_party_assignment(subject)
        if assignment is None:
            excluded["subject_unresolvable"] += 1
            continue
        household_ref = assignment.product_household_id
        subject_to_household[subject] = household_ref
        slot_name = spec.feature_binding.slot_map[revision.body.event_kind.value]
        key = (household_ref, slot_name)
        current = chosen.get(key)
        if current is None or (
            revision.effective_at,
            _observed(revision) or revision.effective_at,
            revision.applied_at,
            revision.revision_id,
        ) > (
            current.effective_at,
            _observed(current) or current.effective_at,
            current.applied_at,
            current.revision_id,
        ):
            chosen[key] = revision

    assert_no_post_cutoff_supersession(chosen, every_revision, cutoff)

    slots_by_household: dict[str, list[Slot]] = {}
    sources_by_household: dict[str, set[str]] = {}
    fact_ids: set[str] = set()
    slot_ids: set[str] = set()
    features: list[FeatureAsOf] = []
    for (household_ref, slot_name), revision in sorted(chosen.items()):
        sources_by_household.setdefault(household_ref, set()).add(revision.provenance.source_id)
        spec_row = inventory[slot_name]
        household_id = HouseholdId(household_ref)
        slots_by_household.setdefault(household_ref, []).append(
            Slot(
                household_id=household_id,
                slot_name=slot_name,
                family=spec_row.family,
                state=SlotState.CONFIRMED,
                value_weight=spec_row.value_weight,
                as_of=revision.effective_at,
                resolved_by=ResolvedBy.deterministic,
                research_contributed=False,
            )
        )
        fact_ids.add(revision.revision_id)
        slot_ids.add(f"{household_ref}:{slot_name}")
        features.append(
            FeatureAsOf(
                household_id=household_id,
                feature=slot_name,
                as_of=revision.effective_at,
                research_contributed=False,
                retrieved_at=_observed(revision),
            )
        )

    # The one narrow door to product state: dated, resolved slots admitted by the same
    # cutoff rule. An undated resolved slot is refused and counted, never admitted; a
    # first-party slot already materialized above always wins over the product cache.
    for household_ref in sorted(set(subject_to_household.values())):
        household_id = HouseholdId(household_ref)
        for slot in feature_reader.product_slots_as_of(household_id, cutoff):
            rows = slots_by_household.setdefault(household_ref, [])
            if any(row.slot_name == slot.slot_name for row in rows):
                continue
            rows.append(slot)
            slot_ids.add(f"{household_ref}:{slot.slot_name}")
            assert slot.as_of is not None
            features.append(
                FeatureAsOf(
                    household_id=household_id,
                    feature=slot.slot_name,
                    as_of=slot.as_of,
                    research_contributed=slot.research_contributed,
                    retrieved_at=slot.as_of,
                )
            )

    excluded["undated_product_slot"] += _count_undated_product_slots(
        store, sorted(set(subject_to_household.values())), cutoff
    )

    assert_features_precede_cutoff(features, cutoff)

    snapshots = tuple(
        HouseholdSnapshot(
            household_id=HouseholdId(household_ref),
            label=household_ref,
            as_of=cutoff,
            slots=sorted(rows, key=lambda row: row.slot_name),
        )
        for household_ref, rows in sorted(slots_by_household.items())
    )

    manifest = build_snapshot_manifest(
        cohort_id=spec.cohort_id,
        cutoff_at=cutoff,
        household_refs=tuple(sorted(slots_by_household)),
        revision_ids=tuple(sorted(row.revision_id for row in admitted)),
        fact_ids=tuple(sorted(fact_ids)),
        slot_ids=tuple(sorted(slot_ids)),
        mapping_approval_refs=tuple(
            sorted({row.provenance.approved_mapping_checksum for row in admitted})
        ),
        completeness_refs=tuple(sorted({row.declaration_ref for row in spec.completeness})),
        exclusion_counts=dict(sorted(excluded.items())),
    )
    return AsOfSnapshotSet(
        manifest=manifest,
        snapshots=snapshots,
        features=tuple(features),
        admitted_revision_ids=tuple(sorted(row.revision_id for row in admitted)),
        subject_to_household=subject_to_household,
        sources_by_household={
            household_ref: frozenset(sources)
            for household_ref, sources in sorted(sources_by_household.items())
        },
    )


def _count_undated_product_slots(store: Any, household_refs: list[str], cutoff: datetime) -> int:
    """Count resolved product slots the cutoff could not admit, for the manifest's honesty."""
    total = 0
    for household_ref in household_refs:
        snapshot = store.snapshot(HouseholdId(household_ref))
        for slot in snapshot.slots:
            if slot.state.value == "UNKNOWN":
                continue
            if slot.as_of is None or slot.as_of > cutoff:
                total += 1
    return total


__all__ = ["SNAPSHOT_EXCLUSION_REASONS", "AsOfSnapshotSet", "materialize_as_of"]
