"""Issue #601 S2: executable six-dimension assessment contract."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from mip_contracts.assessment import (
    ASSESSED_STATES,
    ASSESSMENT_REASON_CODES,
    DEFAULT_PROVISIONAL_WEIGHTS,
    FUTURE_BEHAVIORAL_FIELDS,
    READINESS_RANK,
    AssessmentDimension,
    AssessmentState,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    HouseholdAssessment,
    Lane,
    MeasurementKind,
    ProvisionalWeights,
    ReadinessState,
    aggregate_household_assessment,
    assess_dimension,
    opportunity,
    readiness,
)
from mip_contracts.ids import HouseholdId, PersonId

HH = HouseholdId("hh-601")
ALICE = PersonId("alice")
BOB = PersonId("bob")


def measurement(
    dimension: AssessmentDimension,
    value: float | None,
    *,
    person_id: PersonId | None = ALICE,
    state: AvailabilityState | None = None,
    attribution: Attribution = Attribution.personal,
    confidence: float = 0.8,
    producer: str = "tests.issue601",
    event_keys: tuple[str, ...] = (),
    readiness_state: ReadinessState | None = None,
    as_of: datetime | None = None,
) -> DimensionMeasurement:
    if state is None:
        state = AvailabilityState.observed if value is not None else AvailabilityState.unknown
    return DimensionMeasurement(
        dimension=dimension,
        person_id=person_id,
        household_id=HH,
        state=state,
        value=value,
        units="normalized",
        denominator="applicable_submeasures",
        as_of=as_of,
        confidence=confidence,
        attribution=attribution,
        kind=MeasurementKind.provisional_heuristic,
        producer=producer,
        producer_version="1",
        contributing_event_keys=event_keys,
        readiness_state=readiness_state,
    )


def test_assessment_module_keeps_the_scoring_import_surface_closed() -> None:
    forbidden = {
        "evidence",
        "person_profile",
        "profile_projection",
        "roles",
        "role_projection",
        "regional",
        "regional_projection",
        "financial",
        "financial_projection",
        "education",
        "education_projection",
        "conflict_projection",
    }
    path = Path(__file__).parents[1] / "src" / "mip_contracts" / "assessment.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.rsplit(".", 1)[-1] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.rsplit(".", 1)[-1])
    assert imported.isdisjoint(forbidden)


def test_public_enums_reason_codes_and_future_fields_are_closed() -> None:
    assert [dimension.value for dimension in AssessmentDimension] == [
        "capacity",
        "engagement",
        "use_case_fit",
        "regional_attachment",
        "member_relationships",
        "buying_readiness",
    ]
    assert {
        AvailabilityState.observed,
        AvailabilityState.sparse_positive,
        AvailabilityState.confirmed_low,
        AvailabilityState.conflicting,
    } == ASSESSED_STATES
    assert len(ASSESSMENT_REASON_CODES) == len(set(ASSESSMENT_REASON_CODES)) == 15
    assert len(FUTURE_BEHAVIORAL_FIELDS) == 10
    assert {field.owner for field in FUTURE_BEHAVIORAL_FIELDS} == {"#623"}


def test_weights_are_deeply_immutable_and_round_trip_with_their_version() -> None:
    weights = DEFAULT_PROVISIONAL_WEIGHTS
    with pytest.raises(TypeError):
        weights.weights[AssessmentDimension.capacity] = 0.1  # type: ignore[index]
    replay = ProvisionalWeights.model_validate_json(weights.model_dump_json())
    assert replay == weights
    assert replay.version == "sixdim-provisional-1"
    assert sum(replay.weights.values()) == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"weights": {AssessmentDimension.capacity: 1.0}}, "every assessment dimension"),
        (
            {
                "weights": {
                    **DEFAULT_PROVISIONAL_WEIGHTS.weights,
                    AssessmentDimension.buying_readiness: 0.1,
                }
            },
            "buying_readiness weight",
        ),
        (
            {
                "weights": {
                    **DEFAULT_PROVISIONAL_WEIGHTS.weights,
                    AssessmentDimension.capacity: float("nan"),
                }
            },
            "finite number",
        ),
        ({"company_context_max": 0.1}, "fixed at zero"),
    ],
)
def test_weights_refuse_incomplete_nonzero_readiness_and_nonfinite_maps(
    updates: dict[str, object], message: str
) -> None:
    payload = DEFAULT_PROVISIONAL_WEIGHTS.model_dump(mode="json")
    payload.update(updates)
    with pytest.raises(ValidationError, match=message):
        ProvisionalWeights.model_validate(payload)


def test_accepted_near_one_weight_total_keeps_aggregate_arithmetic_bounded() -> None:
    weights = ProvisionalWeights(
        version="near-one-test",
        weights={
            **DEFAULT_PROVISIONAL_WEIGHTS.weights,
            AssessmentDimension.member_relationships: 0.1000000000001,
        },
    )
    rows = [
        measurement(dimension, 1.0, confidence=1.0)
        for dimension in AssessmentDimension
        if dimension is not AssessmentDimension.buying_readiness
    ]
    result = aggregate_household_assessment(HH, [rows], weights=weights)
    assert sum(weights.weights.values()) == pytest.approx(1.0)
    assert result.opportunity_point == 100.0
    assert result.confidence == result.completeness == result.assessed_weight == 1.0


def test_weight_validation_preserves_zero_weights_and_exact_replay() -> None:
    values = (
        0.1511123544515023,
        0.028640634996353005,
        0.5157734269021391,
        0.3044735836500055,
        0.0,
        0.0,
    )
    weights = ProvisionalWeights(
        version="zero-weight-rounding-test",
        weights=dict(zip(AssessmentDimension, values, strict=True)),
    )
    assert all(0.0 <= value <= 1.0 for value in weights.weights.values())
    assert weights.weights[AssessmentDimension.member_relationships] == 0.0
    assert ProvisionalWeights.model_validate_json(weights.model_dump_json()) == weights
    rows = [
        measurement(dimension, 1.0, confidence=1.0)
        for dimension in AssessmentDimension
        if dimension is not AssessmentDimension.buying_readiness
    ]
    result = aggregate_household_assessment(HH, [rows], weights=weights)
    assert result.opportunity_point == 100.0
    assert result.confidence == pytest.approx(1.0)
    assert result.completeness == pytest.approx(1.0)
    assert result.assessed_weight == pytest.approx(1.0)


@pytest.mark.parametrize("state", list(AvailabilityState))
def test_measurement_value_is_present_exactly_for_assessed_states(
    state: AvailabilityState,
) -> None:
    value = 0.5 if state in ASSESSED_STATES else None
    row = measurement(AssessmentDimension.capacity, value, state=state)
    assert (row.value is not None) == (state in ASSESSED_STATES)
    with pytest.raises(ValidationError, match="present exactly"):
        measurement(
            AssessmentDimension.capacity,
            None if value is not None else 0.5,
            state=state,
        )


def test_measurement_refuses_bad_identity_ranges_dates_and_unavailable_events() -> None:
    base = measurement(AssessmentDimension.capacity, 0.5).model_dump()
    invalid = [
        ({**base, "person_id": None}, "reserved for household_joint"),
        (
            {
                **base,
                "window_start": date(2026, 2, 1),
                "window_end": date(2026, 1, 1),
            },
            "window_start",
        ),
        (
            {
                **base,
                "uncertainty_low": 0.7,
                "uncertainty_high": 0.9,
            },
            "within its uncertainty",
        ),
        (
            {
                **base,
                "state": AvailabilityState.unavailable,
                "value": None,
                "contributing_event_keys": ("event",),
            },
            "cannot carry",
        ),
    ]
    for payload, message in invalid:
        with pytest.raises(ValidationError, match=message):
            DimensionMeasurement.model_validate(payload)


def test_readiness_state_is_explicit_and_never_inferred_from_value() -> None:
    with pytest.raises(ValidationError, match="explicit assessed state"):
        measurement(AssessmentDimension.buying_readiness, 0.99)
    signal = measurement(
        AssessmentDimension.buying_readiness,
        0.99,
        readiness_state=ReadinessState.signal,
    )
    pipeline = measurement(
        AssessmentDimension.buying_readiness,
        0.01,
        readiness_state=ReadinessState.in_pipeline,
        producer="tests.pipeline",
    )
    assert readiness([signal, pipeline]) == (ReadinessState.in_pipeline, 1.0)


def test_readiness_refuses_property_or_other_nonreadiness_inputs() -> None:
    for dimension in (
        AssessmentDimension.capacity,
        AssessmentDimension.regional_attachment,
        AssessmentDimension.use_case_fit,
    ):
        with pytest.raises(ValueError, match="only buying_readiness"):
            readiness([measurement(dimension, 1.0)])


def test_all_unknown_is_unassessed_with_zero_support() -> None:
    result = aggregate_household_assessment(
        HH,
        [[measurement(dimension, None) for dimension in AssessmentDimension]],
    )
    assert result.assessment_state is AssessmentState.unassessed
    assert result.opportunity_point is None
    assert result.ranking_opportunity_point is None
    assert result.lane is Lane.unassessed
    assert result.confidence == result.completeness == result.assessed_weight == 0.0


def test_one_strong_dimension_is_headline_only_and_two_qualified_dimensions_rank() -> None:
    one = aggregate_household_assessment(HH, [[measurement(AssessmentDimension.capacity, 1.0)]])
    assert one.opportunity_point == 100.0
    assert one.ranking_opportunity_point is None
    assert one.lane is Lane.thin_evidence

    two = aggregate_household_assessment(
        HH,
        [
            [
                measurement(AssessmentDimension.capacity, 0.5),
                measurement(AssessmentDimension.regional_attachment, 0.5),
            ]
        ],
    )
    assert two.ranking_opportunity_point == pytest.approx(50.0)
    assert two.ranking_assessed_weight == pytest.approx(0.50)
    assert two.ranking_assessed_dimension_count == 2
    assert two.lane is Lane.ranked


def test_confirmed_low_changes_same_profile_point_while_missing_does_not() -> None:
    unknown = aggregate_household_assessment(
        HH,
        [
            [
                measurement(AssessmentDimension.capacity, 1.0),
                measurement(AssessmentDimension.engagement, None),
            ]
        ],
    )
    unavailable = aggregate_household_assessment(
        HH,
        [
            [
                measurement(AssessmentDimension.capacity, 1.0),
                measurement(
                    AssessmentDimension.engagement,
                    None,
                    state=AvailabilityState.unavailable,
                ),
            ]
        ],
    )
    low = aggregate_household_assessment(
        HH,
        [
            [
                measurement(AssessmentDimension.capacity, 1.0),
                measurement(
                    AssessmentDimension.engagement,
                    0.0,
                    state=AvailabilityState.confirmed_low,
                ),
            ]
        ],
    )
    assert unknown.opportunity_point == unavailable.opportunity_point == 100.0
    assert unknown.confidence == unavailable.confidence
    assert unknown.completeness == unavailable.completeness
    assert low.opportunity_point == pytest.approx(100 * 0.30 / 0.45)


def test_unavailable_share_is_unique_disclosure_and_never_a_support_penalty() -> None:
    base = [
        measurement(AssessmentDimension.capacity, 0.8),
        measurement(AssessmentDimension.engagement, None),
    ]
    unknown = aggregate_household_assessment(HH, [base])
    once = aggregate_household_assessment(
        HH,
        [
            [
                base[0],
                base[1].model_copy(update={"state": AvailabilityState.unavailable}),
            ]
        ],
    )
    twice = aggregate_household_assessment(
        HH,
        [
            [
                base[0],
                base[1].model_copy(update={"state": AvailabilityState.unavailable}),
                measurement(
                    AssessmentDimension.engagement,
                    None,
                    state=AvailabilityState.unavailable,
                    producer="tests.second_inactive_source",
                ),
            ]
        ],
    )
    assert (once.opportunity_point, once.confidence, once.completeness) == (
        unknown.opportunity_point,
        unknown.confidence,
        unknown.completeness,
    )
    assert once.unavailable_share == twice.unavailable_share == pytest.approx(0.15)


def test_sparse_headline_cannot_borrow_another_profiles_ranking_support() -> None:
    result = aggregate_household_assessment(
        HH,
        [
            [measurement(AssessmentDimension.capacity, 1.0, person_id=ALICE)],
            [
                measurement(AssessmentDimension.capacity, 0.6, person_id=BOB),
                measurement(AssessmentDimension.regional_attachment, 0.6, person_id=BOB),
            ],
        ],
    )
    assert result.opportunity_point == 100.0
    assert result.opportunity_driver_person_id == ALICE
    assert result.ranking_opportunity_point == pytest.approx(60.0)
    assert result.ranking_driver_person_id == BOB
    assert result.ranking_assessed_weight == pytest.approx(0.50)
    assert result.ranking_assessed_dimension_count == 2


def test_dimension_maxima_are_display_only_and_never_form_a_synthetic_profile() -> None:
    result = aggregate_household_assessment(
        HH,
        [
            [measurement(AssessmentDimension.capacity, 1.0, person_id=ALICE)],
            [
                measurement(AssessmentDimension.engagement, 0.5, person_id=BOB),
                measurement(AssessmentDimension.use_case_fit, 0.5, person_id=BOB),
            ],
        ],
    )
    assert {row.dimension: row.value for row in result.dimensions}[
        AssessmentDimension.capacity
    ] == 1.0
    assert result.opportunity_point == 100.0
    assert result.ranking_opportunity_point == 50.0
    assert result.ranking_driver_person_id == BOB
    assert result.ranking_assessed_weight == pytest.approx(0.40)


def test_opportunity_helper_refuses_duplicate_dimensions_and_household_display_rows() -> None:
    alice = assess_dimension([measurement(AssessmentDimension.capacity, 0.8)])
    with pytest.raises(ValueError, match="duplicate dimensions"):
        opportunity([alice, alice])
    mixed_people = assess_dimension([measurement(AssessmentDimension.capacity, 0.9, person_id=BOB)])
    with pytest.raises(ValueError, match="mix person profiles"):
        opportunity(
            [
                alice,
                mixed_people.model_copy(update={"dimension": AssessmentDimension.engagement}),
            ]
        )
    wrong_household = assess_dimension(
        [
            measurement(AssessmentDimension.engagement, 0.5).model_copy(
                update={"household_id": HouseholdId("other")}
            )
        ]
    )
    with pytest.raises(ValueError, match="mix households"):
        opportunity([alice, wrong_household])


def test_other_profiles_conflict_does_not_shrink_existing_display_maximum() -> None:
    result = aggregate_household_assessment(
        HH,
        [
            [measurement(AssessmentDimension.capacity, 1.0, person_id=ALICE)],
            [
                measurement(
                    AssessmentDimension.capacity,
                    0.2,
                    person_id=BOB,
                    state=AvailabilityState.conflicting,
                )
            ],
        ],
    )
    capacity = result.dimensions[0]
    assert capacity.value == 1.0
    assert capacity.conflict_present is True


def test_context_rows_are_capped_and_excluded_before_scoring_value_selection() -> None:
    personal = measurement(AssessmentDimension.capacity, 0.1)
    family = measurement(
        AssessmentDimension.capacity,
        0.4,
        attribution=Attribution.family_proxy,
        producer="tests.family",
    )
    result = aggregate_household_assessment(HH, [[personal, family]])
    assert result.opportunity_point == pytest.approx(10.0)
    assert result.dimensions[0].value == pytest.approx(0.4)
    assert "family_proxy_context" in result.reason_codes
    with pytest.raises(ValueError, match="context cap"):
        aggregate_household_assessment(
            HH,
            [[family.model_copy(update={"value": 0.41})]],
        )


def test_company_capacity_and_over_cap_possible_path_are_refused() -> None:
    with pytest.raises(ValidationError, match="company_or_fund"):
        measurement(
            AssessmentDimension.capacity,
            0.1,
            attribution=Attribution.company_or_fund,
        )
    with pytest.raises(ValueError, match="possible_path"):
        assess_dimension(
            [
                measurement(
                    AssessmentDimension.member_relationships,
                    0.41,
                    attribution=Attribution.possible_path,
                )
            ]
        )


def test_context_only_prominence_has_no_assessed_opportunity_mass() -> None:
    result = aggregate_household_assessment(
        HH,
        [
            [
                measurement(
                    AssessmentDimension.use_case_fit,
                    1.0,
                    producer="mip_contracts.slots.public_profile_prominence",
                )
            ]
        ],
    )
    assert result.opportunity_point is None
    assert result.assessed_weight == 0.0
    assert result.lane is Lane.unassessed


def test_same_event_keeps_distinct_qualifications_but_deduplicates_display_key() -> None:
    event = ("shared-event",)
    observed = measurement(
        AssessmentDimension.capacity,
        1.0,
        confidence=0.3,
        event_keys=event,
    )
    conflicting = measurement(
        AssessmentDimension.capacity,
        0.2,
        confidence=0.9,
        state=AvailabilityState.conflicting,
        event_keys=event,
        producer="tests.contradiction",
    )
    forward = assess_dimension([observed, conflicting])
    reverse = assess_dimension([conflicting, observed])
    assert forward == reverse
    assert forward.value == pytest.approx(0.5)
    assert forward.confidence == pytest.approx(0.9)
    assert forward.conflict_present
    assert forward.deduplicated_event_keys == event


def test_shared_event_across_people_is_counted_once_at_household_display() -> None:
    result = aggregate_household_assessment(
        HH,
        [
            [measurement(AssessmentDimension.regional_attachment, 0.7, event_keys=("deed",))],
            [
                measurement(
                    AssessmentDimension.regional_attachment,
                    0.7,
                    person_id=BOB,
                    event_keys=("deed",),
                )
            ],
        ],
    )
    regional = result.dimensions[
        list(AssessmentDimension).index(AssessmentDimension.regional_attachment)
    ]
    assert regional.value == pytest.approx(0.7)
    assert regional.deduplicated_event_keys == ("deed",)


def test_grouping_refuses_wrong_household_mixed_people_and_duplicate_groups() -> None:
    wrong_household = measurement(AssessmentDimension.capacity, 0.5).model_copy(
        update={"household_id": HouseholdId("wrong")}
    )
    with pytest.raises(ValueError, match="supplied household"):
        aggregate_household_assessment(HH, [[wrong_household]])
    with pytest.raises(ValueError, match="mix person"):
        aggregate_household_assessment(
            HH,
            [
                [
                    measurement(AssessmentDimension.capacity, 0.5),
                    measurement(AssessmentDimension.engagement, 0.5, person_id=BOB),
                ]
            ],
        )
    with pytest.raises(ValueError, match="duplicate person"):
        aggregate_household_assessment(
            HH,
            [
                [measurement(AssessmentDimension.capacity, 0.5)],
                [measurement(AssessmentDimension.engagement, 0.5)],
            ],
        )


def test_joint_only_candidate_survives_profile_attachment_and_uses_null_driver() -> None:
    joint = measurement(
        AssessmentDimension.capacity,
        0.9,
        person_id=None,
        attribution=Attribution.household_joint,
    )
    only = aggregate_household_assessment(HH, [[joint]])
    attached = aggregate_household_assessment(
        HH,
        [[joint], [measurement(AssessmentDimension.capacity, 0.2, person_id=ALICE)]],
    )
    assert only.opportunity_point == attached.opportunity_point == 90.0
    assert attached.opportunity_driver_person_id == ALICE


def test_custom_weight_policy_controls_conflict_caps_and_ranking_gate() -> None:
    custom = ProvisionalWeights(
        version="test-custom-1",
        weights=DEFAULT_PROVISIONAL_WEIGHTS.weights,
        ranked_lane_min_assessed_weight=0.10,
        ranked_lane_min_assessed_dimensions=1,
        conflicting_shrink=0.25,
        possible_path_max=0.80,
        family_proxy_max=0.80,
    )
    conflict = measurement(
        AssessmentDimension.capacity,
        0.8,
        state=AvailabilityState.conflicting,
    )
    result = aggregate_household_assessment(HH, [[conflict]], weights=custom)
    assert result.opportunity_point == pytest.approx(20.0)
    assert result.ranking_opportunity_point == pytest.approx(20.0)
    assert result.weights_version == custom.version
    assert HouseholdAssessment.model_validate_json(result.model_dump_json()) == result
    possible = measurement(
        AssessmentDimension.member_relationships,
        0.75,
        attribution=Attribution.possible_path,
    )
    assert assess_dimension([possible], weights=custom).value == pytest.approx(0.75)


def test_tie_break_uses_smallest_full_person_id_including_prefixes() -> None:
    a = measurement(AssessmentDimension.capacity, 1.0, person_id=PersonId("a"))
    aa = measurement(AssessmentDimension.capacity, 1.0, person_id=PersonId("aa"))
    result = aggregate_household_assessment(HH, [[aa], [a]])
    assert result.opportunity_driver_person_id == PersonId("a")


def test_mixed_naive_and_aware_as_of_values_are_total_and_deterministic() -> None:
    naive = measurement(
        AssessmentDimension.capacity,
        0.5,
        as_of=datetime(2026, 1, 1, 12),  # noqa: DTZ001 - legacy snapshots may be naive
    )
    aware = measurement(
        AssessmentDimension.engagement,
        0.5,
        as_of=datetime(2026, 1, 1, 11, tzinfo=UTC),
    )
    result = aggregate_household_assessment(HH, [[aware, naive]])
    assert result.as_of == naive.as_of


def _ordinal(result: HouseholdAssessment) -> tuple[int, int, int]:
    return (
        {Lane.unassessed: 0, Lane.thin_evidence: 1, Lane.ranked: 2}[result.lane],
        {AssessmentState.unassessed: 0, AssessmentState.partial: 1, AssessmentState.assessed: 2}[
            result.assessment_state
        ],
        READINESS_RANK[result.readiness_state],
    )


@settings(derandomize=True, max_examples=75, deadline=None)
@given(
    first_capacity=st.floats(min_value=0, max_value=1, allow_nan=False),
    first_regional=st.floats(min_value=0, max_value=1, allow_nan=False),
    added_capacity=st.floats(min_value=0, max_value=1, allow_nan=False),
    added_engagement=st.floats(min_value=0, max_value=1, allow_nan=False),
    added_readiness=st.floats(min_value=0, max_value=1, allow_nan=False),
)
def test_adding_a_profile_never_lowers_household_maxima_or_ordinals(
    first_capacity: float,
    first_regional: float,
    added_capacity: float,
    added_engagement: float,
    added_readiness: float,
) -> None:
    first = [
        measurement(AssessmentDimension.capacity, first_capacity, person_id=ALICE),
        measurement(AssessmentDimension.regional_attachment, first_regional, person_id=ALICE),
    ]
    second = [
        measurement(AssessmentDimension.capacity, added_capacity, person_id=BOB),
        measurement(AssessmentDimension.engagement, added_engagement, person_id=BOB),
        measurement(
            AssessmentDimension.buying_readiness,
            added_readiness,
            person_id=BOB,
            readiness_state=ReadinessState.signal,
        ),
    ]
    before = aggregate_household_assessment(HH, [first])
    after = aggregate_household_assessment(HH, [first, second])
    for field in (
        "opportunity_point",
        "ranking_opportunity_point",
        "confidence",
        "completeness",
        "assessed_weight",
        "unavailable_share",
    ):
        earlier = getattr(before, field)
        later = getattr(after, field)
        if earlier is not None:
            assert later is not None and later >= earlier
    before_dimensions = {row.dimension: row.value for row in before.dimensions}
    after_dimensions = {row.dimension: row.value for row in after.dimensions}
    for dimension, earlier in before_dimensions.items():
        if earlier is not None:
            assert after_dimensions[dimension] is not None
            assert float(after_dimensions[dimension]) >= earlier
    assert all(
        later >= earlier for earlier, later in zip(_ordinal(before), _ordinal(after), strict=True)
    )


def test_household_model_refuses_duplicate_dimensions_and_inconsistent_ranking_support() -> None:
    valid = aggregate_household_assessment(
        HH,
        [
            [
                measurement(AssessmentDimension.capacity, 0.5),
                measurement(AssessmentDimension.regional_attachment, 0.5),
            ]
        ],
    )
    payload = valid.model_dump()
    payload["dimensions"] = (*valid.dimensions[:-1], valid.dimensions[0])
    with pytest.raises(ValidationError, match="six dimensions exactly once"):
        HouseholdAssessment.model_validate(payload)
    payload = valid.model_dump()
    payload.update(
        ranking_opportunity_point=None,
        ranking_assessed_weight=0.5,
        ranking_assessed_dimension_count=2,
        lane=Lane.thin_evidence,
    )
    with pytest.raises(ValidationError, match="ranking (driver|support)"):
        HouseholdAssessment.model_validate(payload)
