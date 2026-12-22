"""Postgres leg for #618 S11's complete nine-household production stage."""

from __future__ import annotations

from packages.features.tests.fixtures.households import fixture_corpus
from packages.orchestrator.tests.test_features_stage import (
    exercise_feature_decision_lifecycle,
    exercise_feature_replacement_rollback,
    feature_adoption_service,
    run_feature_stage,
    run_score_stage,
    seed_fixture,
)

from mip_contracts.assessment import AssessmentDimension
from mip_contracts.calibration import AdmissionState
from mip_contracts.features import MeasurementAvailability


class _FailingAppendPostgresStore:
    """Delegate every read while failing after the real nested measurement write."""

    def __init__(self, postgres: object) -> None:
        self.postgres = postgres

    def transaction(self):
        return self.postgres.transaction()

    def append_feature_measurements(self, measurements):
        self.postgres.append_feature_measurements(measurements)
        raise RuntimeError("injected postgres feature append failure")

    def feature_measurements_for(self, household, *, as_of=None, feature_version=None):
        return self.postgres.feature_measurements_for(
            household, as_of=as_of, feature_version=feature_version
        )

    def record_feature_admission(self, event, *, expected_sequence):
        return self.postgres.record_feature_admission(event, expected_sequence=expected_sequence)

    def feature_admission_events(self, feature_key):
        return self.postgres.feature_admission_events(feature_key)

    def current_feature_admissions(self):
        return self.postgres.current_feature_admissions()

    def __getattr__(self, name: str):
        return getattr(self.postgres, name)


class _FailingAuthorityPostgresStore(_FailingAppendPostgresStore):
    fail_automatic = True

    def append_feature_measurements(self, measurements):
        return self.postgres.append_feature_measurements(measurements)

    def record_feature_admission(self, event, *, expected_sequence):
        recorded = self.postgres.record_feature_admission(
            event, expected_sequence=expected_sequence
        )
        if self.fail_automatic and event.decision_source.value != "registry_declaration":
            raise RuntimeError("injected postgres feature authority failure")
        return recorded


def test_stage_write_unit_rolls_back_in_postgres(pg_store) -> None:
    import pytest

    item = fixture_corpus()[0]
    snapshot = seed_fixture(pg_store, item)
    store = _FailingAppendPostgresStore(pg_store)

    with pytest.raises(RuntimeError, match="injected postgres feature append failure"):
        run_feature_stage(store, snapshot)

    assert pg_store.current_feature_admissions() == {}
    assert pg_store.feature_measurements_for(item.household_id).measurements == ()


def test_nine_households_round_trip_stage_and_score_through_postgres(pg_store) -> None:
    snapshots = []
    for item in fixture_corpus():
        snapshot = seed_fixture(pg_store, item)
        snapshots.append(snapshot)

    assessments = {}
    for snapshot in snapshots:
        result = run_feature_stage(pg_store, snapshot)
        persisted = pg_store.feature_measurements_for(snapshot.household_id)
        assert result.detail["measurements"] == len(persisted.measurements)
        assert persisted.measurements
        assessments[str(snapshot.household_id)] = run_score_stage(pg_store, snapshot)

    c17 = next(
        row
        for row in pg_store.feature_measurements_for("H-FIN-OKAFOR").measurements
        if row.feature_key == "personal_capacity_estimate"
        and row.availability is MeasurementAvailability.available
    )
    assert type(c17.band_low) is int
    assert (c17.band_low, c17.band_high, c17.currency) == (
        1_200_000_00,
        1_800_000_00,
        "USD",
    )
    assert c17.contributing_event_ids == ("okafor-exit",)
    education = next(
        row
        for row in assessments["H-EDU-TWO-ADULTS"].dimensions
        if row.dimension is AssessmentDimension.use_case_fit
    )
    assert education.value is not None


def test_clean_feature_decision_changes_postgres_authority_and_score(pg_store) -> None:
    promotion, rollback = exercise_feature_decision_lifecycle(pg_store, trip=False)
    assert promotion is not None
    assert rollback is None
    current = pg_store.current_feature_admissions()["institution_characteristics"]
    assert current.to_state is AdmissionState.admitted


def test_automatic_feature_rollback_has_postgres_parity(pg_store) -> None:
    promotion, rollback = exercise_feature_decision_lifecycle(pg_store, trip=True)
    assert rollback is not None
    assert rollback.reverts_event_id == promotion.event_id
    current = pg_store.current_feature_admissions()["institution_characteristics"]
    assert current.to_state is AdmissionState.rolled_back


def test_failed_feature_replacement_restores_postgres_authority_and_score(pg_store) -> None:
    exercise_feature_replacement_rollback(pg_store)


def test_feature_bridge_is_atomic_in_postgres(pg_store) -> None:
    import pytest

    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-EDU-TWO-ADULTS")
    snapshot = seed_fixture(pg_store, item)
    run_feature_stage(pg_store, snapshot)
    before = pg_store.feature_admission_events("institution_characteristics")
    wrapped = _FailingAuthorityPostgresStore(pg_store)
    service, _clock, chain, _incumbent, _candidate = feature_adoption_service(wrapped, trip=False)

    with pytest.raises(RuntimeError, match="injected postgres feature authority failure"):
        service.apply_decision(chain[5].decision_id)

    assert pg_store.adoption_events("use_case_fit/institution_characteristics") == ()
    assert pg_store.feature_admission_events("institution_characteristics") == before
    wrapped.fail_automatic = False
    recovered = service.apply_decision(chain[5].decision_id)
    assert recovered is not None
    assert len(pg_store.adoption_events("use_case_fit/institution_characteristics")) == 1
    assert (
        pg_store.current_feature_admissions()["institution_characteristics"].to_state
        is AdmissionState.trial
    )
