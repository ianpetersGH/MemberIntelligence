"""The grounding walk — proof, not promise (F7.6, MVP step 7 AC).

"A hallucinated fact about a real person reaching outreach is the worst failure mode"
(F7.6). So the claim *every declarative line in the dossier maps to a slot or to an
attributed narrative quote* is asserted here, in two independent layers:

**Layer 1 — traceability** (:func:`trace_markdown`). Every emitted md line is attributed
back to a document element: a :class:`~mip_contracts.render.RenderLine`, a
:class:`~mip_contracts.render.GroundedSentence`, a source URL, or a heading from the fixed
vocabulary. The check is not "the serializer produced this" — it is done from the document's
*fields*: the element's own values are removed from the line and the residue must contain no
words beyond a short, declared decoration vocabulary. A line of free prose injected into the
template leaves a residue and is reported.

**Layer 2 — grounding** (:func:`check_grounding`). Every element with declarative force is
backed: a claim sentence's slot refs resolve to *resolved* slots on the snapshot; an evidence
row's slot is resolved and the row carries its source and its date, where *source* means
whoever asserted it — a URL for a research line, the operator's own marking for an
operator-seeded one (FR6/FR7, MVP §4 step 3); a gap sentence's slot refs name *open* slots (a
gap that cited a resolved slot would be lying in the other direction); a quote carries its
attribution (F3.17).

Two content assertions ride along. F9.6 permits a phone number or email address only under
the selected contact policy: the client default requires an exact, typed, source-complete
contact block; legacy ``redact`` forbids every contact detail; and audit ``verbatim`` permits
them. F7.5 rejects **recommended sales actions** — belt-and-braces over the fact that the
template has no section one could occupy. A street address is not a contact detail: since
ADR-0029 (issue #589) it renders verbatim, from the deed row or the claim that states it.

Reject codes come from the frozen :data:`~mip_contracts.gates.GATE_REJECT_CODES` registry:
``gates`` owns the render-review gate and will make the same judgements from the ``RenderDoc``
alone (Architecture C.7); this module is the serializer's own invariant, stated in the same
vocabulary so the two cannot drift apart.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from mip_assembler.dossier import block_of
from mip_assembler.markdown import (
    CONTACT_AUDIT_HEADING,
    heading_vocabulary,
    render_birth_date_audit_line,
    render_contact_audit_line,
    render_review_status_audit_line,
)
from mip_assembler.supporting_evidence import BLOCK, NOTE_TEMPORAL_PREFIX, TEMPORAL_PHRASES
from mip_contracts.contact import DEFAULT_CLIENT_POLICY, ContactRenderPolicy
from mip_contracts.coverage import (
    MATRIX_HEADER,
    MATRIX_RULE,
    RESOLVED_SLOT_STATES,
    matrix_row,
    summarize,
)
from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import SentenceKind
from mip_contracts.gates import GATE_REJECT_CODES, RejectReason
from mip_contracts.privacy import (
    find_contact_details as scan_contact_details,
)
from mip_contracts.privacy import (
    redact_contact_details,
)
from mip_contracts.render import CoveragePanel, GroundedSentence, RenderDoc, RenderLine

#: Words the serializer itself may contribute to a line. Deliberately tiny and deliberately
#: content-free: nothing here says anything about a household. A test asserts that.
DECORATION_WORDS: frozenset[str] = frozenset(
    {
        # from markdown.CORROBORATION — the corroboration count, which F7.10 calls the
        # strongest confidence signal the research pass produces
        "corroborated",
        "by",
        "independent",
        "research",
        "runs",
        # from markdown.OPERATOR_SOURCE
        "no",
        "public",
        "source",
        "operator",
        "asserted",
        # from dossier.UNDATED
        "undated",
        # from render-time redaction (ADR-0026 §3.4)
        "redacted",
        # url scheme fragments
        "https",
        "http",
    }
)

_WORD = re.compile(r"[A-Za-z]{2,}")

#: Substring of a row's provenance marking that means the *public record* produced it, and
#: therefore that FR7 wants a URL. Matches ``research``, ``research: <model>``,
#: ``llm_research`` and ``person_research`` alike. ``gates`` reads the same marking through
#: the same constant name, because the two must not drift (see the module docstring).
RESEARCH_PROVENANCE = "research"

# This is a render-time policy finding, not a run-level gate code. It remains available to
# callers selecting ``redact`` even though #354 removed contact details from the shared gate
# registry.  The labelled-block policy emits it only outside an exact typed contact line;
# verbatim intentionally does not emit it.
CONTACT_RENDER_REJECT_CODE = "contact_detail_present"

#: F7.5 / MVP rail 10. The dossier grades and explains; it never prescribes the sales move.
ACTION_PHRASES: tuple[str, ...] = (
    "recommended action",
    "we recommend",
    "recommend that",
    "you should",
    "next best action",
    "next step",
    "action item",
    "suggested approach",
    "reach out",
    "follow up with",
    "invite them",
    "call them",
    "pitch them",
    "offer them",
    "worth a call",
)


@dataclass(frozen=True)
class LineTrace:
    """One md line and what in the document produced it."""

    line_no: int
    text: str
    #: heading | blank | metadata | claim | gap | quote | source | untraceable
    kind: str
    slot: str | None = None
    attributed_to: str | None = None
    residue: tuple[str, ...] = ()


@dataclass(frozen=True)
class RenderCheck:
    passed: bool
    reasons: list[RejectReason] = field(default_factory=list)
    traces: list[LineTrace] = field(default_factory=list)


def _residue(line: str, values: list[str | None]) -> tuple[str, ...]:
    remaining = line
    for value in sorted((v for v in values if v), key=len, reverse=True):
        remaining = remaining.replace(value, " ")
    words = tuple(word for word in _WORD.findall(remaining) if word.lower() not in DECORATION_WORDS)
    # Numeric contact tokens contain no words. Once sourced values have been removed,
    # an extra phone number must still fail attribution under every rendering policy.
    contacts = tuple(f"unattributed_{detail.kind}" for detail in scan_contact_details(remaining))
    return words + contacts


def _sentence_kind(sentence: GroundedSentence) -> str:
    if sentence.attributed_to and sentence.kind is not SentenceKind.gap:
        return "quote"
    if sentence.kind is SentenceKind.gap:
        return "gap"
    if sentence.kind is SentenceKind.claim:
        return "claim"
    return "metadata"


def trace_markdown(
    doc: RenderDoc,
    md: str,
    *,
    contact_policy: ContactRenderPolicy = DEFAULT_CLIENT_POLICY,
) -> list[LineTrace]:
    """Attribute every md line to a document element (layer 1)."""
    contact_policy = ContactRenderPolicy(contact_policy)
    headings = heading_vocabulary(doc)
    rows: list[RenderLine] = [row for section in doc.sections for row in section.rows]
    sentences: list[tuple[GroundedSentence, str]] = [
        (sentence, block_of(section.name))
        for section in doc.sections
        for sentence in section.sentences
    ]
    sources = {url for section in doc.sections for url in section.sources}
    coverage_lines: dict[str, str | None] = {}
    for section in doc.sections:
        if section.coverage is not None:
            coverage_lines.update(coverage_line_index(section.coverage))
    contact_lines = {
        render_contact_audit_line(contact): contact
        for contact in doc.contacts
        if contact.source_title is not None and contact.source_date is not None
    }
    birth_date_lines = {
        render_birth_date_audit_line(birth_date): birth_date
        for birth_date in doc.verified_birth_dates
    }
    review_status_line = render_review_status_audit_line(doc)

    traces: list[LineTrace] = []
    for index, line in enumerate(md.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            traces.append(LineTrace(index, line, "blank"))
            continue
        if stripped in headings:
            traces.append(LineTrace(index, line, "heading"))
            continue

        if stripped in coverage_lines:
            traces.append(
                LineTrace(index, line, "metadata", slot=coverage_lines[stripped], residue=())
            )
            continue

        if stripped in contact_lines:
            traces.append(LineTrace(index, line, "claim"))
            continue

        if stripped in birth_date_lines or stripped == review_status_line:
            traces.append(LineTrace(index, line, "metadata"))
            continue

        match = _match_row(stripped, rows, contact_policy=contact_policy)
        if match is not None:
            row, residue = match
            traces.append(
                LineTrace(
                    index,
                    line,
                    "untraceable" if residue else "claim",
                    slot=row.slot,
                    residue=residue,
                )
            )
            continue

        hit = _match_sentence(stripped, sentences, contact_policy=contact_policy)
        if hit is not None:
            sentence, residue = hit
            traces.append(
                LineTrace(
                    index,
                    line,
                    "untraceable" if residue else _sentence_kind(sentence),
                    slot=sentence.slot_refs[0].slot if sentence.slot_refs else None,
                    attributed_to=sentence.attributed_to,
                    residue=residue,
                )
            )
            continue

        source_hit = next((url for url in sources if url in stripped), None)
        if source_hit is not None:
            residue = _residue(stripped, [source_hit])
            traces.append(
                LineTrace(index, line, "untraceable" if residue else "source", residue=residue)
            )
            continue

        traces.append(LineTrace(index, line, "untraceable", residue=tuple(_WORD.findall(stripped))))
    return traces


def coverage_line_index(panel: CoveragePanel) -> dict[str, str | None]:
    """Map every line the coverage serializer emits to the slot it speaks for.

    Exact whole-line keys, derived from :func:`mip_contracts.coverage.matrix_lines` — the
    same function :mod:`mip_assembler.markdown` renders from. Two failures of the earlier
    prefix whitelist are structurally impossible against this index:

    * a line merely *starting* ``"Coverage:"``, ``"Legend:"`` or ``"Note:"`` anywhere in
      the document was traced as metadata with empty residue, which is an open door in the
      frozen grounding rail — a whole injected sentence could ride behind the prefix;
    * a table row was matched on its ``"| Family | Label |"`` prefix alone, so a wrong
      state glyph, state name or weight in the remaining cells traced clean.

    Anything not in this index falls through to the normal row/sentence/source/untraceable
    paths, exactly as any other line does.
    """
    index: dict[str, str | None] = {}
    summary = summarize(panel)
    for line in (summary.summary_text, summary.legend_text, summary.note_text):
        index[line] = None
    index[MATRIX_HEADER] = None
    index[MATRIX_RULE] = None
    for segment in panel.segments:
        index[matrix_row(segment)] = segment.slot
    return index


def _match_row(
    line: str,
    rows: list[RenderLine],
    *,
    contact_policy: ContactRenderPolicy,
) -> tuple[RenderLine, tuple[str, ...]] | None:
    for row in rows:
        if not row.text:
            continue
        # Keep accepting the current renderer's redacted output while #519 migrates the
        # producer to the typed contact block. The policy controls rejection below; both
        # source and redacted forms remain traceable during that handoff.
        redacted_text = redact_contact_details(row.text)
        traceable_texts = (
            (redacted_text,)
            if contact_policy is ContactRenderPolicy.redact
            else (row.text, redacted_text)
        )
        if any(text in line for text in traceable_texts) and line.startswith(row.state_glyph):
            values = [
                row.text,
                redacted_text,
                row.state_glyph,
                row.source_url,
                row.source_date,
                row.provenance,
                str(row.corroborating_models) if row.corroborating_models else None,
            ]
            return row, _residue(line, values)
    return None


def _match_sentence(
    line: str,
    sentences: list[tuple[GroundedSentence, str]],
    *,
    contact_policy: ContactRenderPolicy,
) -> tuple[GroundedSentence, tuple[str, ...]] | None:
    best: tuple[GroundedSentence, tuple[str, ...]] | None = None
    for sentence, _block in sentences:
        if not sentence.text:
            continue
        redacted_text = redact_contact_details(sentence.text)
        traceable_texts = (
            (redacted_text,)
            if contact_policy is ContactRenderPolicy.redact
            else (sentence.text, redacted_text)
        )
        if any(text in line for text in traceable_texts):
            candidate = (
                sentence,
                _residue(line, [sentence.text, redacted_text, sentence.attributed_to]),
            )
            if best is None or len(candidate[0].text) > len(best[0].text):
                best = candidate
    return best


# --------------------------------------------------------------------------------------
# Layer 2 — grounding
# --------------------------------------------------------------------------------------


def _reason(code: str, detail: str, *, sentence_idx: int | None = None) -> RejectReason:
    assert code in GATE_REJECT_CODES, f"{code!r} is not in the frozen reject-code registry"
    return RejectReason(code=code, detail=detail, sentence_idx=sentence_idx)


#: Owned by ``contracts`` (Issue #71); never a fresh literal.
_RESOLVED = RESOLVED_SLOT_STATES


def _profile_person_for_section(section_name: str) -> str | None:
    """Return a parallel dossier section's owner, if it has one.

    Profile sections intentionally continue to reference canonical slot *names* in
    ``RenderLine`` and ``SlotRef``.  The person identity lives in the section namespace,
    which keeps the old serializer shape readable while still making a same-named slot on
    a second adult a distinct grounding target.
    """

    parts = section_name.split(":", maxsplit=2)
    if len(parts) == 3 and parts[0] == "profile" and parts[1]:
        return parts[1]
    return None


def _section_slot(
    snapshot: HouseholdSnapshot,
    section_name: str,
    slot_name: str,
    *,
    profile_slots: Mapping[object, Sequence[Slot]] | None = None,
) -> Slot | None:
    """Resolve a canonical name through the section's actual owner.

    A profile-qualified section never falls back to the household's first matching slot:
    that fallback is exactly the cross-adult grounding leak #283 forbids.  Supplying an
    explicit mapping lets callers whose snapshot is already projected retain the original
    per-person surfaces; a full household snapshot remains sufficient for the normal
    serializer proof.
    """

    person_id = _profile_person_for_section(section_name)
    if person_id is None:
        return snapshot.slot(slot_name)
    if profile_slots is not None:
        scoped_slots = next(
            (slots for owner, slots in profile_slots.items() if str(owner) == person_id),
            (),
        )
    else:
        scoped_slots = (slot for slot in snapshot.slots if str(slot.person_id) == person_id)
    return next((slot for slot in scoped_slots if slot.slot_name == slot_name), None)


def _section_slot_key(section_name: str, slot_name: str) -> tuple[str | None, str]:
    """Keep profile-local evidence and gap judgments separate by construction."""

    return (_profile_person_for_section(section_name), slot_name)


def _supporting_evidence_reasons(row: RenderLine) -> list[RejectReason]:
    """What a display-only evidence record owes the reader (ADR-0021 §9).

    Three things, and each of them is a rail the ADR states rather than a formatting rule:

    1. **A URL and a date, both.** Every record in this layer came out of a research pass,
       so FR7's "a claim you cannot source does not get recorded" applies without exception
       — unlike a slot line, which may honestly carry no URL when the operator is the
       source. There is no operator-asserted evidence record.
    2. **No canonical slot.** A record never resolves, re-resolves or contradicts a slot,
       and a row that named one would invite exactly the reading the ADR forbids. The
       namespaced label is what makes that structural, so it is checked.
    3. **Its temporal framing.** A line that dropped its temporal phrase would let a
       historical record read as a current one — the single failure ADR-0021 §5 spends the
       most words on.
    """
    reasons: list[RejectReason] = []
    if not (row.source_url or "").strip() or not (row.source_date or "").strip():
        reasons.append(
            _reason(
                "render_missing_source_or_date",
                "supporting-evidence line carries "
                f"{'no source date' if row.source_url else 'no source URL'}; a retained "
                "research record renders with both or it does not render (FR6/FR7)",
            )
        )
    if not row.slot.startswith(f"{BLOCK}:"):
        reasons.append(
            _reason(
                "sentence_ungrounded",
                f"supporting-evidence line names {row.slot!r}, which reads as a canonical "
                "slot; an evidence record resolves no slot and must not appear to (ADR-0021)",
            )
        )
    if not any(phrase in row.text for phrase in TEMPORAL_PHRASES.values()) and not (
        row.slot.startswith(f"{BLOCK}:sourced_staff_note:") and NOTE_TEMPORAL_PREFIX in row.text
    ):
        reasons.append(
            _reason(
                "sentence_ungrounded",
                "supporting-evidence line carries no temporal framing; a record whose "
                "period is unstated must say so rather than read as current (ADR-0021 §5)",
            )
        )
    return reasons


def check_grounding(
    doc: RenderDoc,
    snapshot: HouseholdSnapshot,
    *,
    profile_slots: Mapping[object, Sequence[Slot]] | None = None,
) -> list[RejectReason]:
    """Every declarative element is backed by a slot or by an attribution (layer 2)."""
    reasons: list[RejectReason] = []
    #: Slots the evidence body actually rendered. A slot may be evidence *or* a gap, never
    #: both — which is the rule a gap sentence citing a resolved slot really breaks. A slot
    #: that is resolved but carries no sourced fact is legitimately a gap (FR6).
    #: Supporting-evidence rows are excluded on purpose. They are not slot judgments, their
    #: ``slot`` field carries a namespaced label rather than a slot name, and letting one
    #: into this set could silence a legitimate gap sentence about an open slot.
    evidenced = {
        _section_slot_key(section.name, row.slot)
        for section in doc.sections
        for row in section.rows
        if not row.non_scoring_evidence and not row.connection_evidence
    }

    for section in doc.sections:
        for row in section.rows:
            if row.connection_evidence:
                if (
                    not row.slot.startswith(("connection:", "connection-skip:"))
                    or not row.source_date
                    or not row.source_title
                    or not row.provenance
                ):
                    reasons.append(
                        _reason(
                            "sentence_ungrounded",
                            "named-connection evidence needs its own id, titled source, source "
                            "date and provenance",
                        )
                    )
                continue
            if row.non_scoring_evidence:
                # ADR-0021. A repeatable evidence record is a *new line kind*, not a badly
                # formed slot line: it has no slot to be resolved, by construction — the
                # whole reason it exists is that every slot its category could resolve was
                # already answered. The checks below are therefore additive rather than a
                # relaxation of the slot rule, and they are strictly stronger than what a
                # slot line faces: both a URL and a date are required unconditionally, where
                # a slot line may legitimately carry neither (an operator line, a gap line).
                reasons.extend(_supporting_evidence_reasons(row))
                continue
            slot = _section_slot(
                snapshot,
                section.name,
                row.slot,
                profile_slots=profile_slots,
            )
            if slot is None or not slot.applicable or slot.state not in _RESOLVED:
                reasons.append(
                    _reason(
                        "sentence_ungrounded",
                        f"evidence line cites slot {row.slot!r}, which is not a resolved "
                        "applicable slot on this household",
                    )
                )
            if not row.source_date:
                reasons.append(
                    _reason(
                        "render_missing_source_or_date",
                        f"evidence line for {row.slot!r} carries no source date; 'undated' is "
                        "a value, a missing date is a broken run (F3.18/FR6)",
                    )
                )
            if not row.source_url and RESEARCH_PROVENANCE in (row.provenance or "").lower():
                reasons.append(
                    _reason(
                        "render_missing_source_or_date",
                        f"research-derived line for {row.slot!r} carries no source URL (FR7)",
                    )
                )
            elif not row.source_url and not (row.provenance or "").strip():
                # The other half of the same policy, and the reason ``gates`` and this walk
                # agree: a line with no URL is legitimate *because* it says who asserted it
                # — "operator" for a seed (MVP §4 step 3), the feed's own source kind for a
                # deterministic one. Unmarked and uncitable is indistinguishable from a
                # research line that lost its citation.
                reasons.append(
                    _reason(
                        "render_missing_source_or_date",
                        f"evidence line for {row.slot!r} carries no source URL and no "
                        "provenance marking to account for its absence (FR6/F7.10)",
                    )
                )

        for index, sentence in enumerate(section.sentences):
            if sentence.kind is SentenceKind.claim:
                if not sentence.slot_refs:
                    reasons.append(
                        _reason(
                            "sentence_ungrounded",
                            f"claim sentence {sentence.text!r} cites no slot",
                            sentence_idx=index,
                        )
                    )
                for ref in sentence.slot_refs:
                    slot = _section_slot(
                        snapshot,
                        section.name,
                        ref.slot,
                        profile_slots=profile_slots,
                    )
                    if slot is None or slot.state not in _RESOLVED:
                        reasons.append(
                            _reason(
                                "sentence_ungrounded",
                                f"claim sentence cites slot {ref.slot!r}, which is missing or "
                                "unresolved",
                                sentence_idx=index,
                            )
                        )
            elif sentence.kind is SentenceKind.gap:
                for ref in sentence.slot_refs:
                    if _section_slot_key(section.name, ref.slot) in evidenced:
                        reasons.append(
                            _reason(
                                "sentence_ungrounded",
                                f"gap sentence cites slot {ref.slot!r}, which the evidence body "
                                "already rendered — a slot is evidence or a gap, never both",
                                sentence_idx=index,
                            )
                        )
            elif block_of(section.name) == "research_narrative" and not sentence.attributed_to:
                reasons.append(
                    _reason(
                        "sentence_ungrounded",
                        "quoted research narrative carries no attribution; quarantined "
                        "narrative may be quoted only *with* attribution (F3.17)",
                        sentence_idx=index,
                    )
                )
    return reasons


# --------------------------------------------------------------------------------------
# Content rails 9 and 10
# --------------------------------------------------------------------------------------


def find_contact_details(md: str) -> list[str]:
    """Return phone numbers and email addresses found outside policy interpretation.

    The shapes are :mod:`mip_contracts.privacy`, shared verbatim with the two other rails
    that enforce F9.6 — the research gate and the mapper. They were once written out here
    as well, and that copy drifted from the gate's (#190/#202), which is the argument for
    one shape and three enforcement points rather than three of each.

    A street address is not a contact detail. Since ADR-0029 (issue #589) it renders
    verbatim — "owns 638 Juniper Meadow Road" is a public-record fact the dossier may
    state — and this scan neither reports nor redacts it.

    Source URLs are stripped before the scan — a URL is a citation, not a contact detail.
    :func:`check_render` interprets these hits by policy.  ``redact`` rejects every hit;
    the default labelled-block policy permits a hit only on an exact, source-complete typed
    contact line; and ``verbatim`` permits hits.  Thus a sourced contact block passes while
    a contact detail inside an ordinary evidence claim still fails.
    """
    return [found.text for found in scan_contact_details(md)]


def find_recommended_actions(md: str) -> list[str]:
    """F7.5: the dossier grades and explains; it never prescribes the sales move."""
    lowered = md.lower()
    return [phrase for phrase in ACTION_PHRASES if phrase in lowered]


def check_render(
    doc: RenderDoc,
    md: str,
    snapshot: HouseholdSnapshot,
    *,
    profile_slots: Mapping[object, Sequence[Slot]] | None = None,
    contact_policy: ContactRenderPolicy = DEFAULT_CLIENT_POLICY,
) -> RenderCheck:
    """Both layers plus the two content rails. The step-7 acceptance criterion in one call."""
    contact_policy = ContactRenderPolicy(contact_policy)
    traces = trace_markdown(doc, md, contact_policy=contact_policy)
    reasons = check_grounding(doc, snapshot, profile_slots=profile_slots)

    for trace in traces:
        if trace.kind == "untraceable":
            reasons.append(
                _reason(
                    "sentence_ungrounded",
                    f"line {trace.line_no} is not traceable to any slot, sentence or source "
                    f"in the render document: {trace.text!r} (residue: {list(trace.residue)})",
                    sentence_idx=trace.line_no,
                )
            )

    permitted_contact_lines = {
        render_contact_audit_line(contact)
        for contact in doc.contacts
        if contact.source_title is not None and contact.source_date is not None
    }
    if contact_policy is ContactRenderPolicy.labelled_block:
        contact_scan_lines: list[tuple[str, bool]] = []
        inside_contact_block = False
        for line in md.splitlines():
            stripped = line.strip()
            if stripped.startswith("## "):
                inside_contact_block = stripped == f"## {CONTACT_AUDIT_HEADING}"
            contact_scan_lines.append((line, inside_contact_block))
    elif contact_policy is ContactRenderPolicy.redact:
        contact_scan_lines = [(md, False)]
    else:
        contact_scan_lines = []
    for line, inside_contact_block in contact_scan_lines:
        if inside_contact_block and line.strip() in permitted_contact_lines:
            continue
        for hit in find_contact_details(line):
            reasons.append(
                RejectReason(
                    code=CONTACT_RENDER_REJECT_CODE,
                    detail=f"rendered output contains {hit!r} (F9.6)",
                )
            )
    for phrase in find_recommended_actions(md):
        reasons.append(
            _reason(
                "render_contains_recommended_action",
                f"rendered output contains the action phrase {phrase!r} (F7.5)",
            )
        )

    return RenderCheck(passed=not reasons, reasons=reasons, traces=traces)


__all__ = [
    "ACTION_PHRASES",
    "DECORATION_WORDS",
    "LineTrace",
    "RenderCheck",
    "check_grounding",
    "check_render",
    "find_contact_details",
    "find_recommended_actions",
    "redact_contact_details",
    "trace_markdown",
]
