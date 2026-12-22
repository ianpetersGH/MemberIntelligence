"""Pure, reversible feature removal used by #622 evaluation runs."""

from __future__ import annotations

from dataclasses import dataclass

from mip_contracts.assessment import AssessmentDimension
from mip_contracts.features import MeasurementAvailability

from .builder import MeasurementSet
from .dedup import shared_events


@dataclass(frozen=True)
class AblationReport:
    households: tuple[str, ...]
    features_removed: tuple[str, ...]
    shared_events: tuple[str, ...]
    availability_counts: dict[str, int]

    def to_json(self) -> dict[str, object]:
        return {
            "households": self.households,
            "features_removed": self.features_removed,
            "shared_events": self.shared_events,
            "availability_counts": self.availability_counts,
        }


def ablate(measurements: MeasurementSet, *, without: frozenset[str]) -> MeasurementSet:
    """Remove named feature keys only; applying the same set twice changes nothing further."""

    return MeasurementSet(
        household_id=measurements.household_id,
        measurements=tuple(
            row for row in measurements.measurements if row.feature_key not in without
        ),
    )


def report(measurements: MeasurementSet, *, without: frozenset[str]) -> AblationReport:
    """Produce the compact JSON-shaped receipt consumed by evaluation tooling."""

    result = ablate(measurements, without=without)
    availability_counts = {dimension.value: 0 for dimension in AssessmentDimension}
    for row in result.measurements:
        if row.availability is MeasurementAvailability.available:
            availability_counts[row.dimension.value] += 1
    return AblationReport(
        households=(str(result.household_id),),
        features_removed=tuple(sorted(without)),
        shared_events=tuple(event.event_id for event in shared_events(result)),
        availability_counts=availability_counts,
    )


__all__ = ["AblationReport", "ablate", "report"]
