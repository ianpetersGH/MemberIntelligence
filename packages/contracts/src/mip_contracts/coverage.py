"""The one coverage projection three components must agree on (Issue #71, Functional §7).

``assembler`` projects the panel, ``gates`` re-derives it to verify the render, and
``workbench`` displays the persisted one. Under the component dependency rail those three
packages share exactly one dependency — ``contracts`` — so the shared *function* lives
here rather than being copied into each of them. Four hand copies of the same arithmetic
is precisely how the shipped fixtures came to disagree with their own header sentence.

Two deliberate deviations from the usual "``contracts`` holds no runtime logic" rail are
recorded rather than hidden:

* :func:`evaluate_applicability` moved here from ``mip_scoring.evidence`` (Architecture
  E.10 assigned its evaluation to ``scoring``). ``scoring`` re-exports it, so its public
  name is unchanged; the move exists because the *panel denominator must be the score's
  denominator*, and ``assembler`` and ``gates`` cannot import ``scoring``. The predicate
  language is still declared in :mod:`mip_contracts.slots` — this is its evaluator, not a
  second definition.
* :data:`STATE_GLYPHS` and :data:`FAMILY_TITLES` are display strings. They are here
  because Functional §4's four states must read identically in Markdown, HTML, PDF and the
  workbench, and "distinct without colour" is a contract, not a theme.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .domain import Fact, HouseholdSnapshot, Slot
from .enums import IdentityStatus, SignalFamily, SlotState
from .ids import FactId, RunId
from .render import CoveragePanel, CoverageSegment
from .research import ResearchRunRecord
from .slots import ALWAYS, DEFAULT_SLOT_INVENTORY, ApplicabilityPredicate, PredicateKind, SlotSpec

#: Exactly ``CONFIRMED | CONTRADICTED | ABSENT`` (Issue #71, Functional §4). UNKNOWN is
#: open and lowers completeness only. No other state coercion is permitted, which is why
#: this is one frozen set rather than a literal re-typed at each call site.
RESOLVED_SLOT_STATES: frozenset[SlotState] = frozenset(
    {SlotState.CONFIRMED, SlotState.CONTRADICTED, SlotState.ABSENT}
)

#: The enum's declaration order *is* the Functional §4 order, so there is one place for it.
FAMILY_ORDER: tuple[SignalFamily, ...] = tuple(SignalFamily)

FAMILY_TITLES: dict[SignalFamily, str] = {
    SignalFamily.capacity: "Capacity",
    SignalFamily.engagement: "Engagement",
    SignalFamily.affinity: "Affinity",
    SignalFamily.intent: "Intent",
    SignalFamily.life_stage: "Life stage",
}

#: Colour is never the only signal (Issue #71 state table).
STATE_GLYPHS: dict[SlotState, str] = {
    SlotState.CONFIRMED: "✓",
    SlotState.CONTRADICTED: "✗",
    SlotState.ABSENT: "∅",
    SlotState.UNKNOWN: "·",
}

LEGEND_TEXT = "Legend: [✓] CONFIRMED  [✗] CONTRADICTED  [∅] ABSENT  [·] UNKNOWN"

#: One string, not two. Markdown carries no geometry, but the sentence describes what the
#: *weight* means in every format, and two wordings for one rule is a drift surface.
NOTE_TEXT = (
    "Note: Segment widths and weights represent completeness contribution, not evidence strength."
)

MATRIX_HEADER = "| Family | Signal | State | Weight |"
MATRIX_RULE = "|---|---|---|---:|"


def evaluate_applicability(predicate: ApplicabilityPredicate, snapshot: HouseholdSnapshot) -> bool:
    """Evaluate a declared predicate (Architecture E.10).

    Re-exported by :mod:`mip_scoring.evidence`, which is where this used to live.
    """
    if predicate.kind is PredicateKind.always:
        return True
    if predicate.kind is PredicateKind.entry_kind_in:
        return snapshot.entry is not None and snapshot.entry.kind in predicate.entry_kinds
    attribute = predicate.attribute or ""
    if predicate.kind is PredicateKind.attribute_present:
        return attribute in snapshot.attributes
    if predicate.kind is PredicateKind.attribute_true:
        return bool(snapshot.attributes.get(attribute))
    if predicate.kind is PredicateKind.attribute_equals:
        return snapshot.attributes.get(attribute) == predicate.value
    raise AssertionError(f"unhandled predicate kind {predicate.kind!r}")


def suppressed_research_run_id(
    snapshot: HouseholdSnapshot, runs: Sequence[ResearchRunRecord]
) -> RunId | None:
    """The current NOT_FOUND run whose output must remain a gap, not dossier content.

    Lifted out of ``DossierInputs`` so the gate can compute the identical value from the
    identical inputs instead of trusting the document to have applied it.
    """
    if not runs:
        return None
    last_run_id = snapshot.research.last_run_id
    run = runs[-1]
    for candidate in runs:
        if last_run_id is not None and candidate.run_id == last_run_id:
            run = candidate
            break
    return run.run_id if run.identity_status is IdentityStatus.NOT_FOUND else None


def _facts_by_id(facts: Iterable[Fact]) -> dict[FactId, Fact]:
    return {fact.fact_id: fact for fact in facts}


def _backing_fact(slot: Slot, by_id: Mapping[FactId, Fact], facts: Sequence[Fact]) -> Fact | None:
    """Mirror of ``mip_assembler.dossier.fact_for_slot``, including the operator-seed
    fallback, so the panel's suppression seam and the evidence body's agree exactly."""
    if slot.fact_ref is not None:
        found = by_id.get(slot.fact_ref)
        if found is not None:
            return found
    for fact in facts:
        if fact.body.get("slot") == slot.slot_name:
            return fact
    return None


def coverage_slots(
    slots: Iterable[Slot],
    *,
    include_research: bool,
    inventory: Sequence[SlotSpec] = DEFAULT_SLOT_INVENTORY,
    snapshot: HouseholdSnapshot | None = None,
    facts: Sequence[Fact] = (),
    suppressed_run_id: RunId | None = None,
) -> tuple[Slot, ...]:
    """The active coverage set, in panel order.

    Identical filter order to :func:`mip_scoring.evidence.build_evidence` — variant first,
    so it lands on the denominator as well as the numerator — plus the two seams the panel
    owns:

    * ``suppressed_run_id`` drops slots whose backing fact came from the current NOT_FOUND
      research run. The evidence body already withholds those rows; a panel that still
      showed the slot resolved would reinstate the withheld finding as a glyph.
    * ordering is ``FAMILY_ORDER`` then inventory index, because the panel is read as five
      family rows and the score is not read at all.

    ``snapshot`` supplies the attribute/entry context applicability predicates read. When
    it is omitted the predicate filter cannot run and only the declared ``slot.applicable``
    flag applies; every production caller passes it.
    """
    index = {spec.slot_name: position for position, spec in enumerate(inventory)}
    specs = {spec.slot_name: spec for spec in inventory}
    by_id = _facts_by_id(facts)

    active: list[Slot] = []
    for slot in slots:
        if not include_research and slot.research_contributed:
            continue
        if not slot.applicable:
            continue
        if snapshot is not None:
            spec = specs.get(slot.slot_name)
            predicate = spec.applicability if spec is not None else ALWAYS
            if not evaluate_applicability(predicate, snapshot):
                continue
        if suppressed_run_id is not None:
            fact = _backing_fact(slot, by_id, facts)
            if fact is not None and fact.research_run_id == suppressed_run_id:
                continue
        active.append(slot)

    family_rank = {family: position for position, family in enumerate(FAMILY_ORDER)}
    return tuple(
        sorted(
            active,
            key=lambda s: (
                family_rank.get(s.family, len(family_rank)),
                index.get(s.slot_name, len(index)),
                s.slot_name,
            ),
        )
    )


def build_panel(
    slots: Iterable[Slot],
    *,
    include_research: bool,
    scored: bool,
    inventory: Sequence[SlotSpec] = DEFAULT_SLOT_INVENTORY,
    snapshot: HouseholdSnapshot | None = None,
    facts: Sequence[Fact] = (),
    suppressed_run_id: RunId | None = None,
) -> CoveragePanel:
    """Project a panel from authoritative slot state. No facts, claims, URLs, private
    values or research narrative enter it — only label, family, state and weight."""
    specs = {spec.slot_name: spec for spec in inventory}
    active = coverage_slots(
        slots,
        include_research=include_research,
        inventory=inventory,
        snapshot=snapshot,
        facts=facts,
        suppressed_run_id=suppressed_run_id,
    )
    segments = []
    for slot in active:
        spec = specs.get(slot.slot_name)
        label = spec.ui.label if spec and spec.ui and spec.ui.label else slot.slot_name
        segments.append(
            CoverageSegment(
                slot=slot.slot_name,
                label=label,
                family=slot.family,
                state=slot.state,
                value_weight=slot.value_weight,
            )
        )
    return CoveragePanel(include_research=include_research, scored=scored, segments=segments)


def fmt_weight(value: float) -> str:
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.1f}"


def weighted_completeness(segments: Iterable[Slot | CoverageSegment]) -> float:
    """The Issue #71 formula, once. Resolved weight over applicable weight."""
    items = list(segments)
    denominator = sum(item.value_weight for item in items)
    if denominator <= 0.0:
        return 0.0
    numerator = sum(item.value_weight for item in items if item.state in RESOLVED_SLOT_STATES)
    return numerator / denominator


@dataclass(frozen=True)
class CoverageSummary:
    """The three strings and two counts every renderer needs, computed in one place."""

    resolved_count: int
    applicable_count: int
    weighted_completeness: float
    percent_text: str
    summary_text: str
    legend_text: str = LEGEND_TEXT
    note_text: str = NOTE_TEXT


def summarize(panel: CoveragePanel) -> CoverageSummary:
    """Summary line for a panel.

    The scored/unscored wording comes from ``panel.scored`` — a persisted field — not from
    sniffing the rendered title for ``" · C "``. Without a score there is no score variant
    to claim, so the metric is labelled "current coverage" (Issue #71, weight semantics).
    """
    resolved_count = sum(1 for seg in panel.segments if seg.state in RESOLVED_SLOT_STATES)
    applicable_count = len(panel.segments)
    fraction = weighted_completeness(panel.segments)
    percent = fraction * 100.0
    percent_text = f"{percent:.0f}%" if float(percent).is_integer() else f"{percent:.1f}%"
    metric = "weighted completeness" if panel.scored else "current coverage"
    return CoverageSummary(
        resolved_count=resolved_count,
        applicable_count=applicable_count,
        weighted_completeness=fraction,
        percent_text=percent_text,
        summary_text=(
            f"Coverage: {resolved_count} of {applicable_count} applicable slots resolved"
            f" ({percent_text} {metric})."
        ),
    )


def matrix_lines(panel: CoveragePanel) -> list[str]:
    """The canonical Markdown/email serialization of a panel.

    ``markdown`` renders these lines and ``grounding`` traces against these lines, so the
    grounding walk exact-matches the serializer's own output instead of whitelisting a
    ``"Coverage:"`` prefix that any injected line could wear.
    """
    summary = summarize(panel)
    lines = [
        summary.summary_text,
        summary.legend_text,
        summary.note_text,
        "",
        MATRIX_HEADER,
        MATRIX_RULE,
    ]
    lines.extend(matrix_row(seg) for seg in panel.segments)
    return lines


def matrix_row(segment: CoverageSegment) -> str:
    family_title = FAMILY_TITLES.get(segment.family, segment.family.value)
    glyph = STATE_GLYPHS.get(segment.state, "·")
    return (
        f"| {family_title} | {segment.label} | {glyph} {segment.state.value}"
        f" | {fmt_weight(segment.value_weight)} |"
    )


def accessible_label(segment: CoverageSegment) -> str:
    """Human label, canonical slot name, state, family and weight — the Issue #71
    accessibility requirement, in one string every format reuses."""
    family_title = FAMILY_TITLES.get(segment.family, segment.family.value)
    return (
        f"{segment.label} ({segment.slot}): {segment.state.value},"
        f" {family_title}, weight {fmt_weight(segment.value_weight)}"
    )


__all__ = [
    "FAMILY_ORDER",
    "FAMILY_TITLES",
    "LEGEND_TEXT",
    "MATRIX_HEADER",
    "MATRIX_RULE",
    "NOTE_TEXT",
    "RESOLVED_SLOT_STATES",
    "STATE_GLYPHS",
    "CoverageSummary",
    "accessible_label",
    "build_panel",
    "coverage_slots",
    "evaluate_applicability",
    "fmt_weight",
    "matrix_lines",
    "matrix_row",
    "summarize",
    "suppressed_research_run_id",
    "weighted_completeness",
]
