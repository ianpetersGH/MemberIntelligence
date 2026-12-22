"""Typed six-dimension assessment contract for Issue #601.

The module deliberately depends only on identity aliases and Pydantic.  Producers and
scoring consumers can therefore share the contract without opening a path into any
evidence, projection, or other domain layer.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    field_validator,
    model_validator,
)

from .ids import FactId, HouseholdId, PersonId

Normalized = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
Point = Annotated[float, Field(ge=0.0, le=100.0, allow_inf_nan=False)]
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class AssessmentDimension(StrEnum):
    capacity = "capacity"
    engagement = "engagement"
    use_case_fit = "use_case_fit"
    regional_attachment = "regional_attachment"
    member_relationships = "member_relationships"
    buying_readiness = "buying_readiness"


class AvailabilityState(StrEnum):
    observed = "observed"
    sparse_positive = "sparse_positive"
    confirmed_low = "confirmed_low"
    conflicting = "conflicting"
    unknown = "unknown"
    unavailable = "unavailable"


ASSESSED_STATES = frozenset(
    {
        AvailabilityState.observed,
        AvailabilityState.sparse_positive,
        AvailabilityState.confirmed_low,
        AvailabilityState.conflicting,
    }
)


class MeasurementKind(StrEnum):
    descriptive = "descriptive"
    provisional_heuristic = "provisional_heuristic"
    fitted = "fitted"


class Attribution(StrEnum):
    personal = "personal"
    household_joint = "household_joint"
    company_or_fund = "company_or_fund"
    family_proxy = "family_proxy"
    possible_path = "possible_path"
    confirmed_direct = "confirmed_direct"


class ReadinessState(StrEnum):
    unavailable = "unavailable"
    unknown = "unknown"
    none_observed = "none_observed"
    signal = "signal"
    active_consideration = "active_consideration"
    in_pipeline = "in_pipeline"


READINESS_RANK: Mapping[ReadinessState, int] = MappingProxyType(
    {state: rank for rank, state in enumerate(ReadinessState)}
)


class AssessmentState(StrEnum):
    unassessed = "unassessed"
    partial = "partial"
    assessed = "assessed"


class Lane(StrEnum):
    ranked = "ranked"
    thin_evidence = "thin_evidence"
    unassessed = "unassessed"


ASSESSMENT_REASON_CODES = (
    "capacity_unassessed",
    "engagement_unavailable",
    "engagement_unknown",
    "engagement_low_observed",
    "readiness_none_observed",
    "readiness_signal",
    "readiness_active",
    "readiness_in_pipeline",
    "possible_introduction_path",
    "relationship_confirmed",
    "dimension_conflict",
    "thin_evidence_lane",
    "unassessed",
    "family_proxy_context",
    "company_scale_context_only",
)
_ASSESSMENT_REASON_CODE_SET = frozenset(ASSESSMENT_REASON_CODES)


class DimensionMeasurement(BaseModel):
    """One producer's immutable measurement for one declared identity scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dimension: AssessmentDimension
    person_id: PersonId | None
    household_id: HouseholdId
    state: AvailabilityState
    value: Normalized | None
    units: NonEmpty
    window_start: date | None = None
    window_end: date | None = None
    denominator: NonEmpty
    as_of: datetime | None = None
    freshness_days: int | None = Field(default=None, ge=0)
    confidence: Normalized
    uncertainty_low: Normalized | None = None
    uncertainty_high: Normalized | None = None
    attribution: Attribution
    kind: MeasurementKind
    producer: NonEmpty
    producer_version: NonEmpty
    contributing_event_keys: tuple[NonEmpty, ...] = ()
    contributing_fact_refs: tuple[FactId, ...] = ()
    reason_codes: tuple[NonEmpty, ...] = ()
    readiness_state: ReadinessState | None = None

    @model_validator(mode="after")
    def _validate_semantics(self) -> DimensionMeasurement:
        assessed = self.state in ASSESSED_STATES
        if (self.value is not None) != assessed:
            raise ValueError("value must be present exactly for assessed availability states")
        if self.attribution is Attribution.household_joint:
            if self.person_id is not None:
                raise ValueError("household_joint measurements require person_id=None")
        elif self.person_id is None:
            raise ValueError("person_id=None is reserved for household_joint measurements")
        if self.state is AvailabilityState.unavailable and self.contributing_event_keys:
            raise ValueError("unavailable measurements cannot carry contributing event keys")
        if self.window_start and self.window_end and self.window_start > self.window_end:
            raise ValueError("window_start must not be after window_end")
        if (self.uncertainty_low is None) != (self.uncertainty_high is None):
            raise ValueError("uncertainty bounds must be supplied together")
        if self.uncertainty_low is not None and self.uncertainty_high is not None:
            if self.uncertainty_low > self.uncertainty_high:
                raise ValueError("uncertainty_low must not exceed uncertainty_high")
            if self.value is None:
                raise ValueError("missing measurements cannot carry numeric uncertainty bounds")
            if not self.uncertainty_low <= self.value <= self.uncertainty_high:
                raise ValueError("measurement value must lie within its uncertainty range")
        if len(set(self.contributing_event_keys)) != len(self.contributing_event_keys):
            raise ValueError("contributing_event_keys must be unique")
        if len(set(self.contributing_fact_refs)) != len(self.contributing_fact_refs):
            raise ValueError("contributing_fact_refs must be unique")
        if len(set(self.reason_codes)) != len(self.reason_codes):
            raise ValueError("reason_codes must be unique")
        unknown_reasons = set(self.reason_codes) - _ASSESSMENT_REASON_CODE_SET
        if unknown_reasons:
            raise ValueError(f"unknown assessment reason code(s): {sorted(unknown_reasons)}")
        if self.dimension is AssessmentDimension.buying_readiness:
            if assessed and self.readiness_state not in {
                ReadinessState.none_observed,
                ReadinessState.signal,
                ReadinessState.active_consideration,
                ReadinessState.in_pipeline,
            }:
                raise ValueError("assessed buying_readiness requires an explicit assessed state")
            if not assessed and self.readiness_state is not None:
                raise ValueError("missing buying_readiness must not declare readiness_state")
        elif self.readiness_state is not None:
            raise ValueError("readiness_state is valid only for buying_readiness")
        if self.attribution in {Attribution.possible_path, Attribution.confirmed_direct} and (
            self.dimension is not AssessmentDimension.member_relationships
        ):
            raise ValueError("relationship attribution is valid only for member_relationships")
        if (
            self.dimension is AssessmentDimension.capacity
            and self.attribution is Attribution.company_or_fund
            and self.value is not None
            and self.value > 0.0
        ):
            raise ValueError("company_or_fund attribution cannot carry positive capacity")
        return self


class DimensionAssessment(BaseModel):
    """Deterministic display roll-up for one dimension."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dimension: AssessmentDimension
    state: AvailabilityState
    value: Normalized | None
    confidence: Normalized
    conflict_present: bool
    contributing_person_ids: tuple[PersonId, ...] = ()
    deduplicated_event_keys: tuple[str, ...] = ()
    measurements: tuple[DimensionMeasurement, ...] = ()

    @model_validator(mode="after")
    def _validate_rollup(self) -> DimensionAssessment:
        if (self.value is not None) != (self.state in ASSESSED_STATES):
            raise ValueError("dimension value must be present exactly for assessed states")
        if len(set(self.contributing_person_ids)) != len(self.contributing_person_ids):
            raise ValueError("contributing_person_ids must be unique")
        if len(set(self.deduplicated_event_keys)) != len(self.deduplicated_event_keys):
            raise ValueError("deduplicated_event_keys must be unique")
        if any(row.dimension is not self.dimension for row in self.measurements):
            raise ValueError("all measurements must match the assessed dimension")
        households = {row.household_id for row in self.measurements}
        if len(households) > 1:
            raise ValueError("dimension assessment cannot mix households")
        if self.measurements:
            expected_people = tuple(
                sorted(
                    {row.person_id for row in self.measurements if row.person_id is not None},
                    key=str,
                )
            )
            if self.contributing_person_ids != expected_people:
                raise ValueError("contributing_person_ids disagree with measurements")
            expected_events = tuple(
                sorted(
                    {
                        event_key
                        for row in self.measurements
                        for event_key in row.contributing_event_keys
                    }
                )
            )
            if self.deduplicated_event_keys != expected_events:
                raise ValueError("deduplicated_event_keys disagree with measurements")
            expected_conflict = any(
                row.state is AvailabilityState.conflicting for row in self.measurements
            )
            if self.conflict_present != expected_conflict:
                raise ValueError("conflict_present disagrees with measurements")
        return self


class ProvisionalWeights(BaseModel):
    """Versioned immutable provisional formula parameters."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: NonEmpty
    weights: Mapping[AssessmentDimension, Normalized]
    ranked_lane_min_assessed_weight: Normalized = 0.35
    ranked_lane_min_assessed_dimensions: int = Field(default=2, ge=1, le=5)
    conflicting_shrink: Normalized = 0.50
    possible_path_max: Normalized = 0.40
    family_proxy_max: Normalized = 0.40
    company_context_max: Normalized = 0.00
    kind: MeasurementKind = MeasurementKind.provisional_heuristic

    @field_validator("weights", mode="after")
    @classmethod
    def _freeze_weights(
        cls, value: Mapping[AssessmentDimension, float]
    ) -> Mapping[AssessmentDimension, float]:
        return MappingProxyType(dict(value))

    @field_serializer("weights")
    def _serialize_weights(self, value: Mapping[AssessmentDimension, float]) -> dict[str, float]:
        return {dimension.value: weight for dimension, weight in value.items()}

    @model_validator(mode="after")
    def _validate_formula(self) -> ProvisionalWeights:
        if set(self.weights) != set(AssessmentDimension):
            raise ValueError("weights must contain every assessment dimension exactly once")
        if any(not math.isfinite(weight) for weight in self.weights.values()):
            raise ValueError("weights must be finite")
        if self.weights[AssessmentDimension.buying_readiness] != 0.0:
            raise ValueError("buying_readiness weight must be zero")
        if self.company_context_max != 0.0:
            raise ValueError("company_context_max is fixed at zero")
        opportunity_total = math.fsum(
            weight
            for dimension, weight in self.weights.items()
            if dimension is not AssessmentDimension.buying_readiness
        )
        if not math.isclose(opportunity_total, 1.0, rel_tol=0.0, abs_tol=1e-12):
            raise ValueError("opportunity weights must total 1.0")
        # Preserve the validated coefficients exactly for immutable JSON replay.
        # Repeated float normalization can drift, and assigning a residual to a
        # zero weight can make it negative. Roll-ups bound rounding at [0, 1].
        return self


DEFAULT_PROVISIONAL_WEIGHTS = ProvisionalWeights(
    version="sixdim-provisional-1",
    weights={
        AssessmentDimension.capacity: 0.30,
        AssessmentDimension.engagement: 0.15,
        AssessmentDimension.use_case_fit: 0.25,
        AssessmentDimension.regional_attachment: 0.20,
        AssessmentDimension.member_relationships: 0.10,
        AssessmentDimension.buying_readiness: 0.00,
    },
)


class HouseholdAssessment(BaseModel):
    """Frozen household result; dimension maxima remain display-only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    weights_version: NonEmpty
    dimensions: tuple[DimensionAssessment, ...]
    opportunity_point: Point | None
    opportunity_driver_person_id: PersonId | None = None
    ranking_opportunity_point: Point | None = None
    ranking_driver_person_id: PersonId | None = None
    ranking_assessed_weight: Normalized = 0.0
    ranking_assessed_dimension_count: int = Field(default=0, ge=0, le=5)
    readiness_state: ReadinessState
    readiness_point: Point | None
    confidence: Normalized
    completeness: Normalized
    unavailable_share: Normalized
    assessed_weight: Normalized
    assessment_state: AssessmentState
    lane: Lane
    caps_applied: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    as_of: datetime | None = None

    @model_validator(mode="after")
    def _validate_result(self) -> HouseholdAssessment:
        dimension_names = [row.dimension for row in self.dimensions]
        if len(dimension_names) != 6 or set(dimension_names) != set(AssessmentDimension):
            raise ValueError("dimensions must contain each of the six dimensions exactly once")
        for row in self.dimensions:
            if any(
                measurement.household_id != self.household_id for measurement in row.measurements
            ):
                raise ValueError("dimension measurement household must match household assessment")
        unassessed = self.assessment_state is AssessmentState.unassessed
        if (self.opportunity_point is None) != unassessed:
            raise ValueError("opportunity_point is None exactly when assessment is unassessed")
        if self.ranking_opportunity_point is None:
            if self.ranking_driver_person_id is not None:
                raise ValueError("ranking driver requires a ranking opportunity point")
            if self.ranking_assessed_weight != 0.0 or self.ranking_assessed_dimension_count != 0:
                raise ValueError("absent ranking point requires zero ranking support")
        else:
            if self.opportunity_point is None:
                raise ValueError("ranking point requires a headline opportunity point")
            if self.ranking_opportunity_point > self.opportunity_point:
                raise ValueError("ranking point cannot exceed headline opportunity point")
            if self.ranking_assessed_weight <= 0.0 or self.ranking_assessed_dimension_count < 1:
                # Exact thresholds belong to the stamped weight version. The frozen household
                # shape stores that version rather than duplicating its policy. Aggregation
                # applies the supplied version's two gates; replay resolves the same version.
                raise ValueError("ranking point requires positive driver support")
        expected_lane = lane_for(
            self.opportunity_point,
            self.ranking_opportunity_point,
        )
        if self.lane is not expected_lane:
            raise ValueError("lane disagrees with headline and ranking opportunity points")
        if self.readiness_state in {ReadinessState.unknown, ReadinessState.unavailable}:
            if self.readiness_point is not None:
                raise ValueError("missing readiness states cannot carry a point")
        elif self.readiness_point is None:
            raise ValueError("assessed readiness states require an intra-state point")
        if len(set(self.caps_applied)) != len(self.caps_applied):
            raise ValueError("caps_applied must be unique")
        if len(set(self.reason_codes)) != len(self.reason_codes):
            raise ValueError("reason_codes must be unique")
        unknown_reasons = set(self.reason_codes) - _ASSESSMENT_REASON_CODE_SET
        if unknown_reasons:
            raise ValueError(f"unknown assessment reason code(s): {sorted(unknown_reasons)}")
        return self


class FutureEventField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: NonEmpty
    dimension: AssessmentDimension
    source: Annotated[str, Field(pattern="^(patron_crm|retail|access)$")]
    unit: NonEmpty
    note: NonEmpty
    owner: str = "#623"

    @field_validator("owner")
    @classmethod
    def _fixed_owner(cls, value: str) -> str:
        if value != "#623":
            raise ValueError("future behavioral fields are owned by #623")
        return value


FUTURE_BEHAVIORAL_FIELDS = (
    FutureEventField(
        name="visits_per_season",
        dimension=AssessmentDimension.engagement,
        source="access",
        unit="count/person/season",
        note="Deduplicate scans into visits; require season coverage.",
    ),
    FutureEventField(
        name="spend_per_visit",
        dimension=AssessmentDimension.engagement,
        source="retail",
        unit="currency/person/visit",
        note="Net refunds and reversals; normalize after identity attribution.",
    ),
    FutureEventField(
        name="spend_per_person",
        dimension=AssessmentDimension.engagement,
        source="retail",
        unit="currency/person/season",
        note="Allocate only by supported party attribution; no group-total inflation.",
    ),
    FutureEventField(
        name="household_participation_share",
        dimension=AssessmentDimension.engagement,
        source="patron_crm",
        unit="fraction/household/season",
        note="Disclose represented-person coverage for the household denominator.",
    ),
    FutureEventField(
        name="seasonal_opportunity_index",
        dimension=AssessmentDimension.use_case_fit,
        source="patron_crm",
        unit="0-1/season",
        note="Admit only after recorded evaluation as provisional or fitted.",
    ),
    FutureEventField(
        name="returns_refunds_count",
        dimension=AssessmentDimension.engagement,
        source="retail",
        unit="count/person/window",
        note="Qualification input; never a negative opportunity feature by itself.",
    ),
    FutureEventField(
        name="pipeline_stage_change",
        dimension=AssessmentDimension.buying_readiness,
        source="patron_crm",
        unit="ordinal event",
        note="Open or closed stage and effective time are required.",
    ),
    FutureEventField(
        name="inquiry_event",
        dimension=AssessmentDimension.buying_readiness,
        source="patron_crm",
        unit="event",
        note="Deduplicate by source event id and map only qualified inquiry kinds.",
    ),
    FutureEventField(
        name="tour_event",
        dimension=AssessmentDimension.buying_readiness,
        source="patron_crm",
        unit="event",
        note="Cancellation removes an open scheduled-tour state.",
    ),
    FutureEventField(
        name="copresence_scan_days",
        dimension=AssessmentDimension.member_relationships,
        source="access",
        unit="distinct days/pair/window",
        note="Possible path until the personal relationship is independently confirmed.",
    ),
)


_STATE_PRECEDENCE = {
    state: rank
    for rank, state in enumerate(
        reversed(
            (
                AvailabilityState.observed,
                AvailabilityState.sparse_positive,
                AvailabilityState.conflicting,
                AvailabilityState.confirmed_low,
                AvailabilityState.unknown,
                AvailabilityState.unavailable,
            )
        )
    )
}


def _measurement_sort_key(row: DimensionMeasurement) -> str:
    """Full semantic identity for deterministic exact-row deduplication."""
    return row.model_dump_json()


def _deduplicate_measurements(
    measurements: Iterable[DimensionMeasurement],
) -> tuple[DimensionMeasurement, ...]:
    """Drop exact rows while retaining distinct qualifications of a shared event.

    Event keys themselves are deduplicated on output. Keeping distinct rows ensures a
    contradiction, higher confidence, or stronger explicit readiness state cannot vanish
    merely because two producers cite the same event.
    """
    kept: list[DimensionMeasurement] = []
    seen_rows: set[str] = set()
    for row in sorted(measurements, key=_measurement_sort_key):
        row_key = _measurement_sort_key(row)
        if row_key in seen_rows:
            continue
        kept.append(row)
        seen_rows.add(row_key)
    return tuple(kept)


def _rollup_dimension(
    measurements: Sequence[DimensionMeasurement],
    *,
    require_one_candidate: bool,
    weights: ProvisionalWeights = DEFAULT_PROVISIONAL_WEIGHTS,
) -> DimensionAssessment:
    if not measurements:
        raise ValueError("assess_dimension requires at least one measurement")
    households = {row.household_id for row in measurements}
    dimensions = {row.dimension for row in measurements}
    if len(households) != 1:
        raise ValueError("dimension measurements must belong to one household")
    if len(dimensions) != 1:
        raise ValueError("dimension measurements must belong to one dimension")
    if require_one_candidate:
        candidate_people = {row.person_id for row in measurements if row.person_id is not None}
        if len(candidate_people) > 1:
            raise ValueError("dimension measurements must belong to one candidate")
    for row in measurements:
        if (
            row.attribution is Attribution.family_proxy
            and row.value is not None
            and row.value > weights.family_proxy_max
        ):
            raise ValueError("family_proxy measurement exceeds the weight-set context cap")
        if (
            row.attribution is Attribution.company_or_fund
            and row.value is not None
            and row.value > weights.company_context_max
        ):
            raise ValueError("company_or_fund measurement exceeds the weight-set context cap")
        if (
            row.dimension is AssessmentDimension.member_relationships
            and row.attribution is Attribution.possible_path
            and row.value is not None
            and row.value > weights.possible_path_max
        ):
            raise ValueError("possible_path relationship exceeds the weight-set cap")

    rows = _deduplicate_measurements(measurements)
    conflict = any(row.state is AvailabilityState.conflicting for row in rows)
    assessed_rows = [row for row in rows if row.state in ASSESSED_STATES]
    if assessed_rows:
        selected = max(
            assessed_rows,
            key=lambda row: (
                -1.0 if row.value is None else row.value,
                row.confidence,
                _STATE_PRECEDENCE[row.state],
                _measurement_sort_key(row),
            ),
        )
        assert selected.value is not None
        state = (
            AvailabilityState.conflicting
            if conflict
            else max((row.state for row in assessed_rows), key=_STATE_PRECEDENCE.__getitem__)
        )
        value = selected.value * (weights.conflicting_shrink if conflict else 1)
        confidence = max(row.confidence for row in assessed_rows)
    else:
        state = max((row.state for row in rows), key=_STATE_PRECEDENCE.__getitem__)
        value = None
        confidence = 0.0
    contributing_people = tuple(
        sorted({row.person_id for row in rows if row.person_id is not None}, key=str)
    )
    events = tuple(sorted({key for row in rows for key in row.contributing_event_keys}))
    return DimensionAssessment(
        dimension=next(iter(dimensions)),
        state=state,
        value=value,
        confidence=confidence,
        conflict_present=conflict,
        contributing_person_ids=contributing_people,
        deduplicated_event_keys=events,
        measurements=rows,
    )


def assess_dimension(
    measurements: Sequence[DimensionMeasurement],
    *,
    weights: ProvisionalWeights = DEFAULT_PROVISIONAL_WEIGHTS,
) -> DimensionAssessment:
    """Assess one dimension for one person or the joint-only candidate."""
    return _rollup_dimension(measurements, require_one_candidate=True, weights=weights)


def _is_context_only(row: DimensionMeasurement) -> bool:
    if row.attribution in {
        Attribution.company_or_fund,
        Attribution.family_proxy,
    }:
        return True
    producer_key = row.producer.rsplit(".", 1)[-1].replace("-", "_")
    return producer_key in {"public_profile_prominence", "public_profile_prominence_slot"}


def _opportunity_dimensions(
    dimensions: Sequence[DimensionAssessment],
    *,
    weights: ProvisionalWeights = DEFAULT_PROVISIONAL_WEIGHTS,
) -> tuple[DimensionAssessment, ...]:
    eligible: list[DimensionAssessment] = []
    for row in dimensions:
        if (
            row.dimension is AssessmentDimension.buying_readiness
            or row.state not in ASSESSED_STATES
            or row.value is None
        ):
            continue
        if not row.measurements:
            eligible.append(row)
            continue
        scoring_measurements = tuple(
            measurement
            for measurement in row.measurements
            if measurement.state in ASSESSED_STATES and not _is_context_only(measurement)
        )
        if scoring_measurements:
            eligible.append(
                _rollup_dimension(
                    scoring_measurements,
                    require_one_candidate=False,
                    weights=weights,
                )
            )
    return tuple(eligible)


def _validate_opportunity_candidate(dimensions: Sequence[DimensionAssessment]) -> None:
    names = [row.dimension for row in dimensions]
    if len(names) != len(set(names)):
        raise ValueError("opportunity candidate cannot contain duplicate dimensions")
    households = {
        measurement.household_id for row in dimensions for measurement in row.measurements
    }
    if len(households) > 1:
        raise ValueError("opportunity candidate cannot mix households")
    people = {person_id for row in dimensions for person_id in row.contributing_person_ids} | {
        measurement.person_id
        for row in dimensions
        for measurement in row.measurements
        if measurement.person_id is not None
    }
    if len(people) > 1:
        raise ValueError("opportunity candidate cannot mix person profiles")


def opportunity(
    dimensions: Sequence[DimensionAssessment],
    *,
    weights: ProvisionalWeights = DEFAULT_PROVISIONAL_WEIGHTS,
) -> float | None:
    """Return a 0-100 missing-aware opportunity point for one candidate."""
    _validate_opportunity_candidate(dimensions)
    assessed = _opportunity_dimensions(dimensions, weights=weights)
    denominator = math.fsum(weights.weights[row.dimension] for row in assessed)
    if denominator == 0.0:
        return None
    weighted_values: list[float] = []
    for row in assessed:
        assert row.value is not None
        weighted_values.append(weights.weights[row.dimension] * row.value)
    numerator = math.fsum(weighted_values)
    return min(100.0, 100.0 * numerator / denominator)


def readiness(
    measurements: Sequence[DimensionMeasurement],
) -> tuple[ReadinessState, float | None]:
    """Select explicit readiness ordinal and its 0-100 intra-state point."""
    if any(row.dimension is not AssessmentDimension.buying_readiness for row in measurements):
        raise ValueError("readiness accepts only buying_readiness measurements")
    if not measurements:
        return ReadinessState.unknown, None
    assessed = [
        row for row in _deduplicate_measurements(measurements) if row.state in ASSESSED_STATES
    ]
    if assessed:
        selected_state = max(
            (row.readiness_state for row in assessed if row.readiness_state is not None),
            key=READINESS_RANK.__getitem__,
        )
        selected_point = max(
            100.0 * float(row.value)
            for row in assessed
            if row.readiness_state is selected_state and row.value is not None
        )
        return selected_state, selected_point
    state = (
        ReadinessState.unknown
        if any(row.state is AvailabilityState.unknown for row in measurements)
        else ReadinessState.unavailable
    )
    return state, None


def lane_for(
    opportunity_point: float | None,
    ranking_opportunity_point: float | None,
) -> Lane:
    if opportunity_point is None:
        return Lane.unassessed
    if ranking_opportunity_point is not None:
        return Lane.ranked
    return Lane.thin_evidence


class _Candidate:
    def __init__(
        self,
        person_id: PersonId | None,
        measurements: tuple[DimensionMeasurement, ...],
        weights: ProvisionalWeights,
    ) -> None:
        self.person_id = person_id
        self.measurements = measurements
        self.dimensions = tuple(
            _candidate_dimension(dimension, measurements, weights=weights)
            for dimension in AssessmentDimension
        )
        assessed = _opportunity_dimensions(self.dimensions, weights=weights)
        self.point = opportunity(self.dimensions, weights=weights)
        self.assessed_weight = min(
            1.0, math.fsum(weights.weights[row.dimension] for row in assessed)
        )
        self.assessed_count = len(assessed)
        self.completeness = self.assessed_weight
        self.confidence = min(
            1.0,
            math.fsum(weights.weights[row.dimension] * row.confidence for row in assessed),
        )
        unavailable_weight = math.fsum(
            weights.weights[row.dimension]
            for row in self.dimensions
            if row.dimension is not AssessmentDimension.buying_readiness
            and row.state is AvailabilityState.unavailable
        )
        self.unavailable_share = min(1.0, unavailable_weight)
        self.readiness_state, self.readiness_point = readiness(
            [row for row in measurements if row.dimension is AssessmentDimension.buying_readiness]
        )
        self.ranked = (
            self.point is not None
            and self.assessed_weight >= weights.ranked_lane_min_assessed_weight
            and self.assessed_count >= weights.ranked_lane_min_assessed_dimensions
        )
        self.fully_assessed = self.point is not None and all(
            row.state in ASSESSED_STATES or row.state is AvailabilityState.unavailable
            for row in self.dimensions
            if row.dimension is not AssessmentDimension.buying_readiness
        )

    def point_order_key(self) -> tuple[float, float, float, bool, str]:
        return (
            1.0 if self.point is None else -self.point,
            -self.confidence,
            -self.completeness,
            self.person_id is None,
            "" if self.person_id is None else str(self.person_id),
        )

    def readiness_order_key(self) -> tuple[int, float, float, float, bool, str]:
        return (
            -READINESS_RANK[self.readiness_state],
            1.0 if self.readiness_point is None else -self.readiness_point,
            -self.confidence,
            -self.completeness,
            self.person_id is None,
            "" if self.person_id is None else str(self.person_id),
        )


def _candidate_dimension(
    dimension: AssessmentDimension,
    measurements: tuple[DimensionMeasurement, ...],
    *,
    weights: ProvisionalWeights = DEFAULT_PROVISIONAL_WEIGHTS,
) -> DimensionAssessment:
    rows = [row for row in measurements if row.dimension is dimension]
    if rows:
        return _rollup_dimension(rows, require_one_candidate=False, weights=weights)
    return DimensionAssessment(
        dimension=dimension,
        state=AvailabilityState.unknown,
        value=None,
        confidence=0.0,
        conflict_present=False,
    )


def _validate_groups(
    household_id: HouseholdId,
    per_person: Sequence[Sequence[DimensionMeasurement]],
) -> tuple[dict[PersonId, tuple[DimensionMeasurement, ...]], tuple[DimensionMeasurement, ...]]:
    people: dict[PersonId, tuple[DimensionMeasurement, ...]] = {}
    joint: tuple[DimensionMeasurement, ...] = ()
    joint_seen = False
    for group in per_person:
        rows = tuple(group)
        if not rows:
            raise ValueError("assessment groups cannot be empty")
        if any(row.household_id != household_id for row in rows):
            raise ValueError("measurement household_id disagrees with supplied household")
        person_ids = {row.person_id for row in rows}
        if len(person_ids) != 1:
            raise ValueError("assessment group cannot mix person identifiers")
        person_id = next(iter(person_ids))
        if person_id is None:
            if joint_seen:
                raise ValueError("duplicate household_joint groups are not allowed")
            if any(row.attribution is not Attribution.household_joint for row in rows):
                raise ValueError("null-person group must contain only household_joint rows")
            joint = _deduplicate_measurements(rows)
            joint_seen = True
        else:
            if person_id in people:
                raise ValueError("duplicate person assessment groups are not allowed")
            if any(row.attribution is Attribution.household_joint for row in rows):
                raise ValueError("person group cannot contain household_joint rows")
            people[person_id] = _deduplicate_measurements(rows)
    return people, joint


def _display_dimension(
    dimension: AssessmentDimension,
    candidates: Sequence[_Candidate],
) -> DimensionAssessment:
    candidate_rows = [
        candidate.dimensions[list(AssessmentDimension).index(dimension)] for candidate in candidates
    ]
    assessed = [row for row in candidate_rows if row.state in ASSESSED_STATES]
    all_measurements = _deduplicate_measurements(
        measurement for row in candidate_rows for measurement in row.measurements
    )
    if assessed:
        values = [row.value for row in assessed if row.value is not None]
        value = max(values)
        state = max((row.state for row in assessed), key=_STATE_PRECEDENCE.__getitem__)
        confidence = max(row.confidence for row in assessed)
    else:
        value = None
        state = max((row.state for row in candidate_rows), key=_STATE_PRECEDENCE.__getitem__)
        confidence = 0.0
    return DimensionAssessment(
        dimension=dimension,
        state=state,
        value=value,
        confidence=confidence,
        conflict_present=any(row.conflict_present for row in candidate_rows),
        contributing_person_ids=tuple(
            sorted(
                {person_id for row in candidate_rows for person_id in row.contributing_person_ids},
                key=str,
            )
        ),
        deduplicated_event_keys=tuple(
            sorted(
                {event_key for row in candidate_rows for event_key in row.deduplicated_event_keys}
            )
        ),
        measurements=all_measurements,
    )


def _automatic_reasons(
    dimensions: Sequence[DimensionAssessment],
    lane: Lane,
    readiness_state: ReadinessState,
) -> set[str]:
    reasons = {
        reason
        for dimension in dimensions
        for measurement in dimension.measurements
        for reason in measurement.reason_codes
    }
    by_dimension = {row.dimension: row for row in dimensions}
    if by_dimension[AssessmentDimension.capacity].state not in ASSESSED_STATES:
        reasons.add("capacity_unassessed")
    engagement = by_dimension[AssessmentDimension.engagement].state
    if engagement is AvailabilityState.unavailable:
        reasons.add("engagement_unavailable")
    elif engagement is AvailabilityState.unknown:
        reasons.add("engagement_unknown")
    elif engagement is AvailabilityState.confirmed_low:
        reasons.add("engagement_low_observed")
    if any(row.conflict_present for row in dimensions):
        reasons.add("dimension_conflict")
    if lane is Lane.thin_evidence:
        reasons.add("thin_evidence_lane")
    elif lane is Lane.unassessed:
        reasons.add("unassessed")
    readiness_reason = {
        ReadinessState.none_observed: "readiness_none_observed",
        ReadinessState.signal: "readiness_signal",
        ReadinessState.active_consideration: "readiness_active",
        ReadinessState.in_pipeline: "readiness_in_pipeline",
    }.get(readiness_state)
    if readiness_reason:
        reasons.add(readiness_reason)
    all_measurements = [item for row in dimensions for item in row.measurements]
    if any(row.attribution is Attribution.possible_path for row in all_measurements):
        reasons.add("possible_introduction_path")
    if any(row.attribution is Attribution.confirmed_direct for row in all_measurements):
        reasons.add("relationship_confirmed")
    if any(row.attribution is Attribution.family_proxy for row in all_measurements):
        reasons.add("family_proxy_context")
    if any(row.attribution is Attribution.company_or_fund for row in all_measurements):
        reasons.add("company_scale_context_only")
    return reasons


def aggregate_household_assessment(
    household_id: HouseholdId,
    per_person: Sequence[Sequence[DimensionMeasurement]],
    *,
    weights: ProvisionalWeights = DEFAULT_PROVISIONAL_WEIGHTS,
    caps: Sequence[str] = (),
) -> HouseholdAssessment:
    """Build a deterministic max/OR household assessment without using a clock."""
    people, joint = _validate_groups(household_id, per_person)
    candidates = [
        _Candidate(person_id, tuple((*rows, *joint)), weights)
        for person_id, rows in sorted(people.items(), key=lambda item: str(item[0]))
    ]
    if joint:
        candidates.append(_Candidate(None, joint, weights))
    if not candidates:
        candidates.append(_Candidate(None, (), weights))

    headline = min(candidates, key=_Candidate.point_order_key)
    ranked_candidates = [candidate for candidate in candidates if candidate.ranked]
    ranking = min(ranked_candidates, key=_Candidate.point_order_key) if ranked_candidates else None
    readiness_driver = min(candidates, key=_Candidate.readiness_order_key)
    all_rows = _deduplicate_measurements(row for group in per_person for row in group)
    display_dimensions = tuple(
        _display_dimension(dimension, candidates) for dimension in AssessmentDimension
    )
    headline_point = headline.point
    ranking_point = None if ranking is None else ranking.point
    lane = lane_for(headline_point, ranking_point)
    if headline_point is None:
        assessment_state = AssessmentState.unassessed
    elif any(candidate.fully_assessed for candidate in candidates):
        assessment_state = AssessmentState.assessed
    else:
        assessment_state = AssessmentState.partial
    reasons = _automatic_reasons(display_dimensions, lane, readiness_driver.readiness_state)
    all_as_of = [row.as_of for row in all_rows if row.as_of is not None]
    return HouseholdAssessment(
        household_id=household_id,
        weights_version=weights.version,
        dimensions=display_dimensions,
        opportunity_point=headline_point,
        opportunity_driver_person_id=headline.person_id if headline_point is not None else None,
        ranking_opportunity_point=ranking_point,
        ranking_driver_person_id=None if ranking is None else ranking.person_id,
        ranking_assessed_weight=0.0 if ranking is None else ranking.assessed_weight,
        ranking_assessed_dimension_count=0 if ranking is None else ranking.assessed_count,
        readiness_state=readiness_driver.readiness_state,
        readiness_point=readiness_driver.readiness_point,
        confidence=max(candidate.confidence for candidate in candidates),
        completeness=max(candidate.completeness for candidate in candidates),
        unavailable_share=max(candidate.unavailable_share for candidate in candidates),
        assessed_weight=max(candidate.assessed_weight for candidate in candidates),
        assessment_state=assessment_state,
        lane=lane,
        caps_applied=tuple(sorted(set(caps))),
        reason_codes=tuple(sorted(reasons)),
        as_of=max(all_as_of, key=_datetime_order_key) if all_as_of else None,
    )


def _datetime_order_key(value: datetime) -> datetime:
    """Compare mixed legacy naive/aware stamps deterministically, treating naive as UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


__all__ = [
    "ASSESSED_STATES",
    "ASSESSMENT_REASON_CODES",
    "DEFAULT_PROVISIONAL_WEIGHTS",
    "FUTURE_BEHAVIORAL_FIELDS",
    "READINESS_RANK",
    "AssessmentDimension",
    "AssessmentState",
    "Attribution",
    "AvailabilityState",
    "DimensionAssessment",
    "DimensionMeasurement",
    "FutureEventField",
    "HouseholdAssessment",
    "Lane",
    "MeasurementKind",
    "ProvisionalWeights",
    "ReadinessState",
    "aggregate_household_assessment",
    "assess_dimension",
    "lane_for",
    "opportunity",
    "readiness",
]
