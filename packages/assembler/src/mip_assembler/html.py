"""HTML rendering over RenderDoc using Jinja2 (Step 3.2)."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import jinja2

from mip_assembler.citations import CitationRegistry
from mip_assembler.dossier import (
    DOSSIER_BLOCKS,
    profile_section_parts,
)
from mip_assembler.markdown import (
    BLOCK_HEADINGS,
    HOUSEHOLD_PROJECTION_HEADING,
    block_of,
    family_title,
    redact_contact_details,
    render_row_line,
    render_sentence_line,
    render_source_line,
)
from mip_assembler.supporting_evidence import BLOCK as SUPPORTING_EVIDENCE_BLOCK
from mip_assembler.supporting_evidence import NOTE_DIRECT_QUALIFIED_PROVENANCE, category_title
from mip_contracts.config import NEUTRAL_ASSESSMENT_REASON_CODES
from mip_contracts.coverage import (
    FAMILY_ORDER,
    FAMILY_TITLES,
    RESOLVED_SLOT_STATES,
    STATE_GLYPHS,
    CoveragePanel,
    fmt_weight,
    summarize,
)
from mip_contracts.enums import Quadrant, RenderKind, SignalFamily, SlotState
from mip_contracts.render import (
    FACTUAL_FALLBACK_NOTICE,
    RenderAssessment,
    RenderDoc,
    RenderHeader,
    RenderSection,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY


@dataclass(frozen=True)
class ViewLine:
    text: str
    club_internal_minor: bool = False


@dataclass(frozen=True)
class CoverageSegmentView:
    slot: str
    label: str
    family: SignalFamily
    #: The display title from ``FAMILY_TITLES``. Carried on the view model because the
    #: template previously wrote ``family.value | capitalize``, which renders the
    #: ``life_stage`` enum member as "Life_stage" in the accessible detail table.
    family_title: str
    state: SlotState
    value_weight: float
    state_glyph: str
    width_pct: float
    accessible_label: str
    weight_str: str


@dataclass(frozen=True)
class CoverageFamilyView:
    family: SignalFamily
    title: str
    segments: tuple[CoverageSegmentView, ...]


@dataclass(frozen=True)
class CoveragePanelView:
    summary_text: str
    legend_text: str
    note_text: str
    families: tuple[CoverageFamilyView, ...]
    segments: tuple[CoverageSegmentView, ...]


@dataclass(frozen=True)
class ViewSection:
    """Prepared view-model for a single section in the HTML template."""

    h2: str | None
    h3: str | None
    lines: tuple[ViewLine, ...]
    coverage: CoveragePanelView | None = None


@dataclass(frozen=True)
class HybridEvidenceLineView:
    """One claims-first evidence row for the hybrid layouts."""

    claim: str
    #: Stable within the dossier projection.  The continuation uses the exact same
    #: evidence-row shape, so this id makes the lossless budget invariant observable.
    evidence_id: str
    slot: str
    families: tuple[str, ...]
    state: str
    state_glyph: str
    source: str
    source_event_id: str | None
    method: str
    source_date: str
    provenance: str
    corroboration: str | None = None
    club_internal_minor: bool = False


@dataclass(frozen=True)
class HybridEvidenceFamilyView:
    title: str
    lines: tuple[HybridEvidenceLineView, ...]


@dataclass(frozen=True)
class HybridNamedSectionView:
    label: str
    lines: tuple[ViewLine, ...]


@dataclass(frozen=True)
class HybridConnectionLineView:
    """One client-safe named connection with a visually distinct status chip."""

    status: str
    text: str
    source: str
    source_date: str


@dataclass(frozen=True)
class HybridConnectionsView:
    """Household-level connection block, deliberately outside profile canvases."""

    label: str
    lines: tuple[HybridConnectionLineView, ...]
    availability: tuple[ViewLine, ...]


@dataclass(frozen=True)
class HybridContactLineView:
    """One typed contact point whose source and date are complete."""

    kind: str
    value: str
    label: str | None
    owner: str
    attribution: str
    source: str
    source_date: str


@dataclass(frozen=True)
class HybridContactsView:
    label: str
    lines: tuple[HybridContactLineView, ...]


@dataclass(frozen=True)
class HybridStaffContextLineView:
    statement: str
    attribution: str
    timing: str
    status: str
    qualification: str


@dataclass(frozen=True)
class HybridStaffContextView:
    label: str
    lines: tuple[HybridStaffContextLineView, ...]


@dataclass(frozen=True)
class HybridSourceView:
    marker: str
    title: str
    url: str


@dataclass(frozen=True)
class AssessmentDimensionView:
    """One accessible six-dimension meter, directly projected from RenderAssessment."""

    title: str
    state: str
    state_label: str
    value: str | None
    value_pct: float
    confidence: str
    confidence_pct: float
    statement: str
    unavailable_reason: str | None
    accessible_label: str


@dataclass(frozen=True)
class AssessmentPanelView:
    """The four reader-facing graphics; formatting only, never score calculation."""

    dimensions: tuple[AssessmentDimensionView, ...]
    opportunity: str | None
    ranking_opportunity: str | None
    assessment_state: str
    readiness_state: str
    readiness_point: str | None
    confidence: str
    confidence_pct: float
    completeness: str
    completeness_pct: float
    unavailable_share: str
    unavailable_share_pct: float
    caps: tuple[str, ...]
    weights_version: str
    kind: str
    as_of: str | None


@dataclass(frozen=True)
class HybridProfileView:
    name: str
    metadata: tuple[ViewLine, ...]
    evidence: tuple[HybridEvidenceFamilyView, ...]
    honest_edge: tuple[ViewLine, ...]
    supporting: tuple[HybridNamedSectionView, ...]
    quiet: bool


@dataclass(frozen=True)
class HybridFurtherEvidenceView:
    """Evidence rows continued after the first-page reading budget."""

    profile_name: str
    lines: tuple[HybridEvidenceLineView, ...]


@dataclass(frozen=True)
class HybridCoverageAppendixView:
    label: str
    coverage: CoveragePanelView


@dataclass(frozen=True)
class HybridDossierView:
    title: str
    profiled: bool
    tier: str
    evidence_score: str
    completeness: str
    picture: str
    quadrant: str
    thesis: tuple[str, ...]
    reason_chips: tuple[str, ...]
    household_metadata: tuple[ViewLine, ...]
    assessment: AssessmentPanelView | None
    profiles: tuple[HybridProfileView, ...]
    further_evidence: tuple[HybridFurtherEvidenceView, ...]
    contacts: HybridContactsView | None
    connections: HybridConnectionsView | None
    staff_context: tuple[HybridStaffContextView, ...]
    review_notice: str | None
    household_projection: ViewSection | None
    narratives: tuple[HybridNamedSectionView, ...]
    sources: tuple[HybridSourceView, ...]
    appendix: tuple[HybridCoverageAppendixView, ...]


@dataclass
class _HybridProfileBuilder:
    person_id: str
    name: str
    metadata: list[ViewLine]
    coverage: CoveragePanelView | None
    evidence: list[HybridEvidenceFamilyView]
    honest_edge: list[ViewLine]
    supporting: list[HybridNamedSectionView]


#: Issue #596 S6 client labels for the six-dimension assessment's positive reason codes
#: (:data:`~mip_contracts.config.POSITIVE_ASSESSMENT_REASON_CODES`). Kept short and free of
#: any sales-move language (F7.5), matching the legacy engine's chip style below.
_ASSESSMENT_REASON_LABELS = {
    "readiness_signal": "Early buying-readiness signal",
    "readiness_active": "Active consideration observed",
    "readiness_in_pipeline": "Already in the membership pipeline",
    "relationship_confirmed": "Confirmed social tie to a member",
}

_REASON_LABELS = {
    "capacity_confirmed": "Capacity confirmed",
    "regional_tie_confirmed": "Regional tie confirmed",
    "second_home_derived": "Second home confirmed",
    "member_tie_detected": "Possible member connection",
    "life_stage_confirmed": "Life stage confirmed",
    **_ASSESSMENT_REASON_LABELS,
}

_EXCLUDED_REASON_CODES = frozenset(
    {
        "capacity_below_floor",
        "capacity_contradicted",
        "member_tie_unknown",
        "archetype_match",
        "archetype_no_match",
        "breadth_gate_capped",
        "territorial_ceiling",
        "thin_picture",
        "research_absent_run",
        "research_blocked_ambiguous",
        "research_exhausted",
        "research_truncated",
        "insufficient_data",
        "exploration_slice",
        "operator_seeded",
    }
    # Issue #596 S6: the assessment engine's neutral/unknown/contextual codes never render
    # as a positive chip (#614's "unknown is not poor opportunity" rail).
    | NEUTRAL_ASSESSMENT_REASON_CODES
)

_POSITIVE_REASON_CODES = frozenset(_REASON_LABELS)

_QUADRANT_LABELS = {
    Quadrant.strong: "Strong",
    Quadrant.promising_thin: "Thin",
    Quadrant.looked_not_there: "Partial",
    Quadrant.unknown: "Thin",
}

_DOMAIN_SOURCE_TITLES = {
    "data.ny.gov": "NYS tax parcel record",
    "appext20.dos.ny.gov": "New York corporation record",
    "sec.gov": "SEC filing",
    "www.sec.gov": "SEC filing",
    "fec.gov": "Federal contributions record",
    "www.fec.gov": "Federal contributions record",
    "apps.irs.gov": "IRS filing",
}


# This is a reading budget, not a truncation rule.  The estimate deliberately
# charges longer claims more than one short row; rows above it continue intact.
_BODY_EVIDENCE_UNIT_BUDGET = 8
_REASON_CHIP_LIMIT = 3


_ENV = jinja2.Environment(
    loader=jinja2.PackageLoader("mip_assembler", "templates"),
    autoescape=True,
)


def _coverage_panel_view(panel: CoveragePanel) -> CoveragePanelView:
    """Project the shared coverage panel into the HTML-only view shape."""

    # Summary/legend/note come from the one shared helper, so the HTML, the markdown
    # matrix and the workbench cannot word the same panel three ways.
    summary = summarize(panel)

    all_segment_views: list[CoverageSegmentView] = []
    family_views: list[CoverageFamilyView] = []

    for family in FAMILY_ORDER:
        family_segs = [s for s in panel.segments if s.family is family]
        if not family_segs:
            continue
        family_weight_sum = sum(s.value_weight for s in family_segs)
        family_title_str = FAMILY_TITLES.get(family, family.value)
        family_seg_views: list[CoverageSegmentView] = []
        for s in family_segs:
            width_pct = (
                round(s.value_weight / family_weight_sum * 100.0, 2)
                if family_weight_sum > 0
                else 0.0
            )
            seg_view = CoverageSegmentView(
                slot=s.slot,
                label=s.label,
                family=s.family,
                family_title=family_title_str,
                state=s.state,
                value_weight=s.value_weight,
                state_glyph=STATE_GLYPHS.get(s.state, "·"),
                width_pct=width_pct,
                accessible_label=(
                    f"{s.label}: {s.state.value}, {family_title_str}, "
                    f"weight {fmt_weight(s.value_weight)}"
                ),
                weight_str=fmt_weight(s.value_weight),
            )
            family_seg_views.append(seg_view)
            all_segment_views.append(seg_view)
        family_views.append(
            CoverageFamilyView(
                family=family,
                title=family_title_str,
                segments=tuple(family_seg_views),
            )
        )

    return CoveragePanelView(
        summary_text=summary.summary_text,
        legend_text=summary.legend_text,
        note_text=summary.note_text,
        families=tuple(family_views),
        segments=tuple(all_segment_views),
    )


def _new_profile(person_id: str, name: str) -> _HybridProfileBuilder:
    return _HybridProfileBuilder(
        person_id=person_id,
        name=name,
        metadata=[],
        coverage=None,
        evidence=[],
        honest_edge=[],
        supporting=[],
    )


def _hybrid_evidence_lines(
    doc: RenderDoc,
    rows: tuple[Any, ...] | list[Any],
    registry: CitationRegistry | None,
    family: str,
) -> tuple[HybridEvidenceLineView, ...]:
    result: list[HybridEvidenceLineView] = []
    state_names = {state.value for state in SlotState}
    for row in rows:
        redacted = redact_contact_details(row.text)
        prefix, separator, rest = redacted.partition(" · ")
        if separator and prefix in state_names:
            state = prefix
            claim = rest
        else:
            state = "STATE"
            claim = redacted
        marker = (
            registry.get_marker(row.source_url) if registry is not None and row.source_url else None
        )
        source = marker or row.source_url or "no public source"
        provenance = row.provenance or "unrecorded"
        client_method = _client_method(provenance)
        claim = _client_claim(claim, row.slot, client_method)
        corroboration = (
            f"{row.corroborating_models}-run corroboration" if row.corroborating_models else None
        )
        result.append(
            HybridEvidenceLineView(
                claim=claim,
                evidence_id="evidence-"
                + hashlib.sha256(
                    (row.source_event_id or f"{row.slot}:{row.source_url}:{len(result)}").encode()
                ).hexdigest()[:12],
                slot=row.slot,
                families=(family,),
                state=state,
                state_glyph=row.state_glyph,
                source=source,
                source_event_id=row.source_event_id,
                method=client_method,
                source_date=row.source_date,
                provenance=client_method if doc.provenance_glyphs else "not shown",
                corroboration=corroboration,
                club_internal_minor=(row.contains_minor_detail and row.provenance == "club_export"),
            )
        )
    return tuple(result)


def _hybrid_row_lines(
    doc: RenderDoc,
    rows: tuple[Any, ...] | list[Any],
    registry: CitationRegistry | None,
) -> tuple[ViewLine, ...]:
    return tuple(
        ViewLine(
            render_row_line(
                row,
                show_provenance=doc.provenance_glyphs,
                citation_marker=(
                    registry.get_marker(row.source_url)
                    if registry is not None and row.source_url
                    else None
                ),
            ),
            club_internal_minor=(row.contains_minor_detail and row.provenance == "club_export"),
        )
        for row in rows
    )


def _hybrid_header_parts(lines: list[ViewLine]) -> tuple[list[ViewLine], list[str]]:
    metadata: list[ViewLine] = []
    reasons: list[str] = []
    for line in lines:
        if line.text.startswith("Reason codes: "):
            for item in line.text.removeprefix("Reason codes: ").split(";"):
                code = item.strip().split(" (", 1)[0]
                if code in _POSITIVE_REASON_CODES:
                    reasons.append(_REASON_LABELS[code])
        else:
            metadata.append(line)
    return metadata, reasons


def _reason_codes(lines: list[ViewLine]) -> tuple[str, ...]:
    codes: list[str] = []
    for line in lines:
        if line.text.startswith("Reason codes: "):
            codes.extend(
                item.strip().split(" (", 1)[0]
                for item in line.text.removeprefix("Reason codes: ").split(";")
                if item.strip()
            )
    return tuple(dict.fromkeys(codes))


def _natural_join(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def _fallback_thesis(codes: tuple[str, ...]) -> str:
    known_map = {
        "capacity_confirmed": "capacity",
        "regional_tie_confirmed": "regional tie",
        "second_home_derived": "second-home ownership",
        "member_tie_detected": "member connections",
        "life_stage_confirmed": "life stage",
    }
    open_map = {
        "member_tie_unknown": "member social ties",
        "thin_picture": "specifics",
        "insufficient_data": "specifics",
        "research_absent_run": "public specifics",
    }
    known = list(dict.fromkeys(known_map[code] for code in codes if code in known_map))
    open_items = list(dict.fromkeys(open_map[code] for code in codes if code in open_map))
    if not known:
        return "The public picture remains thin; specifics remain open."
    if not open_items:
        open_items = ["specifics"]
    known_verb = "is" if len(known) == 1 else "are"
    open_verb = "remains" if len(open_items) == 1 and not open_items[0].endswith("s") else "remain"
    return (
        f"{_natural_join(known).capitalize()} {known_verb} clear; "
        f"{_natural_join(open_items)} {open_verb} open."
    )


def _condense(text: str, *, words: int = 60) -> str:
    cleaned = re.sub(r"https?://\S+", "", redact_contact_details(text)).strip().strip('"')
    tokens = cleaned.split()
    return cleaned if len(tokens) <= words else " ".join(tokens[:words]).rstrip(".,;:") + "…"


_SLOT_ALIASES: dict[str, tuple[str, ...]] = {
    "second_home_owner": ("second home", "second-home ownership"),
    "regional_property_tie": ("regional property", "parcel", "deed record"),
    "household_has_children": ("household includes children", "children"),
    "capacity_band": ("capacity band",),
    "member_social_tie": ("member social tie", "social ties"),
    "club_or_membership_affiliation": ("club affiliation", "club membership"),
    "public_profile_prominence": ("public profile", "profile prominence"),
    "relocation_signal": ("relocation", "relocation signal"),
    "recent_life_milestone": ("life milestone", "milestone"),
}


_DEFAULT_SLOT_LABELS: dict[str, str] = {
    spec.slot_name: spec.ui.label for spec in DEFAULT_SLOT_INVENTORY if spec.ui and spec.ui.label
}

#: ``mip_assembler.gaps.open_slot_line``'s shape. The slot part is whatever the gap block
#: called the slot for a reader — since #597 S8 that is the inventory's ``ui.label``, not
#: the internal key — so this matches on the sentence's shape and takes the key from the
#: slot ref instead of from the prose.
_OPEN_SLOT_SENTENCE = re.compile(r"(?P<family>[a-z_]+) · (?P<slot>[^:]+): open")


def _sentence_negates_resolved(
    text: str,
    resolved: set[str],
    labels: dict[str, str],
) -> bool:
    lowered = text.lower().replace("_", " ")
    negative = any(
        phrase in lowered
        for phrase in (
            "not established",
            "not found",
            "unknown",
            "unresolved",
            "no record",
            "not confirmed",
            "open",
        )
    )
    if not negative:
        return False
    for slot in resolved:
        terms = [slot.replace("_", " ")]
        if slot in labels:
            terms.append(labels[slot].lower())
        if slot in _DEFAULT_SLOT_LABELS:
            terms.append(_DEFAULT_SLOT_LABELS[slot].lower())
        if slot in _SLOT_ALIASES:
            terms.extend(_SLOT_ALIASES[slot])
        if any(term in lowered for term in terms):
            return True
    return False


def _fact_gap_ledger(
    sentences_or_statements: tuple[Any, ...] | list[Any] = (),
    coverage_or_gaps: CoveragePanelView | tuple[Any, ...] | list[Any] | None = None,
    *,
    statements: tuple[Any, ...] | list[Any] | None = None,
) -> tuple[list[ViewLine], list[ViewLine]]:
    """One ledger producing both statements and gaps (Issue #519 S2).

    No gap may negate a resolved/confirmed statement by construction.
    """
    coverage: Any | None
    sentences: tuple[Any, ...] | list[Any]
    explicit_statements: tuple[Any, ...] | list[Any] | None

    if hasattr(coverage_or_gaps, "segments"):
        sentences = sentences_or_statements
        coverage = coverage_or_gaps
        explicit_statements = statements
    elif isinstance(coverage_or_gaps, (list, tuple)):
        sentences = coverage_or_gaps
        coverage = None
        explicit_statements = sentences_or_statements
    else:
        sentences = sentences_or_statements
        coverage = None
        explicit_statements = statements

    labels = dict(_DEFAULT_SLOT_LABELS)
    if coverage:
        labels.update({segment.slot: segment.label for segment in coverage.segments})
    resolved: set[str] = (
        {segment.slot for segment in coverage.segments if segment.state in RESOLVED_SLOT_STATES}
        if coverage
        else set()
    )

    statement_lines: list[ViewLine] = []
    if explicit_statements is not None:
        for item in explicit_statements:
            state = getattr(item, "state", None)
            if state is not None and state not in RESOLVED_SLOT_STATES and state != "CONFIRMED":
                continue
            slot_name = getattr(item, "slot_name", None) or getattr(item, "slot", None)
            if slot_name:
                resolved.add(slot_name)
                label = getattr(item, "label", None)
                if not label and hasattr(item, "ui") and hasattr(item.ui, "label"):
                    label = item.ui.label
                if label:
                    labels[slot_name] = label
            if isinstance(item, ViewLine):
                statement_lines.append(item)
            elif hasattr(item, "text"):
                statement_lines.append(ViewLine(item.text))
            elif hasattr(item, "slot_name") and hasattr(item, "family"):
                family_val = getattr(item.family, "value", str(item.family))
                statement_lines.append(ViewLine(f"{family_val}: {item.slot_name} confirmed."))
            else:
                statement_lines.append(ViewLine(str(item)))
            if hasattr(item, "slot_refs"):
                for ref in item.slot_refs:
                    if hasattr(ref, "slot"):
                        resolved.add(ref.slot)
    elif coverage is not None:
        for segment in coverage.segments:
            if segment.state in RESOLVED_SLOT_STATES:
                family_title = getattr(segment, "family_title", None) or (
                    FAMILY_TITLES.get(
                        segment.family, getattr(segment.family, "value", str(segment.family))
                    )
                    if hasattr(segment, "family")
                    else "Evidence"
                )
                statement_lines.append(ViewLine(f"{family_title}: {segment.label} confirmed."))

    open_by_family: dict[str, list[str]] = {}
    research_notes: list[str] = []

    for sentence in sentences:
        text = redact_contact_details(
            sentence.text if hasattr(sentence, "text") else str(sentence)
        ).strip()
        match = _OPEN_SLOT_SENTENCE.match(text)
        if match:
            # The sentence names the slot the way a reader is shown it; the internal key
            # rides on the slot ref, which is where this rollup reads it from. Falling back
            # to the printed name keeps a hand-built sentence with no ref working.
            refs = [ref.slot for ref in getattr(sentence, "slot_refs", None) or ()]
            slot_key = refs[0] if refs else match.group("slot").strip().lower().replace(" ", "_")
            if slot_key in resolved:
                # Contradicts confirmed statement: suppressed by construction
                continue
            if _sentence_negates_resolved(text, resolved, labels):
                continue
            family_key = match.group("family")
            try:
                family_enum = SignalFamily(family_key)
                family = FAMILY_TITLES.get(family_enum, family_key.replace("_", " "))
            except ValueError:
                family = family_key.replace("_", " ")
            label = labels.get(slot_key) or match.group("slot").strip()
            open_by_family.setdefault(family, []).append(label.lower())
            continue

        if (
            hasattr(sentence, "slot_refs")
            and sentence.slot_refs
            and any(ref.slot in resolved for ref in sentence.slot_refs)
        ):
            continue

        if _sentence_negates_resolved(text, resolved, labels):
            continue

        if hasattr(sentence, "attributed_to") and sentence.attributed_to:
            note = _condense(text, words=18)
            if note and note not in research_notes:
                research_notes.append(note)
            continue
        if "recorded " in text and "carries no source" in text:
            research_notes.append("An operator-recorded fact has no public source.")
            continue
        if text and text not in research_notes:
            research_notes.append(_condense(text, words=24))

    gap_lines: list[ViewLine] = []
    for family, items in open_by_family.items():
        unique = list(dict.fromkeys(items))
        verb = "remains" if len(unique) == 1 else "remain"
        gap_lines.append(ViewLine(f"{family}: {_natural_join(unique)} {verb} open."))
    gap_lines.extend(ViewLine(note) for note in research_notes[:3])

    return (statement_lines, gap_lines)


def _honest_edge(
    sentences: tuple[Any, ...] | list[Any], coverage: CoveragePanelView | None
) -> list[ViewLine]:
    return _fact_gap_ledger(sentences, coverage)[1]


def _contradicts_resolved(text: str, resolved: set[str]) -> bool:
    return _sentence_negates_resolved(text, resolved, {})


def _supporting_client_lines(
    doc: RenderDoc,
    rows: tuple[Any, ...] | list[Any],
    registry: CitationRegistry | None,
) -> tuple[ViewLine, ...]:
    rendered = _hybrid_row_lines(doc, rows, registry)
    cleaned: list[str] = []
    prefixes = (
        "Undated source, period not established · attribution not established, and not read as the subject personally · ",
        "Period not established · attribution not established, and not read as the subject personally · ",
    )
    for line in rendered:
        text = line.text
        for prefix in prefixes:
            text = text.replace(prefix, "", 1)
        cleaned.append(text)
    return (
        (ViewLine("; ".join(cleaned), any(line.club_internal_minor for line in rendered)),)
        if cleaned
        else ()
    )


def _merged_coverage(panels: list[CoveragePanelView]) -> CoveragePanelView | None:
    """Build the presentation-only max/OR coverage rail used by Variant A.

    This mirrors the already-established household projection rank: CONFIRMED wins over
    CONTRADICTED, ABSENT and UNKNOWN. A quieter profile can therefore never lower a slot.
    No score or RenderDoc content is changed.
    """

    if not panels:
        return None
    if len(panels) == 1:
        return panels[0]
    rank = {
        SlotState.UNKNOWN: 0,
        SlotState.ABSENT: 1,
        SlotState.CONTRADICTED: 2,
        SlotState.CONFIRMED: 3,
    }
    by_slot: dict[str, CoverageSegmentView] = {}
    for panel in panels:
        for segment in panel.segments:
            current = by_slot.get(segment.slot)
            if current is None or rank[segment.state] > rank[current.state]:
                by_slot[segment.slot] = segment

    all_segments: list[CoverageSegmentView] = []
    family_views: list[CoverageFamilyView] = []
    for family in FAMILY_ORDER:
        source = [segment for segment in by_slot.values() if segment.family is family]
        if not source:
            continue
        weight_sum = sum(segment.value_weight for segment in source)
        family_segments = tuple(
            CoverageSegmentView(
                slot=segment.slot,
                label=segment.label,
                family=segment.family,
                family_title=segment.family_title,
                state=segment.state,
                value_weight=segment.value_weight,
                state_glyph=segment.state_glyph,
                width_pct=(
                    round(segment.value_weight / weight_sum * 100.0, 2) if weight_sum else 0.0
                ),
                accessible_label=segment.accessible_label,
                weight_str=segment.weight_str,
            )
            for segment in sorted(source, key=lambda item: item.slot)
        )
        family_views.append(
            CoverageFamilyView(
                family=family,
                title=FAMILY_TITLES.get(family, family.value),
                segments=family_segments,
            )
        )
        all_segments.extend(family_segments)

    resolved = [segment for segment in all_segments if segment.state in RESOLVED_SLOT_STATES]
    resolved_families = {segment.family for segment in resolved}
    total_weight = sum(segment.value_weight for segment in all_segments)
    resolved_weight = sum(segment.value_weight for segment in resolved)
    pct = round(resolved_weight / total_weight * 100.0, 1) if total_weight else 0.0
    return CoveragePanelView(
        summary_text=(
            f"{len(resolved)} of {len(all_segments)} slots resolved across "
            f"{len(resolved_families)} of {len(family_views)} signal families ({pct}%)."
        ),
        legend_text=panels[0].legend_text,
        note_text=(
            "Household roll-up uses the strongest state per slot; a quieter profile "
            "does not lower the projection."
        ),
        families=tuple(family_views),
        segments=tuple(all_segments),
    )


def _fmt_number(value: float) -> str:
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.1f}"


def _assessment_state_label(value: str) -> str:
    return value.replace("_", " ").capitalize()


def _assessment_pct(value: float) -> tuple[str, float]:
    """Format a persisted normalized measurement for a meter without re-scoring it."""

    percent = value * 100.0
    return (f"{_fmt_number(percent)}%", percent)


def _assessment_panel_view(assessment: RenderAssessment) -> AssessmentPanelView:
    """Prepare the frozen assessment for the client template without local roll-ups."""

    dimensions: list[AssessmentDimensionView] = []
    for dimension in assessment.dimensions:
        value, value_pct = (
            _assessment_pct(dimension.value) if dimension.value is not None else (None, 0.0)
        )
        confidence, confidence_pct = _assessment_pct(dimension.confidence)
        state_label = _assessment_state_label(dimension.state)
        accessible = f"{dimension.title}: {state_label}"
        if value is not None:
            accessible += f", value {value}"
        if dimension.unavailable_reason:
            accessible += f", {dimension.unavailable_reason}"
        dimensions.append(
            AssessmentDimensionView(
                title=dimension.title,
                state=dimension.state,
                state_label=state_label,
                value=value,
                value_pct=value_pct,
                confidence=confidence,
                confidence_pct=confidence_pct,
                statement=dimension.statement,
                unavailable_reason=dimension.unavailable_reason,
                accessible_label=accessible,
            )
        )

    confidence, confidence_pct = _assessment_pct(assessment.confidence)
    completeness, completeness_pct = _assessment_pct(assessment.completeness)
    unavailable_share, unavailable_share_pct = _assessment_pct(assessment.unavailable_share)
    return AssessmentPanelView(
        dimensions=tuple(dimensions),
        opportunity=(
            _fmt_number(assessment.opportunity_point)
            if assessment.opportunity_point is not None
            else None
        ),
        ranking_opportunity=(
            _fmt_number(assessment.ranking_opportunity_point)
            if assessment.ranking_opportunity_point is not None
            else None
        ),
        assessment_state=_assessment_state_label(assessment.assessment_state),
        readiness_state=_assessment_state_label(assessment.readiness_state),
        readiness_point=(
            _fmt_number(assessment.readiness_point)
            if assessment.readiness_point is not None
            else None
        ),
        confidence=confidence,
        confidence_pct=confidence_pct,
        completeness=completeness,
        completeness_pct=completeness_pct,
        unavailable_share=unavailable_share,
        unavailable_share_pct=unavailable_share_pct,
        caps=tuple(_assessment_state_label(cap) for cap in assessment.caps_applied),
        weights_version=assessment.weights_version,
        kind=_assessment_state_label(assessment.kind),
        as_of=assessment.as_of,
    )


def _hybrid_title_stats(
    title: str | RenderHeader | RenderDoc = "",
    coverage: CoveragePanelView | None = None,
    header: RenderHeader | None = None,
) -> tuple[str, str, str, str, str]:
    if isinstance(title, RenderDoc):
        if header is None:
            for s in title.sections:
                if s.name == "header" and s.header is not None:
                    header = s.header
                    break
        title_str = title.title
    elif isinstance(title, RenderHeader):
        if header is None:
            header = title
        title_str = title.title
    else:
        title_str = str(title)

    if header is not None and header.tier is not None:
        title_val = (
            header.title
            or (title_str.split(" — ")[0].strip() if " — " in title_str else title_str)
            or title_str
        )
        tier_val = header.tier.value if hasattr(header.tier, "value") else str(header.tier)
        if header.evidence_strength is not None:
            evidence_val = _fmt_number(round(header.evidence_strength, 6))
        else:
            evidence_val = "Not scored"
        if header.completeness is not None:
            pct = header.completeness * 100.0 if header.completeness <= 1.0 else header.completeness
            completeness_val = f"{_fmt_number(round(pct, 6))}%"
        else:
            completeness_val = "Not available"
        if header.quadrant is not None:
            quadrant_val = _QUADRANT_LABELS.get(
                header.quadrant,
                header.quadrant.value
                if hasattr(header.quadrant, "value")
                else str(header.quadrant),
            )
        else:
            quadrant_val = _QUADRANT_LABELS[Quadrant.unknown]
        return (title_val, tier_val, evidence_val, completeness_val, quadrant_val)

    # Plain-label fallback: no regex parsing, field mapping only, no arithmetic.
    plain_title = (
        (header.title if header and header.title else None)
        or (title_str.split(" — ")[0].strip() if " — " in title_str else title_str)
        or title_str
    )
    completeness_val = "Not available"
    if header is not None and header.completeness is not None:
        pct = header.completeness * 100.0 if header.completeness <= 1.0 else header.completeness
        completeness_val = f"{_fmt_number(round(pct, 6))}%"
    return (
        plain_title,
        "Unrated",
        "Not scored",
        completeness_val,
        _QUADRANT_LABELS[Quadrant.unknown],
    )


def source_title(url: str, supplied_title: str | None = None) -> str:
    """Return a short client-facing title while the audit render retains the URL."""

    supplied = (supplied_title or "").strip()
    if supplied:
        return redact_contact_details(supplied)
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host in _DOMAIN_SOURCE_TITLES:
        return _DOMAIN_SOURCE_TITLES[host]
    return host.removeprefix("www.") or "Public source"


def _contact_source_title(value: str) -> str:
    return source_title(value) if value.startswith(("https://", "http://")) else value


def _contacts_view(doc: RenderDoc) -> HybridContactsView | None:
    """Project only typed contacts carrying both source and source date."""

    lines = tuple(
        HybridContactLineView(
            kind=contact.kind.value.capitalize(),
            value=contact.value,
            label=contact.label,
            owner=contact.person_display or "Household contact",
            attribution=contact.attribution.value.replace("_", " "),
            source=_contact_source_title(contact.source_title),
            source_date=contact.source_date.isoformat(),
        )
        for contact in doc.contacts
        if contact.source_title is not None and contact.source_date is not None
    )
    return HybridContactsView(label="Contact details", lines=lines) if lines else None


def _connections_view(section: RenderSection) -> HybridConnectionsView:
    """Prepare #450's existing block with explicit confidence labels."""

    prepared: list[HybridConnectionLineView] = []
    for row in section.rows:
        if row.slot.startswith("connection-skip:"):
            continue
        status, separator, description = redact_contact_details(row.text).partition(": ")
        if not separator:
            status, description = "Connection", redact_contact_details(row.text)
        if status in {"Club record", "Public source"}:
            status = "Confirmed personal tie"
        elif status == "Possible connection" and "Shared institution" in description:
            status = "Possible institutional path"
        prepared.append(
            HybridConnectionLineView(
                status=status,
                text=description,
                source=row.source_title or "Source",
                source_date=row.source_date or "undated",
            )
        )
    availability = tuple(
        ViewLine(redact_contact_details(sentence.text)) for sentence in section.sentences
    )
    if not prepared:
        availability = (ViewLine("No recorded member ties."),)
    return HybridConnectionsView(
        label=BLOCK_HEADINGS["connections"],
        lines=tuple(prepared),
        availability=availability,
    )


def _human_note_token(value: str) -> str:
    return value.replace("_", " ").strip().capitalize()


def _notes_view(section: RenderSection) -> HybridStaffContextView | None:
    """Present structurally marked #598 notes without promoting prose to authority."""

    note_rows = tuple(
        row
        for row in section.rows
        if row.non_scoring_evidence
        and row.slot.startswith(f"{SUPPORTING_EVIDENCE_BLOCK}:sourced_staff_note:")
        and (row.provenance or "").startswith("staff_note:")
    )
    if not note_rows:
        return None

    lines: list[HybridStaffContextLineView] = []
    for row in note_rows:
        if row.note_text is not None or row.note_author is not None:
            statement = redact_contact_details(
                row.note_text or "Staff context retained in the audit."
            )
            author = redact_contact_details(row.note_author or row.source_title or "Staff source")
            source = row.note_source or ""
            owner = row.note_owner or ""
            attribution = " · ".join(filter(None, (author, source, owner)))
            timing = row.note_timing or "not projected"
            if row.note_states:
                states = list(row.note_states)
            elif row.note_support:
                states = [
                    (
                        "Hearsay"
                        if row.note_support == "hearsay"
                        else "Source-supported"
                        if row.note_support == "verified"
                        else "Attributed assertion"
                    )
                ]
            else:
                states = []
        else:
            tokens = row.text.split(" · ")
            timing = tokens[0].removeprefix("Source-stated time: ")
            timing = timing.replace("asserted=", "Asserted ").replace("observed=", "observed ")
            owner = ""
            author = row.source_title or "Staff source"
            source = ""
            statement = "Staff context retained in the audit."
            states = []
            for token in tokens[1:]:
                if token.startswith("owner="):
                    owner_value = token.removeprefix("owner=")
                    if owner_value.startswith("person "):
                        owner = "For this person"
                    elif owner_value.startswith("household "):
                        owner = "For this household"
                    else:
                        owner = "For the recorded subject"
                elif token.startswith("author="):
                    author = token.removeprefix("author=")
                elif token.startswith("source="):
                    source = _human_note_token(token.removeprefix("source="))
                elif token.startswith("kind="):
                    states.append(_human_note_token(token.removeprefix("kind=")))
                elif token.startswith("support="):
                    support = token.removeprefix("support=")
                    states.append(
                        "Hearsay"
                        if support == "hearsay"
                        else "Source-supported"
                        if support == "verified"
                        else "Attributed assertion"
                    )
                elif token.startswith("lifecycle="):
                    lifecycle = token.removeprefix("lifecycle=")
                    if lifecycle != "active":
                        states.append(_human_note_token(lifecycle))
                elif token.startswith("promise="):
                    states.append("Promise " + token.removeprefix("promise=").replace("_", " "))
                elif token.startswith("statement omitted="):
                    reason = token.removeprefix("statement omitted=").split(";", 1)[0]
                    statement = f"Statement omitted ({reason.replace('_', ' ')}); history retained in the audit."
                elif token.startswith(("corrects=", "qualifies=", "qualified by=")):
                    states.append("Related revision retained in the audit")
                elif token.startswith("correction reason="):
                    states.append("Correction: " + token.removeprefix("correction reason="))
                elif token.startswith(("context only;", "qualified descriptive measurement;")):
                    continue
                else:
                    statement = token
            statement = redact_contact_details(statement)
            author = redact_contact_details(author)
            attribution = " · ".join(filter(None, (author, source, owner)))

        qualified = row.provenance == NOTE_DIRECT_QUALIFIED_PROVENANCE
        qualification = (
            "Qualified staff context; assessment confidence and completeness remain unchanged here."
            if qualified
            else "Unqualified staff assertion; does not change confidence or completeness."
        )
        lines.append(
            HybridStaffContextLineView(
                statement=statement,
                attribution=attribution,
                timing=f"{timing} · source date {row.source_date or 'undated'}",
                status=" · ".join(dict.fromkeys(states)) or "Context only",
                qualification=qualification,
            )
        )
    return HybridStaffContextView(label="Staff context", lines=tuple(lines))


def _review_notice(doc: RenderDoc) -> str | None:
    """Return #619's fixed notice only for a restricted factual fallback."""

    if doc.review_status is None or doc.review_status.state != "factual_fallback":
        return None
    return FACTUAL_FALLBACK_NOTICE


def _client_method(provenance: str) -> str:
    lowered = provenance.lower()
    if "research" in lowered:
        return "research"
    if "operator" in lowered:
        return "operator"
    if "enrichment" in lowered or "parcel" in lowered or "feed" in lowered:
        return "enrichment"
    return "club record"


def _client_claim(claim: str, slot: str, method: str) -> str:
    engineering_fallback = any(
        phrase in claim
        for phrase in (" resolved by ", " asserted by the operator", " established by research")
    )
    if not engineering_fallback:
        return claim
    label = slot.replace("_", " ")
    if method == "operator":
        return f"{label.capitalize()} is confirmed by club knowledge."
    if method == "research":
        return f"A public source confirms {label}."
    return f"{label.capitalize()} is confirmed by club records."


def _group_evidence(
    families: list[HybridEvidenceFamilyView],
) -> tuple[HybridEvidenceFamilyView, ...]:
    """Collapse deterministic rows from one source event into one client line."""

    grouped: dict[tuple[str, ...], HybridEvidenceLineView] = {}
    order: list[tuple[str, ...]] = []
    for family in families:
        for line in family.lines:
            key = (
                ("event", line.source_event_id)
                if line.source_event_id
                else ("row", str(len(order)))
            )
            existing = grouped.get(key)
            if existing is None:
                grouped[key] = line
                order.append(key)
                continue
            merged_families = tuple(dict.fromkeys((*existing.families, *line.families)))
            claim = existing.claim
            slots = {existing.slot, line.slot}
            if "second_home_owner" in slots and "regional_property_tie" in slots:
                parcel_claim = (
                    "A residential parcel record confirms a regional property tie and "
                    "supports a second-home indicator."
                )
                retained = [
                    item
                    for item in (existing.claim, line.claim)
                    if item
                    not in {
                        existing.claim
                        if existing.slot in {"regional_property_tie", "second_home_owner"}
                        else "",
                        line.claim
                        if line.slot in {"regional_property_tie", "second_home_owner"}
                        else "",
                    }
                ]
                claim = " ".join(dict.fromkeys((parcel_claim, *retained)))
            elif line.claim != existing.claim:
                claim = " ".join(dict.fromkeys((existing.claim, line.claim)))
            grouped[key] = HybridEvidenceLineView(
                claim=claim,
                evidence_id=existing.evidence_id,
                slot=existing.slot,
                families=merged_families,
                state=existing.state,
                state_glyph=existing.state_glyph,
                source=existing.source,
                source_event_id=existing.source_event_id,
                method=_client_method(existing.method),
                source_date=existing.source_date,
                provenance=_client_method(existing.provenance),
                corroboration=existing.corroboration,
                club_internal_minor=(existing.club_internal_minor or line.club_internal_minor),
            )
    lines = tuple(grouped[key] for key in order)
    return (HybridEvidenceFamilyView(title="Evidence", lines=lines),) if lines else ()


def _evidence_units(line: HybridEvidenceLineView) -> int:
    """Conservative printed-height estimate for one indivisible evidence row."""

    return 1 + (len(line.claim.split()) + len(line.source.split())) // 28


def _budget_evidence(
    profiles: tuple[HybridProfileView, ...],
) -> tuple[tuple[HybridProfileView, ...], tuple[HybridFurtherEvidenceView, ...]]:
    """Move only excess rows into a lossless continuation shared by HTML and PDF."""

    remaining = _BODY_EVIDENCE_UNIT_BUDGET
    budgeted: list[HybridProfileView] = []
    overflow: list[HybridFurtherEvidenceView] = []
    for profile in profiles:
        body_families: list[HybridEvidenceFamilyView] = []
        continued: list[HybridEvidenceLineView] = []
        for family in profile.evidence:
            body_lines: list[HybridEvidenceLineView] = []
            for line in family.lines:
                units = _evidence_units(line)
                if units <= remaining:
                    body_lines.append(line)
                    remaining -= units
                else:
                    continued.append(line)
            if body_lines:
                body_families.append(
                    HybridEvidenceFamilyView(title=family.title, lines=tuple(body_lines))
                )
        budgeted.append(
            HybridProfileView(
                name=profile.name,
                metadata=profile.metadata,
                evidence=tuple(body_families),
                honest_edge=profile.honest_edge,
                supporting=profile.supporting,
                quiet=profile.quiet,
            )
        )
        if continued:
            overflow.append(
                HybridFurtherEvidenceView(profile_name=profile.name, lines=tuple(continued))
            )
    return tuple(budgeted), tuple(overflow)


def prepare_hybrid_dossier_view(
    doc: RenderDoc, *, apply_page_budget: bool = True
) -> HybridDossierView:
    """Re-cut one immutable RenderDoc into the Concept-10 Variant A co-primary layout."""

    registry = CitationRegistry(doc) if doc.kind is RenderKind.dossier else None
    builders: dict[str, _HybridProfileBuilder] = {}
    doc_header = next((s.header for s in doc.sections if s.name == "header" and s.header), None)
    unprofiled = _new_profile(
        "household", _hybrid_title_stats(doc.title, None, header=doc_header)[0]
    )
    has_profile_sections = any(profile_section_parts(section.name) for section in doc.sections)
    household_header: list[ViewLine] = []
    household_thesis: list[str] = []
    reason_chips: list[str] = []
    all_reason_codes: list[str] = []
    narratives: list[HybridNamedSectionView] = []
    sources: list[HybridSourceView] = []
    connections: HybridConnectionsView | None = None
    staff_context: list[HybridStaffContextView] = []
    contacts = _contacts_view(doc)
    review_notice = _review_notice(doc)
    supplied_source_titles: dict[str, str] = {}
    for section in doc.sections:
        for row in section.rows:
            if row.source_url and row.source_title:
                supplied_source_titles.setdefault(row.source_url, row.source_title)
    projection: ViewSection | None = None

    for section in doc.sections:
        profile_parts = profile_section_parts(section.name)
        profile: _HybridProfileBuilder
        profile_label: str
        if profile_parts is not None:
            person_id, content_name = profile_parts
            profile = builders.setdefault(person_id, _new_profile(person_id, person_id))
            if content_name == "identity":
                for sentence in section.sentences:
                    if sentence.text.startswith("Profile: "):
                        profile.name = sentence.text.removeprefix("Profile: ").strip() or person_id
                continue
            profile_label = profile.name
        else:
            content_name = section.name
            profile = unprofiled
            profile_label = unprofiled.name

        block = block_of(section.name)
        if section.name == "household_projection":
            projection_lines: list[ViewLine] = []
            joint_written = False
            for sentence in section.sentences:
                text = redact_contact_details(sentence.text)
                if text.startswith("Household projection uses") or text.startswith(
                    "Joint evidence is deduplicated"
                ):
                    continue
                if text.startswith("Joint evidence —"):
                    if not joint_written:
                        projection_lines.append(
                            ViewLine("Joint evidence is represented once across the household.")
                        )
                        joint_written = True
                    continue
                if text.endswith(": quiet"):
                    continue
                projection_lines.append(ViewLine(text.replace("_", " ")))
            projection = ViewSection(
                h2=HOUSEHOLD_PROJECTION_HEADING,
                h3=None,
                lines=tuple(projection_lines)
                + tuple(
                    ViewLine(
                        f"{row.state_glyph} {redact_contact_details(row.text).replace('_', ' ')}"
                    )
                    for row in section.rows
                ),
            )
            continue

        if block == "header":
            rendered = [
                ViewLine(render_sentence_line(sentence, block="header"))
                for sentence in section.sentences
            ]
            metadata, reasons = _hybrid_header_parts(rendered)
            all_reason_codes.extend(_reason_codes(rendered))
            reason_chips.extend(reasons)
            if profile_parts is None:
                household_header.extend(metadata)
            else:
                profile.metadata.extend(metadata)
            continue

        if block == "picture_completeness":
            if section.coverage is not None:
                profile.coverage = _coverage_panel_view(section.coverage)
            continue

        if block == "short_version":
            rendered = [
                redact_contact_details(sentence.text).strip()
                for sentence in section.sentences
                if sentence.text.strip()
            ]
            if profile_parts is None:
                household_thesis.extend(rendered)
            elif rendered:
                profile.supporting.append(
                    HybridNamedSectionView(
                        label="Short version",
                        lines=tuple(ViewLine(text) for text in rendered),
                    )
                )
            continue

        if block == "evidence":
            profile.evidence.append(
                HybridEvidenceFamilyView(
                    title=family_title(content_name),
                    lines=_hybrid_evidence_lines(
                        doc, section.rows, registry, family_title(content_name)
                    ),
                )
            )
            continue

        if block == "what_we_dont_know":
            _, gaps = _fact_gap_ledger(section.sentences, profile.coverage)
            profile.honest_edge.extend(gaps)
            continue

        if block == "research_narrative":
            label = (
                f"{profile_label} - quoted, not evidence"
                if profile_parts is not None
                else "Quoted, not evidence"
            )
            lines = tuple(ViewLine(_condense(sentence.text)) for sentence in section.sentences)
            narratives.append(HybridNamedSectionView(label=label, lines=lines))
            continue

        if block == "sources":
            if registry is not None:
                for url in section.sources:
                    marker = registry.get_marker(url) or ""
                    if all(item.url != url for item in sources):
                        sources.append(
                            HybridSourceView(
                                marker=marker,
                                title=source_title(url, supplied_source_titles.get(url)),
                                url=url,
                            )
                        )
            continue

        if block == SUPPORTING_EVIDENCE_BLOCK:
            notes = _notes_view(section)
            if notes is not None:
                staff_context.append(notes)
                continue
            heading = (
                category_title(content_name)
                if ":" in content_name
                else BLOCK_HEADINGS[SUPPORTING_EVIDENCE_BLOCK]
            )
            if not any(item.label == "Supporting evidence" for item in profile.supporting):
                profile.supporting.append(
                    HybridNamedSectionView(
                        label="Supporting evidence",
                        lines=(
                            ViewLine(
                                "Periods and personal attribution are not established unless a line says otherwise. Retained, non-scoring."
                            ),
                        ),
                    )
                )
            sentence_lines = tuple(
                ViewLine(render_sentence_line(sentence, block=block))
                for sentence in section.sentences
            )
            lines = sentence_lines + _supporting_client_lines(doc, section.rows, registry)
            profile.supporting.append(HybridNamedSectionView(label=heading, lines=lines))
            continue

        if block == "connections":
            connections = _connections_view(section)
            continue

        if block == "family_context":
            profile.supporting.append(
                HybridNamedSectionView(
                    label=BLOCK_HEADINGS[block],
                    lines=_hybrid_row_lines(doc, section.rows, registry),
                )
            )
            continue

        heading = BLOCK_HEADINGS.get(block)
        if heading is None:
            raise ValueError(
                f"{section.name!r} is not one of the fixed dossier blocks {DOSSIER_BLOCKS}; "
                "the hybrid template has no room for a new section (F7.5)"
            )
        lines = tuple(
            ViewLine(render_sentence_line(sentence, block=block)) for sentence in section.sentences
        ) + tuple(ViewLine(render_source_line(url)) for url in section.sources)
        profile.supporting.append(HybridNamedSectionView(label=heading, lines=lines))

    profiles_builders = list(builders.values()) if has_profile_sections else [unprofiled]
    title, tier, evidence, completeness, quadrant = _hybrid_title_stats(
        doc.title, None, header=doc_header
    )
    if not has_profile_sections:
        unprofiled.name = title
    if not household_thesis and review_notice is None:
        household_thesis.append(_fallback_thesis(tuple(dict.fromkeys(all_reason_codes))))
    unique_reasons = tuple(dict.fromkeys(reason_chips))
    profiles_tuple = tuple(
        HybridProfileView(
            name=profile.name,
            metadata=tuple(profile.metadata),
            evidence=_group_evidence(profile.evidence),
            honest_edge=tuple(profile.honest_edge),
            supporting=tuple(profile.supporting),
            quiet=(
                has_profile_sections
                and not any(family.lines for family in profile.evidence)
                and not any(
                    section.label != "Supporting evidence" and section.lines
                    for section in profile.supporting
                )
            ),
        )
        for profile in profiles_builders
    )
    if apply_page_budget:
        profiles_tuple, further_evidence = _budget_evidence(profiles_tuple)
    else:
        further_evidence = ()
    return HybridDossierView(
        title=title,
        profiled=has_profile_sections,
        tier=tier,
        evidence_score=evidence,
        completeness=completeness,
        picture="",
        quadrant=quadrant,
        thesis=tuple(household_thesis),
        reason_chips=unique_reasons[:_REASON_CHIP_LIMIT],
        household_metadata=tuple(household_header),
        assessment=_assessment_panel_view(doc.assessment) if doc.assessment is not None else None,
        profiles=profiles_tuple,
        further_evidence=further_evidence,
        contacts=contacts,
        connections=connections,
        staff_context=tuple(staff_context),
        review_notice=review_notice,
        household_projection=projection,
        narratives=tuple(narratives),
        sources=tuple(
            sorted(
                sources,
                key=lambda source: (
                    int(source.marker.removeprefix("[").removesuffix("]"))
                    if source.marker.startswith("[") and source.marker.endswith("]")
                    else len(sources) + 1
                ),
            )
        ),
        appendix=(),
    )


def render_html(doc: RenderDoc) -> str:
    """Render a RenderDoc to HTML using Jinja2 templates."""
    template = _ENV.get_template("dossier_hybrid.html.j2")
    return template.render(view=prepare_hybrid_dossier_view(doc)) + "\n"


__all__ = [
    "AssessmentDimensionView",
    "AssessmentPanelView",
    "CoverageFamilyView",
    "CoveragePanelView",
    "CoverageSegmentView",
    "HybridCoverageAppendixView",
    "HybridConnectionLineView",
    "HybridConnectionsView",
    "HybridDossierView",
    "HybridEvidenceFamilyView",
    "HybridEvidenceLineView",
    "HybridFurtherEvidenceView",
    "HybridNamedSectionView",
    "HybridProfileView",
    "ViewLine",
    "ViewSection",
    "_assessment_panel_view",
    "_fact_gap_ledger",
    "_budget_evidence",
    "prepare_hybrid_dossier_view",
    "render_html",
]
