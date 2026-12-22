"""PostgreSQL persistence for the #618 six-dimension named-feature layer (S3).

Two append-only surfaces: ``feature_measurement`` (one row per named feature reading) and
``feature_admission_event`` (the #622 trial/adopt/rollback ledger, written through the
``feature_admission_append`` compare-and-set function migration 0026 defines). Both are
append-only by privilege as well as by convention, exactly as ``research_evidence_record``
is (:mod:`mip_store.repositories.evidence`).
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

from mip_contracts.calibration import FeatureAdmissionEvent
from mip_contracts.errors import (
    FeatureAdmissionConcurrentTransition,
    FeatureMeasurementImmutable,
)
from mip_contracts.features import FeatureMeasurement, MeasurementSet, select_live_measurements
from mip_contracts.ids import HouseholdId

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _measurement(document: dict[str, Any]) -> FeatureMeasurement:
    return FeatureMeasurement.model_validate_json(json.dumps(document, default=str))


def _admission_event(row: dict[str, Any]) -> FeatureAdmissionEvent:
    return FeatureAdmissionEvent(
        event_id=row["event_id"],
        sequence=row["sequence"],
        feature_key=row["feature_key"],
        from_state=row["from_state"],
        to_state=row["to_state"],
        feature_version=row["feature_version"],
        rollback_to_version=row["rollback_to_version"],
        decision_source=row["decision_source"],
        decision_ref=row["decision_ref"],
        evaluation_ref=row["evaluation_ref"],
        recorded_at=row["recorded_at"],
        content_checksum=row["content_checksum"],
    )


class FeaturesRepo(_PostgresBase):
    """Append and read for both #618 S3 persisted surfaces."""

    def append_feature_measurements(self, measurements: MeasurementSet) -> MeasurementSet:
        with self._write("features"):
            stored = [
                self._append_one_measurement(measurement)
                for measurement in measurements.measurements
            ]
        return MeasurementSet(household_id=measurements.household_id, measurements=tuple(stored))

    def _append_one_measurement(self, measurement: FeatureMeasurement) -> FeatureMeasurement:
        existing = self._fetchone(
            """SELECT document FROM feature_measurement
                WHERE household_id = %s AND person_id IS NOT DISTINCT FROM %s
                  AND feature_key = %s AND feature_version = %s AND computed_as_of = %s""",
            (
                measurement.household_id,
                measurement.person_id,
                measurement.feature_key,
                measurement.feature_version,
                measurement.computed_as_of,
            ),
        )
        if existing is not None:
            stored = _measurement(existing["document"])
            if stored.model_dump(mode="json", exclude={"recorded_at"}) != measurement.model_dump(
                mode="json", exclude={"recorded_at"}
            ):
                raise FeatureMeasurementImmutable(
                    f"feature measurement {measurement.measurement_id!r} already exists with "
                    "different content; a changed value needs a new computed_as_of or "
                    "feature_version rather than a rewrite"
                )
            return stored
        recorded = (
            measurement
            if measurement.recorded_at is not None
            else measurement.model_copy(update={"recorded_at": datetime.now(UTC)})
        )
        document = recorded.model_dump(mode="json")
        self._conn.execute(
            """
            INSERT INTO feature_measurement (
                measurement_id, household_id, person_id, feature_key, feature_version,
                dimension, attribution, availability, value, band_low, band_high,
                currency, status, admission_decision_ref, computed_as_of, recorded_at,
                document
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (measurement_id) DO NOTHING
            """,
            (
                recorded.measurement_id,
                recorded.household_id,
                recorded.person_id,
                recorded.feature_key,
                recorded.feature_version,
                recorded.dimension.value,
                recorded.attribution.value,
                recorded.availability.value,
                recorded.value,
                recorded.band_low,
                recorded.band_high,
                recorded.currency,
                recorded.status.value,
                recorded.admission_decision_ref,
                recorded.computed_as_of,
                recorded.recorded_at,
                Jsonb(document),
            ),
        )
        return recorded

    def feature_measurements_for(
        self,
        household: HouseholdId,
        *,
        as_of: date | None = None,
        feature_version: int | None = None,
    ) -> MeasurementSet:
        rows = self._fetchall(
            "SELECT document FROM feature_measurement WHERE household_id = %s",
            (household,),
        )
        all_rows = tuple(_measurement(row["document"]) for row in rows)
        live = select_live_measurements(all_rows, as_of=as_of, feature_version=feature_version)
        return MeasurementSet(household_id=household, measurements=live)

    def record_feature_admission(
        self, event: FeatureAdmissionEvent, *, expected_sequence: int
    ) -> FeatureAdmissionEvent:
        with self._write("features"):
            try:
                row = self._fetchone(
                    "SELECT feature_admission_append(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) AS n",
                    (
                        event.event_id,
                        event.feature_key,
                        event.from_state.value if event.from_state is not None else None,
                        event.to_state.value,
                        event.feature_version,
                        event.rollback_to_version,
                        event.decision_source.value,
                        event.decision_ref,
                        event.evaluation_ref,
                        event.recorded_at,
                        event.content_checksum,
                        expected_sequence,
                    ),
                )
            except psycopg.Error as exc:
                if getattr(getattr(exc, "diag", None), "sqlstate", None) == "MI090":
                    raise FeatureAdmissionConcurrentTransition(str(exc).strip()) from exc
                raise
        assert row is not None
        return event.model_copy(update={"sequence": row["n"]})

    def feature_admission_events(self, feature_key: str) -> tuple[FeatureAdmissionEvent, ...]:
        rows = self._fetchall(
            """SELECT event_id, sequence, feature_key, from_state, to_state, feature_version,
                      rollback_to_version, decision_source, decision_ref, evaluation_ref,
                      recorded_at, content_checksum
                 FROM feature_admission_event WHERE feature_key = %s ORDER BY sequence""",
            (feature_key,),
        )
        return tuple(_admission_event(row) for row in rows)

    def current_feature_admissions(self) -> dict[str, FeatureAdmissionEvent]:
        rows = self._fetchall(
            """SELECT DISTINCT ON (feature_key)
                      event_id, sequence, feature_key, from_state, to_state, feature_version,
                      rollback_to_version, decision_source, decision_ref, evaluation_ref,
                      recorded_at, content_checksum
                 FROM feature_admission_event
                ORDER BY feature_key, sequence DESC""",
            (),
        )
        return {row["feature_key"]: _admission_event(row) for row in rows}


__all__ = ["FeaturesRepo"]
