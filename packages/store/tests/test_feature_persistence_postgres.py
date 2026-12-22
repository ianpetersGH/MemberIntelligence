"""Postgres-only guarantees for issue #618 S3 that a raw-SQL bypass must still hold.

The shared conformance suite (:mod:`mip_contracts.testing.conformance.features`, run via
``STORE_INVARIANT_CHECKS`` in ``test_invariant_parity.py``) proves the store API's
behaviour identically on both stores. What it cannot prove is the database's own defense of
last resort: a caller that writes SQL past ``FeaturesRepo`` entirely. These tests do that —
raw INSERT/UPDATE/DELETE against ``feature_measurement`` and ``feature_admission_event`` —
and a real concurrency race against the ``feature_admission_append`` compare-and-set
function, none of which the in-memory fake can exercise.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from threading import Barrier

import psycopg
import pytest

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.calibration import (
    FeatureAdmissionDecisionSource,
    FeatureAdmissionEvent,
    FeatureAdmissionTransitionState,
)
from mip_contracts.errors import FeatureAdmissionConcurrentTransition
from mip_contracts.features import (
    FeatureMeasurement,
    MeasurementAvailability,
    MeasurementSet,
    feature_measurement_id,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_store import PostgresStore

HH = HouseholdId("hh-feature-persistence-postgres")
ALICE = PersonId("alice-feature-persistence")


def _seed_household(pg_store) -> None:
    pg_store.create_household(HH, "Feature Persistence Household")


def _measurement() -> FeatureMeasurement:
    computed_as_of = date(2026, 9, 1)
    return FeatureMeasurement(
        measurement_id=feature_measurement_id(
            HH, ALICE, "organization_prestige_band", 1, computed_as_of
        ),
        household_id=HH,
        person_id=ALICE,
        feature_key="organization_prestige_band",
        feature_version=1,
        dimension=AssessmentDimension.capacity,
        attribution=Attribution.personal,
        availability=MeasurementAvailability.available,
        value=0.5,
        status=MeasurementKind.descriptive,
        computed_as_of=computed_as_of,
        recorded_at=datetime(2026, 9, 1, 12, tzinfo=UTC),
    )


@pytest.mark.postgres
def test_feature_measurement_rows_refuse_update_and_delete(pg_store, raw_conn) -> None:
    _seed_household(pg_store)
    row = _measurement()
    pg_store.append_feature_measurements(MeasurementSet(household_id=HH, measurements=(row,)))

    financial = row.model_copy(
        update={
            "measurement_id": feature_measurement_id(
                HH, ALICE, "personal_capacity_estimate", 1, row.computed_as_of
            ),
            "feature_key": "personal_capacity_estimate",
            "value": None,
            "band_low": 120_000_000,
            "band_high": 180_000_000,
        }
    )
    life_stage = row.model_copy(
        update={
            "measurement_id": feature_measurement_id(
                HH, ALICE, "life_stage_context", 1, row.computed_as_of
            ),
            "feature_key": "life_stage_context",
            "dimension": AssessmentDimension.use_case_fit,
            "value": None,
            "band_low": 17.5,
            "band_high": 18.5,
        }
    )
    pg_store.append_feature_measurements(
        MeasurementSet(household_id=HH, measurements=(financial, life_stage))
    )
    band_rows = raw_conn.execute(
        """SELECT feature_key, band_low, band_high FROM feature_measurement
             WHERE feature_key IN ('personal_capacity_estimate', 'life_stage_context')
             ORDER BY feature_key"""
    ).fetchall()
    assert band_rows == [
        {
            "feature_key": "life_stage_context",
            "band_low": Decimal("17.5"),
            "band_high": Decimal("18.5"),
        },
        {
            "feature_key": "personal_capacity_estimate",
            "band_low": Decimal("120000000"),
            "band_high": Decimal("180000000"),
        },
    ]
    band_types = raw_conn.execute(
        """SELECT column_name, data_type FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name = 'feature_measurement'
               AND column_name IN ('band_low', 'band_high')
             ORDER BY column_name"""
    ).fetchall()
    assert band_types == [
        {"column_name": "band_high", "data_type": "numeric"},
        {"column_name": "band_low", "data_type": "numeric"},
    ]

    with pytest.raises(Exception, match="append-only; updates are refused"):
        raw_conn.execute(
            "UPDATE feature_measurement SET value = 0.9 WHERE measurement_id = %s",
            (row.measurement_id,),
        )
    raw_conn.rollback()
    with pytest.raises(Exception, match="append-only; deletes are refused"):
        raw_conn.execute(
            "DELETE FROM feature_measurement WHERE measurement_id = %s", (row.measurement_id,)
        )
    raw_conn.rollback()


@pytest.mark.postgres
def test_feature_measurement_unavailable_value_refused_by_db_check(pg_store, raw_conn) -> None:
    """The reviewer's acceptance case: an unavailable row cannot smuggle a value past the
    typed pre-check by writing SQL directly. ``feature_unknown_has_no_value`` catches it."""
    _seed_household(pg_store)
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """
            INSERT INTO feature_measurement (
                measurement_id, household_id, person_id, feature_key, feature_version,
                dimension, attribution, availability, value, status, computed_as_of,
                document
            ) VALUES (
                'featmeas-bypass', %s, %s, 'organization_prestige_band', 1, 'capacity',
                'personal', 'unavailable_no_source', 0.5, 'descriptive', %s, '{}'::jsonb
            )
            """,
            (HH, ALICE, date(2026, 9, 1)),
        )
    raw_conn.rollback()


@pytest.mark.postgres
def test_feature_admission_event_rows_refuse_update_and_delete(pg_store, raw_conn) -> None:
    event = FeatureAdmissionEvent(
        event_id="admit-postgres-bypass",
        sequence=1,
        feature_key="organization_prestige_band",
        from_state=None,
        to_state=FeatureAdmissionTransitionState.trial,
        feature_version=1,
        rollback_to_version=None,
        decision_source=FeatureAdmissionDecisionSource.registry_declaration,
        decision_ref="docs/decisions/LOG.md#postgres-bypass",
        evaluation_ref=None,
        recorded_at=datetime(2026, 9, 1, 12, tzinfo=UTC),
        content_checksum="1" * 64,
    )
    pg_store.record_feature_admission(event, expected_sequence=0)

    with pytest.raises(Exception, match="append-only; updates are refused"):
        raw_conn.execute(
            "UPDATE feature_admission_event SET to_state = 'admitted' WHERE event_id = %s",
            (event.event_id,),
        )
    raw_conn.rollback()
    with pytest.raises(Exception, match="append-only; deletes are refused"):
        raw_conn.execute(
            "DELETE FROM feature_admission_event WHERE event_id = %s", (event.event_id,)
        )
    raw_conn.rollback()


@pytest.mark.postgres
def test_feature_admission_concurrent_same_expected_sequence_one_wins(dsn: str) -> None:
    """Two writers racing ``expected_sequence=0`` for the same feature_key: exactly one
    admission event survives and the loser gets a typed conflict, not a corrupted ledger."""
    seed_store = PostgresStore.connect(dsn, migrate=False, actor="feature-admission-seed")
    try:
        seed_store.create_household(HH, "Feature Admission Race Household")
    finally:
        seed_store.close()

    feature_key = "org-prestige-race"
    barrier = Barrier(2)

    def _trial(event_id: str) -> str | None:
        store = PostgresStore.connect(dsn, migrate=False, actor=f"feature-admission-{event_id}")
        try:
            barrier.wait(timeout=5)
            store.record_feature_admission(
                FeatureAdmissionEvent(
                    event_id=event_id,
                    sequence=1,
                    feature_key=feature_key,
                    from_state=None,
                    to_state=FeatureAdmissionTransitionState.trial,
                    feature_version=1,
                    rollback_to_version=None,
                    decision_source=FeatureAdmissionDecisionSource.registry_declaration,
                    decision_ref=f"docs/decisions/LOG.md#{event_id}",
                    evaluation_ref=None,
                    recorded_at=datetime(2026, 9, 1, 12, tzinfo=UTC),
                    content_checksum=("2" if event_id.endswith("a") else "3") * 64,
                ),
                expected_sequence=0,
            )
            return None
        except FeatureAdmissionConcurrentTransition as exc:
            return str(exc)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_trial, ["race-a", "race-b"]))

    winners = [result for result in results if result is None]
    losers = [result for result in results if result is not None]
    assert len(winners) == 1, f"expected exactly one winner, got {results}"
    assert len(losers) == 1

    reader = PostgresStore.connect(dsn, migrate=False, actor="feature-admission-reader")
    try:
        history = reader.feature_admission_events(feature_key)
    finally:
        reader.close()
    assert len(history) == 1
    assert history[0].sequence == 1
