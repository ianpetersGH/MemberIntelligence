# ruff: noqa: F401, F403, F405, F811
"""Feature-persistence conformance checks (issue #618 S3).

One suite, both stores, exactly like :mod:`mip_contracts.testing.conformance.evidence`:
measurements repeat safely under an idempotent identity, refuse a silent rewrite, and the
admission ledger is a real compare-and-set append rather than a convention.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from pydantic import ValidationError

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.calibration import (
    FeatureAdmissionDecisionSource,
    FeatureAdmissionEvent,
    FeatureAdmissionTransitionState,
)
from mip_contracts.errors import (
    FeatureAdmissionConcurrentTransition,
    FeatureMeasurementImmutable,
)
from mip_contracts.features import (
    FeatureMeasurement,
    MeasurementAvailability,
    MeasurementSet,
    feature_measurement_id,
)
from mip_contracts.ids import HouseholdId, PersonId

from ._shared import *  # noqa: F401,F403
from ._shared import _seeded

_ALICE = PersonId("alice")


def _measurement(
    household: HouseholdId,
    *,
    person_id: PersonId | None = _ALICE,
    feature_key: str = "organization_prestige_band",
    feature_version: int = 1,
    availability: MeasurementAvailability = MeasurementAvailability.available,
    value: float | None = 0.5,
    band_low: int | float | None = None,
    band_high: int | float | None = None,
    computed_as_of: date = date(2026, 9, 1),
    attribution: Attribution = Attribution.personal,
    dimension: AssessmentDimension = AssessmentDimension.capacity,
) -> FeatureMeasurement:
    return FeatureMeasurement(
        measurement_id=feature_measurement_id(
            household, person_id, feature_key, feature_version, computed_as_of
        ),
        household_id=household,
        person_id=person_id,
        feature_key=feature_key,
        feature_version=feature_version,
        dimension=dimension,
        attribution=attribution,
        availability=availability,
        value=value if availability is MeasurementAvailability.available else None,
        band_low=band_low if availability is MeasurementAvailability.available else None,
        band_high=band_high if availability is MeasurementAvailability.available else None,
        status=MeasurementKind.descriptive,
        computed_as_of=computed_as_of,
        recorded_at=datetime(2026, 9, 1, 12, tzinfo=UTC),
    )


def check_feature_measurement_append_is_idempotent_and_immutable(factory: StoreFactory) -> None:
    """Re-appending the identical row is a no-op; different content under the same
    identity is refused rather than silently rewriting history."""
    store, household = _seeded(factory)
    row = _measurement(household)
    first = store.append_feature_measurements(  # type: ignore[attr-defined]
        MeasurementSet(household_id=household, measurements=(row,))
    )
    again = store.append_feature_measurements(  # type: ignore[attr-defined]
        MeasurementSet(household_id=household, measurements=(row,))
    )
    assert first.measurements == again.measurements
    assert len(store.feature_measurements_for(household).measurements) == 1  # type: ignore[attr-defined]

    rewritten = row.model_copy(update={"value": 0.9})
    with raises(FeatureMeasurementImmutable, "measurements are append-only"):
        store.append_feature_measurements(  # type: ignore[attr-defined]
            MeasurementSet(household_id=household, measurements=(rewritten,))
        )


def check_feature_measurement_repeats_across_computed_as_of(factory: StoreFactory) -> None:
    """A recompute on a later date is a new row, not a rewrite of the earlier one."""
    store, household = _seeded(factory)
    first = _measurement(household, value=0.4, computed_as_of=date(2026, 8, 1))
    second = _measurement(household, value=0.6, computed_as_of=date(2026, 9, 1))
    store.append_feature_measurements(  # type: ignore[attr-defined]
        MeasurementSet(household_id=household, measurements=(first, second))
    )
    live = store.feature_measurements_for(household)  # type: ignore[attr-defined]
    assert len(live.measurements) == 1, "only the live row for this feature_key should show"
    assert live.measurements[0].computed_as_of == date(2026, 9, 1)
    assert live.measurements[0].value == 0.6


def check_feature_measurement_bands_preserve_integer_and_fractional_precision(
    factory: StoreFactory,
) -> None:
    """Persist money as integer minor units and continuous intervals as fractions."""
    store, household = _seeded(factory)
    financial = _measurement(
        household,
        feature_key="personal_capacity_estimate",
        value=None,
        band_low=120_000_000,
        band_high=180_000_000,
    )
    life_stage = _measurement(
        household,
        feature_key="life_stage_context",
        value=None,
        dimension=AssessmentDimension.use_case_fit,
        band_low=17.5,
        band_high=18.5,
    )

    stored = store.append_feature_measurements(  # type: ignore[attr-defined]
        MeasurementSet(household_id=household, measurements=(financial, life_stage))
    )
    by_key = {row.feature_key: row for row in stored.measurements}

    financial_low = by_key["personal_capacity_estimate"].band_low
    financial_high = by_key["personal_capacity_estimate"].band_high
    assert (financial_low, type(financial_low)) == (120_000_000, int)
    assert (financial_high, type(financial_high)) == (180_000_000, int)
    life_stage_low = by_key["life_stage_context"].band_low
    life_stage_high = by_key["life_stage_context"].band_high
    assert (life_stage_low, type(life_stage_low)) == (17.5, float)
    assert (life_stage_high, type(life_stage_high)) == (18.5, float)


def check_feature_measurements_for_as_of_returns_the_version_live_then(
    factory: StoreFactory,
) -> None:
    """Reading with ``as_of`` in the past returns the row that was live at that date."""
    store, household = _seeded(factory)
    early = _measurement(household, value=0.2, computed_as_of=date(2026, 7, 1))
    later = _measurement(household, value=0.8, computed_as_of=date(2026, 9, 1))
    store.append_feature_measurements(  # type: ignore[attr-defined]
        MeasurementSet(household_id=household, measurements=(early, later))
    )
    as_of_august = store.feature_measurements_for(household, as_of=date(2026, 8, 1))  # type: ignore[attr-defined]
    assert [row.value for row in as_of_august.measurements] == [0.2]
    as_of_today = store.feature_measurements_for(household, as_of=date(2026, 9, 15))  # type: ignore[attr-defined]
    assert [row.value for row in as_of_today.measurements] == [0.8]


def check_feature_measurements_for_filters_by_feature_version(factory: StoreFactory) -> None:
    """A ``feature_version`` filter narrows the read to one exact algorithm version."""
    store, household = _seeded(factory)
    v1 = _measurement(household, feature_version=1, value=0.3, computed_as_of=date(2026, 8, 1))
    v2 = _measurement(household, feature_version=2, value=0.7, computed_as_of=date(2026, 9, 1))
    store.append_feature_measurements(  # type: ignore[attr-defined]
        MeasurementSet(household_id=household, measurements=(v1, v2))
    )
    only_v1 = store.feature_measurements_for(household, feature_version=1)  # type: ignore[attr-defined]
    assert [row.value for row in only_v1.measurements] == [0.3]
    default_latest = store.feature_measurements_for(household)  # type: ignore[attr-defined]
    assert [row.value for row in default_latest.measurements] == [0.7]


def check_feature_measurement_unavailable_carries_no_value(factory: StoreFactory) -> None:
    """Missing inputs are unknown, not a poor opportunity (#614): an unavailable row can
    never carry a value, at the contract layer and (separately, Postgres-only) the DB."""
    with raises(ValidationError, "value must be null for an unavailable measurement"):
        FeatureMeasurement(
            measurement_id="featmeas-bad",
            household_id=HH,
            person_id=_ALICE,
            feature_key="organization_prestige_band",
            feature_version=1,
            dimension=AssessmentDimension.capacity,
            attribution=Attribution.personal,
            availability=MeasurementAvailability.unavailable_no_source,
            value=0.5,
            status=MeasurementKind.descriptive,
            computed_as_of=date(2026, 9, 1),
        )
    store, household = _seeded(factory)
    row = _measurement(
        household,
        availability=MeasurementAvailability.unavailable_no_source,
        value=None,
    )
    stored = store.append_feature_measurements(  # type: ignore[attr-defined]
        MeasurementSet(household_id=household, measurements=(row,))
    )
    assert stored.measurements[0].value is None


def check_feature_measurement_relative_lane_requires_a_named_key(factory: StoreFactory) -> None:
    """A relative's or a company's fact may only feed a family_/affiliated_-prefixed
    feature key: it can never silently become the subject's own reading."""
    with raises(ValidationError, "feature_relative_lane"):
        FeatureMeasurement(
            measurement_id="featmeas-relative-bad",
            household_id=HH,
            person_id=_ALICE,
            feature_key="organization_prestige_band",
            feature_version=1,
            dimension=AssessmentDimension.capacity,
            attribution=Attribution.family_proxy,
            availability=MeasurementAvailability.available,
            value=0.1,
            status=MeasurementKind.descriptive,
            computed_as_of=date(2026, 9, 1),
        )
    store, household = _seeded(factory)
    named = _measurement(
        household,
        feature_key="family_resource_context",
        attribution=Attribution.family_proxy,
        value=0.1,
    )
    stored = store.append_feature_measurements(  # type: ignore[attr-defined]
        MeasurementSet(household_id=household, measurements=(named,))
    )
    assert stored.measurements[0].feature_key == "family_resource_context"


def check_feature_measurement_household_joint_requires_no_person(factory: StoreFactory) -> None:
    """A household_joint reading names no one profile; a personal reading always names
    one, exactly like #601's ``DimensionMeasurement``."""
    with raises(ValidationError, "person_id"):
        FeatureMeasurement(
            measurement_id="featmeas-joint-bad",
            household_id=HH,
            person_id=_ALICE,
            feature_key="organization_prestige_band",
            feature_version=1,
            dimension=AssessmentDimension.capacity,
            attribution=Attribution.household_joint,
            availability=MeasurementAvailability.available,
            value=0.1,
            status=MeasurementKind.descriptive,
            computed_as_of=date(2026, 9, 1),
        )


def _admission(
    *,
    feature_key: str = "organization_prestige_band",
    from_state: FeatureAdmissionTransitionState | None,
    to_state: FeatureAdmissionTransitionState,
    rollback_to_version: int | None = None,
    decision_source: FeatureAdmissionDecisionSource = FeatureAdmissionDecisionSource.registry_declaration,
) -> FeatureAdmissionEvent:
    # event_id is unique per row; the (from_state, to_state) pair is unique within one
    # check's linear trial -> admitted -> rolled_back progression, so it makes a distinct
    # id without a separate counter parameter every caller would have to keep in sync.
    event_id = f"admit-{feature_key}-{from_state.value if from_state else 'start'}-{to_state.value}"
    return FeatureAdmissionEvent(
        event_id=event_id,
        sequence=1,
        feature_key=feature_key,
        from_state=from_state,
        to_state=to_state,
        feature_version=1,
        rollback_to_version=rollback_to_version,
        decision_source=decision_source,
        decision_ref="docs/decisions/LOG.md#conformance",
        evaluation_ref=None,
        recorded_at=datetime(2026, 9, 1, 12, tzinfo=UTC),
        content_checksum="0" * 64,
    )


def check_feature_admission_ledger_is_sequenced_and_readable(factory: StoreFactory) -> None:
    """A well-formed compare-and-set chain of transitions round-trips in order."""
    store = factory()
    trial = _admission(
        from_state=None,
        to_state=FeatureAdmissionTransitionState.trial,
        decision_source=FeatureAdmissionDecisionSource.registry_declaration,
    )
    recorded_trial = store.record_feature_admission(trial, expected_sequence=0)  # type: ignore[attr-defined]
    assert recorded_trial.sequence == 1

    admitted = _admission(
        from_state=FeatureAdmissionTransitionState.trial,
        to_state=FeatureAdmissionTransitionState.admitted,
        decision_source=FeatureAdmissionDecisionSource.automatic_evaluation,
    )
    recorded_admitted = store.record_feature_admission(admitted, expected_sequence=1)  # type: ignore[attr-defined]
    assert recorded_admitted.sequence == 2

    history = store.feature_admission_events("organization_prestige_band")  # type: ignore[attr-defined]
    assert [event.to_state for event in history] == [
        FeatureAdmissionTransitionState.trial,
        FeatureAdmissionTransitionState.admitted,
    ]
    current = store.current_feature_admissions()  # type: ignore[attr-defined]
    assert (
        current["organization_prestige_band"].to_state is FeatureAdmissionTransitionState.admitted
    )


def check_feature_admission_ledger_refuses_a_stale_expected_sequence(
    factory: StoreFactory,
) -> None:
    """A caller whose expected sequence has fallen behind is refused, not merged."""
    store = factory()
    trial = _admission(
        from_state=None,
        to_state=FeatureAdmissionTransitionState.trial,
    )
    store.record_feature_admission(trial, expected_sequence=0)  # type: ignore[attr-defined]

    stale = _admission(
        from_state=FeatureAdmissionTransitionState.trial,
        to_state=FeatureAdmissionTransitionState.admitted,
    )
    with raises(FeatureAdmissionConcurrentTransition, "stale expected_sequence must be refused"):
        store.record_feature_admission(stale, expected_sequence=0)  # type: ignore[attr-defined]


def check_feature_admission_rollback_requires_a_target_version(factory: StoreFactory) -> None:
    """A rollback event names the version it reverts to; the ledger keeps that lineage."""
    store = factory()
    store.record_feature_admission(  # type: ignore[attr-defined]
        _admission(from_state=None, to_state=FeatureAdmissionTransitionState.trial),
        expected_sequence=0,
    )
    store.record_feature_admission(  # type: ignore[attr-defined]
        _admission(
            from_state=FeatureAdmissionTransitionState.trial,
            to_state=FeatureAdmissionTransitionState.admitted,
            decision_source=FeatureAdmissionDecisionSource.automatic_evaluation,
        ),
        expected_sequence=1,
    )
    rollback = _admission(
        from_state=FeatureAdmissionTransitionState.admitted,
        to_state=FeatureAdmissionTransitionState.rolled_back,
        rollback_to_version=1,
        decision_source=FeatureAdmissionDecisionSource.automatic_rollback,
    )
    recorded = store.record_feature_admission(rollback, expected_sequence=2)  # type: ignore[attr-defined]
    assert recorded.rollback_to_version == 1
    assert (
        store.current_feature_admissions()["organization_prestige_band"].to_state  # type: ignore[attr-defined]
        is FeatureAdmissionTransitionState.rolled_back
    )


FEATURE_PERSISTENCE_CHECKS: tuple[Callable[[StoreFactory], None], ...] = (
    check_feature_measurement_append_is_idempotent_and_immutable,
    check_feature_measurement_bands_preserve_integer_and_fractional_precision,
    check_feature_measurement_repeats_across_computed_as_of,
    check_feature_measurements_for_as_of_returns_the_version_live_then,
    check_feature_measurements_for_filters_by_feature_version,
    check_feature_measurement_unavailable_carries_no_value,
    check_feature_measurement_relative_lane_requires_a_named_key,
    check_feature_measurement_household_joint_requires_no_person,
    check_feature_admission_ledger_is_sequenced_and_readable,
    check_feature_admission_ledger_refuses_a_stale_expected_sequence,
    check_feature_admission_rollback_requires_a_target_version,
)


__all__ = [
    "FEATURE_PERSISTENCE_CHECKS",
    "check_feature_admission_ledger_is_sequenced_and_readable",
    "check_feature_admission_ledger_refuses_a_stale_expected_sequence",
    "check_feature_admission_rollback_requires_a_target_version",
    "check_feature_measurement_append_is_idempotent_and_immutable",
    "check_feature_measurement_bands_preserve_integer_and_fractional_precision",
    "check_feature_measurement_household_joint_requires_no_person",
    "check_feature_measurement_relative_lane_requires_a_named_key",
    "check_feature_measurement_repeats_across_computed_as_of",
    "check_feature_measurement_unavailable_carries_no_value",
    "check_feature_measurements_for_as_of_returns_the_version_live_then",
    "check_feature_measurements_for_filters_by_feature_version",
]
