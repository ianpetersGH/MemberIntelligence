"""Registry-backed admission filtering and durable declaration synchronization."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from mip_contracts.calibration import (
    CANDIDATE_FEATURE_REGISTRY,
    AdmissionState,
    FeatureAdmissionDecisionSource,
    FeatureAdmissionEvent,
)
from mip_contracts.store import FeatureAdmissionStore

from .builder import DimensionMeasurement, MeasurementSet


class AdmissionResult:
    """Split result: withheld rows remain inspectable and never silently disappear."""

    def __init__(
        self, admitted: MeasurementSet, withheld: tuple[tuple[DimensionMeasurement, str], ...]
    ) -> None:
        self.admitted = admitted
        self.withheld = withheld


_BY_MEASUREMENT_KEY = {
    row.measurement_key: row for row in CANDIDATE_FEATURE_REGISTRY if row.measurement_key
}


def admitted_measurements(
    measurements: MeasurementSet, *, lanes: frozenset[str] = frozenset({"admitted"})
) -> AdmissionResult:
    """Return only measurement rows whose registry lifecycle is in the requested lanes."""

    admitted = []
    withheld: list[tuple[DimensionMeasurement, str]] = []
    for row in measurements.measurements:
        candidate = _BY_MEASUREMENT_KEY.get(row.feature_key)
        state = candidate.admission.value if candidate else "not_admitted"
        if state in lanes:
            admitted.append(row)
        else:
            withheld.append((row, state))
    return AdmissionResult(
        MeasurementSet(household_id=measurements.household_id, measurements=tuple(admitted)),
        tuple(withheld),
    )


def _checksum(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def sync_registry_admissions(
    store: FeatureAdmissionStore, now: datetime
) -> tuple[FeatureAdmissionEvent, ...]:
    """Append registry declaration transitions that are absent or stale; repeated calls are no-ops."""

    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    current = store.current_feature_admissions()
    written: list[FeatureAdmissionEvent] = []
    for candidate in CANDIDATE_FEATURE_REGISTRY:
        feature_key = candidate.measurement_key or candidate.key
        desired = candidate.admission
        latest = current.get(feature_key)
        # A current-version automatic evaluation or rollback is the durable authority.
        # Replaying the registry for every household must never undo it. A newly declared
        # feature version may begin a new registry-governed chain.
        if latest is not None and latest.feature_version >= candidate.version:
            continue
        sequence = 0 if latest is None else latest.sequence
        event = FeatureAdmissionEvent(
            event_id=f"registry-{_checksum(feature_key, str(candidate.version), desired.value)[:24]}",
            sequence=sequence + 1,
            feature_key=feature_key,
            from_state=None if latest is None else latest.to_state,
            to_state=desired,
            feature_version=candidate.version,
            rollback_to_version=candidate.rollback_to_version
            if desired is AdmissionState.rolled_back
            else None,
            decision_source=FeatureAdmissionDecisionSource.registry_declaration,
            decision_ref=candidate.admission_decision_ref or f"registry:{candidate.register_id}",
            recorded_at=now,
            content_checksum=_checksum(
                feature_key, desired.value, str(candidate.version), now.isoformat()
            ),
        )
        recorded = store.record_feature_admission(event, expected_sequence=sequence)
        written.append(recorded)
        current[feature_key] = recorded
    return tuple(written)


__all__ = ["AdmissionResult", "admitted_measurements", "sync_registry_admissions"]
