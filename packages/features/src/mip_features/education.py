"""Sourced education measurements (C32/C33), scoped to each profiled adult."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.education import EducationRecordDetail, EducationRecordSubtype
from mip_contracts.education_projection import attendance_phrase, degree_phrase
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.person_profile import PersonProfile, ProfileResearchPosture

from .builder import BuilderInputs, DimensionMeasurement, Uncertainty

EDUCATION_ATTENDANCE = "education_attendance"
INSTITUTION_CHARACTERISTICS = "institution_characteristics"
_ATTENDANCE_DECISION = "LOG.md:2026-09-09:#618:education-attendance-record"
_CHARACTERISTICS_DECISION = "LOG.md:2026-09-09:#618:school-prestige"


class InstitutionCharacteristic(BaseModel):
    """One independently sourced table row, with a point or a typed interval."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    institution_key: str = Field(min_length=1)
    source_url: str = Field(min_length=1)
    as_of_year: int = Field(ge=1900, le=2100)
    characteristic: str = Field(min_length=1)
    unit: MeasurementUnit
    value: float | None = None
    band_low: float | None = None
    band_high: float | None = None

    @model_validator(mode="after")
    def _validate_source_and_shape(self) -> "InstitutionCharacteristic":
        if not self.source_url.strip():
            raise ValueError("institution characteristic rows require source_url")
        if self.value is None and self.band_low is None and self.band_high is None:
            raise ValueError("institution characteristic rows require a point or band")
        if (
            self.band_low is not None
            and self.band_high is not None
            and self.band_low > self.band_high
        ):
            raise ValueError("institution characteristic band_low must not exceed band_high")
        return self


@dataclass(frozen=True)
class TableInstitutionCharacteristics:
    """Explicit CSV/JSON lookup. An institution label never manufactures a row."""

    rows: tuple[InstitutionCharacteristic, ...]

    @classmethod
    def from_csv(cls, path: Path) -> "TableInstitutionCharacteristics":
        with path.open(newline="", encoding="utf-8") as handle:
            return cls._from_rows(csv.DictReader(handle))

    @classmethod
    def from_json(cls, path: Path) -> "TableInstitutionCharacteristics":
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
        rows = payload["rows"] if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ValueError("institution characteristics JSON must contain rows")
        return cls._from_rows(rows)

    @classmethod
    def _from_rows(cls, rows: Iterable[Mapping[str, object]]) -> "TableInstitutionCharacteristics":
        return cls(tuple(InstitutionCharacteristic.model_validate(row) for row in rows))

    def characteristics_for(
        self, institution_key: str, *, as_of: date
    ) -> Mapping[str, object] | None:
        candidates = [
            row
            for row in self.rows
            if row.institution_key == institution_key and row.as_of_year <= as_of.year
        ]
        if not candidates:
            return None
        latest_year = max(row.as_of_year for row in candidates)
        latest = [row for row in candidates if row.as_of_year == latest_year]
        # A feature row represents one sourced characteristic.  Choosing among equally
        # current rows would turn table order into an unrecorded proxy decision.
        if len(latest) != 1:
            return None
        return latest[0].model_dump(mode="json")


def _records_for(records: Iterable[EvidenceRecord], person_id: str) -> tuple[EvidenceRecord, ...]:
    by_key: dict[str, EvidenceRecord] = {}
    for record in records:
        detail = record.detail
        if (
            str(record.person_id) != person_id
            or not isinstance(detail, EducationRecordDetail)
            or detail.subtype is EducationRecordSubtype.honorary_degree
        ):
            continue
        by_key.setdefault(detail.institution_key, record)
    return tuple(by_key[key] for key in sorted(by_key))


class EducationBuilder:
    """Build attendance and source-table characteristics without reading claim text."""

    builder_id = "mip_features.education.EDUCATION_ATTENDANCE"
    feature_keys = (EDUCATION_ATTENDANCE, INSTITUTION_CHARACTERISTICS)
    dimension = AssessmentDimension.use_case_fit

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        output: list[DimensionMeasurement] = []
        for profile in inputs.profiles:
            records = _records_for(inputs.records, str(profile.person_id))
            output.append(self._attendance(profile, records, inputs))
            output.append(self._characteristics(profile, records, inputs))
        return tuple(output)

    def _attendance(
        self, profile: PersonProfile, records: tuple[EvidenceRecord, ...], inputs: BuilderInputs
    ) -> DimensionMeasurement:
        if profile.research_posture is ProfileResearchPosture.ambiguous:
            return self._unavailable(
                profile,
                EDUCATION_ATTENDANCE,
                inputs,
                MeasurementAvailability.unavailable_identity_unconfirmed,
                "Identity is ambiguous, so education attendance is unavailable.",
            )
        if not records:
            return self._unavailable(
                profile,
                EDUCATION_ATTENDANCE,
                inputs,
                MeasurementAvailability.unavailable_no_source,
                "No anchored education attendance record is available.",
            )
        phrases = "; ".join(
            phrase
            for record in records
            for phrase in (
                degree_phrase(cast(EducationRecordDetail, record.detail)),
                attendance_phrase(cast(EducationRecordDetail, record.detail)),
            )
            if phrase
        )
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=str(profile.person_id),
            feature_key=EDUCATION_ATTENDANCE,
            feature_version=1,
            dimension=self.dimension,
            unit=MeasurementUnit.item_count,
            value=float(min(len(records), 3)),
            attribution=Attribution.personal,
            as_of=inputs.as_of,
            uncertainty=Uncertainty(0.9, "Distinct anchored education records."),
            availability=MeasurementAvailability.available,
            contributing_event_ids=tuple(
                record.underlying_event_key or str(record.record_id) for record in records
            ),
            contributing_record_ids=tuple(str(record.record_id) for record in records),
            status=MeasurementKind.descriptive,
            admission_decision_ref=_ATTENDANCE_DECISION,
            builder_id=self.builder_id,
            explanation=f"The named person's sourced attendance records: {phrases}.",
        )

    def _characteristics(
        self, profile: PersonProfile, records: tuple[EvidenceRecord, ...], inputs: BuilderInputs
    ) -> DimensionMeasurement:
        if profile.research_posture is ProfileResearchPosture.ambiguous:
            return self._unavailable(
                profile,
                INSTITUTION_CHARACTERISTICS,
                inputs,
                MeasurementAvailability.unavailable_identity_unconfirmed,
                "Identity is ambiguous, so institution characteristics are unavailable.",
            )
        if inputs.institution_characteristics is None:
            return self._unavailable(
                profile,
                INSTITUTION_CHARACTERISTICS,
                inputs,
                MeasurementAvailability.unavailable_no_source,
                "No sourced institution-characteristics table is loaded.",
            )
        found: list[tuple[EvidenceRecord, InstitutionCharacteristic]] = []
        for record in records:
            detail = record.detail
            assert isinstance(detail, EducationRecordDetail)
            raw = inputs.institution_characteristics.characteristics_for(
                detail.institution_key, as_of=inputs.as_of
            )
            if raw is not None:
                found.append((record, InstitutionCharacteristic.model_validate(raw)))
        if len(found) != 1:
            return self._unavailable(
                profile,
                INSTITUTION_CHARACTERISTICS,
                inputs,
                MeasurementAvailability.unavailable_no_source,
                "No single sourced institution characteristic is available for this profile.",
            )
        record, row = found[0]
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=str(profile.person_id),
            feature_key=INSTITUTION_CHARACTERISTICS,
            feature_version=1,
            dimension=self.dimension,
            unit=row.unit,
            value=row.value,
            band_low=row.band_low,
            band_high=row.band_high,
            attribution=Attribution.personal,
            as_of=inputs.as_of,
            uncertainty=Uncertainty(0.8, f"Sourced table row: {row.source_url}"),
            availability=MeasurementAvailability.available,
            contributing_event_ids=(record.underlying_event_key or str(record.record_id),),
            contributing_record_ids=(str(record.record_id),),
            status=MeasurementKind.provisional_heuristic,
            admission_decision_ref=_CHARACTERISTICS_DECISION,
            builder_id="mip_features.education.INSTITUTION_CHARACTERISTICS",
            explanation=f"A sourced {row.characteristic} table row supports this profile: {row.source_url}.",
        )

    def _unavailable(
        self,
        profile: PersonProfile,
        key: str,
        inputs: BuilderInputs,
        availability: MeasurementAvailability,
        explanation: str,
    ) -> DimensionMeasurement:
        characteristics = key == INSTITUTION_CHARACTERISTICS
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=str(profile.person_id),
            feature_key=key,
            feature_version=1,
            dimension=self.dimension,
            unit=MeasurementUnit.item_count,
            attribution=Attribution.personal,
            as_of=inputs.as_of,
            uncertainty=Uncertainty(0.0, explanation),
            availability=availability,
            status=MeasurementKind.provisional_heuristic
            if characteristics
            else MeasurementKind.descriptive,
            admission_decision_ref=_CHARACTERISTICS_DECISION
            if characteristics
            else _ATTENDANCE_DECISION,
            builder_id="mip_features.education.INSTITUTION_CHARACTERISTICS"
            if characteristics
            else self.builder_id,
            explanation=explanation,
        )


__all__ = [
    "EDUCATION_ATTENDANCE",
    "INSTITUTION_CHARACTERISTICS",
    "EducationBuilder",
    "InstitutionCharacteristic",
    "TableInstitutionCharacteristics",
]
