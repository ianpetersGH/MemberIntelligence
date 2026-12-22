"""The leakage assertions (Tech §7, extended by Phase 8.4).

The original step-0 assertion is still here, unchanged in meaning:

    "A ``pytest`` check failing any run where a feature's ``as_of`` postdates its record's
    label event. Runs in CI for every model change, forever."

It shipped at step 0 and was wired into CI from day one, trivially passing, precisely
because it is small and must never be retrofitted (MVP §2). A harness that acquires its
leakage check after the fact has already reported numbers nobody can defend.

Phase 8.4 extends — never replaces — that assertion with the cutoff rails the real engine
needs: revision/approval existence at the cutoff, invisibility of post-cutoff supersessions,
the research-free denominator, structural refusal of outcome reads during feature assembly,
and the rule that a subject's own label event can never be one of its features.

What this can and cannot do is stated honestly rather than implied. ``fact.source_date``
lets the harness exclude claims published after a cutoff — necessary, and implemented — but
it cannot un-know what a model already learned about the post-cutoff years, and the fact
that a page *exists today* is itself post-cutoff information. That is why the harness runs
two variants and rests the out-of-time claim on the research-free one (F4.9, Tech §7); these
assertions cover the half that is mechanically checkable.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from mip_contracts.domain import HouseholdSnapshot, OutcomeLabel
from mip_contracts.errors import MipError
from mip_contracts.first_party import CanonicalEventKind
from mip_contracts.ids import HouseholdId
from mip_contracts.prediction import (
    DISCOVERY_OUTCOME_PROXIES,
    POST_DECISION_ARTIFACT_KINDS,
    AvailabilityBasis,
    EligibleCohort,
    HouseholdTimeSplit,
    PredictionEventRecord,
    PredictionObservationRecord,
    PredictionOutcomeRecord,
)

_DISCOVERY_ELIGIBILITY_SOURCE_KINDS = frozenset(
    {
        CanonicalEventKind.crm_lead,
        CanonicalEventKind.crm_pipeline,
        CanonicalEventKind.crm_roster,
    }
)


class LeakageDetected(MipError):
    """A feature is dated after the label event it is used to predict."""


@dataclass(frozen=True)
class FeatureAsOf:
    """One feature value and the moment it became true."""

    household_id: HouseholdId
    feature: str
    as_of: datetime
    #: For research-derived features, the source's publication date governs (F3.18).
    research_contributed: bool = False
    #: When the system could first have seen the value. Distinct from ``as_of``: a fact
    #: effective before the cutoff but retrieved after it is still leakage.
    retrieved_at: datetime | None = None


def features_from_snapshot(snapshot: HouseholdSnapshot) -> list[FeatureAsOf]:
    """Read a snapshot's resolved slots as dated features.

    A resolved slot with no ``as_of`` is itself a leakage risk — the harness cannot prove
    when it became true — so it is reported rather than skipped.
    """
    out: list[FeatureAsOf] = []
    for slot in snapshot.slots:
        if slot.state.value == "UNKNOWN":
            continue
        if slot.as_of is None:
            raise LeakageDetected(
                f"{snapshot.household_id}: slot {slot.slot_name!r} is resolved but undated; "
                "an undated feature cannot be shown to precede its label"
            )
        out.append(
            FeatureAsOf(
                household_id=snapshot.household_id,
                feature=slot.slot_name,
                as_of=slot.as_of,
                research_contributed=slot.research_contributed,
            )
        )
    return out


def assert_no_leakage(features: Iterable[FeatureAsOf], labels: Iterable[OutcomeLabel]) -> None:
    """Fail the run if any feature's ``as_of`` postdates its record's label event."""
    label_at: dict[HouseholdId, datetime] = {
        label.household_id: label.label_event_at for label in labels
    }
    offenders: list[str] = []
    for feature in features:
        event_at = label_at.get(feature.household_id)
        if event_at is None:
            continue
        if feature.as_of > event_at:
            offenders.append(
                f"{feature.household_id}: feature {feature.feature!r} as_of "
                f"{feature.as_of.isoformat()} postdates label event {event_at.isoformat()}"
            )
    if offenders:
        raise LeakageDetected(
            "features postdate their label events — the model would be predicting the past "
            "from the future:\n  " + "\n  ".join(offenders)
        )


def assert_snapshots_are_leakage_clean(
    snapshots: Iterable[HouseholdSnapshot], labels: Iterable[OutcomeLabel]
) -> None:
    """The convenience form: snapshots in, verdict out."""
    features: list[FeatureAsOf] = []
    for snapshot in snapshots:
        features.extend(features_from_snapshot(snapshot))
    assert_no_leakage(features, labels)


# -- Phase 8.4 cutoff rails --------------------------------------------------------------


def assert_features_precede_cutoff(features: Iterable[FeatureAsOf], cutoff: datetime) -> None:
    """Rail 1: neither the effective time nor the retrieval time may cross the cutoff."""
    offenders: list[str] = []
    for feature in features:
        if feature.as_of > cutoff:
            offenders.append(
                f"{feature.household_id}: {feature.feature!r} as_of "
                f"{feature.as_of.isoformat()} postdates cutoff {cutoff.isoformat()}"
            )
        elif feature.retrieved_at is not None and feature.retrieved_at > cutoff:
            offenders.append(
                f"{feature.household_id}: {feature.feature!r} was retrieved at "
                f"{feature.retrieved_at.isoformat()}, after cutoff {cutoff.isoformat()}"
            )
    if offenders:
        raise LeakageDetected("features cross the cutoff:\n  " + "\n  ".join(offenders))


def assert_admitted_provenance_existed(revisions: Iterable[Any], cutoff: datetime) -> None:
    """Rail 2: every admitted revision, mapping approval and binding approval predates the
    cutoff. A revision whose approval was recorded later did not exist to be read."""
    offenders: list[str] = []
    for revision in revisions:
        provenance = revision.provenance
        observed = revision.observed_at or provenance.observed_at
        if revision.effective_at > cutoff:
            offenders.append(f"{revision.revision_id}: effective after the cutoff")
        if observed is None:
            offenders.append(f"{revision.revision_id}: has no observed time to check")
        elif observed > cutoff:
            offenders.append(f"{revision.revision_id}: observed after the cutoff")
        if provenance.mapping_approved_at > cutoff:
            offenders.append(f"{revision.revision_id}: mapping approved after the cutoff")
        if provenance.binding_approved_at > cutoff:
            offenders.append(f"{revision.revision_id}: binding approved after the cutoff")
    if offenders:
        raise LeakageDetected(
            "the as-of snapshot admitted provenance that did not exist at the cutoff:\n  "
            + "\n  ".join(sorted(set(offenders)))
        )


def assert_no_post_cutoff_supersession(
    admitted: Mapping[tuple[str, str], Any], superseding: Iterable[Any], cutoff: datetime
) -> None:
    """Rail 3: the snapshot sees a record as it stood at the cutoff, not as corrected later.

    ``admitted`` maps ``(subject, slot)`` to the revision the snapshot chose; ``superseding``
    is every revision the source has for those subjects. A later revision changing a
    pre-cutoff value is expected and fine — it is only leakage if it reached the snapshot.
    """
    offenders: list[str] = []
    chosen = {revision.revision_id for revision in admitted.values()}
    for revision in superseding:
        observed = revision.observed_at or revision.provenance.observed_at
        later = revision.effective_at > cutoff or (observed is not None and observed > cutoff)
        if later and revision.revision_id in chosen:
            offenders.append(revision.revision_id)
    if offenders:
        raise LeakageDetected(
            "post-cutoff supersessions reached the snapshot: " + ", ".join(sorted(set(offenders)))
        )


def assert_research_free_variant_excludes_research(
    snapshots: Iterable[HouseholdSnapshot],
) -> None:
    """Rail 4: exclusion is by ``research_contributed``, never by ``resolved_by``.

    A slot first resolved deterministically and later touched by research carries mixed
    provenance; ``research_contributed`` is the sticky flag that catches it.
    """
    offenders = [
        f"{snapshot.household_id}:{slot.slot_name}"
        for snapshot in snapshots
        for slot in snapshot.slots
        if slot.research_contributed and slot.state.value != "UNKNOWN"
    ]
    if offenders:
        raise LeakageDetected(
            "research-contributed slots reached the research-free variant: "
            + ", ".join(sorted(offenders))
        )


def assert_labels_are_not_features(
    admitted_revision_ids: Iterable[str], label_source_refs: Iterable[str]
) -> None:
    """Rail 5: a subject's own label event can never also be one of its features.

    Revision identity carries the subject, so an intersection here is by construction a
    label event assembled as a feature for the very subject it labels.
    """
    offenders = sorted(set(admitted_revision_ids) & set(label_source_refs))
    if offenders:
        raise LeakageDetected(
            "label events were assembled as features for their own subjects: "
            + ", ".join(offenders)
        )


def assert_no_post_decision_artifacts(
    features: Iterable[PredictionEventRecord | PredictionObservationRecord],
    outcomes: Iterable[PredictionOutcomeRecord],
) -> None:
    """Refuse future facts, outcome proxies, and artifacts after a decision."""
    outcome_by_household = {row.household_ref: row for row in outcomes}
    offenders: list[str] = []
    for feature in features:
        outcome = outcome_by_household.get(feature.household_ref)
        if outcome is None:
            offenders.append(f"{feature.household_ref}: feature has no matching outcome")
            continue
        recorded_at = feature.recorded_at
        if feature.effective_at > outcome.origin_at:
            offenders.append(f"{feature.household_ref}: feature effective_at > origin_at")
        if recorded_at is None or recorded_at > outcome.origin_at:
            offenders.append(
                f"{feature.household_ref}: feature recorded_at is unavailable at origin_at"
            )

        kind = (
            feature.kind
            if isinstance(feature, PredictionEventRecord)
            else feature.source_event_kind
        )
        decision_at = outcome.effective_at or outcome.horizon_end_at
        artifact_at = feature.effective_at
        if isinstance(feature, PredictionEventRecord) and feature.member_since is not None:
            artifact_at = max(artifact_at, feature.member_since)
        if kind in POST_DECISION_ARTIFACT_KINDS and artifact_at > decision_at:
            offenders.append(f"{feature.household_ref}: post-decision {kind.value} artifact")
        if kind is CanonicalEventKind.crm_pipeline:
            offenders.append(f"{feature.household_ref}: crm_pipeline outcome used as a feature")
        if (
            isinstance(feature, PredictionObservationRecord)
            and feature.feature_key in DISCOVERY_OUTCOME_PROXIES
        ):
            offenders.append(
                f"{feature.household_ref}: outcome proxy {feature.feature_key!r} used as a feature"
            )
    if offenders:
        raise LeakageDetected(
            "post-decision feature leakage:\n  " + "\n  ".join(sorted(set(offenders)))
        )


def assert_availability_established(
    observations: Iterable[PredictionObservationRecord], cutoff: datetime
) -> None:
    """Require historically established availability for research-free evaluation."""
    offenders: list[str] = []
    for observation in observations:
        if not observation.research_contributed:
            continue
        if observation.availability_basis is not AvailabilityBasis.as_of_established:
            offenders.append(
                f"{observation.household_ref}: research availability is "
                f"{observation.availability_basis.value}"
            )
            continue
        timestamps = (
            observation.effective_at,
            observation.recorded_at,
            observation.research_completed_at,
        )
        if any(value is None or value > cutoff for value in timestamps):
            offenders.append(
                f"{observation.household_ref}: research was not fully recorded by cutoff"
            )
    if offenders:
        raise LeakageDetected(
            "research availability is not established:\n  " + "\n  ".join(sorted(set(offenders)))
        )


def assert_household_time_separation(split: HouseholdTimeSplit, cohort: EligibleCohort) -> None:
    """Enforce household isolation and historical label availability across a split."""
    train = set(split.train_household_refs)
    holdout = set(split.holdout_household_refs)
    offenders = [
        f"{household_ref}: household appears in both folds"
        for household_ref in sorted(train & holdout)
    ]

    by_ref = {example.household_record.household_ref: example for example in cohort.examples}
    offenders.extend(
        f"{household_ref}: split household is absent from cohort"
        for household_ref in sorted(train | holdout)
        if household_ref not in by_ref
    )
    for household_ref in sorted(train & by_ref.keys()):
        example = by_ref[household_ref]
        outcome = example.outcome
        if outcome.horizon_end_at >= split.split_at:
            offenders.append(f"{household_ref}: training horizon reaches split_at")
        if outcome.recorded_at is not None and outcome.recorded_at > split.split_at:
            offenders.append(f"{household_ref}: training label recorded after split_at")
        used_declarations = {
            row.completeness_ref: row
            for row in example.completeness
            if (
                row.completeness_ref == outcome.completeness_ref
                or (
                    outcome.origin_kind != "first_crm_lead"
                    and row.is_complete
                    and row.coverage_start_at <= outcome.origin_at <= row.coverage_end_at
                    and _DISCOVERY_ELIGIBILITY_SOURCE_KINDS.intersection(row.event_kinds)
                )
            )
        }
        if outcome.completeness_ref:
            declaration = used_declarations.get(outcome.completeness_ref)
            if declaration is None or declaration.recorded_at > split.split_at:
                offenders.append(f"{household_ref}: training completeness recorded after split_at")
        offenders.extend(
            f"{household_ref}: training eligibility completeness recorded after split_at"
            for declaration in used_declarations.values()
            if declaration.recorded_at > split.split_at
        )
    holdout_floor = split.split_at + timedelta(days=split.gap_days)
    offenders.extend(
        f"{household_ref}: holdout origin precedes split gap"
        for household_ref in sorted(holdout & by_ref.keys())
        if by_ref[household_ref].outcome.origin_at < holdout_floor
    )
    if offenders:
        raise LeakageDetected(
            "household/time split leakage:\n  " + "\n  ".join(sorted(set(offenders)))
        )


#: Store surfaces feature assembly may never touch. Named rather than inferred, so adding
#: an outcome reader to the store cannot silently widen what a snapshot can see.
FORBIDDEN_FEATURE_READS: frozenset[str] = frozenset(
    {
        "outcomes_for",
        "outcome_history",
        "apply_outcome",
        "record_outcome",
        "appearances_for",
        "digest_appearances",
        "record_appearance",
        "corrections_for",
        "record_correction",
        "renders_for",
        "render_rows",
        "scores_for",
        "detector_decisions_for",
        "current_candidate_admissions",
    }
)


class AsOfFeatureReader:
    """The only store surface feature assembly is allowed to hold.

    Anything not on the allow-list raises :class:`LeakageDetected` by name. This is a
    structural rail rather than a convention: a later edit that reaches for an outcome,
    appearance, correction, or Stage-5 reader from inside snapshot materialization fails
    the run instead of quietly widening what the cutoff can see.
    """

    _ALLOWED = frozenset(
        {
            "canonical_revisions_as_of",
            "first_party_subject",
            "first_party_assignment",
            "canonical_binding",
            "canonical_binding_approval",
        }
    )

    def __init__(self, store: Any) -> None:
        object.__setattr__(self, "_store", store)

    def canonical_revisions_as_of(self, source_id: str, scope: Any, cutoff: datetime) -> Any:
        return self._store.canonical_revisions_as_of(source_id, scope, cutoff)

    def first_party_subject(self, subject_node_id: str) -> Any:
        return self._store.first_party_subject(subject_node_id)

    def first_party_assignment(self, subject_node_id: str) -> Any:
        return self._store.first_party_assignment(subject_node_id)

    def product_slots_as_of(self, household_id: HouseholdId, cutoff: datetime) -> list[Any]:
        """The one narrow door to product state: resolved, dated slots at or before cutoff.

        Both provenances come through here — enrichment-derived slots are what the
        research-free variant has to score on, and research-derived slots are what makes
        the two variants differ. The sticky ``research_contributed`` flag rides along
        untouched, so the variant filter downstream decides, not this reader.

        Honest limit, stated rather than implied: a product slot carries an effective date
        (``as_of``, the source's publication date under F3.18) but no retrieval time, so
        for these rows the harness can only prove the *value* predates the cutoff, not that
        the system had retrieved it by then. That gap is precisely why the out-of-time claim
        rests on the research-free variant and why an undated resolved slot is refused here
        rather than admitted.
        """
        snapshot = self._store.snapshot(household_id)
        admitted = []
        for slot in snapshot.slots:
            if slot.state.value == "UNKNOWN":
                continue
            if slot.as_of is None or slot.as_of > cutoff:
                continue
            admitted.append(slot)
        return admitted

    def __getattr__(self, name: str) -> Any:
        raise LeakageDetected(
            f"feature assembly may not read {name!r}; the as-of reader exposes only "
            + ", ".join(sorted(self._ALLOWED))
        )


__all__ = [
    "FORBIDDEN_FEATURE_READS",
    "AsOfFeatureReader",
    "FeatureAsOf",
    "LeakageDetected",
    "assert_admitted_provenance_existed",
    "assert_availability_established",
    "assert_features_precede_cutoff",
    "assert_household_time_separation",
    "assert_labels_are_not_features",
    "assert_no_leakage",
    "assert_no_post_decision_artifacts",
    "assert_no_post_cutoff_supersession",
    "assert_research_free_variant_excludes_research",
    "assert_snapshots_are_leakage_clean",
]
