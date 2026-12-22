"""The injected input boundary shared by all named-feature builders."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mip_contracts.affiliation import AffiliationPath
from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.ids import HouseholdId
from mip_contracts.person_profile import PersonProfile
from mip_contracts.relationships import RelationshipEdge


@dataclass(frozen=True)
class Uncertainty:
    """Source-grounded confidence and the short basis displayed with a measurement."""

    confidence: float
    basis: str


FAMILY_OR_COMPANY_LANE_KEYS = ("family_", "affiliated_")


class DimensionMeasurement(BaseModel):
    """One named feature measurement before persistence and dimension roll-up."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    feature_key: str = Field(min_length=1)
    feature_version: int = Field(ge=1)
    dimension: AssessmentDimension
    unit: MeasurementUnit
    value: float | None = None
    # Integer minor-unit bands and continuous fractional intervals share this envelope.
    # Pydantic's union handling preserves the producer's numeric representation.
    band_low: int | float | None = None
    band_high: int | float | None = None
    currency: str | None = None
    attribution: Attribution
    person_id: str | None
    household_id: HouseholdId
    source_interval_start: date | None = None
    source_interval_end: date | None = None
    as_of: date
    uncertainty: Uncertainty
    availability: MeasurementAvailability
    contributing_event_ids: tuple[str, ...] = ()
    contributing_record_ids: tuple[str, ...] = ()
    status: MeasurementKind
    admission_decision_ref: str | None = None
    rollback_to_version: int | None = None
    builder_id: str = Field(min_length=1)
    explanation: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_measurement(self) -> "DimensionMeasurement":
        unavailable = self.availability is not MeasurementAvailability.available
        if unavailable and any(
            value is not None for value in (self.value, self.band_low, self.band_high)
        ):
            raise ValueError("unavailable feature measurements cannot carry a value or bands")
        if (
            self.source_interval_start
            and self.source_interval_end
            and self.source_interval_start > self.source_interval_end
        ):
            raise ValueError("source interval start must not exceed its end")
        is_relative_or_company = self.attribution in {
            Attribution.family_proxy,
            Attribution.company_or_fund,
        }
        is_lane_key = self.feature_key.startswith(FAMILY_OR_COMPANY_LANE_KEYS)
        if is_relative_or_company != is_lane_key:
            raise ValueError(
                "relative/company attribution must use only a family or affiliated lane key"
            )
        return self


class MeasurementSet(BaseModel):
    """A household's assembled feature measurements."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    household_id: HouseholdId
    measurements: tuple[DimensionMeasurement, ...] = ()

    @model_validator(mode="after")
    def _same_household(self) -> "MeasurementSet":
        if any(row.household_id != self.household_id for row in self.measurements):
            raise ValueError("all measurements must belong to the measurement set household")
        return self


@runtime_checkable
class InstitutionCharacteristicsSource(Protocol):
    """Future injected lookup for sourced institution characteristics, never a reputation guess."""

    def characteristics_for(
        self, institution_key: str, *, as_of: date
    ) -> Mapping[str, object] | None: ...


@dataclass(frozen=True)
class BuilderInputs:
    """Already-admitted inputs; builders never retrieve or identity-resolve on their own."""

    household_id: HouseholdId
    profiles: tuple[PersonProfile, ...]
    records: tuple[EvidenceRecord, ...]
    relationship_edges: tuple[RelationshipEdge, ...]
    overlap_edges: tuple[AffiliationPath, ...] = ()
    age_observations: tuple[object, ...] = ()
    institution_characteristics: InstitutionCharacteristicsSource | None = None
    as_of: date = date.min


@runtime_checkable
class FeatureBuilder(Protocol):
    """A dimension producer with stable registry-facing identity and keys."""

    builder_id: str
    feature_keys: tuple[str, ...]
    dimension: AssessmentDimension

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]: ...


__all__ = [
    "BuilderInputs",
    "DimensionMeasurement",
    "FAMILY_OR_COMPANY_LANE_KEYS",
    "FeatureBuilder",
    "InstitutionCharacteristicsSource",
    "MeasurementSet",
    "Uncertainty",
]
