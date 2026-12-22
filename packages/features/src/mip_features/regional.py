"""Regional feature producers for #618's C05 and C22 routes.

The regional projection remains the sole authority for regional-record filtering and
event identity.  This module only turns its already-grounded output into named
measurements: it never treats a relative or an unprofiled spouse as the subject.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from math import exp

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.person_profile import ProfileResearchPosture
from mip_contracts.regional import OWNERSHIP_SUBTYPES, RegionalTieBasis
from mip_contracts.regional_projection import (
    active_records,
    household_feature_records,
    profiles_grounded_by,
    regional_ties,
)

from .builder import BuilderInputs, DimensionMeasurement, Uncertainty

REGIONAL_PROPERTY_HOLDING_KEY = "regional_property_holding"
REGIONAL_EMBEDDEDNESS_KEY = "regional_embeddedness"
REGIONAL_PRESENCE_CURRENT_KEY = "regional_presence_current"
REGIONAL_FEATURE_KEYS = (
    REGIONAL_PROPERTY_HOLDING_KEY,
    REGIONAL_EMBEDDEDNESS_KEY,
    REGIONAL_PRESENCE_CURRENT_KEY,
)
_BUILDER_IDS = {
    REGIONAL_PROPERTY_HOLDING_KEY: "mip_features.regional.REGIONAL_PROPERTY_HOLDING",
    REGIONAL_EMBEDDEDNESS_KEY: "mip_features.regional.REGIONAL_EMBEDDEDNESS",
    REGIONAL_PRESENCE_CURRENT_KEY: "mip_features.regional.REGIONAL_PRESENCE_CURRENT",
}


@dataclass(frozen=True)
class RegionalEmbeddednessSaturation:
    """A versioned, feature-local curve for C22's distinct-event breadth.

    The #601/#596 roll-up contract consumes already-normalized measurements and currently
    has no feature-local saturation parameter.  Keeping this curve at the S9 producer
    boundary makes the persisted value safe for that contract and makes a changed curve a
    new feature version rather than a silent replay change.
    """

    version: int
    k: float

    def apply(self, distinct_event_count: int) -> float:
        if distinct_event_count < 0:
            raise ValueError("distinct_event_count must not be negative")
        return 1.0 - exp(-distinct_event_count / self.k)


#: C22's provisional v1 curve.  ``k=1`` matches the existing provisional
#: within-dimension convention: one distinct event reaches 63%, with diminishing returns
#: thereafter.  Future calibration must introduce a new version, never alter this value.
REGIONAL_EMBEDDEDNESS_SATURATION = RegionalEmbeddednessSaturation(version=1, k=1.0)


def _records_for_confirmed_profiles(inputs: BuilderInputs) -> tuple[EvidenceRecord, ...]:
    """Keep household records and records attached to a confirmed profile only."""

    confirmed = {
        profile.person_id
        for profile in inputs.profiles
        if profile.research_posture is not ProfileResearchPosture.ambiguous
    }
    return tuple(
        record
        for record in household_feature_records(active_records(inputs.records))
        if record.person_id is None or record.person_id in confirmed
    )


def _interval(records: Iterable[EvidenceRecord]) -> tuple[date | None, date | None]:
    dates = tuple(record.source_date for record in records if record.source_date is not None)
    return (min(dates), max(dates)) if dates else (None, None)


def _unavailable(
    inputs: BuilderInputs,
    *,
    key: str,
    unit: MeasurementUnit,
    attribution: Attribution,
    person_id: str | None,
    availability: MeasurementAvailability,
    explanation: str,
) -> DimensionMeasurement:
    return DimensionMeasurement(
        household_id=inputs.household_id,
        person_id=person_id,
        feature_key=key,
        feature_version=1,
        dimension=AssessmentDimension.regional_attachment,
        unit=unit,
        attribution=attribution,
        availability=availability,
        status=(
            MeasurementKind.provisional_heuristic
            if key == REGIONAL_EMBEDDEDNESS_KEY
            else MeasurementKind.descriptive
        ),
        as_of=inputs.as_of,
        uncertainty=Uncertainty(confidence=0.0, basis=availability.value),
        builder_id=_BUILDER_IDS[key],
        admission_decision_ref=_decision_ref(key),
        explanation=explanation,
    )


def _decision_ref(key: str) -> str:
    return {
        REGIONAL_PROPERTY_HOLDING_KEY: (
            "LOG.md:2026-09-09:#618:regional-property-tie-from-joint-instrument"
        ),
        REGIONAL_EMBEDDEDNESS_KEY: "LOG.md:2026-09-09:#618:regional-embeddedness-breadth",
        REGIONAL_PRESENCE_CURRENT_KEY: "LOG.md:2026-09-09:#618:regional-presence-current",
    }[key]


class RegionalBuilder:
    """Produce named regional context without reopening family or spouse attribution."""

    builder_id = "mip_features.regional.REGIONAL_BUILDER"
    feature_keys = REGIONAL_FEATURE_KEYS
    dimension = AssessmentDimension.regional_attachment

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        rows = _records_for_confirmed_profiles(inputs)
        property_rows = self._property_measurements(inputs, rows)
        if not any(
            profile.research_posture is not ProfileResearchPosture.ambiguous
            for profile in inputs.profiles
        ):
            return (
                *property_rows,
                _unavailable(
                    inputs,
                    key=REGIONAL_EMBEDDEDNESS_KEY,
                    unit=MeasurementUnit.item_count,
                    attribution=Attribution.household_joint,
                    person_id=None,
                    availability=MeasurementAvailability.unavailable_identity_unconfirmed,
                    explanation="No confirmed profile is available for regional embeddedness.",
                ),
                _unavailable(
                    inputs,
                    key=REGIONAL_PRESENCE_CURRENT_KEY,
                    unit=MeasurementUnit.boolean,
                    attribution=Attribution.household_joint,
                    person_id=None,
                    availability=MeasurementAvailability.unavailable_identity_unconfirmed,
                    explanation="No confirmed profile is available for regional presence.",
                ),
            )
        return (
            *property_rows,
            self._embeddedness_measurement(inputs, rows),
            self._presence_measurement(inputs, rows),
        )

    def _property_measurements(
        self, inputs: BuilderInputs, rows: tuple[EvidenceRecord, ...]
    ) -> tuple[DimensionMeasurement, ...]:
        names = {profile.person_id: profile.display_name for profile in inputs.profiles}
        entries = regional_ties(rows)
        result: list[DimensionMeasurement] = []
        for profile in inputs.profiles:
            if profile.research_posture is ProfileResearchPosture.ambiguous:
                result.append(
                    _unavailable(
                        inputs,
                        key=REGIONAL_PROPERTY_HOLDING_KEY,
                        unit=MeasurementUnit.item_count,
                        attribution=Attribution.personal,
                        person_id=str(profile.person_id),
                        availability=MeasurementAvailability.unavailable_identity_unconfirmed,
                        explanation="Identity is ambiguous, so regional property is unavailable.",
                    )
                )
                continue
            grounded: list[EvidenceRecord] = []
            events: list[str] = []
            for entry in entries:
                if (
                    entry.is_contradicted
                    or not entry.in_target_region
                    or entry.subtype not in OWNERSHIP_SUBTYPES
                    or entry.tie_basis
                    not in {RegionalTieBasis.public_instrument, RegionalTieBasis.first_party}
                ):
                    continue
                if any(
                    profile.person_id in profiles_grounded_by(record, names)
                    for record in entry.records
                ):
                    events.append(entry.event_key)
                    grounded.extend(entry.records)
            if not events:
                result.append(
                    _unavailable(
                        inputs,
                        key=REGIONAL_PROPERTY_HOLDING_KEY,
                        unit=MeasurementUnit.item_count,
                        attribution=Attribution.personal,
                        person_id=str(profile.person_id),
                        availability=MeasurementAvailability.unavailable_no_source,
                        explanation="No in-target title instrument names this profile as a holder.",
                    )
                )
                continue
            start, end = _interval(grounded)
            result.append(
                DimensionMeasurement(
                    household_id=inputs.household_id,
                    person_id=str(profile.person_id),
                    feature_key=REGIONAL_PROPERTY_HOLDING_KEY,
                    feature_version=1,
                    dimension=self.dimension,
                    unit=MeasurementUnit.item_count,
                    value=float(len(events)),
                    attribution=Attribution.personal,
                    source_interval_start=start,
                    source_interval_end=end,
                    as_of=inputs.as_of,
                    uncertainty=Uncertainty(
                        0.9, "Distinct in-target title instruments naming holder."
                    ),
                    availability=MeasurementAvailability.available,
                    contributing_event_ids=tuple(events),
                    contributing_record_ids=tuple(
                        dict.fromkeys(str(row.record_id) for row in grounded)
                    ),
                    status=MeasurementKind.descriptive,
                    admission_decision_ref=_decision_ref(REGIONAL_PROPERTY_HOLDING_KEY),
                    builder_id=_BUILDER_IDS[REGIONAL_PROPERTY_HOLDING_KEY],
                    explanation="Sourced in-target title instruments name this profile as a holder.",
                )
            )
        return tuple(result)

    def _embeddedness_measurement(
        self, inputs: BuilderInputs, rows: tuple[EvidenceRecord, ...]
    ) -> DimensionMeasurement:
        entries = tuple(
            entry
            for entry in regional_ties(rows)
            if entry.in_target_region and not entry.is_contradicted
        )
        if not entries:
            return _unavailable(
                inputs,
                key=REGIONAL_EMBEDDEDNESS_KEY,
                unit=MeasurementUnit.item_count,
                attribution=Attribution.household_joint,
                person_id=None,
                availability=MeasurementAvailability.unavailable_no_source,
                explanation="No sourced in-target subject or household regional event is available.",
            )
        records = tuple(record for entry in entries for record in entry.records)
        start, end = _interval(records)
        saturated_value = REGIONAL_EMBEDDEDNESS_SATURATION.apply(len(entries))
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=None,
            feature_key=REGIONAL_EMBEDDEDNESS_KEY,
            feature_version=REGIONAL_EMBEDDEDNESS_SATURATION.version,
            dimension=self.dimension,
            unit=MeasurementUnit.item_count,
            value=saturated_value,
            attribution=Attribution.household_joint,
            source_interval_start=start,
            source_interval_end=end,
            as_of=inputs.as_of,
            uncertainty=Uncertainty(
                0.8,
                "Distinct in-target subject or household events; "
                f"regional embeddedness saturation v{REGIONAL_EMBEDDEDNESS_SATURATION.version}.",
            ),
            availability=MeasurementAvailability.available,
            contributing_event_ids=tuple(entry.event_key for entry in entries),
            contributing_record_ids=tuple(dict.fromkeys(str(row.record_id) for row in records)),
            status=MeasurementKind.provisional_heuristic,
            admission_decision_ref=_decision_ref(REGIONAL_EMBEDDEDNESS_KEY),
            builder_id=_BUILDER_IDS[REGIONAL_EMBEDDEDNESS_KEY],
            explanation=(
                "Distinct in-target subject or household regional events, normalized by "
                f"regional embeddedness saturation v{REGIONAL_EMBEDDEDNESS_SATURATION.version}."
            ),
        )

    def _presence_measurement(
        self, inputs: BuilderInputs, rows: tuple[EvidenceRecord, ...]
    ) -> DimensionMeasurement:
        entries = tuple(
            entry
            for entry in regional_ties(rows)
            if entry.in_target_region and not entry.is_contradicted
        )
        current = tuple(
            entry for entry in entries if entry.is_established_current(as_of=inputs.as_of)
        )
        if not current:
            return _unavailable(
                inputs,
                key=REGIONAL_PRESENCE_CURRENT_KEY,
                unit=MeasurementUnit.boolean,
                attribution=Attribution.household_joint,
                person_id=None,
                availability=MeasurementAvailability.unavailable_no_source,
                explanation="No established-current in-target regional presence is available.",
            )
        records = tuple(record for entry in current for record in entry.records)
        start, end = _interval(records)
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=None,
            feature_key=REGIONAL_PRESENCE_CURRENT_KEY,
            feature_version=1,
            dimension=self.dimension,
            unit=MeasurementUnit.boolean,
            value=1.0,
            attribution=Attribution.household_joint,
            source_interval_start=start,
            source_interval_end=end,
            as_of=inputs.as_of,
            uncertainty=Uncertainty(0.9, "At least one established-current in-target event."),
            availability=MeasurementAvailability.available,
            contributing_event_ids=tuple(entry.event_key for entry in current),
            contributing_record_ids=tuple(dict.fromkeys(str(row.record_id) for row in records)),
            status=MeasurementKind.descriptive,
            admission_decision_ref=_decision_ref(REGIONAL_PRESENCE_CURRENT_KEY),
            builder_id=_BUILDER_IDS[REGIONAL_PRESENCE_CURRENT_KEY],
            explanation="At least one sourced in-target regional event is established current.",
        )


@dataclass(frozen=True)
class _RegionalProducer:
    """One registry-facing route over the shared regional implementation."""

    builder_id: str
    feature_keys: tuple[str, ...]
    dimension: AssessmentDimension = AssessmentDimension.regional_attachment

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        return tuple(
            measurement
            for measurement in RegionalBuilder().build(inputs)
            if measurement.feature_key in self.feature_keys
        )


# Registry-facing producer objects.  C05 and C22 are the admitted routes; current
# presence remains descriptive context surfaced by the same implementation.
REGIONAL_PROPERTY_HOLDING = _RegionalProducer(
    _BUILDER_IDS[REGIONAL_PROPERTY_HOLDING_KEY],
    (REGIONAL_PROPERTY_HOLDING_KEY,),
)
REGIONAL_EMBEDDEDNESS = _RegionalProducer(
    _BUILDER_IDS[REGIONAL_EMBEDDEDNESS_KEY],
    (REGIONAL_EMBEDDEDNESS_KEY,),
)
REGIONAL_PRESENCE_CURRENT = _RegionalProducer(
    _BUILDER_IDS[REGIONAL_PRESENCE_CURRENT_KEY],
    (REGIONAL_PRESENCE_CURRENT_KEY,),
)


__all__ = [
    "REGIONAL_EMBEDDEDNESS",
    "REGIONAL_EMBEDDEDNESS_KEY",
    "REGIONAL_EMBEDDEDNESS_SATURATION",
    "REGIONAL_FEATURE_KEYS",
    "REGIONAL_PRESENCE_CURRENT_KEY",
    "REGIONAL_PRESENCE_CURRENT",
    "REGIONAL_PROPERTY_HOLDING",
    "REGIONAL_PROPERTY_HOLDING_KEY",
    "RegionalBuilder",
    "RegionalEmbeddednessSaturation",
]
