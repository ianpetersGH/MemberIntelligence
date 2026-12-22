"""Deterministic synthetic cohorts for the vendor-neutral prediction contract.

The builders in this module are deliberately boring data.  They are a stable seam for
the evaluator and learning slices: every record is synthetic, every timestamp is fixed,
and the published expected values are hand-computed from the fixture rows.  No function
accepts an origin or data-origin override.

``Mutator`` returns an :class:`~mip_contracts.prediction.EligibleCohort` when its change is
structurally valid.  Mutations that are meant to be rejected by a structural validator
return a raw ``dict`` payload instead; callers pass that payload to
``build_eligible_cohort`` at the validation boundary.  This avoids constructing invalid
Pydantic models with ``model_construct`` while still giving downstream rails an exact
adversarial input.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TypeAlias

from mip_contracts.first_party import (
    CanonicalEventKind,
    OriginClass,
    PipelineClass,
    RosterClass,
    RosterStatus,
)
from mip_contracts.outcomes import BehaviorClass
from mip_contracts.prediction import (
    AvailabilityBasis,
    EligibleCohort,
    HouseholdTimeSplit,
    OutcomeStatus,
    PredictionEventRecord,
    PredictionExample,
    PredictionHouseholdRecord,
    PredictionObservationRecord,
    PredictionOutcomeRecord,
    PredictionPersonRecord,
    PredictionSourceCompletenessRecord,
    RegimeTag,
    build_eligible_cohort,
)

SEED = "prediction-ref-v1"
_ASSEMBLED_AT = datetime(2027, 1, 1, tzinfo=UTC)
_DISCOVERY_ORIGINS = (
    datetime(2022, 1, 1, tzinfo=UTC),
    datetime(2024, 1, 1, tzinfo=UTC),
    datetime(2025, 2, 1, tzinfo=UTC),
)
_DISCOVERY_REGIMES = (
    RegimeTag.pre_private,
    RegimeTag.post_private,
    RegimeTag.unknown_regime,
)
_INQUIRY_ORIGIN = datetime(2024, 6, 1, tzinfo=UTC)
REFERENCE_HOLDOUT_ORIGIN_AT = datetime(2025, 2, 1, tzinfo=UTC)
REFERENCE_REGIME_BOUNDARY_AT = datetime(2022, 6, 1, tzinfo=UTC)
REFERENCE_SPLIT_AT = datetime(2025, 1, 2, tzinfo=UTC)
REFERENCE_SPLIT_GAP_DAYS = 7

RawFixturePayload: TypeAlias = dict[str, object]
MutationResult: TypeAlias = EligibleCohort | RawFixturePayload
Mutator: TypeAlias = Callable[[EligibleCohort], MutationResult]

# These are intentionally literal expectations.  They are evidence for the evaluator's
# semantics, not values calculated by a production metric implementation.
EXPECTED_USEFUL_TOP_K_YIELD: dict[str, int] = {
    "incumbent": 5,
    "candidate_better": 8,
    "candidate_worse": 0,
}
EXPECTED_CONVERTED_TOP_K_YIELD: dict[str, int] = {
    "incumbent": 2,
    "candidate_better": 3,
    "candidate_worse": 0,
}
EXPECTED_READINESS_SEPARATION: dict[str, float] = {
    "incumbent": 0.7555555555555555,
    "candidate_better": 1.0,
    "candidate_worse": 0.6,
}
EXPECTED_BEHAVIORAL_BASELINE_ORDER: tuple[str, ...] = (
    "discovery-006",
    "discovery-009",
    "discovery-007",
    "discovery-015",
    "discovery-001",
    "discovery-010",
    "discovery-002",
    "discovery-016",
    "discovery-003",
    "discovery-004",
)
_BEHAVIORAL_EVENT_AGES: dict[int, tuple[int, ...]] = {
    1: (2, 3),
    2: (3, 4, 5),
    3: (3,),
    4: (4,),
    6: (1, 2, 3),
    7: (1,),
    9: (1, 2),
    10: (2,),
    15: (2, 3, 4),
    16: (3, 4),
}
EXPECTED_EXCLUSION_COUNTS: dict[str, int] = {
    "censored_before_horizon": 4,
    "excluded": 2,
}


def _person(
    household_ref: str,
    person_ref: str,
    origin: datetime,
    *,
    effective_at: datetime | None = None,
) -> PredictionPersonRecord:
    when = effective_at or origin - timedelta(days=2)
    return PredictionPersonRecord(
        person_ref=person_ref,
        household_ref=household_ref,
        identity_confirmed=True,
        independent_anchor_count=2,
        effective_at=when,
        recorded_at=when,
        source_id="synthetic-crm",
        origin_class=OriginClass.synthetic,
    )


def _household(
    household_ref: str,
    person_refs: tuple[str, ...],
    origin: datetime,
) -> PredictionHouseholdRecord:
    when = origin - timedelta(days=2)
    return PredictionHouseholdRecord(
        household_ref=household_ref,
        person_refs=tuple(sorted(person_refs)),
        effective_at=when,
        recorded_at=when,
        source_id="synthetic-crm",
        origin_class=OriginClass.synthetic,
    )


def _event(
    household_ref: str,
    event_ref: str,
    canonical_event_id: str,
    kind: CanonicalEventKind,
    effective_at: datetime,
    *,
    person_ref: str | None = None,
    pipeline_class: PipelineClass | None = None,
    roster_class: RosterClass | None = None,
    roster_status: RosterStatus | None = None,
    member_since: datetime | None = None,
) -> PredictionEventRecord:
    return PredictionEventRecord(
        event_ref=event_ref,
        canonical_event_id=canonical_event_id,
        kind=kind,
        household_ref=household_ref,
        person_ref=person_ref,
        effective_at=effective_at,
        recorded_at=effective_at,
        source_id="synthetic-crm",
        pipeline_class=pipeline_class,
        roster_class=roster_class,
        roster_status=roster_status,
        member_since=member_since,
        origin_class=OriginClass.synthetic,
    )


def _behavioral_events(
    household_ref: str, origin: datetime, number: int, person_ref: str
) -> tuple[PredictionEventRecord, ...]:
    """Plant pre-origin events used by the behavioral baseline hand calculation."""
    ages = _BEHAVIORAL_EVENT_AGES.get(number, ())
    kinds = (
        CanonicalEventKind.pos_transaction,
        CanonicalEventKind.stay,
        CanonicalEventKind.scan_observation,
    )
    return tuple(
        _event(
            household_ref,
            f"event-{household_ref}-behavior-{index}",
            f"canonical-{household_ref}-behavior-{index}",
            kinds[index % len(kinds)],
            origin - timedelta(days=age),
            person_ref=person_ref,
        )
        for index, age in enumerate(ages)
    )


def _observation(
    household_ref: str,
    person_ref: str,
    origin: datetime,
    *,
    observation_ref: str,
    feature_key: str = "prior_visits",
    feature_status: str = "descriptive",
    evaluation_ref: str | None = None,
) -> PredictionObservationRecord:
    when = origin - timedelta(days=3)
    return PredictionObservationRecord(
        observation_ref=observation_ref,
        feature_key=feature_key,
        value=2,
        household_ref=household_ref,
        person_ref=person_ref,
        source_id="synthetic-crm",
        attribution="household_joint",
        effective_at=when,
        recorded_at=when,
        availability_basis=AvailabilityBasis.unknown,
        research_contributed=False,
        feature_status=feature_status,  # type: ignore[arg-type]
        evaluation_ref=evaluation_ref,
        origin_class=OriginClass.synthetic,
    )


def _completeness(
    household_ref: str,
    origin: datetime,
    horizon_end: datetime,
    *,
    completeness_ref: str,
    is_complete: bool = True,
    coverage_end_at: datetime | None = None,
    event_kinds: tuple[CanonicalEventKind, ...] = (
        CanonicalEventKind.crm_lead,
        CanonicalEventKind.crm_pipeline,
        CanonicalEventKind.crm_roster,
    ),
) -> PredictionSourceCompletenessRecord:
    coverage_end = coverage_end_at or horizon_end
    return PredictionSourceCompletenessRecord(
        completeness_ref=completeness_ref,
        source_id="synthetic-crm",
        household_ref=household_ref,
        event_kinds=event_kinds,
        coverage_start_at=origin - timedelta(days=365),
        coverage_end_at=coverage_end,
        recorded_at=coverage_end + timedelta(days=1),
        is_complete=is_complete,
        declaration_basis="full_snapshot",
        origin_class=OriginClass.synthetic,
    )


def _outcome(
    household_ref: str,
    origin: datetime,
    *,
    status: OutcomeStatus,
    approach_state: str,
    regime: RegimeTag,
    behavior_class: BehaviorClass | None = None,
    shortlisted_at_origin: bool = False,
    origin_kind: str = "outcome_appearance",
    effective_at: datetime | None = None,
    completeness_ref: str = "",
    exclusion_reason: str = "",
) -> PredictionOutcomeRecord:
    horizon_end = origin + timedelta(days=365)
    recorded_at = effective_at + timedelta(days=1) if effective_at is not None else None
    return PredictionOutcomeRecord(
        household_ref=household_ref,
        origin_ref=f"origin-{household_ref}",
        origin_kind=origin_kind,
        origin_at=origin,
        horizon_end_at=horizon_end,
        shortlisted_at_origin=shortlisted_at_origin,
        status=status,
        behavior_class=behavior_class,
        approach_state=approach_state,
        regime=regime,
        effective_at=effective_at,
        recorded_at=recorded_at,
        completeness_ref=completeness_ref,
        exclusion_reason=exclusion_reason,
    )


def _example(
    household_ref: str,
    origin: datetime,
    regime: RegimeTag,
    *,
    status: OutcomeStatus,
    approach_state: str,
    behavior_class: BehaviorClass | None = None,
    effective_offset_days: int | None = None,
    events: tuple[PredictionEventRecord, ...] = (),
    person_refs: tuple[str, ...] | None = None,
    completeness: bool = True,
    completeness_ref: str | None = None,
    shortlisted_at_origin: bool = False,
    origin_kind: str = "outcome_appearance",
    exclusion_reason: str = "",
    fitted: bool = False,
) -> PredictionExample:
    refs = person_refs or (f"{household_ref}-person-1",)
    horizon_end = origin + timedelta(days=365)
    ref = completeness_ref or f"complete-{household_ref}"
    completeness_rows = (
        _completeness(
            household_ref,
            origin,
            horizon_end,
            completeness_ref=ref,
            is_complete=completeness,
            coverage_end_at=horizon_end if completeness else horizon_end - timedelta(days=1),
        ),
    )
    # A censored row retains its incomplete declaration as lineage but does not point the
    # outcome at it: the S2 structural contract requires a referenced declaration to cover
    # the full origin-to-horizon interval.
    outcome_ref = (
        ref if status not in {OutcomeStatus.censored_before_horizon, OutcomeStatus.excluded} else ""
    )
    effective_at = (
        origin + timedelta(days=effective_offset_days)
        if effective_offset_days is not None
        else None
    )
    people = tuple(_person(household_ref, person_ref, origin) for person_ref in refs)
    observations = (
        _observation(
            household_ref,
            refs[0],
            origin,
            observation_ref=f"observation-{household_ref}",
            feature_status="fitted" if fitted else "descriptive",
            evaluation_ref=f"evaluation-{household_ref}" if fitted else None,
        ),
    )
    return PredictionExample(
        person_records=people,
        household_record=_household(household_ref, refs, origin),
        events=events,
        observations=observations,
        completeness=completeness_rows,
        outcome=_outcome(
            household_ref,
            origin,
            status=status,
            approach_state=approach_state,
            regime=regime,
            behavior_class=behavior_class,
            shortlisted_at_origin=shortlisted_at_origin,
            origin_kind=origin_kind,
            effective_at=effective_at,
            completeness_ref=outcome_ref,
            exclusion_reason=exclusion_reason,
        ),
    )


def reference_discovery_cohort(seed: str = SEED) -> EligibleCohort:
    """Return the fixed 60-household synthetic discovery reference cohort.

    ``seed`` is retained as a compatibility argument for the frozen fixture contract;
    only ``prediction-ref-v1`` is accepted, so callers cannot silently change origin dates,
    provenance, or planted labels.
    """
    if seed != SEED:
        raise ValueError(f"reference discovery cohort only supports seed={SEED!r}")

    examples: list[PredictionExample] = []
    useful_classes = (
        BehaviorClass.tour_scheduled,
        BehaviorClass.tour_completed,
        BehaviorClass.tour_scheduled,
        BehaviorClass.tour_completed,
        BehaviorClass.tour_scheduled,
    )
    for number in range(1, 61):
        household_ref = f"discovery-{number:03d}"
        origin = _DISCOVERY_ORIGINS[(number - 1) % 3]
        regime = _DISCOVERY_REGIMES[(number - 1) % 3]
        events: tuple[PredictionEventRecord, ...] = ()
        person_refs: tuple[str, ...] | None = None
        if number == 1:
            # One household may have two people and repeated revisions of one canonical
            # event.  It receives one useful response credit, never two.
            person_refs = (f"{household_ref}-person-1", f"{household_ref}-person-2")
            outcome_at = origin + timedelta(days=30)
            events = (
                _event(
                    household_ref,
                    "event-discovery-001-a",
                    "canonical-discovery-001-tour",
                    CanonicalEventKind.crm_pipeline,
                    outcome_at,
                    person_ref=person_refs[0],
                    pipeline_class=PipelineClass.tour_scheduled,
                ),
                _event(
                    household_ref,
                    "event-discovery-001-b",
                    "canonical-discovery-001-tour",
                    CanonicalEventKind.crm_pipeline,
                    outcome_at,
                    person_ref=person_refs[1],
                    pipeline_class=PipelineClass.tour_scheduled,
                ),
                _event(
                    household_ref,
                    "event-discovery-001-composition",
                    "canonical-discovery-001-composition",
                    CanonicalEventKind.family_relationship,
                    origin + timedelta(days=45),
                    person_ref=person_refs[1],
                ),
            )
        behavior_person_ref = (person_refs or (f"{household_ref}-person-1",))[0]
        events = _behavioral_events(household_ref, origin, number, behavior_person_ref) + events
        if 1 <= number <= 5:
            status = OutcomeStatus.useful_response
            behavior = useful_classes[number - 1]
            approach = "approached_open"
            offset = 30 if number == 1 else number * 7
        elif 6 <= number <= 8:
            status = OutcomeStatus.converted
            behavior = BehaviorClass.converted
            approach = "converted"
            # discovery-006 is exactly on the inclusive horizon boundary.
            offset = 365 if number == 6 else number * 9
        elif 9 <= number <= 14:
            status = OutcomeStatus.declined
            behavior = BehaviorClass.declined
            approach = "declined"
            offset = number * 5
        elif 15 <= number <= 54:
            status = OutcomeStatus.no_response
            behavior = None
            approach = "never_approached"
            offset = None
        elif 55 <= number <= 58:
            status = OutcomeStatus.censored_before_horizon
            behavior = None
            approach = "approached_open"
            offset = None
        else:
            status = OutcomeStatus.excluded
            behavior = None
            approach = "never_approached"
            offset = None
        # discovery-058 contains a converted event one day beyond the fixed horizon.  The
        # row is censored and has no admitted label, proving the late boundary is excluded.
        if number == 58:
            events = events + (
                _event(
                    household_ref,
                    "event-discovery-058-late",
                    "canonical-discovery-058-late",
                    CanonicalEventKind.crm_pipeline,
                    origin + timedelta(days=366),
                    person_ref=f"{household_ref}-person-1",
                    pipeline_class=PipelineClass.converted,
                ),
            )
        examples.append(
            _example(
                household_ref,
                origin,
                regime,
                status=status,
                approach_state=approach,
                behavior_class=behavior,
                effective_offset_days=offset,
                events=events,
                person_refs=person_refs,
                completeness=status not in {OutcomeStatus.censored_before_horizon},
                fitted=number == 2,
                exclusion_reason="unknown_label" if status is OutcomeStatus.excluded else "",
            )
        )
    return build_eligible_cohort(
        spec_ref="prediction-target-v1",
        assembled_at=_ASSEMBLED_AT,
        examples=tuple(examples),
        excluded_counts=EXPECTED_EXCLUSION_COUNTS,
        origin_class=OriginClass.synthetic,
    )


def reference_inquiry_cohort(seed: str = SEED) -> EligibleCohort:
    """Return the fixed 24-household known-inquiry reference cohort.

    It contains nine converted, six declined, and nine complete open-at-horizon rows.
    ``origin_kind`` is ``first_crm_lead`` for every example and all rows are synthetic.
    """
    if seed != SEED:
        raise ValueError(f"reference inquiry cohort only supports seed={SEED!r}")
    examples: list[PredictionExample] = []
    for number in range(1, 25):
        household_ref = f"inquiry-{number:03d}"
        origin = _INQUIRY_ORIGIN + timedelta(days=(number - 1) * 3)
        horizon_end = origin + timedelta(days=180)
        person_ref = f"{household_ref}-person-1"
        lead = _event(
            household_ref,
            f"event-{household_ref}-lead",
            f"canonical-{household_ref}-lead",
            CanonicalEventKind.crm_lead,
            origin,
            person_ref=person_ref,
        )
        events: tuple[PredictionEventRecord, ...] = (lead,)
        if number <= 9:
            status = OutcomeStatus.converted
            behavior = BehaviorClass.converted
            approach = "converted"
            offset = 30 + number
        elif number <= 15:
            status = OutcomeStatus.declined
            behavior = BehaviorClass.declined
            approach = "declined"
            offset = 45 + number
        else:
            status = OutcomeStatus.no_response
            behavior = None
            approach = "approached_open"
            offset = None
        if offset is not None:
            events += (
                _event(
                    household_ref,
                    f"event-{household_ref}-outcome",
                    f"canonical-{household_ref}-outcome",
                    CanonicalEventKind.crm_pipeline,
                    origin + timedelta(days=offset),
                    person_ref=person_ref,
                    pipeline_class=(
                        PipelineClass.converted
                        if status is OutcomeStatus.converted
                        else PipelineClass.declined
                    ),
                ),
            )
        ref = f"complete-{household_ref}"
        completeness = _completeness(
            household_ref,
            origin,
            horizon_end,
            completeness_ref=ref,
            event_kinds=(CanonicalEventKind.crm_lead, CanonicalEventKind.crm_pipeline),
        )
        person = _person(household_ref, person_ref, origin)
        observation = _observation(
            household_ref, person_ref, origin, observation_ref=f"observation-{household_ref}"
        )
        examples.append(
            PredictionExample(
                person_records=(person,),
                household_record=_household(household_ref, (person_ref,), origin),
                events=events,
                observations=(observation,),
                completeness=(completeness,),
                outcome=PredictionOutcomeRecord(
                    household_ref=household_ref,
                    origin_ref=f"origin-{household_ref}",
                    origin_kind="first_crm_lead",
                    origin_at=origin,
                    horizon_end_at=horizon_end,
                    shortlisted_at_origin=True,
                    status=status,
                    behavior_class=behavior,
                    approach_state=approach,
                    regime=RegimeTag.post_private,
                    effective_at=(origin + timedelta(days=offset)) if offset else None,
                    recorded_at=(origin + timedelta(days=offset + 1)) if offset else None,
                    completeness_ref=ref,
                ),
            )
        )
    return build_eligible_cohort(
        spec_ref="prediction-target-v1-known-inquiry",
        assembled_at=_ASSEMBLED_AT,
        examples=tuple(examples),
        origin_class=OriginClass.synthetic,
    )


def reference_time_split() -> HouseholdTimeSplit:
    """Return the fixed discovery train/holdout split consumed by S4.

    The 2022 and 2024 origins are train rows whose 365-day horizons finish before the
    split.  The 2025-02 unknown-regime origins are holdout rows after the seven-day gap.
    """
    train_refs = tuple(
        f"discovery-{number:03d}"
        for number in range(1, 61)
        if _DISCOVERY_ORIGINS[(number - 1) % 3] < REFERENCE_SPLIT_AT
        and _DISCOVERY_ORIGINS[(number - 1) % 3] + timedelta(days=365) < REFERENCE_SPLIT_AT
    )
    holdout_refs = tuple(
        f"discovery-{number:03d}"
        for number in range(1, 61)
        if _DISCOVERY_ORIGINS[(number - 1) % 3]
        >= REFERENCE_SPLIT_AT + timedelta(days=REFERENCE_SPLIT_GAP_DAYS)
    )
    return HouseholdTimeSplit(
        split_at=REFERENCE_SPLIT_AT,
        gap_days=REFERENCE_SPLIT_GAP_DAYS,
        train_household_refs=train_refs,
        holdout_household_refs=holdout_refs,
        seed=SEED,
    )


def _scores(refs: tuple[str, ...], order: tuple[str, ...]) -> dict[str, float]:
    ordered = order + tuple(ref for ref in refs if ref not in order)
    return {ref: float(len(ordered) - index) for index, ref in enumerate(ordered)}


def reference_rankings() -> dict[str, dict[str, dict[str, float]]]:
    """Return deterministic incumbent/better/worse score vectors for both cohorts."""
    discovery_refs = tuple(f"discovery-{number:03d}" for number in range(1, 61))
    inquiry_refs = tuple(f"inquiry-{number:03d}" for number in range(1, 25))
    discovery_incumbent = (
        "discovery-006",
        "discovery-009",
        "discovery-007",
        "discovery-015",
        "discovery-001",
        "discovery-010",
        "discovery-002",
        "discovery-016",
        "discovery-003",
    )
    discovery_better = (
        "discovery-006",
        "discovery-007",
        "discovery-008",
        "discovery-001",
        "discovery-002",
        "discovery-003",
        "discovery-004",
        "discovery-005",
        "discovery-009",
    )
    discovery_worse = tuple(f"discovery-{number:03d}" for number in range(15, 24))
    inquiry_incumbent = (
        "inquiry-001",
        "inquiry-010",
        "inquiry-002",
        "inquiry-011",
        "inquiry-003",
        "inquiry-012",
        "inquiry-004",
        "inquiry-013",
        "inquiry-005",
        "inquiry-014",
        "inquiry-006",
        "inquiry-015",
        "inquiry-007",
        "inquiry-008",
        "inquiry-009",
    )
    inquiry_better = tuple(f"inquiry-{number:03d}" for number in range(1, 25))
    inquiry_worse = tuple(
        [f"inquiry-{number:03d}" for number in range(10, 16)]
        + [f"inquiry-{number:03d}" for number in range(1, 10)]
        + [f"inquiry-{number:03d}" for number in range(16, 25)]
    )
    return {
        "discovery": {
            "incumbent": _scores(discovery_refs, discovery_incumbent),
            "candidate_better": _scores(discovery_refs, discovery_better),
            "candidate_worse": _scores(discovery_refs, discovery_worse),
        },
        "known_inquiry": {
            "incumbent": _scores(inquiry_refs, inquiry_incumbent),
            "candidate_better": _scores(inquiry_refs, inquiry_better),
            "candidate_worse": _scores(inquiry_refs, inquiry_worse),
        },
    }


def _raw(cohort: EligibleCohort) -> RawFixturePayload:
    payload = cohort.model_dump(mode="python")
    payload.pop("content_checksum", None)
    return payload


def _examples(payload: RawFixturePayload) -> list[dict[str, object]]:
    examples = payload["examples"]
    assert isinstance(examples, tuple)
    return [dict(example) for example in examples]


def _rebuild(payload: RawFixturePayload) -> EligibleCohort:
    return build_eligible_cohort(**payload)


def _mutate_observation(cohort: EligibleCohort, **updates: object) -> RawFixturePayload:
    payload = _raw(cohort)
    examples = _examples(payload)
    observation = dict(examples[0]["observations"][0])
    observation.update(updates)
    examples[0]["observations"] = (observation,)
    payload["examples"] = tuple(examples)
    return payload


def _future_fact(cohort: EligibleCohort) -> RawFixturePayload:
    example = cohort.examples[0]
    return _mutate_observation(
        cohort,
        effective_at=example.outcome.origin_at + timedelta(days=1),
    )


def _late_recorded_fact(cohort: EligibleCohort) -> RawFixturePayload:
    example = cohort.examples[0]
    return _mutate_observation(
        cohort,
        recorded_at=example.outcome.origin_at + timedelta(days=1),
    )


def _post_decision_artifact(cohort: EligibleCohort) -> RawFixturePayload:
    payload = _raw(cohort)
    examples = _examples(payload)
    example = examples[0]
    origin = example["outcome"]["origin_at"]
    assert isinstance(origin, datetime)
    events = [dict(event) for event in example["events"]]
    household_ref = example["household_record"]["household_ref"]
    person_ref = example["person_records"][0]["person_ref"]
    roster_event = _event(
        household_ref,
        "event-discovery-001-post-decision-roster",
        "canonical-discovery-001-post-decision-roster",
        CanonicalEventKind.crm_roster,
        origin + timedelta(days=31),
        person_ref=person_ref,
        roster_class=RosterClass.member,
        roster_status=RosterStatus.active,
        member_since=origin + timedelta(days=31),
    )
    transaction_event = _event(
        household_ref,
        "event-discovery-001-post-decision-pos",
        "canonical-discovery-001-post-decision-pos",
        CanonicalEventKind.pos_transaction,
        origin + timedelta(days=32),
        person_ref=person_ref,
    )
    events.extend(
        [roster_event.model_dump(mode="python"), transaction_event.model_dump(mode="python")]
    )
    observations = [dict(observation) for observation in example["observations"]]
    for event, feature_key in (
        (roster_event, "member_since"),
        (transaction_event, "post_decision_pos_transaction"),
    ):
        observations.append(
            {
                "observation_ref": f"observation-discovery-001-{feature_key}",
                "feature_key": feature_key,
                "value": event.effective_at.isoformat(),
                "household_ref": household_ref,
                "person_ref": person_ref,
                "source_id": event.source_id,
                "source_event_ref": event.event_ref,
                "source_event_kind": event.kind,
                "attribution": "personal",
                "effective_at": origin - timedelta(days=1),
                "recorded_at": origin - timedelta(days=1),
                "availability_basis": AvailabilityBasis.unknown,
                "research_contributed": False,
                "feature_status": "descriptive",
                "origin_class": OriginClass.synthetic,
            }
        )
    example["events"] = tuple(events)
    example["observations"] = tuple(observations)
    payload["examples"] = tuple(examples)
    return payload


def _outcome_proxy_as_feature(cohort: EligibleCohort) -> EligibleCohort:
    return _rebuild(_mutate_observation(cohort, feature_key="tour_event"))


def _acquired_now_research(cohort: EligibleCohort) -> EligibleCohort:
    example = cohort.examples[0]
    return _rebuild(
        _mutate_observation(
            cohort,
            availability_basis=AvailabilityBasis.acquired_after_cutoff,
            research_contributed=True,
            research_run_ref="research-run-acquired-now",
            research_completed_at=example.outcome.origin_at + timedelta(days=1),
        )
    )


def raw_fitted_without_evaluation(cohort: EligibleCohort | None = None) -> RawFixturePayload:
    """Return a raw fitted observation without ``evaluation_ref`` for boundary tests."""
    source = cohort or reference_discovery_cohort()
    payload = _raw(source)
    examples = _examples(payload)
    observation = dict(examples[0]["observations"][0])
    observation["feature_status"] = "fitted"
    observation["evaluation_ref"] = None
    examples[0]["observations"] = (observation,)
    payload["examples"] = tuple(examples)
    return payload


def _censored_as_negative(cohort: EligibleCohort) -> RawFixturePayload:
    payload = _raw(cohort)
    examples = _examples(payload)
    row = dict(examples[54]["outcome"])
    row["status"] = OutcomeStatus.no_response
    examples[54]["outcome"] = row
    payload["examples"] = tuple(examples)
    return payload


def _never_approached_as_declined(cohort: EligibleCohort) -> EligibleCohort:
    payload = _raw(cohort)
    examples = _examples(payload)
    row = dict(examples[14]["outcome"])
    row["status"] = OutcomeStatus.declined
    examples[14]["outcome"] = row
    payload["examples"] = tuple(examples)
    return _rebuild(payload)


def _household_in_both_folds(cohort: EligibleCohort) -> RawFixturePayload:
    payload = _raw(cohort)
    examples = _examples(payload)
    source = examples[0]
    duplicate = examples[1]
    household_ref = source["household_record"]["household_ref"]
    for key in ("household_record", "outcome"):
        duplicate[key] = dict(duplicate[key])
        duplicate[key]["household_ref"] = household_ref
    duplicate["person_records"] = tuple(
        {**person, "household_ref": household_ref} for person in duplicate["person_records"]
    )
    duplicate["events"] = tuple(
        {**event, "household_ref": household_ref} for event in duplicate["events"]
    )
    duplicate["observations"] = tuple(
        {**observation, "household_ref": household_ref} for observation in duplicate["observations"]
    )
    duplicate["completeness"] = tuple(
        {**row, "household_ref": household_ref} for row in duplicate["completeness"]
    )
    duplicate["household_record"]["person_refs"] = ("discovery-002-person-1",)
    duplicate["person_records"] = tuple(
        {**person, "person_ref": "discovery-002-person-1"} for person in duplicate["person_records"]
    )
    examples[1] = duplicate
    payload["examples"] = tuple(examples)
    return payload


def _train_outcome_after_holdout_origin(cohort: EligibleCohort) -> EligibleCohort:
    payload = _raw(cohort)
    examples = _examples(payload)
    # Keep the training origin, horizon, and effective outcome fixed.  The label arrives
    # after the earliest heldout origin, so its provenance is unavailable at fit time.
    example = examples[1]
    outcome = dict(example["outcome"])
    outcome["recorded_at"] = REFERENCE_HOLDOUT_ORIGIN_AT + timedelta(days=1)
    example["outcome"] = outcome
    payload["examples"] = tuple(examples)
    return _rebuild(payload)


def _duplicate_event_credit(cohort: EligibleCohort) -> EligibleCohort:
    payload = _raw(cohort)
    examples = _examples(payload)
    example = examples[0]
    events = [dict(event) for event in example["events"]]
    duplicate = dict(events[0])
    duplicate["event_ref"] = "event-discovery-001-c"
    duplicate["person_ref"] = "discovery-001-person-1"
    events.append(duplicate)
    example["events"] = tuple(events)
    payload["examples"] = tuple(examples)
    return _rebuild(payload)


def _cross_household_event(cohort: EligibleCohort) -> RawFixturePayload:
    payload = _raw(cohort)
    examples = _examples(payload)
    first = [dict(event) for event in examples[0]["events"]]
    target = examples[57]["events"]
    assert target
    first[0]["canonical_event_id"] = target[0]["canonical_event_id"]
    examples[0]["events"] = tuple(first)
    payload["examples"] = tuple(examples)
    return payload


def _mixed_regime_positive(cohort: EligibleCohort) -> EligibleCohort:
    payload = _raw(cohort)
    examples = _examples(payload)
    # discovery-007 starts before the boundary and its positive outcome is moved to the
    # boundary.  The row remains structurally valid, while S4 must report mixed_regime.
    example = examples[6]
    outcome = dict(example["outcome"])
    outcome["regime"] = RegimeTag.post_private
    outcome["effective_at"] = REFERENCE_REGIME_BOUNDARY_AT
    outcome["recorded_at"] = REFERENCE_REGIME_BOUNDARY_AT + timedelta(days=1)
    example["outcome"] = outcome
    payload["examples"] = tuple(examples)
    return _rebuild(payload)


def _shortlisted_in_discovery(cohort: EligibleCohort) -> EligibleCohort:
    payload = _raw(cohort)
    examples = _examples(payload)
    example = examples[14]
    origin = example["outcome"]["origin_at"]
    household_ref = example["household_record"]["household_ref"]
    person_ref = example["person_records"][0]["person_ref"]
    events = list(example["events"])
    events.append(
        _event(
            household_ref,
            "event-discovery-015-lead",
            "canonical-discovery-015-lead",
            CanonicalEventKind.crm_lead,
            origin - timedelta(days=1),
            person_ref=person_ref,
        ).model_dump(mode="python")
    )
    example["events"] = tuple(events)
    outcome = dict(example["outcome"])
    outcome["shortlisted_at_origin"] = True
    example["outcome"] = outcome
    payload["examples"] = tuple(examples)
    return _rebuild(payload)


def adversarial_mutations() -> dict[str, tuple[Mutator, str]]:
    """Return every exact §13 mutation and the rail expected to reject or report it."""
    return {
        "future_fact": (_future_fact, "feature effective_at > origin_at"),
        "late_recorded_fact": (_late_recorded_fact, "feature recorded_at > origin_at"),
        "post_decision_artifact": (
            _post_decision_artifact,
            "post-decision crm_roster member_since and pos_transaction",
        ),
        "outcome_proxy_as_feature": (_outcome_proxy_as_feature, "discovery outcome proxy feature"),
        "acquired_now_research": (
            _acquired_now_research,
            "research availability is acquired_after_cutoff",
        ),
        "censored_as_negative": (_censored_as_negative, "incomplete horizon cannot be no_response"),
        "never_approached_as_declined": (
            _never_approached_as_declined,
            "never_approached is not declined",
        ),
        "household_in_both_folds": (_household_in_both_folds, "household appears in both folds"),
        "train_outcome_after_holdout_origin": (
            _train_outcome_after_holdout_origin,
            "training outcome crosses holdout origin",
        ),
        "duplicate_event_credit": (
            _duplicate_event_credit,
            "one canonical event receives one credit",
        ),
        "cross_household_event": (
            _cross_household_event,
            "canonical event ownership conflict",
        ),
        "mixed_regime_positive": (_mixed_regime_positive, "mixed_regime positive"),
        "shortlisted_in_discovery": (
            _shortlisted_in_discovery,
            "shortlisted household excluded from discovery",
        ),
    }


__all__ = [
    "EXPECTED_BEHAVIORAL_BASELINE_ORDER",
    "EXPECTED_CONVERTED_TOP_K_YIELD",
    "EXPECTED_EXCLUSION_COUNTS",
    "EXPECTED_READINESS_SEPARATION",
    "EXPECTED_USEFUL_TOP_K_YIELD",
    "REFERENCE_HOLDOUT_ORIGIN_AT",
    "REFERENCE_REGIME_BOUNDARY_AT",
    "REFERENCE_SPLIT_AT",
    "REFERENCE_SPLIT_GAP_DAYS",
    "Mutator",
    "MutationResult",
    "RawFixturePayload",
    "adversarial_mutations",
    "raw_fitted_without_evaluation",
    "reference_discovery_cohort",
    "reference_inquiry_cohort",
    "reference_rankings",
    "reference_time_split",
]
