"""Pure, monotone household projection for profiled adults (ADR-0023 §4--§5).

The projection is a contract-layer transformation, not scoring.  It receives only
already-owned per-person slot and score surfaces, applies max/OR and event-key
deduplication, and cannot map a claim or admit evidence to the scoring engine.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence

from .coverage import RESOLVED_SLOT_STATES, weighted_completeness
from .domain import Slot
from .enums import SlotState, Tier
from .ids import HouseholdId, PersonId
from .person_profile import (
    HouseholdProjection,
    ProfileContribution,
    ProfileProjectionInput,
    ProjectedSlot,
)

_SLOT_STATE_RANK: dict[SlotState, int] = {
    SlotState.UNKNOWN: 0,
    SlotState.ABSENT: 1,
    SlotState.CONTRADICTED: 2,
    SlotState.CONFIRMED: 3,
}
_TIER_RANK: dict[Tier, int] = {
    Tier.watch: 0,
    Tier.C: 1,
    Tier.B: 2,
    Tier.A: 3,
}


def profile_completeness(input_: ProfileProjectionInput) -> float:
    """Return the profile's own denominator, never a household sum.

    A profile-scoring adapter may supply the scorer's established completeness value.  It
    is the same slot-local measurement in the normal path, but accepting it keeps the
    projection faithful to a scored profile surface and never lets a household average
    (or a second profile) alter the denominator.
    """

    slot_completeness = weighted_completeness(slot for slot in input_.slots if slot.applicable)
    return input_.score.completeness if input_.score is not None else slot_completeness


def project_household(
    household_id: HouseholdId,
    inputs: Sequence[ProfileProjectionInput],
    *,
    joint_completeness: float = 0.0,
) -> HouseholdProjection:
    """Project existing profile surfaces with max/OR only.

    Adding an input can only extend maxima or ORs.  In particular, the function does
    not average profile completeness or sum a per-adult score.
    """

    if not inputs:
        raise ValueError("a household projection needs at least one profile input")
    if not 0.0 <= joint_completeness <= 1.0:
        raise ValueError("joint completeness must be between 0 and 1")
    if any(input_.profile.household_id != household_id for input_ in inputs):
        raise ValueError("every projection input must belong to the projected household")
    people = [input_.profile.person_id for input_ in inputs]
    if len(people) != len(set(people)):
        raise ValueError("a profile can appear only once in one projection")

    ordered = tuple(sorted(inputs, key=lambda input_: str(input_.profile.person_id)))
    all_slots: dict[str, list[tuple[ProfileProjectionInput, Slot]]] = {}
    for input_ in ordered:
        for slot in input_.slots:
            if slot.person_id is not None and slot.person_id != input_.profile.person_id:
                raise ValueError("a profile projection may only receive that profile's own slots")
            all_slots.setdefault(slot.slot_name, []).append((input_, slot))

    projected_slots: list[ProjectedSlot] = []
    driving_by_person: dict[PersonId, list[str]] = {
        input_.profile.person_id: [] for input_ in ordered
    }
    for slot_name in sorted(all_slots):
        candidates = all_slots[slot_name]
        winner_input, winner = max(
            candidates,
            key=lambda entry: (
                _SLOT_STATE_RANK[entry[1].state],
                bool(entry[1].research_contributed),
                str(entry[0].profile.person_id),
            ),
        )
        research_contributed = any(
            candidate_slot.research_contributed for _candidate_input, candidate_slot in candidates
        )
        projected_slots.append(
            ProjectedSlot(
                slot_name=slot_name,
                state=winner.state,
                contributing_person_id=winner_input.profile.person_id,
                contributing_fact_ref=winner.fact_ref,
                research_contributed=research_contributed,
            )
        )
        if winner.state in RESOLVED_SLOT_STATES:
            driving_by_person[winner_input.profile.person_id].append(slot_name)

    profile_completenesses = {
        input_.profile.person_id: profile_completeness(input_) for input_ in ordered
    }
    scores = [input_.score for input_ in ordered if input_.score is not None]
    best_tier_rank = max((_TIER_RANK[score.tier] for score in scores), default=None)
    contributions = tuple(
        ProfileContribution(
            person_id=input_.profile.person_id,
            display_name=input_.profile.display_name,
            driving_slots=tuple(sorted(driving_by_person[input_.profile.person_id])),
            completeness=profile_completenesses[input_.profile.person_id],
            research_posture=input_.profile.research_posture,
        )
        for input_ in ordered
    )
    events = tuple(sorted({key for input_ in ordered for key in input_.underlying_event_keys}))
    return HouseholdProjection(
        household_id=household_id,
        profiles=contributions,
        projected_slots=tuple(projected_slots),
        completeness=max(joint_completeness, *profile_completenesses.values()),
        deduplicated_event_keys=events,
        both_strong_bonus_applied=False,
        fit=max((score.fit for score in scores), default=None),
        evidence_strength=max((score.evidence_strength for score in scores), default=None),
        tier_rank=best_tier_rank,
    )


def projected_slot_by_name(projection: HouseholdProjection, slot_name: str) -> ProjectedSlot | None:
    """Read one canonical household slot without fabricating a person key."""

    return next((slot for slot in projection.projected_slots if slot.slot_name == slot_name), None)


def projected_slots_to_legacy_rows(
    projection: HouseholdProjection,
    profile_inputs: Iterable[ProfileProjectionInput],
) -> Iterator[Slot]:
    """Yield compatibility-shaped slot rows while preserving winning provenance."""

    source: dict[tuple[str, PersonId], Slot] = {
        (slot.slot_name, input_.profile.person_id): slot
        for input_ in profile_inputs
        for slot in input_.slots
    }
    for projected in projection.projected_slots:
        original = source.get((projected.slot_name, projected.contributing_person_id))
        if original is None:
            continue
        yield original.model_copy(
            update={
                "person_id": projected.contributing_person_id,
                "state": projected.state,
                "fact_ref": projected.contributing_fact_ref,
                "research_contributed": projected.research_contributed,
            }
        )


__all__ = [
    "profile_completeness",
    "project_household",
    "projected_slot_by_name",
    "projected_slots_to_legacy_rows",
]
