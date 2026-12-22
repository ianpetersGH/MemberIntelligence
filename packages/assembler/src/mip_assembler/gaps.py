"""The "what we don't know" block — **generated, never authored** (Tech §6, F7.10).

Nobody writes these lines. They are computed from two sources and nothing else:

1. the household's **open applicable slots** — a slot still UNKNOWN is a gap by definition,
   and saying so is what keeps an absence of evidence from reading as evidence of absence
   (F2.6, FR8);
2. the **research outcome states** — truncated, exhausted/refused, ambiguous, NOT_FOUND and
   a ``none_found`` footprint verdict each state themselves here in plain language. A
   household whose research came back empty reads as *"public research found little — this
   is a gap, not a finding"*, never as an implied negative (F7.10).

The run's own ``unknowns`` and ``sources_checked_but_empty`` are the model's words, so they
travel as *attributed quotes* rather than as system statements (F3.17).

Order of dispatch matters: **branch on ``outcome`` before ``identity_status``**. A refusal
is operational, not evidential; treating it as a NOT_FOUND finding would re-import the
never-ABSENT failure through the back door (contracts golden fixtures, refused-run note).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import (
    FootprintVerdict,
    IdentityStatus,
    RunOutcome,
    SentenceKind,
    SignalFamily,
    SlotState,
)
from mip_contracts.render import GroundedSentence, SlotRef
from mip_contracts.research import ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

#: F7.10, verbatim in spirit and close to verbatim in words. This is the sentence the whole
#: block exists to be able to say.
GAP_RESEARCH_FOUND_LITTLE = (
    "Public research found little — this is a gap, not a finding. Nothing here says the "
    "household lacks these signals; it says the public web did not show them."
)

GAP_NO_RESEARCH_YET = (
    "No research pass has run for this household yet, so every open slot below is open for "
    "that reason alone."
)

GAP_TRUNCATED = (
    "The research run stopped at its search ceiling. The categories it did not reach are "
    "unexamined, not empty."
)

GAP_EXHAUSTED = (
    "The research routing chain was exhausted before the public record was read — a "
    "refusal or an outage, not a reading of the household. Nothing here is a statement "
    "about them."
)

GAP_ERROR = "The research run failed before completing. Nothing from it was recorded."


def ambiguous_line(candidate_count: int) -> str:
    return (
        f"Identity could not be separated from {candidate_count} other public "
        "identities under this name and region, so no claims were recorded and the "
        "household is parked pending a disambiguating anchor."
    )


#: The inventory's reader-facing names, keyed by slot. The same map
#: ``dossier._evidence_sections`` and ``html._DEFAULT_SLOT_LABELS`` build.
DEFAULT_SLOT_LABELS: dict[str, str] = {
    spec.slot_name: spec.ui.label for spec in DEFAULT_SLOT_INVENTORY if spec.ui and spec.ui.label
}


def label_for_slot_name(slot_name: str, labels: Mapping[str, str] | None = None) -> str:
    """The reader-facing name of a slot: the inventory's own ``ui.label``.

    One source for the whole render, so a slot is called one thing rather than "Visit
    frequency" in the evidence body and ``visit_frequency`` in the gap block or the
    projection. The internal key still travels — on the sentence's :class:`SlotRef`, where
    a machine reads it and a member does not (#597 S8 readability; §7.2 names
    ``visit_frequency`` a readability failure wherever a reader can see it).

    ``labels`` is the render's own inventory when it has one; the frozen default inventory
    answers for a slot it does not carry, and a slot neither knows is spelled out rather
    than printed as a key.
    """
    if labels is not None and slot_name in labels:
        return labels[slot_name]
    return DEFAULT_SLOT_LABELS.get(slot_name, slot_name.replace("_", " "))


def slot_label(slot: Slot, labels: Mapping[str, str] | None = None) -> str:
    """:func:`label_for_slot_name` for a :class:`Slot`."""
    return label_for_slot_name(slot.slot_name, labels)


def open_slot_line(slot: Slot, labels: Mapping[str, str] | None = None) -> str:
    """Slot labels, not paraphrases and not internal keys.

    The inventory's own descriptions are spec prose — they cite spec sections and, in one
    case, the words "tax-mailing address". A gap line names the slot and says it is open;
    it names it the way the rest of the render names it (:func:`slot_label`).
    """
    return f"{slot.family.value} · {slot_label(slot, labels)}: open, nothing has resolved it."


def _unsourced_slot_line(slot: Slot, labels: Mapping[str, str] | None = None) -> str:
    return (
        f"{slot.family.value} · {slot_label(slot, labels)}: recorded {slot.state.value} but "
        "carries no source on file, so it is shown here as a gap rather than as evidence (FR6)."
    )


def _research_story(snapshot: HouseholdSnapshot, runs: Sequence[ResearchRunRecord]) -> list[str]:
    """Plain-language lines for the research outcome states (F7.10)."""
    lines: list[str] = []
    if not runs:
        flags = snapshot.research
        if flags.research_blocked_ambiguous:
            lines.append(ambiguous_line(0))
        if flags.research_exhausted:
            lines.append(GAP_EXHAUSTED)
        if not lines:
            lines.append(GAP_NO_RESEARCH_YET)
        return lines

    for run in runs:
        # Outcome first, identity second — a refusal is not a finding about the person.
        if run.outcome in {RunOutcome.refused, RunOutcome.exhausted}:
            lines.append(GAP_EXHAUSTED)
            continue
        if run.outcome is RunOutcome.error:
            lines.append(GAP_ERROR)
            continue
        if run.outcome is RunOutcome.truncated:
            lines.append(GAP_TRUNCATED)

        if run.identity_status is IdentityStatus.AMBIGUOUS:
            lines.append(ambiguous_line(len(run.ambiguous_candidates)))
        elif run.identity_status is IdentityStatus.NOT_FOUND:
            lines.append(GAP_RESEARCH_FOUND_LITTLE)
        elif run.footprint_verdict is FootprintVerdict.none_found:
            lines.append(GAP_RESEARCH_FOUND_LITTLE)

    if snapshot.research.research_exhausted and GAP_EXHAUSTED not in lines:
        lines.append(GAP_EXHAUSTED)
    return lines


def _attributed_quotes(runs: Sequence[ResearchRunRecord]) -> list[GroundedSentence]:
    """The run's own gap statements, quoted rather than restated."""
    out: list[GroundedSentence] = []
    for run in runs:
        if run.identity_status is IdentityStatus.NOT_FOUND:
            # The generated F7.10 line is the complete render treatment for NOT_FOUND.
            # Model-supplied unknowns are still research narrative and do not render.
            continue
        attribution = f"{run.model or 'an unrecorded model'}, run {run.run_id}"
        for unknown in run.unknowns:
            out.append(
                GroundedSentence(
                    text=f'"{unknown.strip()}"',
                    kind=SentenceKind.gap,
                    attributed_to=attribution,
                )
            )
        if run.sources_checked_but_empty:
            checked = ", ".join(run.sources_checked_but_empty)
            out.append(
                GroundedSentence(
                    text=f'"checked and found nothing: {checked}"',
                    kind=SentenceKind.gap,
                    attributed_to=attribution,
                )
            )
    return out


def build_gap_sentences(
    *,
    snapshot: HouseholdSnapshot,
    runs: Sequence[ResearchRunRecord],
    inventory: Sequence[SlotSpec],
    unsourced: Sequence[Slot] = (),
) -> list[GroundedSentence]:
    """Generate the block. Deterministic, deduplicated, and derived only from state."""
    sentences: list[GroundedSentence] = []
    seen: set[str] = set()
    #: Reader-facing slot names, from the inventory this render was built against.
    labels = {spec.slot_name: spec.ui.label for spec in inventory if spec.ui and spec.ui.label}

    def add(sentence: GroundedSentence) -> None:
        if sentence.text in seen:
            return
        seen.add(sentence.text)
        sentences.append(sentence)

    # 1. The research story, first: it frames everything under it.
    for line in _research_story(snapshot, runs):
        add(GroundedSentence(text=line, kind=SentenceKind.gap))

    # 2. Resolved-but-unsourced slots. Honest, and rare enough to be a bug report.
    for slot in unsourced:
        add(
            GroundedSentence(
                text=_unsourced_slot_line(slot, labels),
                kind=SentenceKind.gap,
                slot_refs=[SlotRef(household=snapshot.household_id, slot=slot.slot_name)],
            )
        )

    # 3. Every open applicable slot, in inventory order within family order.
    open_slots = [
        slot for slot in snapshot.slots if slot.applicable and slot.state is SlotState.UNKNOWN
    ]
    order = {spec.slot_name: index for index, spec in enumerate(inventory)}
    # The enum's declaration order is the Functional §4 family order (capacity, engagement,
    # affinity, intent, life stage) — the same order the evidence body blocks in.
    family_order = {family: index for index, family in enumerate(SignalFamily)}
    for slot in sorted(
        open_slots,
        key=lambda s: (family_order.get(s.family, 99), order.get(s.slot_name, 99)),
    ):
        add(
            GroundedSentence(
                text=open_slot_line(slot, labels),
                kind=SentenceKind.gap,
                slot_refs=[SlotRef(household=snapshot.household_id, slot=slot.slot_name)],
            )
        )

    # 4. The run's own words, quoted with attribution.
    for quote in _attributed_quotes(runs):
        add(quote)

    return sentences


__all__ = [
    "DEFAULT_SLOT_LABELS",
    "GAP_ERROR",
    "GAP_EXHAUSTED",
    "GAP_NO_RESEARCH_YET",
    "GAP_RESEARCH_FOUND_LITTLE",
    "GAP_TRUNCATED",
    "ambiguous_line",
    "build_gap_sentences",
    "label_for_slot_name",
    "open_slot_line",
    "slot_label",
]
