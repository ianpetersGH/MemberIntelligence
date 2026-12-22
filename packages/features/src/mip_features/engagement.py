"""Declared engagement surface, intentionally unavailable until a current-source producer exists."""

from __future__ import annotations

from dataclasses import dataclass

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.features import MeasurementAvailability, MeasurementUnit

from .builder import BuilderInputs, DimensionMeasurement, Uncertainty

ENGAGEMENT_FEATURE_KEYS = (
    "visits_per_season",
    "spend_per_visit",
    "spend_per_person",
    "household_participation_share",
    "seasonal_opportunity_window",
    "returns_refunds_rate",
    "readiness_events",
)


@dataclass(frozen=True)
class EngagementEventContract:
    """#623 producer vocabulary; declaring this is not a claim that a feed is connected."""

    canonical_event_kinds: tuple[str, ...] = (
        "pos_transaction",
        "pos_reversal",
        "stay",
        "scan_observation",
        "crm_pipeline",
    )


class EngagementBuilder:
    builder_id = "mip_features.engagement.ENGAGEMENT_BUILDER"
    feature_keys = ENGAGEMENT_FEATURE_KEYS
    dimension = AssessmentDimension.engagement

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        return tuple(
            DimensionMeasurement(
                household_id=inputs.household_id,
                person_id=None,
                feature_key=key,
                feature_version=1,
                dimension=self.dimension,
                attribution=Attribution.household_joint,
                availability=MeasurementAvailability.unavailable_no_producer,
                value=None,
                unit=MeasurementUnit.item_count,
                status=MeasurementKind.descriptive,
                as_of=inputs.as_of,
                uncertainty=Uncertainty(
                    confidence=0.0, basis="No current-source producer is registered."
                ),
                builder_id=self.builder_id,
                explanation="Household engagement data has no current-source producer.",
            )
            for key in self.feature_keys
        )


__all__ = ["ENGAGEMENT_FEATURE_KEYS", "EngagementBuilder", "EngagementEventContract"]
