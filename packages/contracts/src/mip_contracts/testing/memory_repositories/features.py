"""In-memory persistence for the #618 six-dimension named-feature layer (S3).

Mirrors :mod:`mip_store.repositories.features` field for field so the shared conformance
suite in :mod:`mip_contracts.testing.conformance.features` can run identically against
both stores (Architecture E.3).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING

from mip_contracts.calibration import FeatureAdmissionEvent
from mip_contracts.errors import (
    FeatureAdmissionConcurrentTransition,
    FeatureMeasurementImmutable,
)
from mip_contracts.features import FeatureMeasurement, MeasurementSet, select_live_measurements
from mip_contracts.ids import HouseholdId

from .. import memory_store as _facade

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class FeaturesRepo(_InMemoryBase):
    """Append-only, insertion-ordered, and deliberately without a lock.

    Same rationale as :class:`mip_contracts.testing.memory_repositories.evidence.EvidenceRepo`:
    a plain dict is enough because ``transaction()`` rolls back by deep-copying ``__dict__``.
    """

    _feature_measurements: dict[tuple[str, str, str, int, date], FeatureMeasurement]
    _feature_admission_events: dict[str, list[FeatureAdmissionEvent]]

    def _features_state(self) -> None:
        if not hasattr(self, "_feature_measurements"):
            self._feature_measurements = {}
        if not hasattr(self, "_feature_admission_events"):
            self._feature_admission_events = {}

    def append_feature_measurements(self, measurements: MeasurementSet) -> MeasurementSet:
        self._features_state()
        stored = tuple(
            self._append_one_measurement(measurement) for measurement in measurements.measurements
        )
        return MeasurementSet(household_id=measurements.household_id, measurements=stored)

    def _append_one_measurement(self, measurement: FeatureMeasurement) -> FeatureMeasurement:
        key = (
            str(measurement.household_id),
            "" if measurement.person_id is None else str(measurement.person_id),
            measurement.feature_key,
            measurement.feature_version,
            measurement.computed_as_of,
        )
        existing = self._feature_measurements.get(key)
        if existing is not None:
            if existing.model_dump(mode="json", exclude={"recorded_at"}) != measurement.model_dump(
                mode="json", exclude={"recorded_at"}
            ):
                raise FeatureMeasurementImmutable(
                    f"feature measurement {measurement.measurement_id!r} already exists with "
                    "different content; a changed value needs a new computed_as_of or "
                    "feature_version rather than a rewrite"
                )
            return existing
        recorded = (
            measurement
            if measurement.recorded_at is not None
            else measurement.model_copy(update={"recorded_at": _now()})
        )
        self._feature_measurements[key] = recorded
        return recorded

    def feature_measurements_for(
        self,
        household: HouseholdId,
        *,
        as_of: date | None = None,
        feature_version: int | None = None,
    ) -> MeasurementSet:
        self._features_state()
        rows = tuple(
            row for row in self._feature_measurements.values() if row.household_id == household
        )
        live = select_live_measurements(rows, as_of=as_of, feature_version=feature_version)
        return MeasurementSet(household_id=household, measurements=live)

    def record_feature_admission(
        self, event: FeatureAdmissionEvent, *, expected_sequence: int
    ) -> FeatureAdmissionEvent:
        self._features_state()
        history = self._feature_admission_events.setdefault(event.feature_key, [])
        live_sequence = history[-1].sequence if history else 0
        live_state = history[-1].to_state if history else None
        if live_state != event.from_state:
            raise FeatureAdmissionConcurrentTransition(
                f"admission event from_state {event.from_state!r} disagrees with the "
                f"ledger's current state {live_state!r} for feature_key {event.feature_key!r}"
            )
        if live_sequence != expected_sequence:
            raise FeatureAdmissionConcurrentTransition(
                f"the feature_key {event.feature_key!r} admission ledger is at sequence "
                f"{live_sequence}, not {expected_sequence}"
            )
        recorded = event.model_copy(update={"sequence": live_sequence + 1})
        history.append(recorded)
        return recorded

    def feature_admission_events(self, feature_key: str) -> tuple[FeatureAdmissionEvent, ...]:
        self._features_state()
        return tuple(self._feature_admission_events.get(feature_key, ()))

    def current_feature_admissions(self) -> dict[str, FeatureAdmissionEvent]:
        self._features_state()
        return {
            feature_key: history[-1]
            for feature_key, history in self._feature_admission_events.items()
            if history
        }


__all__ = ["FeaturesRepo"]
