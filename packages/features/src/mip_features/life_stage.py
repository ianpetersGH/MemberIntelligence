"""Continuous, source-grounded life-stage context (C30).

This module deliberately measures a source statement about life stage; it does not turn
age into an eligibility rule.  In particular, it contains no threshold or band-driven
branch that could make one birthday change a member's treatment.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.birth_date import BirthDatePrecision, LifeStageRecordDetail, VerifiedBirthDate
from mip_contracts.evidence import EvidenceRecord, EvidenceTemporalStatus
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.person_profile import ProfileResearchPosture

from .builder import BuilderInputs, DimensionMeasurement, Uncertainty

_BAND = re.compile(r"^(?P<low>\d{1,3})s$")
_PRECISION_CONFIDENCE = {"exact": 0.95, "year": 0.75, "band": 0.5}
_DAYS_PER_YEAR = 365.2425


@dataclass(frozen=True)
class AgeObservation:
    """One already-grounded statement of a person's age at a stated date.

    ``years`` is continuous for an exact statement.  Coarser statements carry explicit
    ascending age bounds, preserving their source precision instead of quietly turning
    an interval into a point estimate.
    """

    person_id: str
    years: float
    as_of: date
    source_record_id: str
    precision: Literal["exact", "year", "band"]
    band_low: float | None = None
    band_high: float | None = None

    def interval_at(self, on: date) -> tuple[float, float]:
        """Return this statement's possible age interval at ``on``.

        A statement ages continuously between its source date and the requested as-of
        date.  ``band_high`` is the exclusive upper boundary in source terms; the feature
        persists it as an explanatory bound and never uses it as a decision threshold.
        """

        elapsed_years = (on - self.as_of).days / _DAYS_PER_YEAR
        low = (self.band_low if self.band_low is not None else self.years) + elapsed_years
        if self.band_high is not None:
            return low, self.band_high + elapsed_years
        width = {"exact": 0.0, "year": 1.0, "band": 10.0}[self.precision]
        return low, low + width


def _age_years_at(birth_boundary: date, *, as_of: date) -> float:
    return (as_of - birth_boundary).days / _DAYS_PER_YEAR


def _birth_date_upper_boundary(birth_date: date, precision: BirthDatePrecision) -> date:
    """Return the exclusive calendar end of #616's partial-date interval."""

    if precision is BirthDatePrecision.year:
        return date(birth_date.year + 1, 1, 1)
    if precision is BirthDatePrecision.month:
        return (date(birth_date.year, birth_date.month, 28) + timedelta(days=4)).replace(day=1)
    return birth_date


def _birth_date_observation(
    *,
    person_id: str,
    birth_date: date,
    precision: BirthDatePrecision,
    as_of: date,
    source_record_id: str,
) -> AgeObservation:
    """Turn #616's lower-bound encoding into an age interval without inventing a day.

    #616 represents ``YYYY`` as ``[YYYY-01-01, (YYYY + 1)-01-01)`` and ``YYYY-MM`` as
    the analogous calendar-month interval.  Age runs in the opposite direction from a
    birth date: the unobserved *upper* date boundary gives the younger (lower) age, and
    the stored lower boundary gives the older (upper) age.  Thus a partial birth date is
    represented as ``(age_at_upper_boundary, age_at_lower_boundary]``.
    """

    upper_boundary = _birth_date_upper_boundary(birth_date, precision)
    older_age = _age_years_at(birth_date, as_of=as_of)
    if precision is BirthDatePrecision.exact:
        return AgeObservation(
            person_id=person_id,
            years=older_age,
            as_of=as_of,
            source_record_id=source_record_id,
            precision="exact",
        )
    return AgeObservation(
        person_id=person_id,
        years=_age_years_at(upper_boundary, as_of=as_of),
        as_of=as_of,
        source_record_id=source_record_id,
        precision="year",
        band_low=_age_years_at(upper_boundary, as_of=as_of),
        band_high=older_age,
    )


def age_observation_from_verified_birth_date(
    birth_date: VerifiedBirthDate, *, as_of: date
) -> AgeObservation:
    """Adapt #616's verified birth-date contract without changing its ownership."""

    return _birth_date_observation(
        person_id=str(birth_date.person_id),
        birth_date=birth_date.birth_date,
        precision=birth_date.precision,
        as_of=as_of,
        source_record_id=birth_date.source_ref,
    )


def age_observation_from_band(
    person_id: str, age_band: str, *, as_of: date, source_record_id: str
) -> AgeObservation | None:
    """Adapt a precise operator decade band (``"30s"``) to an interval.

    Broad labels such as ``adult`` intentionally return ``None``: they do not state a
    bounded age interval and must not be sharpened by the feature layer.
    """

    match = _BAND.fullmatch(age_band.strip())
    if match is None:
        return None
    low = float(match.group("low"))
    return AgeObservation(
        person_id=person_id,
        years=low,
        as_of=as_of,
        source_record_id=source_record_id,
        precision="band",
        band_low=low,
        band_high=low + 10.0,
    )


def age_observations_from_records(
    records: tuple[EvidenceRecord, ...],
) -> tuple[AgeObservation, ...]:
    """Adapt typed #616 life-stage evidence; untyped or undated rows add no value."""

    observations: list[AgeObservation] = []
    for record in records:
        detail = record.detail
        if (
            detail is None
            or record.person_id is None
            or record.source_date is None
            or record.temporal_status is EvidenceTemporalStatus.contradicted
            or not isinstance(detail, LifeStageRecordDetail)
            or detail.age_years is None
        ):
            continue
        observations.append(
            AgeObservation(
                person_id=str(record.person_id),
                years=float(detail.age_years),
                as_of=detail.stated_as_of,
                source_record_id=str(record.record_id),
                precision=("exact" if detail.precision is BirthDatePrecision.exact else "year"),
            )
        )
    return tuple(observations)


def _deduplicated_observations(
    observations: tuple[AgeObservation, ...], *, as_of: date
) -> tuple[AgeObservation, ...]:
    """Keep one observation per source statement, preferring its newest rendition."""

    by_record: dict[str, AgeObservation] = {}
    for observation in observations:
        current = by_record.get(observation.source_record_id)
        if current is None or observation.as_of > current.as_of:
            by_record[observation.source_record_id] = observation
    return tuple(sorted(by_record.values(), key=lambda row: (row.as_of, row.source_record_id)))


def _contradict(observations: tuple[AgeObservation, ...], *, as_of: date) -> bool:
    """Whether statements disagree beyond the width of their coarser precision."""

    intervals = tuple(observation.interval_at(as_of) for observation in observations)
    for index, (left_low, left_high) in enumerate(intervals):
        for right_low, right_high in intervals[index + 1 :]:
            coarser_width = max(left_high - left_low, right_high - right_low)
            if abs((left_low + left_high) / 2 - (right_low + right_high) / 2) > coarser_width:
                return True
    return False


class LifeStageBuilder:
    """Emit a descriptive, continuous life-stage context for each confirmed profile."""

    builder_id = "mip_features.life_stage.LIFE_STAGE_CONTEXT"
    feature_keys = ("life_stage_context",)
    dimension = AssessmentDimension.use_case_fit

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        supplied = tuple(
            observation
            for observation in inputs.age_observations
            if isinstance(observation, AgeObservation)
        )
        observations = supplied + age_observations_from_records(inputs.records)
        by_person: dict[str, tuple[AgeObservation, ...]] = {}
        for observation in observations:
            by_person[observation.person_id] = by_person.get(observation.person_id, ()) + (
                observation,
            )
        return tuple(
            self._measurement(profile.person_id, profile.research_posture, by_person, inputs)
            for profile in inputs.profiles
        )

    def _measurement(
        self,
        person_id: str,
        posture: ProfileResearchPosture,
        by_person: dict[str, tuple[AgeObservation, ...]],
        inputs: BuilderInputs,
    ) -> DimensionMeasurement:
        if posture is ProfileResearchPosture.ambiguous:
            return self._unavailable(
                person_id,
                inputs,
                MeasurementAvailability.unavailable_identity_unconfirmed,
                "Identity is ambiguous, so life-stage context is unavailable.",
            )
        observations = _deduplicated_observations(
            by_person.get(str(person_id), ()), as_of=inputs.as_of
        )
        if not observations:
            return self._unavailable(
                person_id,
                inputs,
                MeasurementAvailability.unavailable_no_source,
                "No dated age or verified birth-date source is available.",
            )
        if _contradict(observations, as_of=inputs.as_of):
            return self._unavailable(
                person_id,
                inputs,
                MeasurementAvailability.contradicted,
                "Life-stage statements conflict beyond their recorded precision.",
                record_ids=tuple(row.source_record_id for row in observations),
            )
        latest = max(observations, key=lambda row: (row.as_of, row.source_record_id))
        low, high = latest.interval_at(inputs.as_of)
        # A coarser statement is evidence for an interval, not a fabricated point.
        value = low if latest.precision == "exact" else None
        measurement = DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=person_id,
            feature_key="life_stage_context",
            feature_version=1,
            dimension=self.dimension,
            unit=MeasurementUnit.years,
            value=value,
            band_low=low,
            band_high=high,
            attribution=Attribution.personal,
            as_of=inputs.as_of,
            uncertainty=Uncertainty(
                confidence=_PRECISION_CONFIDENCE[latest.precision],
                basis=f"{latest.precision} age statement; interval retained.",
            ),
            availability=MeasurementAvailability.available,
            contributing_record_ids=tuple(row.source_record_id for row in observations),
            status=MeasurementKind.descriptive,
            admission_decision_ref="LOG.md:2026-09-09:#618:age-or-life-stage-band",
            builder_id=self.builder_id,
            explanation="The named person's sourced life-stage statement provides context, not eligibility.",
        )
        return measurement

    def _unavailable(
        self,
        person_id: str,
        inputs: BuilderInputs,
        availability: MeasurementAvailability,
        explanation: str,
        *,
        record_ids: tuple[str, ...] = (),
    ) -> DimensionMeasurement:
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=person_id,
            feature_key="life_stage_context",
            feature_version=1,
            dimension=self.dimension,
            unit=MeasurementUnit.years,
            attribution=Attribution.personal,
            as_of=inputs.as_of,
            uncertainty=Uncertainty(confidence=0.0, basis=explanation),
            availability=availability,
            contributing_record_ids=record_ids,
            status=MeasurementKind.descriptive,
            admission_decision_ref="LOG.md:2026-09-09:#618:age-or-life-stage-band",
            builder_id=self.builder_id,
            explanation=explanation,
        )

    def explain(self, measurement: DimensionMeasurement) -> str:
        """Return display text; its interval is explanatory rather than a score boundary."""

        if measurement.availability is not MeasurementAvailability.available:
            return measurement.explanation
        return (
            f"Life-stage context is approximately {measurement.band_low:.1f} to "
            f"{measurement.band_high:.1f} years as of {measurement.as_of.isoformat()}."
        )


LIFE_STAGE_CONTEXT = LifeStageBuilder()


__all__ = [
    "AgeObservation",
    "LIFE_STAGE_CONTEXT",
    "LifeStageBuilder",
    "age_observation_from_band",
    "age_observation_from_verified_birth_date",
    "age_observations_from_records",
]
