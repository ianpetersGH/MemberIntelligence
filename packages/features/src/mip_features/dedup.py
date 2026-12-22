"""One underlying event receives one credit in each dimension."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from mip_contracts.assessment import AssessmentDimension
from mip_contracts.calibration import CANDIDATE_FEATURE_REGISTRY

from .builder import DimensionMeasurement, MeasurementSet

_REGISTRY_BY_MEASUREMENT_KEY = {
    row.measurement_key: row for row in CANDIDATE_FEATURE_REGISTRY if row.measurement_key
}
_DIMENSION_PRIORITY = {
    row.measurement_key: row.register_id
    for row in CANDIDATE_FEATURE_REGISTRY
    if row.measurement_key
}


@dataclass(frozen=True)
class SharedEvent:
    """An event which remains visible because it fed more than one dimension."""

    event_id: str
    dimensions: tuple[AssessmentDimension, ...]
    measurement_ids: tuple[str, ...]


def assign_events(measurements: MeasurementSet) -> MeasurementSet:
    """Remove duplicate event credit within a dimension, retaining registry-priority evidence."""

    claimed: set[tuple[AssessmentDimension, str]] = set()
    ordered = sorted(
        measurements.measurements,
        key=lambda row: (_DIMENSION_PRIORITY.get(row.feature_key, "ZZZ"), row.feature_key),
    )
    result: list[DimensionMeasurement] = []
    for row in ordered:
        kept = tuple(
            event for event in row.contributing_event_ids if (row.dimension, event) not in claimed
        )
        claimed.update((row.dimension, event) for event in kept)
        result.append(
            row
            if kept == row.contributing_event_ids
            else row.model_copy(update={"contributing_event_ids": kept})
        )
    return MeasurementSet(household_id=measurements.household_id, measurements=tuple(result))


def shared_events(measurements: MeasurementSet) -> tuple[SharedEvent, ...]:
    """Return events which legitimately contribute to more than one dimension."""

    by_event: dict[str, list[DimensionMeasurement]] = defaultdict(list)
    for row in measurements.measurements:
        for event in row.contributing_event_ids:
            by_event[event].append(row)
    return tuple(
        SharedEvent(
            event_id=event,
            dimensions=tuple(sorted({row.dimension for row in rows}, key=str)),
            measurement_ids=tuple(sorted(row.feature_key for row in rows)),
        )
        for event, rows in sorted(by_event.items())
        if len({row.dimension for row in rows}) > 1
    )


__all__ = ["SharedEvent", "assign_events", "shared_events"]
