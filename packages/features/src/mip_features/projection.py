"""Lossless persistence and conservative #596 scoring projections for named features.

C17 monetary intervals intentionally have no scalar projection here.  They remain exact
minor-unit bands for the cohort-level assembler order.  Other features reach the scoring
contract only where their producer already declares a bounded scalar or an explicit count
cap; descriptive intervals such as age likewise remain context rather than becoming an
invented preference.
"""

from __future__ import annotations

from datetime import UTC, datetime, time

from mip_contracts.assessment import (
    AssessmentDimension,
    Attribution,
    AvailabilityState,
)
from mip_contracts.assessment import (
    DimensionMeasurement as ScoringMeasurement,
)
from mip_contracts.calibration import CANDIDATE_FEATURE_REGISTRY
from mip_contracts.features import (
    FeatureMeasurement,
    MeasurementAvailability,
    MeasurementUnit,
    feature_measurement_id,
)
from mip_contracts.ids import PersonId

from .builder import DimensionMeasurement

_CANDIDATE_BY_KEY = {
    row.measurement_key: row for row in CANDIDATE_FEATURE_REGISTRY if row.measurement_key
}

# These denominators are feature definitions, not learned weights.  Each matches the
# producer-side cap.  The relationship cap is the fixed #601 possible-path ceiling.
_COUNT_PROJECTIONS: dict[str, tuple[float, float, str]] = {
    "education_attendance": (3.0, 1.0, "distinct institutions; cap=3"),
    "family_regional_context": (3.0, 0.4, "distinct family events; context cap=0.4"),
    "lineage_succession_relevance": (2.0, 1.0, "distinct live lineage pairs; cap=2"),
    "possible_path_school_overlap": (3.0, 0.4, "distinct member pairs; cap=3; path cap=0.4"),
    "generalized_connection_path": (3.0, 0.4, "distinct member pairs; cap=3; path cap=0.4"),
    "regional_property_holding": (1.0, 1.0, "at least one named in-region holding"),
}


def persisted_measurement(row: DimensionMeasurement) -> FeatureMeasurement:
    """Copy a builder row into the append-only contract without dropping provenance."""

    candidate = _CANDIDATE_BY_KEY.get(row.feature_key)
    person_id = None if row.person_id is None else PersonId(row.person_id)
    return FeatureMeasurement(
        measurement_id=feature_measurement_id(
            row.household_id,
            person_id,
            row.feature_key,
            row.feature_version,
            row.as_of,
        ),
        household_id=row.household_id,
        person_id=person_id,
        feature_key=row.feature_key,
        feature_version=row.feature_version,
        dimension=row.dimension,
        attribution=row.attribution,
        availability=row.availability,
        unit=row.unit,
        value=row.value,
        band_low=row.band_low,
        band_high=row.band_high,
        currency=row.currency,
        status=row.status,
        admission_decision_ref=(
            row.admission_decision_ref
            if row.admission_decision_ref is not None
            else (None if candidate is None else candidate.admission_decision_ref)
        ),
        computed_as_of=row.as_of,
        source_interval_start=row.source_interval_start,
        source_interval_end=row.source_interval_end,
        uncertainty_confidence=row.uncertainty.confidence,
        uncertainty_basis=row.uncertainty.basis,
        contributing_event_ids=tuple(dict.fromkeys(row.contributing_event_ids)),
        contributing_record_ids=tuple(dict.fromkeys(row.contributing_record_ids)),
        builder_id=(
            row.builder_id
            if candidate is None or candidate.builder_id is None
            else candidate.builder_id
        ),
        explanation=row.explanation,
    )


def _bounded_value(row: FeatureMeasurement) -> tuple[float, str] | None:
    """Return only a declared bounded projection; bands and years never enter here."""

    if row.value is None:
        return None
    if row.unit in {MeasurementUnit.minor_units, MeasurementUnit.years}:
        return None
    if row.feature_key == "regional_embeddedness":
        return min(1.0, max(0.0, row.value)), "regional saturation v1"
    count = _COUNT_PROJECTIONS.get(row.feature_key)
    if count is not None:
        denominator, ceiling, label = count
        return min(ceiling, max(0.0, row.value) / denominator * ceiling), label
    # Sourced table ratios and explicit booleans are already on the assessment scale.
    if 0.0 <= row.value <= 1.0 and row.feature_key == "institution_characteristics":
        return row.value, "source-table bounded value"
    return None


def scoring_measurement(row: FeatureMeasurement) -> ScoringMeasurement | None:
    """Project one persisted row into #596, refusing any invented scalar.

    Unavailable measurements are always carried: they have no rank value, but preserve the
    difference between a missing producer and observed low engagement.  Contradicted rows
    cannot satisfy #601's assessed-value invariant without inventing a value, so they are
    represented as unavailable with the explicit conflict reason.
    """

    candidate = _CANDIDATE_BY_KEY.get(row.feature_key)
    producer = row.builder_id or (candidate.builder_id if candidate is not None else None)
    if producer is None:
        producer = f"mip_features.persisted.{row.feature_key}"
    as_of = datetime.combine(row.computed_as_of, time.min, tzinfo=UTC)
    units = row.unit.value if row.unit is not None else row.feature_key
    if row.availability is not MeasurementAvailability.available:
        reasons: tuple[str, ...] = ()
        if row.dimension is AssessmentDimension.engagement:
            reasons = ("engagement_unavailable",)
        elif row.availability is MeasurementAvailability.contradicted:
            reasons = ("dimension_conflict",)
        return ScoringMeasurement(
            dimension=row.dimension,
            person_id=row.person_id,
            household_id=row.household_id,
            state=AvailabilityState.unavailable,
            value=None,
            units=units,
            window_start=row.source_interval_start,
            window_end=row.source_interval_end,
            denominator=row.uncertainty_basis or row.availability.value,
            as_of=as_of,
            confidence=0.0,
            attribution=row.attribution,
            kind=row.status,
            producer=producer,
            producer_version=str(row.feature_version),
            contributing_event_keys=(),
            reason_codes=reasons,
        )

    projected = _bounded_value(row)
    if projected is None:
        return None
    value, denominator = projected
    reason_codes: tuple[str, ...] = ()
    if row.attribution is Attribution.family_proxy:
        reason_codes = ("family_proxy_context",)
    elif row.attribution is Attribution.company_or_fund:
        reason_codes = ("company_scale_context_only",)
    elif row.attribution is Attribution.possible_path:
        reason_codes = ("possible_introduction_path",)
    elif row.attribution is Attribution.confirmed_direct:
        reason_codes = ("relationship_confirmed",)
    return ScoringMeasurement(
        dimension=row.dimension,
        person_id=row.person_id,
        household_id=row.household_id,
        state=AvailabilityState.observed if value > 0.0 else AvailabilityState.confirmed_low,
        value=value,
        units=units,
        window_start=row.source_interval_start,
        window_end=row.source_interval_end,
        denominator=denominator,
        as_of=as_of,
        confidence=row.uncertainty_confidence,
        attribution=row.attribution,
        kind=row.status,
        producer=producer,
        producer_version=str(row.feature_version),
        contributing_event_keys=row.contributing_event_ids,
        reason_codes=reason_codes,
    )


__all__ = ["persisted_measurement", "scoring_measurement"]
