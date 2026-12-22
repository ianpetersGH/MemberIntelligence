"""#596 S3: the production profile adapter uses the monotone assessment roll-up."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from mip_contracts.assessment import (
    READINESS_RANK,
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    HouseholdAssessment,
    MeasurementKind,
)
from mip_contracts.config import AppConfig
from mip_contracts.domain import Fact, HouseholdSnapshot, Person, ScoreRow, Slot
from mip_contracts.enums import PersonKind, SlotState, Tier
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.stages import StageConfig, StageContext, StageResult
from mip_orchestrator.bridges import profile_score_adapter
from mip_scoring import ScoringEngine
from mip_scoring.fixtures import SIXDIM_COHORT

NOW = datetime(2026, 9, 9, tzinfo=UTC)
TIER_RANK = {Tier.watch: 0, Tier.C: 1, Tier.B: 2, Tier.A: 3}
COHORT_NAMES = tuple(sorted(set(SIXDIM_COHORT) - {"joint_instrument_two_adults"}))


class _AdapterStore:
    """The exact read surface used by ``profile_score_adapter``."""

    def __init__(
        self,
        profiles: Sequence[PersonProfile],
        slots: dict[PersonId, tuple[Slot, ...]],
        facts: Sequence[Fact],
        *,
        retired: Sequence[ProfileId] = (),
    ) -> None:
        self._profiles = tuple(profiles)
        self._slots = slots
        self._facts = tuple(facts)
        self._retired = frozenset(retired)

    def profiles_for_household(self, _household: HouseholdId) -> list[PersonProfile]:
        return list(self._profiles)

    def effective_slots_for_profile(self, _household: HouseholdId, person: PersonId) -> list[Slot]:
        return list(self._slots[person])

    def supersession_for(self, profile: ProfileId) -> object | None:
        return object() if profile in self._retired else None

    def evidence_records_for(self, _household: HouseholdId) -> list[object]:
        return []

    def facts_for(self, _household: HouseholdId) -> list[Fact]:
        return list(self._facts)

    def get_run(self, _run_id: object) -> None:
        return None


def _person(household: HouseholdId, person_id: PersonId, *, origin: bool) -> Person:
    return Person(
        person_id=person_id,
        household_id=household,
        full_name=str(person_id),
        kind=PersonKind.candidate if origin else PersonKind.household_member,
    )


def _profile(household: HouseholdId, person_id: PersonId, *, origin: bool) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person_id}"),
        household_id=household,
        person_id=person_id,
        display_name=str(person_id),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{person_id}",
        instantiated_at=NOW,
        is_origin_profile=origin,
    )


def _slots_for(
    source: HouseholdSnapshot,
    household: HouseholdId,
    person: PersonId,
    *,
    quiet: bool = False,
) -> tuple[Slot, ...]:
    by_name: dict[str, Slot] = {}
    for slot in source.slots:
        if slot.person_id is not None and str(slot.person_id) != str(source.people[0].person_id):
            continue
        update: dict[str, object] = {"household_id": household, "person_id": person}
        if quiet:
            update.update(
                {
                    "state": SlotState.UNKNOWN,
                    "fact_ref": None,
                    "resolved_by": None,
                    "research_contributed": False,
                }
            )
        by_name[slot.slot_name] = slot.model_copy(update=update)
    return tuple(by_name[name] for name in sorted(by_name))


def _facts_for(source: HouseholdSnapshot, household: HouseholdId) -> tuple[Fact, ...]:
    return tuple(fact.model_copy(update={"household_id": household}) for fact in source.facts)


def _run_case(
    first: HouseholdSnapshot,
    *,
    second: HouseholdSnapshot | None = None,
    second_quiet: bool = False,
    second_retired: bool = False,
) -> tuple[ScoreRow, HouseholdAssessment, StageResult]:
    household = HouseholdId(f"{first.household_id}-rollup")
    first_id = PersonId("s3-first")
    people = [_person(household, first_id, origin=True)]
    profiles = [_profile(household, first_id, origin=True)]
    slots = {first_id: _slots_for(first, household, first_id)}
    facts = list(_facts_for(first, household))
    graph = first.graph
    entry = first.entry
    retired: list[ProfileId] = []
    if second is not None:
        second_id = PersonId("s3-second")
        profile = _profile(household, second_id, origin=False)
        profiles.append(profile)
        slots[second_id] = _slots_for(
            second,
            household,
            second_id,
            quiet=second_quiet or second_retired,
        )
        facts.extend(_facts_for(second, household))
        if second_retired:
            retired.append(profile.profile_id)
        else:
            people.append(_person(household, second_id, origin=False))
        if second.graph.strongest_tie is not None:
            graph = second.graph
        if entry is None:
            entry = second.entry
    snapshot = first.model_copy(
        update={
            "household_id": household,
            "people": people,
            "slots": [slot for rows in slots.values() for slot in rows],
            "facts": facts,
            "graph": graph,
            "entry": entry,
            "measurements": (),
        }
    )
    store = _AdapterStore(profiles, slots, facts, retired=retired)
    result = profile_score_adapter(
        StageContext(
            record=snapshot,
            stage="score",
            config=StageConfig(
                name="score",
                semantics="route",
                settings={"store": store},
            ),
        ),
        ScoringEngine(),
        True,
    )
    assert result is not None
    return (
        ScoreRow.model_validate(result.detail["score"]),
        HouseholdAssessment.model_validate(result.detail["assessment"]),
        result,
    )


def _assert_monotone(before: tuple[ScoreRow, HouseholdAssessment, StageResult], after) -> None:
    before_row, before_assessment, _ = before
    after_row, after_assessment, _ = after
    if before_assessment.opportunity_point is not None:
        assert after_assessment.opportunity_point is not None
        assert after_assessment.opportunity_point >= before_assessment.opportunity_point
        assert before_assessment.opportunity_driver_person_id == PersonId("s3-first")
        assert after_assessment.opportunity_driver_person_id == PersonId("s3-first")
    assert after_assessment.confidence >= before_assessment.confidence
    assert after_assessment.completeness >= before_assessment.completeness
    assert (
        READINESS_RANK[after_assessment.readiness_state]
        >= READINESS_RANK[before_assessment.readiness_state]
    )
    assert TIER_RANK[after_row.tier] >= TIER_RANK[before_row.tier]
    before_dimensions = {row.dimension: row for row in before_assessment.dimensions}
    for dimension in after_assessment.dimensions:
        prior = before_dimensions[dimension.dimension]
        if prior.value is not None:
            assert dimension.value is not None
            assert dimension.value >= prior.value


@settings(max_examples=24, derandomize=True, deadline=None)
@given(
    name=st.sampled_from(COHORT_NAMES),
    quiet_suffix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8),
)
def test_a_random_quiet_second_profile_never_lowers_the_household(
    name: str, quiet_suffix: str
) -> None:
    source = SIXDIM_COHORT[name]
    before = _run_case(source)
    quiet = SIXDIM_COHORT["all_unknown"].model_copy(update={"label": f"quiet-{quiet_suffix}"})

    after = _run_case(source, second=quiet, second_quiet=True)

    _assert_monotone(before, after)


def test_a_strong_second_profile_never_lowers_and_raises_at_least_one_surface() -> None:
    before = _run_case(SIXDIM_COHORT["all_unknown"])
    after = _run_case(
        SIXDIM_COHORT["all_unknown"],
        second=SIXDIM_COHORT["A_full"],
    )

    _assert_monotone(before, after)
    _, before_assessment, _ = before
    _, after_assessment, _ = after
    assert after_assessment.opportunity_point is not None
    assert after_assessment.opportunity_point != before_assessment.opportunity_point


def test_joint_instrument_two_adults_is_credited_once() -> None:
    joint = SIXDIM_COHORT["joint_instrument_two_adults"]
    household = HouseholdId("hh-596-joint-rollup")
    profiles: list[PersonProfile] = []
    people: list[Person] = []
    slots: dict[PersonId, tuple[Slot, ...]] = {}
    for index, source_person in enumerate(joint.people):
        person = PersonId(f"joint-{index}")
        people.append(_person(household, person, origin=index == 0))
        profiles.append(_profile(household, person, origin=index == 0))
        source_slots = tuple(
            slot for slot in joint.slots if slot.person_id == source_person.person_id
        )
        slots[person] = tuple(
            slot.model_copy(update={"household_id": household, "person_id": person})
            for slot in source_slots
        )
    facts = _facts_for(joint, household)
    snapshot = joint.model_copy(
        update={
            "household_id": household,
            "people": people,
            "slots": [slot for rows in slots.values() for slot in rows],
            "facts": facts,
        }
    )
    result = profile_score_adapter(
        StageContext(
            record=snapshot,
            stage="score",
            config=StageConfig(
                name="score",
                semantics="route",
                settings={"store": _AdapterStore(profiles, slots, facts)},
            ),
        ),
        ScoringEngine(),
        True,
    )
    assert result is not None
    assessment = HouseholdAssessment.model_validate(result.detail["assessment"])
    capacity = next(
        row for row in assessment.dimensions if row.dimension is AssessmentDimension.capacity
    )

    single_snapshot = snapshot.model_copy(
        update={"people": people[:1], "slots": list(slots[people[0].person_id])}
    )
    single_result = profile_score_adapter(
        StageContext(
            record=single_snapshot,
            stage="score",
            config=StageConfig(
                name="score",
                semantics="route",
                settings={
                    "store": _AdapterStore(
                        profiles[:1], {people[0].person_id: slots[people[0].person_id]}, facts
                    )
                },
            ),
        ),
        ScoringEngine(),
        True,
    )
    assert single_result is not None
    single_assessment = HouseholdAssessment.model_validate(single_result.detail["assessment"])
    single_capacity = next(
        row for row in single_assessment.dimensions if row.dimension is AssessmentDimension.capacity
    )

    assert capacity.deduplicated_event_keys == ("evt-596-joint-liquidity-1",)
    assert capacity.value == single_capacity.value
    assert len(capacity.measurements) == 2
    assert len({row.contributing_event_keys for row in capacity.measurements}) == 1


def test_a_retired_profile_contributes_no_measurement() -> None:
    before = _run_case(SIXDIM_COHORT["A_full"])
    after = _run_case(
        SIXDIM_COHORT["A_full"],
        second=SIXDIM_COHORT["C_confirmed_tie"],
        second_retired=True,
    )

    _assert_monotone(before, after)
    _, assessment, result = after
    assert PersonId("s3-second") not in {
        person
        for dimension in assessment.dimensions
        for person in dimension.contributing_person_ids
    }
    retired = next(
        row
        for row in result.detail["household_projection"]["profiles"]
        if row["person_id"] == "s3-second"
    )
    assert retired["driving_slots"] == []


def test_supplied_person_and_joint_measurements_keep_their_identity_scope() -> None:
    source = SIXDIM_COHORT["all_unknown"]
    household = HouseholdId("hh-596-supplied-measurement-rollup")
    alice, bob = PersonId("supplied-alice"), PersonId("supplied-bob")
    people = [
        _person(household, alice, origin=True),
        _person(household, bob, origin=False),
    ]
    profiles = [
        _profile(household, alice, origin=True),
        _profile(household, bob, origin=False),
    ]
    slots = {
        alice: _slots_for(source, household, alice, quiet=True),
        bob: _slots_for(source, household, bob, quiet=True),
    }

    def measurement(
        dimension: AssessmentDimension,
        person: PersonId | None,
        value: float,
        attribution: Attribution,
        *,
        event: str,
    ) -> DimensionMeasurement:
        return DimensionMeasurement(
            dimension=dimension,
            person_id=person,
            household_id=household,
            state=AvailabilityState.observed,
            value=value,
            units="normalized",
            denominator="fixture",
            confidence=0.8,
            attribution=attribution,
            kind=MeasurementKind.provisional_heuristic,
            producer="test.s3",
            producer_version="1",
            contributing_event_keys=(event,),
        )

    joint = measurement(
        AssessmentDimension.regional_attachment,
        None,
        0.5,
        Attribution.household_joint,
        event="joint-deed",
    )
    snapshot = source.model_copy(
        update={
            "household_id": household,
            "people": people,
            "slots": [slot for rows in slots.values() for slot in rows],
            "facts": [],
            "measurements": (
                measurement(
                    AssessmentDimension.capacity,
                    alice,
                    0.8,
                    Attribution.personal,
                    event="alice-capacity",
                ),
                measurement(
                    AssessmentDimension.engagement,
                    bob,
                    0.9,
                    Attribution.personal,
                    event="bob-engagement",
                ),
                joint,
            ),
        }
    )
    engine = ScoringEngine(
        AppConfig(
            assessment={
                "weights_version": "s3-adapter-weight-seam",
                "weights": {
                    AssessmentDimension.capacity: 0.05,
                    AssessmentDimension.engagement: 0.70,
                    AssessmentDimension.use_case_fit: 0.05,
                    AssessmentDimension.regional_attachment: 0.10,
                    AssessmentDimension.member_relationships: 0.10,
                    AssessmentDimension.buying_readiness: 0.00,
                },
            }
        )
    )
    result = profile_score_adapter(
        StageContext(
            record=snapshot,
            stage="score",
            config=StageConfig(
                name="score",
                semantics="route",
                settings={"store": _AdapterStore(profiles, slots, ())},
            ),
        ),
        engine,
        True,
    )
    assert result is not None
    assessment = HouseholdAssessment.model_validate(result.detail["assessment"])
    regional = next(
        row
        for row in assessment.dimensions
        if row.dimension is AssessmentDimension.regional_attachment
    )

    assert regional.measurements == (joint,)
    assert regional.deduplicated_event_keys == ("joint-deed",)
    assert assessment.weights_version == "s3-adapter-weight-seam"
    assert assessment.opportunity_driver_person_id == bob
    assert assessment.ranking_driver_person_id == bob
    assert assessment.ranking_assessed_dimension_count == 2


def test_orchestrator_has_one_assessment_rollup_site_and_no_rank_rebuilder() -> None:
    root = Path(__file__).parents[3]
    paths = tuple((root / "packages/orchestrator/src/mip_orchestrator").glob("**/*.py"))
    aggregate_calls: list[tuple[Path, str]] = []
    function_names: set[str] = set()
    forbidden_functions: list[str] = []
    for path in paths:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function_names.add(node.name)
                names = {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
                if node.name.startswith("_projected_") and names & {"Quadrant", "Tier", "Lane"}:
                    forbidden_functions.append(node.name)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "aggregate_household_assessment"
            ):
                aggregate_calls.append((path, node.func.id))

    assert aggregate_calls == [
        (
            root / "packages/orchestrator/src/mip_orchestrator/bridges.py",
            "aggregate_household_assessment",
        )
    ]
    assert forbidden_functions == []
    assert {"_projected_quadrant", "_projected_score_row"}.isdisjoint(function_names)
