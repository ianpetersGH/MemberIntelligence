"""#283 profile-qualified render sections must resolve their own slot surface."""

from __future__ import annotations

from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import SentenceKind, SignalFamily, SlotState
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.render import GroundedSentence, RenderDoc, RenderSection, SlotRef
from mip_gates.assertions import RenderContext, assert_render_sentences_grounded

HOUSEHOLD = HouseholdId("hh-issue-283-render-identity")
ALICE = PersonId("alice-profile")
BOB = PersonId("bob-profile")


def _slot(person_id: PersonId, state: SlotState) -> Slot:
    return Slot(
        household_id=HOUSEHOLD,
        person_id=person_id,
        slot_name="capacity_band",
        family=SignalFamily.capacity,
        state=state,
    )


def _doc(person_id: PersonId) -> RenderDoc:
    return RenderDoc(
        kind="dossier",
        household=HOUSEHOLD,
        sections=[
            RenderSection(
                name=f"profile:{person_id}:evidence:capacity",
                sentences=[
                    GroundedSentence(
                        text="Capacity band is confirmed.",
                        kind=SentenceKind.claim,
                        slot_refs=[SlotRef(household=HOUSEHOLD, slot="capacity_band")],
                    )
                ],
            )
        ],
    )


def test_profile_section_cannot_ground_an_unknown_adult_from_a_second_adults_slot() -> None:
    alice = _slot(ALICE, SlotState.CONFIRMED)
    bob = _slot(BOB, SlotState.UNKNOWN)
    snapshot = HouseholdSnapshot(
        household_id=HOUSEHOLD,
        label="Profile render identity",
        # Put Alice last to prove the legacy name-only lookup would otherwise accept Bob's
        # sentence.  The qualified section must select Bob's own UNKNOWN slot instead.
        slots=[bob, alice],
    )
    context = RenderContext(
        slots=snapshot.slots,
        snapshot=snapshot,
        profile_slots={ALICE: (alice,), BOB: (bob,)},
    )

    reason = assert_render_sentences_grounded(_doc(BOB), context=context)

    assert reason is not None
    assert reason.code == "sentence_ungrounded"
    assert "UNKNOWN" in reason.detail


def test_profile_section_accepts_its_own_resolved_slot() -> None:
    alice = _slot(ALICE, SlotState.CONFIRMED)
    bob = _slot(BOB, SlotState.UNKNOWN)
    snapshot = HouseholdSnapshot(
        household_id=HOUSEHOLD,
        label="Profile render identity",
        slots=[bob, alice],
    )
    context = RenderContext(
        slots=snapshot.slots,
        snapshot=snapshot,
        profile_slots={ALICE: (alice,), BOB: (bob,)},
    )

    assert assert_render_sentences_grounded(_doc(ALICE), context=context) is None
