from __future__ import annotations

import ast
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from mip_features import LIFE_STAGE_CONTEXT
from mip_features.ablation import ablate, report
from mip_features.admission import admitted_measurements, sync_registry_admissions
from mip_features.builder import (
    BuilderInputs,
    DimensionMeasurement,
    FeatureBuilder,
    MeasurementSet,
    Uncertainty,
)
from mip_features.dedup import assign_events, shared_events
from mip_features.engagement import ENGAGEMENT_FEATURE_KEYS, EngagementBuilder
from mip_features.life_stage import (
    AgeObservation,
    LifeStageBuilder,
    age_observation_from_band,
    age_observation_from_verified_birth_date,
)
from pydantic import ValidationError

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.birth_date import BirthDatePrecision, VerifiedBirthDate
from mip_contracts.calibration import CANDIDATE_FEATURE_REGISTRY
from mip_contracts.contact import ContactSourceKind
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.testing import InMemoryStore

HOUSEHOLD = "household-feature-test"


def _profile(
    person_id: str = "person-1",
    *,
    posture: ProfileResearchPosture = ProfileResearchPosture.confirmed,
) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person_id}"),
        household_id=HouseholdId(HOUSEHOLD),
        person_id=PersonId(person_id),
        display_name="Test Person",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="first-party:test",
        instantiated_at=datetime(2026, 9, 9, tzinfo=UTC),
        research_posture=posture,
        is_origin_profile=True,
    )


def measurement(
    key: str, dimension: AssessmentDimension, *, events: tuple[str, ...] = ("event-1",)
) -> DimensionMeasurement:
    return DimensionMeasurement(
        feature_key=key,
        feature_version=1,
        dimension=dimension,
        unit=MeasurementUnit.item_count,
        value=1.0,
        attribution=Attribution.personal,
        person_id="person-1",
        household_id=HOUSEHOLD,
        as_of=date(2026, 9, 9),
        uncertainty=Uncertainty(0.8, "One sourced event supports this measurement."),
        availability=MeasurementAvailability.available,
        contributing_event_ids=events,
        contributing_record_ids=("record-1",),
        status=MeasurementKind.descriptive,
        builder_id="test.builder",
        explanation="The named person's sourced fact supports this feature.",
    )


def test_fake_builder_conforms_and_output_round_trips() -> None:
    class FakeBuilder:
        builder_id = "test.fake"
        feature_keys = ("personal_capacity_estimate",)
        dimension = AssessmentDimension.capacity

        def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
            return (measurement("personal_capacity_estimate", self.dimension),)

    builder = FakeBuilder()
    assert isinstance(builder, FeatureBuilder)
    built = MeasurementSet(
        household_id=HOUSEHOLD,
        measurements=builder.build(BuilderInputs(HOUSEHOLD, (), (), (), as_of=date(2026, 9, 9))),
    )
    assert ablate(
        admitted_measurements(assign_events(built)).admitted, without=frozenset()
    ).measurements


def test_unavailable_measurement_cannot_carry_a_value() -> None:
    base = measurement("personal_capacity_estimate", AssessmentDimension.capacity).model_dump()
    with pytest.raises(ValidationError, match="cannot carry"):
        DimensionMeasurement(
            **(
                base
                | {"availability": MeasurementAvailability.unavailable_no_producer, "value": 1.0}
            )
        )


def test_relative_and_subject_lanes_are_kept_separate() -> None:
    base = measurement("personal_capacity_estimate", AssessmentDimension.capacity)
    with pytest.raises(ValidationError, match="relative/company"):
        DimensionMeasurement(**(base.model_dump() | {"attribution": Attribution.family_proxy}))
    relative = DimensionMeasurement(
        **(
            base.model_dump()
            | {"feature_key": "family_resource_context", "attribution": Attribution.family_proxy}
        )
    )
    assert relative.attribution is Attribution.family_proxy


def test_dedup_credits_an_event_once_per_dimension_and_exposes_cross_dimension_event() -> None:
    first = measurement("personal_capacity_estimate", AssessmentDimension.capacity)
    second = measurement("property_assessed_value", AssessmentDimension.capacity)
    regional = measurement("regional_property_tie", AssessmentDimension.regional_attachment)
    source = MeasurementSet(household_id=HOUSEHOLD, measurements=(first, second, regional))
    assigned = assign_events(source)
    assert sum("event-1" in row.contributing_event_ids for row in assigned.measurements) == 2
    assert {
        row.dimension for row in assigned.measurements if "event-1" in row.contributing_event_ids
    } == {AssessmentDimension.capacity, AssessmentDimension.regional_attachment}
    assert shared_events(assigned)[0].event_id == "event-1"


def test_admission_withholds_non_admitted_and_trial_rows() -> None:
    rows = MeasurementSet(
        household_id=HOUSEHOLD,
        measurements=(
            measurement("personal_capacity_estimate", AssessmentDimension.capacity),
            measurement("governance_portfolio_breadth", AssessmentDimension.capacity),
            measurement("not-in-registry", AssessmentDimension.capacity),
        ),
    )
    result = admitted_measurements(rows)
    assert [row.feature_key for row in result.admitted.measurements] == [
        "personal_capacity_estimate"
    ]
    assert [(row.feature_key, state) for row, state in result.withheld] == [
        ("governance_portfolio_breadth", "not_admitted"),
        ("not-in-registry", "not_admitted"),
    ]


def test_registry_admission_sync_records_every_declaration_once() -> None:
    store = InMemoryStore()
    now = datetime(2026, 9, 9, tzinfo=UTC)

    written = sync_registry_admissions(store, now)

    assert len(written) == len(CANDIDATE_FEATURE_REGISTRY)
    assert {event.feature_key: event.to_state.value for event in written} == {
        (row.measurement_key or row.key): row.admission.value for row in CANDIDATE_FEATURE_REGISTRY
    }
    assert sync_registry_admissions(store, now) == ()


def test_engagement_builder_declares_exactly_seven_unavailable_keys() -> None:
    rows = EngagementBuilder().build(BuilderInputs(HOUSEHOLD, (), (), (), as_of=date(2026, 9, 9)))
    assert tuple(row.feature_key for row in rows) == ENGAGEMENT_FEATURE_KEYS
    assert all(row.availability is MeasurementAvailability.unavailable_no_producer for row in rows)
    assert all(row.value is None for row in rows)


def test_life_stage_is_continuous_and_explanation_is_not_an_eligibility_rule() -> None:
    builder = LifeStageBuilder()
    for age in (17 + step * 0.5 for step in range(147)):
        row = builder.build(
            BuilderInputs(
                HouseholdId(HOUSEHOLD),
                (_profile(),),
                (),
                (),
                age_observations=(
                    AgeObservation("person-1", age, date(2026, 9, 9), "source-age", "exact"),
                ),
                as_of=date(2026, 9, 9),
            )
        )[0]
        assert row.value == age
        assert "eligib" not in builder.explain(row).lower()


def test_life_stage_band_is_an_interval_and_conflicts_never_become_zero() -> None:
    builder = LifeStageBuilder()
    band = age_observation_from_band(
        "person-1", "30s", as_of=date(2026, 9, 9), source_record_id="seed:age-band"
    )
    assert band is not None
    interval = builder.build(
        BuilderInputs(
            HouseholdId(HOUSEHOLD),
            (_profile(),),
            (),
            (),
            age_observations=(band,),
            as_of=date(2026, 9, 9),
        )
    )[0]
    assert (interval.value, interval.band_low, interval.band_high) == (None, 30.0, 40.0)
    conflict = builder.build(
        BuilderInputs(
            HouseholdId(HOUSEHOLD),
            (_profile(),),
            (),
            (),
            age_observations=(
                AgeObservation("person-1", 40.0, date(2026, 9, 9), "statement-a", "year"),
                AgeObservation("person-1", 60.0, date(2026, 9, 9), "statement-b", "year"),
            ),
            as_of=date(2026, 9, 9),
        )
    )[0]
    assert conflict.availability is MeasurementAvailability.contradicted
    assert conflict.value is None


def test_life_stage_unknown_and_ambiguous_identity_are_not_zero() -> None:
    builder = LifeStageBuilder()
    unknown = builder.build(
        BuilderInputs(HouseholdId(HOUSEHOLD), (_profile(),), (), (), as_of=date(2026, 9, 9))
    )[0]
    ambiguous = builder.build(
        BuilderInputs(
            HouseholdId(HOUSEHOLD),
            (_profile(posture=ProfileResearchPosture.ambiguous),),
            (),
            (),
            age_observations=(
                AgeObservation("person-1", 40.0, date(2026, 9, 9), "statement", "exact"),
            ),
            as_of=date(2026, 9, 9),
        )
    )[0]
    assert unknown.availability is MeasurementAvailability.unavailable_no_source
    assert ambiguous.availability is MeasurementAvailability.unavailable_identity_unconfirmed
    assert unknown.value is ambiguous.value is None


def test_life_stage_public_surface_consumes_the_verified_birth_date_adapter() -> None:
    observation = age_observation_from_verified_birth_date(
        VerifiedBirthDate(
            person_id=PersonId("person-1"),
            household_id=HouseholdId(HOUSEHOLD),
            birth_date=date(1986, 9, 9),
            precision=BirthDatePrecision.exact,
            verified_by="operator",
            source_kind=ContactSourceKind.operator_seed,
            source_ref="seed:birth-date",
            source_url=None,
            source_date=None,
            recorded_at=datetime(2026, 9, 9, tzinfo=UTC),
        ),
        as_of=date(2026, 9, 9),
    )
    row = LIFE_STAGE_CONTEXT.build(
        BuilderInputs(
            HouseholdId(HOUSEHOLD),
            (_profile(),),
            (),
            (),
            age_observations=(observation,),
            as_of=date(2026, 9, 9),
        )
    )[0]
    assert row.unit is MeasurementUnit.years
    assert row.value is not None


@pytest.mark.parametrize(
    ("birth_boundary", "precision", "as_of", "exclusive_birth_boundary"),
    (
        (
            date(1986, 9, 1),
            BirthDatePrecision.month,
            date(2026, 9, 9),
            date(1986, 10, 1),
        ),
        (
            date(1986, 12, 1),
            BirthDatePrecision.month,
            date(2026, 1, 1),
            date(1987, 1, 1),
        ),
        (
            date(1986, 1, 1),
            BirthDatePrecision.year,
            date(2026, 1, 1),
            date(1987, 1, 1),
        ),
    ),
)
def test_partial_birth_date_adapter_orients_calendar_bounds_on_the_age_axis(
    birth_boundary: date,
    precision: BirthDatePrecision,
    as_of: date,
    exclusive_birth_boundary: date,
) -> None:
    """Mutation guard: using the stored boundary as the low age reverses this interval."""

    observation = age_observation_from_verified_birth_date(
        VerifiedBirthDate(
            person_id=PersonId("person-1"),
            household_id=HouseholdId(HOUSEHOLD),
            birth_date=birth_boundary,
            precision=precision,
            verified_by="operator",
            source_kind=ContactSourceKind.operator_seed,
            source_ref="seed:partial-birth-date",
            source_url=None,
            source_date=None,
            recorded_at=datetime(2026, 9, 9, tzinfo=UTC),
        ),
        as_of=as_of,
    )
    expected_low = (as_of - exclusive_birth_boundary).days / 365.2425
    expected_high = (as_of - birth_boundary).days / 365.2425

    assert observation.precision == "year"
    assert observation.years == pytest.approx(expected_low)
    assert observation.interval_at(as_of) == pytest.approx((expected_low, expected_high))
    assert observation.band_low == pytest.approx(expected_low)
    assert observation.band_high == pytest.approx(expected_high)
    assert observation.band_low < observation.band_high


def test_partial_birth_date_context_is_an_interval_not_a_fabricated_age() -> None:
    observation = age_observation_from_verified_birth_date(
        VerifiedBirthDate(
            person_id=PersonId("person-1"),
            household_id=HouseholdId(HOUSEHOLD),
            birth_date=date(1986, 9, 1),
            precision=BirthDatePrecision.month,
            verified_by="operator",
            source_kind=ContactSourceKind.operator_seed,
            source_ref="seed:month-birth-date",
            source_url=None,
            source_date=None,
            recorded_at=datetime(2026, 9, 9, tzinfo=UTC),
        ),
        as_of=date(2026, 9, 9),
    )
    row = LifeStageBuilder().build(
        BuilderInputs(
            HouseholdId(HOUSEHOLD),
            (_profile(),),
            (),
            (),
            age_observations=(observation,),
            as_of=date(2026, 9, 9),
        )
    )[0]

    assert row.availability is MeasurementAvailability.available
    assert row.value is None
    assert row.band_low == pytest.approx(observation.band_low)
    assert row.band_high == pytest.approx(observation.band_high)
    assert isinstance(row.band_low, float)
    assert isinstance(row.band_high, float)


def test_life_stage_module_has_no_numeric_comparison_literals() -> None:
    path = Path(__file__).parents[1] / "src/mip_features/life_stage.py"
    tree = ast.parse(path.read_text())
    assert not any(
        isinstance(node, ast.Compare)
        and any(
            isinstance(comparator, ast.Constant) and isinstance(comparator.value, (int, float))
            for comparator in node.comparators
        )
        for node in ast.walk(tree)
    )


def test_ablation_removes_only_named_keys_and_is_idempotent() -> None:
    source = MeasurementSet(
        household_id=HOUSEHOLD,
        measurements=(
            measurement("personal_capacity_estimate", AssessmentDimension.capacity),
            measurement("regional_property_tie", AssessmentDimension.regional_attachment),
        ),
    )
    once = ablate(source, without=frozenset({"personal_capacity_estimate"}))
    assert [row.feature_key for row in once.measurements] == ["regional_property_tie"]
    assert ablate(once, without=frozenset({"personal_capacity_estimate"})) == once
    assert report(source, without=frozenset({"personal_capacity_estimate"})).to_json()[
        "households"
    ] == (HOUSEHOLD,)


def test_record_feature_admission_callers_are_restricted() -> None:
    root = Path(__file__).resolve().parents[3]
    callers = []
    for path in root.glob("packages/*/src/**/*.py"):
        if "/tests/" in str(path) or "/testing/" in str(path):
            continue
        tree = ast.parse(path.read_text())
        if any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "record_feature_admission"
            for node in ast.walk(tree)
        ):
            callers.append(path.relative_to(root))
    assert sorted(callers) == [
        Path("packages/features/src/mip_features/admission.py"),
        Path("packages/orchestrator/src/mip_orchestrator/adoption_service.py"),
    ]


def test_scoring_does_not_import_features() -> None:
    scoring = Path(__file__).resolve().parents[3] / "packages/scoring/src"
    assert "mip_features" not in "\n".join(path.read_text() for path in scoring.rglob("*.py"))
