"""Deterministic property checks for the scoring core (Phase 7.14 Item 1)."""

from __future__ import annotations

from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import ResolvedBy, SlotState
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from mip_scoring import ScoringEngine
from mip_scoring.examples import EXAMPLE_A

AT = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)
PROPERTY_SETTINGS = settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=60,
)


def _slot(
    spec: SlotSpec,
    *,
    state: SlotState,
    resolved_by: ResolvedBy | None,
    research_contributed: bool,
) -> Slot:
    resolved = state is not SlotState.UNKNOWN
    return Slot(
        household_id=EXAMPLE_A.household_id,
        slot_name=spec.slot_name,
        family=spec.family,
        state=state,
        value_weight=spec.value_weight,
        as_of=AT if resolved else None,
        resolved_by=resolved_by if resolved else None,
        research_contributed=research_contributed,
    )


@st.composite
def _valid_snapshot(
    draw: st.DrawFn,
    *,
    research_contributed_slots_are_resolved: bool = False,
) -> HouseholdSnapshot:
    """Build a valid snapshot from a subset of the closed inventory.

    A missing slot is a valid partial snapshot at a stage boundary; an UNKNOWN slot is
    explicitly represented when it is present. Research-contributed slots are restricted
    to resolved states for the variant inequality, matching the mapper/store path: a
    research touch that becomes evidence is CONFIRMED or CONTRADICTED, never ABSENT.
    """
    ordered = draw(st.permutations(DEFAULT_SLOT_INVENTORY))
    count = draw(st.integers(min_value=0, max_value=len(ordered)))
    specs = ordered[:count]
    slots: list[Slot] = []

    for spec in specs:
        if research_contributed_slots_are_resolved:
            state = draw(st.sampled_from(tuple(SlotState)))
            if state is SlotState.UNKNOWN:
                resolved_by = None
                research_contributed = False
            elif state is SlotState.ABSENT:
                resolved_by = ResolvedBy.deterministic
                research_contributed = False
            else:
                resolved_by = draw(st.sampled_from(tuple(ResolvedBy)))
                research_contributed = draw(st.booleans())
        else:
            state = draw(st.sampled_from(tuple(SlotState)))
            if state is SlotState.UNKNOWN:
                resolved_by = None
                research_contributed = draw(st.booleans())
            elif state is SlotState.ABSENT:
                # The domain validator deliberately forbids research+ABSENT.
                resolved_by = ResolvedBy.deterministic
                research_contributed = draw(st.booleans())
            else:
                resolved_by = draw(st.sampled_from(tuple(ResolvedBy)))
                research_contributed = draw(st.booleans())
        slots.append(
            _slot(
                spec,
                state=state,
                resolved_by=resolved_by,
                research_contributed=research_contributed,
            )
        )

    # EXAMPLE_A supplies the ordinary, already-built household/entry fixture. Only its
    # generated slot snapshot changes, keeping the property on the public engine API.
    return EXAMPLE_A.model_copy(update={"slots": slots})


@st.composite
def _snapshot_with_confirmed_slot(draw: st.DrawFn) -> tuple[HouseholdSnapshot, str]:
    ordered = draw(st.permutations(DEFAULT_SLOT_INVENTORY))
    count = draw(st.integers(min_value=1, max_value=len(ordered)))
    specs = ordered[:count]
    slots: list[Slot] = []
    for index, spec in enumerate(specs):
        if index == 0:
            state = SlotState.CONFIRMED
            resolved_by = draw(st.sampled_from(tuple(ResolvedBy)))
            research_contributed = draw(st.booleans())
        else:
            state = draw(st.sampled_from(tuple(SlotState)))
            if state is SlotState.UNKNOWN:
                resolved_by = None
            elif state is SlotState.ABSENT:
                resolved_by = ResolvedBy.deterministic
            else:
                resolved_by = draw(st.sampled_from(tuple(ResolvedBy)))
            research_contributed = draw(st.booleans())
        slots.append(
            _slot(
                spec,
                state=state,
                resolved_by=resolved_by,
                research_contributed=research_contributed,
            )
        )
    return EXAMPLE_A.model_copy(update={"slots": slots}), specs[0].slot_name


@st.composite
def _snapshot_with_missing_slot(draw: st.DrawFn) -> tuple[HouseholdSnapshot, SlotSpec]:
    ordered = draw(st.permutations(DEFAULT_SLOT_INVENTORY))
    count = draw(st.integers(min_value=0, max_value=len(ordered) - 1))
    specs = ordered[:count]
    missing = ordered[count]
    slots: list[Slot] = []
    for spec in specs:
        state = draw(st.sampled_from(tuple(SlotState)))
        if state is SlotState.UNKNOWN:
            resolved_by = None
        elif state is SlotState.ABSENT:
            resolved_by = ResolvedBy.deterministic
        else:
            resolved_by = draw(st.sampled_from(tuple(ResolvedBy)))
        slots.append(
            _slot(
                spec,
                state=state,
                resolved_by=resolved_by,
                research_contributed=draw(st.booleans()),
            )
        )
    return EXAMPLE_A.model_copy(update={"slots": slots}), missing


@PROPERTY_SETTINGS
@given(_snapshot_with_confirmed_slot())
def test_removing_a_resolved_slot_never_raises_E(
    case: tuple[HouseholdSnapshot, str],
) -> None:
    snapshot, slot_name = case
    engine = ScoringEngine()
    before = engine.score_household(snapshot)
    after = engine.score_household(
        snapshot.model_copy(
            update={
                "slots": [
                    slot.model_copy(
                        update={
                            "state": SlotState.UNKNOWN,
                            "resolved_by": None,
                            "research_contributed": False,
                            "as_of": None,
                        }
                    )
                    if slot.slot_name == slot_name
                    else slot
                    for slot in snapshot.slots
                ]
            }
        )
    )

    assert after.evidence_strength <= before.evidence_strength


@PROPERTY_SETTINGS
@given(_snapshot_with_missing_slot())
def test_adding_an_unknown_slot_never_changes_E_and_never_raises_C(
    case: tuple[HouseholdSnapshot, SlotSpec],
) -> None:
    snapshot, missing = case
    engine = ScoringEngine()
    before = engine.score_household(snapshot)
    with_unknown = snapshot.model_copy(
        update={
            "slots": [
                *snapshot.slots,
                _slot(
                    missing,
                    state=SlotState.UNKNOWN,
                    resolved_by=None,
                    research_contributed=False,
                ),
            ]
        }
    )
    after = engine.score_household(with_unknown)

    assert after.evidence_strength == before.evidence_strength
    assert after.completeness <= before.completeness


@PROPERTY_SETTINGS
@given(_valid_snapshot(research_contributed_slots_are_resolved=True))
def test_research_free_variant_never_scores_higher_C_than_research_inclusive(
    snapshot: HouseholdSnapshot,
) -> None:
    engine = ScoringEngine()
    inclusive = engine.score_household(snapshot, include_research=True)
    research_free = engine.score_household(snapshot, include_research=False)

    assert research_free.completeness <= inclusive.completeness


@PROPERTY_SETTINGS
@given(_valid_snapshot())
def test_fit_is_bounded_and_deterministic(snapshot: HouseholdSnapshot) -> None:
    engine = ScoringEngine()
    first = engine.score_household(snapshot)
    second = engine.score_household(snapshot)

    assert 0.0 <= first.fit <= 100.0
    assert first.model_dump() == second.model_dump()
