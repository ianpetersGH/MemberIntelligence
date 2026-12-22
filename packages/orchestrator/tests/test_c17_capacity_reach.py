"""C17 persisted-band reachability through the real digest production path."""

from __future__ import annotations

from datetime import date

import pytest

from mip_assembler import select
from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.calibration import CANDIDATE_FEATURE_REGISTRY
from mip_contracts.config import AppConfig
from mip_contracts.domain import ScoreRow
from mip_contracts.enums import Quadrant, Tier
from mip_contracts.features import (
    FeatureMeasurement,
    MeasurementAvailability,
    MeasurementSet,
    feature_measurement_id,
)
from mip_contracts.ingest import DateRange
from mip_contracts.testing import GOLDEN_SNAPSHOTS, InMemoryStore
from mip_orchestrator.bridges import build_digest_inputs

_C17 = next(
    row for row in CANDIDATE_FEATURE_REGISTRY if row.measurement_key == "personal_capacity_estimate"
)


def _persist_band(
    store: InMemoryStore,
    snapshot_key: str,
    *,
    low: int | float | None,
    high: int | float | None,
    baseline_fit: float,
    feature_version: int = 1,
    availability: MeasurementAvailability = MeasurementAvailability.available,
) -> None:
    snapshot = GOLDEN_SNAPSHOTS[snapshot_key]
    store.seed_from_snapshot(snapshot)
    store.record_score(
        ScoreRow(
            household_id=snapshot.household_id,
            fit=baseline_fit,
            evidence_strength=baseline_fit,
            completeness=1.0,
            quadrant=Quadrant.strong,
            tier=Tier.A,
            model_version="scoring-sixdim-1.0.0",
        )
    )
    person_id = snapshot.people[0].person_id
    as_of = date(2026, 9, 10)
    measurement = FeatureMeasurement(
        measurement_id=feature_measurement_id(
            snapshot.household_id,
            person_id,
            "personal_capacity_estimate",
            feature_version,
            as_of,
        ),
        household_id=snapshot.household_id,
        person_id=person_id,
        feature_key="personal_capacity_estimate",
        feature_version=feature_version,
        dimension=AssessmentDimension.capacity,
        attribution=Attribution.personal,
        availability=availability,
        value=None,
        band_low=low,
        band_high=high,
        currency="USD" if low is not None else None,
        status=MeasurementKind.descriptive,
        admission_decision_ref=_C17.admission_decision_ref,
        builder_id=_C17.builder_id,
        computed_as_of=as_of,
    )
    store.append_feature_measurements(
        MeasurementSet(household_id=snapshot.household_id, measurements=(measurement,))
    )


def test_admitted_persisted_c17_band_changes_production_digest_rank_and_ablates_cleanly() -> None:
    store = InMemoryStore()
    _persist_band(
        store,
        "fresh_seed",
        low=100_000_00,
        high=200_000_00,
        baseline_fit=50.0,
    )
    _persist_band(
        store,
        "parked_ambiguous",
        low=300_000_00,
        high=400_000_00,
        baseline_fit=50.0,
    )

    inputs = build_digest_inputs(
        store,
        AppConfig(),
        DateRange(start=date(2026, 9, 1), end=date(2026, 9, 7)),
    )
    by_label = {row.label: row for row in inputs.net_new}
    assert by_label["Private Family"].capacity_bands[0].band_low_minor_units == 100_000_00
    assert by_label["Common Name Household"].capacity_bands[0].band_high_minor_units == 400_000_00
    assert [row.label for row in select(inputs).net_new] == [
        "Common Name Household",
        "Private Family",
    ]

    ablated = inputs.model_copy(
        update={
            "net_new": [row.model_copy(update={"capacity_bands": ()}) for row in inputs.net_new]
        }
    )
    assert [row.label for row in select(ablated).net_new] == [
        "Private Family",
        "Common Name Household",
    ]


def test_c17_rank_rail_refuses_fractional_minor_units() -> None:
    store = InMemoryStore()
    _persist_band(
        store,
        "fresh_seed",
        low=100_000.5,
        high=200_000.5,
        baseline_fit=50.0,
    )

    with pytest.raises(ValueError, match="violates the C17 rank rail"):
        build_digest_inputs(
            store,
            AppConfig(),
            DateRange(start=date(2026, 9, 1), end=date(2026, 9, 7)),
        )


def test_c17_rank_rail_refuses_a_version_newer_than_the_admission_authority() -> None:
    store = InMemoryStore()
    _persist_band(
        store,
        "fresh_seed",
        low=100_000_00,
        high=200_000_00,
        baseline_fit=50.0,
        feature_version=2,
    )

    with pytest.raises(ValueError, match="violates the C17 rank rail"):
        build_digest_inputs(
            store,
            AppConfig(),
            DateRange(start=date(2026, 9, 1), end=date(2026, 9, 7)),
        )


def test_c17_rank_rail_skips_an_unavailable_row_instead_of_refusing_the_household() -> None:
    """The financial builder writes an ``unavailable_no_source`` C17 row for every household
    without personal asset evidence; the rail must ignore it, not refuse the digest (#597 S7)."""

    store = InMemoryStore()
    _persist_band(
        store,
        "fresh_seed",
        low=None,
        high=None,
        baseline_fit=50.0,
        availability=MeasurementAvailability.unavailable_no_source,
    )

    inputs = build_digest_inputs(
        store,
        AppConfig(),
        DateRange(start=date(2026, 9, 1), end=date(2026, 9, 7)),
    )
    by_label = {row.label: row for row in inputs.net_new}
    assert by_label["Private Family"].capacity_bands == ()
