"""The Phase 8.4 synthetic golden history.

Versioned fixture data, deliberately checked in beside the tests rather than under
``seeds/``: nothing here is seedable into a real store, and every row is ``synthetic``
origin under ``fixture`` scope, which the Phase 8.3 class matrix pins to non-production
use.

The corpus contains, by construction and with hand-stated expectations in the test file:

* duplicate source records and overlapping batches (``hh-02`` receives the same logical
  transaction twice under different observations);
* a spouse/household composition change across the cutoff (``hh-05``'s second subject is
  reassigned to ``hh-04`` after the cutoff — invisible to the snapshot, visible to nothing);
* refunds/voids/partial refunds whose net effect differs before and after the cutoff
  (``hh-03``);
* late-arriving facts, effective before the cutoff but observed after it (``hh-06``);
* missing source periods — ``hh-07`` has no PMS coverage at all, which lowers completeness
  and never reads as a negative;
* post-cutoff outcomes for pre-cutoff subjects (every joiner and declined label);
* deliberately leaky rows the rails must catch, exposed through :func:`planted_mutations`
  rather than installed into the honest corpus; and
* at least one subject per label class plus an unlabelable subject for every exclusion
  reason.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from mip_contracts.backtest import (
    BacktestCohortSpec,
    BacktestFeatureBinding,
    BacktestLabelClass,
    SourceCompletenessDeclaration,
    build_backtest_cohort,
)
from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import ResolvedBy, SignalFamily, SlotState
from mip_contracts.first_party import (
    AgeEligibility,
    CanonicalCRMLead,
    CanonicalCRMPipelineEvent,
    CanonicalEventRevision,
    CanonicalPOSCustomer,
    CanonicalPOSLineItem,
    CanonicalPOSTransaction,
    CanonicalRevisionObservation,
    CanonicalStay,
    FirstPartyProvenance,
    FirstPartySubjectAssignment,
    FirstPartySubjectNode,
    OriginClass,
    PipelineClass,
    ProductClass,
    RoomClass,
    StayState,
    TransactionState,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.source_chassis import EvidenceScope

CRM_SOURCE = "synthetic-crm"
POS_SOURCE = "synthetic-pos"
PMS_SOURCE = "synthetic-pms"

CUTOFF = datetime(2025, 1, 1, tzinfo=UTC)
LABEL_WINDOW_START = CUTOFF
LABEL_WINDOW_END = datetime(2025, 12, 31, tzinfo=UTC)
BEFORE = datetime(2024, 6, 1, tzinfo=UTC)
LATER_BEFORE = datetime(2024, 9, 1, tzinfo=UTC)
AFTER = datetime(2025, 6, 1, tzinfo=UTC)

#: Every household in the corpus, in cohort order.
HOUSEHOLDS: tuple[str, ...] = tuple(f"hh-{index:02d}" for index in range(1, 11))


def _checksum(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


@dataclass(frozen=True)
class GoldenCorpus:
    spec: BacktestCohortSpec
    revisions: tuple[CanonicalEventRevision, ...]
    subjects: tuple[FirstPartySubjectNode, ...]
    assignments: tuple[FirstPartySubjectAssignment, ...]
    product_snapshots: tuple[HouseholdSnapshot, ...]
    scenario_names: tuple[str, ...]


def _provenance(
    source_id: str,
    ordinal: int,
    *,
    effective_at: datetime,
    observed_at: datetime | None,
    applied_at: datetime,
    mapping_approved_at: datetime | None = None,
    binding_approved_at: datetime | None = None,
) -> FirstPartyProvenance:
    return FirstPartyProvenance(
        source_id=source_id,
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        replay_id=f"phase84-replay-{source_id}-{ordinal}",
        observation_id=f"phase84-observation-{source_id}-{ordinal}",
        artifact_checksum=_checksum("artifact", source_id, str(ordinal)),
        row_ordinal=ordinal,
        source_record_id=f"phase84-source-record-{source_id}-{ordinal}",
        mapping_id=f"phase84-mapping-{source_id}",
        mapping_version="v1",
        approved_mapping_checksum=_checksum("mapping", source_id),
        binding_id=f"phase84-binding-{source_id}",
        binding_version="v1",
        binding_checksum=_checksum("binding", source_id),
        canonical_schema_version="v1",
        history_complete=True,
        mapping_approved_at=mapping_approved_at or BEFORE,
        binding_approved_at=binding_approved_at or BEFORE,
        observed_at=observed_at,
        effective_at=effective_at,
        applied_at=applied_at,
        content_checksum=_checksum("content", source_id, str(ordinal)),
    )


def _revision(
    source_id: str,
    ordinal: int,
    body: Any,
    *,
    effective_at: datetime,
    observed_at: datetime | None = None,
    applied_at: datetime | None = None,
    event_id: str | None = None,
    mapping_approved_at: datetime | None = None,
    binding_approved_at: datetime | None = None,
) -> CanonicalEventRevision:
    observed = observed_at if observed_at is not None else effective_at
    applied = applied_at if applied_at is not None else observed
    return CanonicalEventRevision(
        revision_id=f"first-party-revision-{_checksum(source_id, str(ordinal))}",
        event_id=event_id or f"phase84-event-{source_id}-{ordinal}",
        body=body,
        provenance=_provenance(
            source_id,
            ordinal,
            effective_at=effective_at,
            observed_at=observed,
            applied_at=applied,
            mapping_approved_at=mapping_approved_at,
            binding_approved_at=binding_approved_at,
        ),
        effective_at=effective_at,
        observed_at=observed,
        applied_at=applied,
        content_checksum=_checksum("revision", source_id, str(ordinal)),
    )


def _subject(source_id: str, key: str) -> FirstPartySubjectNode:
    node_id = f"first-party-subject-{_checksum(source_id, key)}"
    return FirstPartySubjectNode(
        subject_node_id=node_id,
        source_id=source_id,
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        source_subject_key=key,
        provisional_person_id=f"first-party-person-{_checksum(source_id, key)}",
        provisional_household_id=f"first-party-household-{_checksum(source_id, key)}",
        created_at=BEFORE,
    )


def _assignment(
    subject: FirstPartySubjectNode, household_ref: str, *, assigned_at: datetime = BEFORE
) -> FirstPartySubjectAssignment:
    return FirstPartySubjectAssignment(
        assignment_id=f"phase84-assignment-{_checksum(subject.subject_node_id, household_ref)}",
        subject_node_id=subject.subject_node_id,
        assignment_method="fixture_manifest",
        product_person_id=f"person-{household_ref}",
        product_household_id=household_ref,
        evidence_scope=EvidenceScope.fixture,
        evidence_ref=f"phase84-fixture-manifest:{household_ref}",
        assigned_at=assigned_at,
    )


def _product_slot(
    household_ref: str,
    slot_name: str,
    family: SignalFamily,
    weight: float,
    *,
    as_of: datetime,
    research: bool,
) -> Slot:
    return Slot(
        household_id=HouseholdId(household_ref),
        slot_name=slot_name,
        family=family,
        state=SlotState.CONFIRMED,
        value_weight=weight,
        as_of=as_of,
        resolved_by=ResolvedBy.research if research else ResolvedBy.deterministic,
        research_contributed=research,
    )


#: Deterministic, enrichment-derived capacity evidence available at the cutoff. This is
#: what the research-free variant scores on; the counts are graded so the cohort produces a
#: real ranking rather than a flat one.
_DETERMINISTIC_CAPACITY: dict[str, tuple[str, ...]] = {
    "hh-01": ("capacity_band", "exec_or_founder_role", "regional_property_tie"),
    "hh-02": ("capacity_band", "exec_or_founder_role"),
    "hh-03": ("capacity_band",),
    "hh-04": ("capacity_band", "regional_property_tie"),
    "hh-05": ("philanthropic_capacity",),
    "hh-06": ("capacity_band", "philanthropic_capacity"),
    "hh-07": ("philanthropic_capacity",),
    "hh-08": ("capacity_band", "exec_or_founder_role", "philanthropic_capacity"),
    "hh-09": (),
    "hh-10": ("philanthropic_capacity",),
}

#: Research-contributed evidence. Present only for the research-inclusive variant, and the
#: reason the two variants can disagree at all.
_RESEARCH_SLOTS: dict[str, tuple[str, ...]] = {
    "hh-03": ("liquidity_event", "public_profile_prominence"),
    "hh-07": ("liquidity_event",),
    "hh-09": ("capacity_band", "liquidity_event"),
}

_SLOT_FAMILY: dict[str, tuple[SignalFamily, float]] = {
    "capacity_band": (SignalFamily.capacity, 1.0),
    "liquidity_event": (SignalFamily.capacity, 0.8),
    "exec_or_founder_role": (SignalFamily.capacity, 0.7),
    "philanthropic_capacity": (SignalFamily.capacity, 0.5),
    "regional_property_tie": (SignalFamily.affinity, 0.9),
    "public_profile_prominence": (SignalFamily.affinity, 0.4),
}

#: Which households joined, which were pitched and declined, and which never entered the
#: pipeline at all. Everything not named here is general pool.
_LABELS: dict[str, PipelineClass] = {
    "hh-01": PipelineClass.converted,
    "hh-02": PipelineClass.converted,
    "hh-08": PipelineClass.converted,
    "hh-03": PipelineClass.declined,
    "hh-04": PipelineClass.declined,
}


def golden_corpus() -> GoldenCorpus:
    """Build the versioned synthetic history and the cohort specification that reads it."""

    subjects: list[FirstPartySubjectNode] = []
    assignments: list[FirstPartySubjectAssignment] = []
    revisions: list[CanonicalEventRevision] = []
    scenarios: list[str] = []
    ordinal = 0

    def next_ordinal() -> int:
        nonlocal ordinal
        ordinal += 1
        return ordinal

    # One CRM subject and one POS subject per household, plus PMS coverage for all but
    # hh-07 (the deliberately missing source period).
    crm_subjects: dict[str, FirstPartySubjectNode] = {}
    pos_subjects: dict[str, FirstPartySubjectNode] = {}
    for household_ref in HOUSEHOLDS:
        crm = _subject(CRM_SOURCE, f"crm-{household_ref}")
        pos = _subject(POS_SOURCE, f"pos-{household_ref}")
        crm_subjects[household_ref] = crm
        pos_subjects[household_ref] = pos
        subjects.extend((crm, pos))
        assignments.extend((_assignment(crm, household_ref), _assignment(pos, household_ref)))

    # --- CRM: a lead per household (unbound as a feature) plus post-cutoff outcomes ------
    for household_ref in HOUSEHOLDS:
        subject = crm_subjects[household_ref]
        index = next_ordinal()
        revisions.append(
            _revision(
                CRM_SOURCE,
                index,
                CanonicalCRMLead(
                    logical_source_event_key=f"lead-{household_ref}",
                    effective_at=BEFORE,
                    subject_node_id=subject.subject_node_id,
                    lead_key=f"lead-{household_ref}",
                    received_at=BEFORE,
                ),
                effective_at=BEFORE,
            )
        )
    scenarios.append("crm-leads-are-not-features")

    for household_ref, pipeline_class in _LABELS.items():
        subject = crm_subjects[household_ref]
        index = next_ordinal()
        revisions.append(
            _revision(
                CRM_SOURCE,
                index,
                CanonicalCRMPipelineEvent(
                    logical_source_event_key=f"pipeline-{household_ref}",
                    effective_at=AFTER,
                    subject_node_id=subject.subject_node_id,
                    lead_event_id=f"lead-{household_ref}",
                    pipeline_class=pipeline_class,
                    occurred_at=AFTER,
                ),
                effective_at=AFTER,
            )
        )
    scenarios.append("post-cutoff-outcomes-for-pre-cutoff-subjects")

    # --- POS: transactions and line items -------------------------------------------------
    for household_ref in HOUSEHOLDS:
        subject = pos_subjects[household_ref]
        index = next_ordinal()
        revisions.append(
            _revision(
                POS_SOURCE,
                index,
                CanonicalPOSCustomer(
                    logical_source_event_key=f"customer-{household_ref}",
                    effective_at=BEFORE,
                    subject_node_id=subject.subject_node_id,
                    customer_key=f"customer-{household_ref}",
                    age_eligibility=AgeEligibility.adult,
                ),
                effective_at=BEFORE,
            )
        )
        index = next_ordinal()
        revisions.append(
            _revision(
                POS_SOURCE,
                index,
                CanonicalPOSTransaction(
                    logical_source_event_key=f"transaction-{household_ref}",
                    effective_at=BEFORE,
                    purchaser_subject_node_id=subject.subject_node_id,
                    transaction_key=f"transaction-{household_ref}",
                    transaction_state=TransactionState.settled,
                    occurred_at=BEFORE,
                    currency="USD",
                    gross_minor_units=250_00,
                ),
                effective_at=BEFORE,
            )
        )
        index = next_ordinal()
        revisions.append(
            _revision(
                POS_SOURCE,
                index,
                CanonicalPOSLineItem(
                    logical_source_event_key=f"line-item-{household_ref}",
                    effective_at=BEFORE,
                    transaction_event_id=f"transaction-{household_ref}",
                    line_item_key=f"line-item-{household_ref}",
                    beneficiary_subject_node_id=subject.subject_node_id,
                    product_class=ProductClass.premium_ticket,
                    quantity=2,
                    net_minor_units=250_00,
                    currency="USD",
                ),
                effective_at=BEFORE,
            )
        )

    # Duplicate source record and overlapping batch: the same logical transaction observed
    # twice. The as-of reader collapses to one revision per logical event, so hh-02 gains
    # no extra evidence for having been ingested twice.
    duplicate = next_ordinal()
    revisions.append(
        _revision(
            POS_SOURCE,
            duplicate,
            CanonicalPOSTransaction(
                logical_source_event_key="transaction-hh-02",
                effective_at=BEFORE,
                purchaser_subject_node_id=pos_subjects["hh-02"].subject_node_id,
                transaction_key="transaction-hh-02",
                transaction_state=TransactionState.settled,
                occurred_at=BEFORE,
                currency="USD",
                gross_minor_units=250_00,
            ),
            effective_at=BEFORE,
            observed_at=LATER_BEFORE,
            event_id=f"phase84-event-{POS_SOURCE}-transaction-hh-02",
        )
    )
    scenarios.append("duplicate-source-records-and-overlapping-batches")

    # Refund and partial refund: hh-03's transaction is reversed before the cutoff and its
    # net effect differs from the post-cutoff correction, which the cutoff cannot see.
    refund_before = next_ordinal()
    revisions.append(
        _revision(
            POS_SOURCE,
            refund_before,
            CanonicalPOSTransaction(
                logical_source_event_key="transaction-hh-03",
                effective_at=LATER_BEFORE,
                purchaser_subject_node_id=pos_subjects["hh-03"].subject_node_id,
                transaction_key="transaction-hh-03",
                transaction_state=TransactionState.refunded,
                occurred_at=LATER_BEFORE,
                currency="USD",
                gross_minor_units=0,
            ),
            effective_at=LATER_BEFORE,
            event_id=f"phase84-event-{POS_SOURCE}-transaction-hh-03",
        )
    )
    refund_after = next_ordinal()
    revisions.append(
        _revision(
            POS_SOURCE,
            refund_after,
            CanonicalPOSTransaction(
                logical_source_event_key="transaction-hh-03",
                effective_at=AFTER,
                purchaser_subject_node_id=pos_subjects["hh-03"].subject_node_id,
                transaction_key="transaction-hh-03",
                transaction_state=TransactionState.settled,
                occurred_at=AFTER,
                currency="USD",
                gross_minor_units=900_00,
            ),
            effective_at=AFTER,
            event_id=f"phase84-event-{POS_SOURCE}-transaction-hh-03",
        )
    )
    scenarios.append("refund-void-and-partial-refund-net-differs-across-cutoff")

    # --- PMS: stays, with hh-07 deliberately uncovered and hh-06 arriving late ------------
    pms_subjects: dict[str, FirstPartySubjectNode] = {}
    for household_ref in HOUSEHOLDS:
        if household_ref == "hh-07":
            continue
        subject = _subject(PMS_SOURCE, f"pms-{household_ref}")
        pms_subjects[household_ref] = subject
        subjects.append(subject)
        assignments.append(_assignment(subject, household_ref))
        late = household_ref == "hh-06"
        index = next_ordinal()
        revisions.append(
            _revision(
                PMS_SOURCE,
                index,
                CanonicalStay(
                    logical_source_event_key=f"stay-{household_ref}",
                    effective_at=BEFORE,
                    stay_key=f"stay-{household_ref}",
                    booker_subject_node_id=subject.subject_node_id,
                    stay_state=StayState.completed,
                    check_in_at=BEFORE,
                    check_out_at=BEFORE + timedelta(days=3),
                    party_size=4,
                    room_class=RoomClass.suite,
                    net_minor_units=1_200_00,
                    currency="USD",
                ),
                effective_at=BEFORE,
                # hh-06's stay was effective before the cutoff but only observed after it.
                # Rule 1 keeps it out: the system could not have known it at the cutoff.
                observed_at=AFTER if late else BEFORE,
            )
        )
    scenarios.append("missing-source-period-lowers-completeness")
    scenarios.append("late-arriving-fact-effective-before-observed-after")

    # Spouse/household composition change across the cutoff: hh-05's PMS subject is
    # reassigned to hh-04 after the cutoff. The snapshot must not see the new household.
    reshuffled = _subject(PMS_SOURCE, "pms-hh-05-spouse")
    subjects.append(reshuffled)
    assignments.append(_assignment(reshuffled, "hh-05"))
    scenarios.append("spouse-household-composition-change-across-cutoff")

    # --- Unlabelable subjects, one per exclusion reason ------------------------------------
    unknown_subject = _subject(CRM_SOURCE, "crm-unknown-label")
    subjects.append(unknown_subject)
    assignments.append(_assignment(unknown_subject, "hh-09"))
    index = next_ordinal()
    revisions.append(
        _revision(
            CRM_SOURCE,
            index,
            CanonicalCRMPipelineEvent(
                logical_source_event_key="pipeline-unknown",
                effective_at=AFTER,
                subject_node_id=unknown_subject.subject_node_id,
                lead_event_id="lead-hh-09",
                # `closed_other` is deliberately absent from the cohort's label state map.
                pipeline_class=PipelineClass.closed_other,
                occurred_at=AFTER,
            ),
            effective_at=AFTER,
        )
    )

    incomplete_subject = _subject(CRM_SOURCE, "crm-incomplete-window")
    subjects.append(incomplete_subject)
    assignments.append(_assignment(incomplete_subject, "hh-10"))
    index = next_ordinal()
    revisions.append(
        _revision(
            CRM_SOURCE,
            index,
            CanonicalCRMPipelineEvent(
                logical_source_event_key="pipeline-incomplete",
                effective_at=LABEL_WINDOW_END - timedelta(days=1),
                subject_node_id=incomplete_subject.subject_node_id,
                lead_event_id="lead-hh-10",
                pipeline_class=PipelineClass.converted,
                # Inside the label window but outside the declared completeness window.
                occurred_at=LABEL_WINDOW_END - timedelta(days=1),
            ),
            effective_at=LABEL_WINDOW_END - timedelta(days=1),
        )
    )

    unresolvable_subject = _subject(CRM_SOURCE, "crm-unassigned")
    subjects.append(unresolvable_subject)  # deliberately given no assignment
    index = next_ordinal()
    revisions.append(
        _revision(
            CRM_SOURCE,
            index,
            CanonicalCRMPipelineEvent(
                logical_source_event_key="pipeline-unassigned",
                effective_at=AFTER,
                subject_node_id=unresolvable_subject.subject_node_id,
                lead_event_id="lead-unassigned",
                pipeline_class=PipelineClass.converted,
                occurred_at=AFTER,
            ),
            effective_at=AFTER,
        )
    )
    scenarios.append("one-unlabelable-subject-per-exclusion-reason")

    product_snapshots = tuple(
        HouseholdSnapshot(
            household_id=HouseholdId(household_ref),
            label=household_ref,
            slots=[
                _product_slot(
                    household_ref,
                    slot_name,
                    _SLOT_FAMILY[slot_name][0],
                    _SLOT_FAMILY[slot_name][1],
                    as_of=BEFORE,
                    research=False,
                )
                for slot_name in _DETERMINISTIC_CAPACITY[household_ref]
            ]
            + [
                _product_slot(
                    household_ref,
                    slot_name,
                    _SLOT_FAMILY[slot_name][0],
                    _SLOT_FAMILY[slot_name][1],
                    as_of=BEFORE,
                    research=True,
                )
                for slot_name in _RESEARCH_SLOTS.get(household_ref, ())
            ],
        )
        for household_ref in HOUSEHOLDS
    )

    spec = build_backtest_cohort(
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        feature_source_ids=(CRM_SOURCE, POS_SOURCE, PMS_SOURCE),
        label_source_ids=(CRM_SOURCE,),
        cutoff_at=CUTOFF,
        label_window_start=LABEL_WINDOW_START,
        label_window_end=LABEL_WINDOW_END,
        label_classes=(
            BacktestLabelClass.post_private_joiner,
            BacktestLabelClass.pitched_and_declined,
            BacktestLabelClass.general_pool,
        ),
        label_state_map={
            PipelineClass.converted.value: BacktestLabelClass.post_private_joiner,
            PipelineClass.declined.value: BacktestLabelClass.pitched_and_declined,
        },
        completeness=(
            SourceCompletenessDeclaration(
                declaration_ref="phase84-crm-joiner-coverage-v1",
                source_id=CRM_SOURCE,
                label_class=BacktestLabelClass.post_private_joiner,
                window_start=LABEL_WINDOW_START,
                # Deliberately short of the label window's end, so hh-10's late conversion
                # is excluded as `label_source_incomplete` rather than admitted.
                window_end=datetime(2025, 9, 1, tzinfo=UTC),
                complete=True,
            ),
            SourceCompletenessDeclaration(
                declaration_ref="phase84-crm-declined-coverage-v1",
                source_id=CRM_SOURCE,
                label_class=BacktestLabelClass.pitched_and_declined,
                window_start=LABEL_WINDOW_START,
                window_end=datetime(2025, 9, 1, tzinfo=UTC),
                complete=True,
            ),
        ),
        feature_binding=BacktestFeatureBinding(
            binding_version="phase84-feature-binding-v1",
            slot_map={
                "pos_transaction": "visit_frequency",
                "pos_line_item": "pass_or_ticket_tier",
                "stay": "ancillary_spend_level",
            },
        ),
        seed="phase84-golden-seed-v1",
        bootstrap_resamples=200,
        top_k=3,
    )

    return GoldenCorpus(
        spec=spec,
        revisions=tuple(revisions),
        subjects=tuple(subjects),
        assignments=tuple(assignments),
        product_snapshots=product_snapshots,
        scenario_names=tuple(scenarios),
    )


def install_golden_corpus(store: Any, corpus: GoldenCorpus) -> None:
    """Install the fixture history into an in-memory store.

    Deliberately writes the store's fixture state directly rather than through the
    canonical apply path: this is a *history*, not an ingest run, and reconstructing one
    through claim/complete would be testing Phase 8.3 rather than Phase 8.4.
    """
    state = getattr(store, "_first_party_state", None)
    if state is None:
        raise ValueError("the Phase 8.4 golden corpus is in-memory fixture evidence only")
    state()
    for subject in corpus.subjects:
        store._first_party_subjects[subject.subject_node_id] = subject
    for assignment in corpus.assignments:
        store._first_party_assignments[assignment.assignment_id] = assignment
    for revision in corpus.revisions:
        store._canonical_revisions[revision.revision_id] = revision
        store._canonical_revision_links[
            (revision.revision_id, revision.provenance.observation_id)
        ] = CanonicalRevisionObservation(
            revision_id=revision.revision_id,
            observation_id=revision.provenance.observation_id,
            replay_id=revision.provenance.replay_id,
            linked_at=revision.applied_at,
        )
    for snapshot in corpus.product_snapshots:
        store.seed_from_snapshot(snapshot)


def reassign_after_cutoff(store: Any, corpus: GoldenCorpus) -> None:
    """Move hh-05's PMS subject into hh-04 *after* the cutoff.

    A composition change recorded after the cutoff must not reach a snapshot taken at it.
    """
    subject = next(row for row in corpus.subjects if row.source_subject_key == "pms-hh-05-spouse")
    assignment = _assignment(subject, "hh-04", assigned_at=AFTER)
    store._first_party_assignments[assignment.assignment_id] = assignment


__all__ = [
    "AFTER",
    "BEFORE",
    "CRM_SOURCE",
    "CUTOFF",
    "HOUSEHOLDS",
    "LABEL_WINDOW_END",
    "LABEL_WINDOW_START",
    "LATER_BEFORE",
    "PMS_SOURCE",
    "POS_SOURCE",
    "GoldenCorpus",
    "golden_corpus",
    "install_golden_corpus",
    "reassign_after_cutoff",
]
