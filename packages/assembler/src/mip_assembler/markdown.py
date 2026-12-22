"""The markdown serializer — ``RenderDoc`` -> the fixed md layout (MVP §5.4).

Jinja2/HTML/PDF arrive post-MVP (on-ramp #4); the MVP emits markdown to a file the operator
reads. The serializer is a **pure function of the document**: it adds headings, glyphs and
punctuation and nothing else. Every word about the household comes from a ``RenderLine``, a
``GroundedSentence``, or a source URL — which is what makes
:func:`mip_assembler.grounding.check_render` able to walk the two against each other and
prove it (F7.6).

The block order is :data:`~mip_assembler.dossier.DOSSIER_BLOCKS` and there is no block a
recommended sales action could occupy (F7.5).
"""

from __future__ import annotations

from datetime import date

from mip_assembler.citations import CitationRegistry
from mip_assembler.dossier import (
    DOSSIER_BLOCKS,
    FAMILY_TITLES,
    block_of,
    profile_section_parts,
    section_content_name,
)
from mip_assembler.supporting_evidence import BLOCK as SUPPORTING_EVIDENCE_BLOCK
from mip_assembler.supporting_evidence import category_title
from mip_contracts.birth_date import VerifiedBirthDate
from mip_contracts.coverage import matrix_lines
from mip_contracts.enums import RenderKind, SignalFamily
from mip_contracts.ids import HouseholdId
from mip_contracts.privacy import redact_contact_details
from mip_contracts.render import (
    CoveragePanel,
    GroundedSentence,
    RenderContact,
    RenderDoc,
    RenderLine,
    RenderSection,
)

#: Fixed block headings. The only strings the serializer contributes that are not fields of
#: the document — deliberately a short, auditable constant.
BLOCK_HEADINGS: dict[str, str] = {
    "picture_completeness": "Picture completeness",
    "short_version": "The short version",
    "family_context": "Family context",
    "connections": "Member connections",
    "evidence": "Evidence",
    # The heading is the proportionality rail's first line of defence: the block announces
    # that it is not graded before the reader reaches a single record (ADR-0021 §9, #259).
    "supporting_evidence": "Supporting evidence (retained, non-scoring)",
    "what_we_dont_know": "What we don't know",
    "sources": "Sources",
}

DIGEST_HEADINGS: dict[str, str] = {
    "tours_needing_dossiers": "Tours needing dossiers",
    "in_motion": "Updates on candidates in motion",
    "net_new": "Net-new candidates",
    "territorial": "Territorial candidates",
    "rated_inbound": "Rated inbound leads",
    "rated_leads": "Rated inbound leads",
    "promising_thin": "Needs your knowledge",
    "member_follower_signals": "Member Follower Signals and pipeline flags",
    "folio_moments": "Member Follower Signals and pipeline flags",
    "priority_member_follower_signal_status": "Priority Member Follower Signals",
}


#: The narrative heading carries its own attribution (MVP §5.4).
NARRATIVE_HEADING = "Research narrative (quoted, attributed to {attribution})"

# ADR-0023 keeps each adult's existing dossier vocabulary intact inside an explicit
# profile namespace.  These headings are serializer structure only; the person's name and
# every household fact still come from the RenderDoc.
PROFILE_HEADING = "Profile"
PROFILE_OVERVIEW_HEADING = "Overview"
HOUSEHOLD_PROJECTION_HEADING = "Household projection"

CORROBORATION = "corroborated by {count} independent research runs"

#: What an operator-asserted line prints where a research line prints a URL. The operator is
#: the source; there is no public document to link.
OPERATOR_SOURCE = "operator-asserted, no public source"

AUDIT_RENDER_NOTE = (
    "Audit render: retains slot codes, provider and run provenance, verbatim research gaps, "
    "source URLs, and the full slot inventory omitted from client HTML/PDF."
)

CONTACT_AUDIT_HEADING = "Contact details"
BIRTH_DATE_AUDIT_HEADING = "Verified birth dates (audit only)"


def render_contact_audit_line(contact: RenderContact) -> str:
    """Render a typed, source-complete contact point with its ownership provenance."""

    label = f" ({contact.label})" if contact.label else ""
    owner = contact.person_display or "Household contact"
    attribution = contact.attribution.value.replace("_", " ")
    return (
        f"- {contact.kind.value.capitalize()}{label}: {contact.value} — {owner} "
        f"({attribution}) — {contact.source_title} ({contact.source_date.isoformat()})"
    )


def render_birth_date_audit_line(birth_date: VerifiedBirthDate) -> str:
    """Render an exact verified date only in the technical audit."""

    source = birth_date.source_url or birth_date.source_ref
    source_date = birth_date.source_date.isoformat() if birth_date.source_date else "undated"
    return (
        f"- Person {birth_date.person_id}: {birth_date.birth_date.isoformat()} "
        f"({birth_date.precision.value}) — verified by {birth_date.verified_by}; "
        f"{birth_date.source_kind.value}; {source} ({source_date})"
    )


def render_review_status_audit_line(doc: RenderDoc) -> str | None:
    """Keep the typed review depth visible in audit output without naming a model."""

    status = doc.review_status
    if status is None:
        return None
    notice = f"; notice={status.notice}" if status.notice else ""
    return f"Review status: {status.state}; reviewer class={status.reviewer_class}{notice}"


def family_title(section_name: str) -> str:
    family = SignalFamily(section_name.split(":", 1)[1])
    return FAMILY_TITLES[family]


def _profile_display_name(section: RenderSection) -> str | None:
    """Read the deterministic profile label carried by its identity section."""

    for sentence in section.sentences:
        if sentence.text.startswith("Profile: "):
            label = sentence.text.removeprefix("Profile: ").strip()
            if label:
                return label
    return None


def profile_section_heading(section: RenderSection) -> str:
    """The fixed, nested heading for one profile-owned section.

    The name is deliberately supplied by the document's identity sentence rather than by
    the person-id namespace, so a rendered line is visibly under the named adult whose
    profile owns it.  Unknown nested names fail closed like the legacy fixed template.
    """

    parts = profile_section_parts(section.name)
    if parts is None:
        raise ValueError("profile_section_heading requires a profile-qualified section")
    person_id, content_name = parts
    block = block_of(section.name)
    if content_name == "identity":
        label = _profile_display_name(section)
        return f"{PROFILE_HEADING} — {label}" if label else f"{PROFILE_HEADING} — {person_id}"
    if block == "header":
        return PROFILE_OVERVIEW_HEADING
    if block == "evidence":
        return f"{BLOCK_HEADINGS['evidence']} — {family_title(content_name)}"
    if block == SUPPORTING_EVIDENCE_BLOCK:
        title = BLOCK_HEADINGS[SUPPORTING_EVIDENCE_BLOCK]
        return f"{title} — {category_title(content_name)}" if ":" in content_name else title
    if block == "research_narrative":
        return NARRATIVE_HEADING.format(attribution=narrative_attribution(section))
    heading = BLOCK_HEADINGS.get(block)
    if heading is None:
        raise ValueError(
            f"{section.name!r} is not one of the fixed dossier blocks {DOSSIER_BLOCKS}; "
            "the profiled template has no room for a new section (ADR-0023 §6)"
        )
    return heading


def render_row_line(
    row: RenderLine,
    *,
    show_provenance: bool = True,
    citation_marker: str | None = None,
) -> str:
    """``{glyph} {state} · {claim} — {source} ({date}) [{provenance}]`` (MVP §5.4 / #72)."""
    if citation_marker is not None:
        source = citation_marker
    elif row.source_url:
        source = row.source_url
    else:
        source = OPERATOR_SOURCE
    text = redact_contact_details(row.text)
    line = f"{row.state_glyph} {text} — {source} ({row.source_date})"
    if show_provenance and row.provenance:
        line += f" [{row.provenance}]"
    if row.corroborating_models:
        line += " · " + CORROBORATION.format(count=row.corroborating_models)
    return line


def render_sentence_line(sentence: GroundedSentence, *, block: str) -> str:
    text = redact_contact_details(sentence.text)
    if block == "research_narrative":
        return f"> {text}"
    if block == "header":
        return text
    if sentence.attributed_to:
        return f"- ({sentence.attributed_to}) {text}"
    return f"- {text}"


def render_source_line(url: str, *, marker: str | None = None) -> str:
    if marker:
        return f"- {marker} {url}"
    return f"- {url}"


def narrative_attribution(section: RenderSection) -> str:
    for sentence in section.sentences:
        if sentence.attributed_to:
            return sentence.attributed_to
    return "an unrecorded model"


def heading_vocabulary(doc: RenderDoc) -> set[str]:
    """Every heading line the serializer may emit for this document.

    Exposed so the grounding walk can recognise structure without re-running the serializer
    — a heading is the only kind of line that is not a document field.
    """
    headings = {f"# {doc.title}", AUDIT_RENDER_NOTE}
    if any(contact.source_title and contact.source_date for contact in doc.contacts):
        headings.add(f"## {CONTACT_AUDIT_HEADING}")
    if doc.verified_birth_dates:
        headings.add(f"## {BIRTH_DATE_AUDIT_HEADING}")
    for section in doc.sections:
        if doc.kind == RenderKind.digest:
            headings.add(f"## {DIGEST_HEADINGS.get(section.name, section.name)}")
            continue
        if profile_section_parts(section.name) is not None:
            heading = profile_section_heading(section)
            if section_content_name(section.name) == "identity":
                headings.add(f"## {heading}")
            elif block_of(section.name) == "picture_completeness" and section.coverage is None:
                continue
            else:
                headings.add(f"### {heading}")
            continue
        if section.name == "household_projection":
            headings.add(f"## {HOUSEHOLD_PROJECTION_HEADING}")
            continue
        block = block_of(section.name)
        if block == "evidence":
            headings.add(f"## {BLOCK_HEADINGS['evidence']}")
            headings.add(f"### {family_title(section.name)}")
        elif block == SUPPORTING_EVIDENCE_BLOCK:
            headings.add(f"## {BLOCK_HEADINGS[SUPPORTING_EVIDENCE_BLOCK]}")
            if ":" in section.name:
                headings.add(f"### {category_title(section.name)}")
        elif block == "research_narrative":
            headings.add(
                f"## {NARRATIVE_HEADING.format(attribution=narrative_attribution(section))}"
            )
        elif block in BLOCK_HEADINGS:
            headings.add(f"## {BLOCK_HEADINGS[block]}")
    return headings


def render_coverage_matrix(panel: CoveragePanel) -> list[str]:
    """Render the accessible coverage matrix and summary for markdown/email.

    A thin alias for :func:`mip_contracts.coverage.matrix_lines`: the serializer, the HTML
    view model, the workbench and the grounding walk all read the *same* lines from the
    *same* function, so a panel cannot render one way and be traced another. Whether the
    summary says "weighted completeness" or "current coverage" comes from ``panel.scored``,
    a persisted field, rather than from sniffing ``doc.title`` for ``" \u00b7 C "``.
    """
    return matrix_lines(panel)


def render_markdown(doc: RenderDoc) -> str:
    """Serialize the document. Deterministic: same doc in, same bytes out."""
    lines: list[str] = [f"# {doc.title}"]
    if doc.kind in {RenderKind.dossier, RenderKind.pretour_dossier}:
        lines += ["", AUDIT_RENDER_NOTE]
        review_status = render_review_status_audit_line(doc)
        if review_status is not None:
            lines += ["", review_status]
        renderable_contacts = tuple(
            contact
            for contact in doc.contacts
            if contact.source_title is not None and contact.source_date is not None
        )
        if renderable_contacts:
            lines += ["", f"## {CONTACT_AUDIT_HEADING}", ""]
            lines.extend(render_contact_audit_line(contact) for contact in renderable_contacts)
        if doc.verified_birth_dates:
            lines += ["", f"## {BIRTH_DATE_AUDIT_HEADING}", ""]
            lines.extend(
                render_birth_date_audit_line(birth_date) for birth_date in doc.verified_birth_dates
            )
    evidence_heading_written = False
    supporting_heading_written = False
    registry = CitationRegistry(doc) if doc.kind is RenderKind.dossier else None

    for section in doc.sections:
        if doc.kind == RenderKind.digest:
            heading = DIGEST_HEADINGS.get(section.name, section.name)
            lines += ["", f"## {heading}", ""]
            lines.extend(
                render_sentence_line(sentence, block=section.name) for sentence in section.sentences
            )
            for row in section.rows:
                lines.append(
                    render_row_line(row, show_provenance=doc.provenance_glyphs)
                    if row.source_url or row.provenance
                    else f"{row.state_glyph} {redact_contact_details(row.text)}"
                )
            continue

        profile_parts = profile_section_parts(section.name)
        if profile_parts is not None:
            content_name = section_content_name(section.name)
            block = block_of(section.name)
            heading = profile_section_heading(section)

            if content_name == "identity":
                lines += ["", f"## {heading}", ""]
                lines.extend(
                    render_sentence_line(sentence, block="header") for sentence in section.sentences
                )
                continue

            if block == "picture_completeness":
                if section.coverage is not None:
                    lines += ["", f"### {heading}", ""]
                    lines.extend(render_coverage_matrix(section.coverage))
                continue

            lines += ["", f"### {heading}", ""]
            if block == "evidence":
                lines.extend(
                    render_row_line(
                        row,
                        show_provenance=doc.provenance_glyphs,
                        citation_marker=(
                            registry.get_marker(row.source_url)
                            if registry and row.source_url
                            else None
                        ),
                    )
                    for row in section.rows
                )
                continue
            if block == SUPPORTING_EVIDENCE_BLOCK:
                lines.extend(
                    render_sentence_line(sentence, block=block) for sentence in section.sentences
                )
                lines.extend(
                    render_row_line(
                        row,
                        show_provenance=doc.provenance_glyphs,
                        citation_marker=(
                            registry.get_marker(row.source_url)
                            if registry and row.source_url
                            else None
                        ),
                    )
                    for row in section.rows
                )
                continue
            if block in {"family_context", "connections"}:
                lines.extend(
                    render_sentence_line(sentence, block=block) for sentence in section.sentences
                )
                lines.extend(
                    render_row_line(
                        row,
                        show_provenance=doc.provenance_glyphs,
                        citation_marker=(
                            registry.get_marker(row.source_url)
                            if registry and row.source_url
                            else None
                        ),
                    )
                    for row in section.rows
                )
                continue
            if block == "sources":
                if registry is not None:
                    for url in section.sources:
                        marker = registry.get_marker(url)
                        lines.append(render_source_line(url, marker=marker))
                else:
                    lines.extend(render_source_line(url) for url in section.sources)
                continue
            lines.extend(
                render_sentence_line(sentence, block=block) for sentence in section.sentences
            )
            lines.extend(render_source_line(url) for url in section.sources)
            continue

        if section.name == "household_projection":
            lines += ["", f"## {HOUSEHOLD_PROJECTION_HEADING}", ""]
            lines.extend(
                render_sentence_line(sentence, block=section.name) for sentence in section.sentences
            )
            lines.extend(
                f"{row.state_glyph} {redact_contact_details(row.text)}" for row in section.rows
            )
            continue

        block = block_of(section.name)

        if block == "header":
            lines.extend(
                render_sentence_line(sentence, block=block) for sentence in section.sentences
            )
            continue

        if block == "picture_completeness":
            if section.coverage is not None:
                lines += ["", f"## {BLOCK_HEADINGS['picture_completeness']}", ""]
                lines.extend(render_coverage_matrix(section.coverage))
            continue

        if block == "evidence":
            if not evidence_heading_written:
                lines += ["", f"## {BLOCK_HEADINGS['evidence']}"]
                evidence_heading_written = True
            lines += ["", f"### {family_title(section.name)}", ""]
            lines.extend(
                render_row_line(
                    row,
                    show_provenance=doc.provenance_glyphs,
                    citation_marker=(
                        registry.get_marker(row.source_url) if registry and row.source_url else None
                    ),
                )
                for row in section.rows
            )
            continue

        if block == SUPPORTING_EVIDENCE_BLOCK:
            if not supporting_heading_written:
                lines += ["", f"## {BLOCK_HEADINGS[SUPPORTING_EVIDENCE_BLOCK]}", ""]
                supporting_heading_written = True
            if ":" in section.name:
                lines += ["", f"### {category_title(section.name)}", ""]
            # The lede and any truncation note first, then the records they frame.
            lines.extend(
                render_sentence_line(sentence, block=block) for sentence in section.sentences
            )
            lines.extend(
                render_row_line(
                    row,
                    show_provenance=doc.provenance_glyphs,
                    citation_marker=(
                        registry.get_marker(row.source_url) if registry and row.source_url else None
                    ),
                )
                for row in section.rows
            )
            continue

        if block == "research_narrative":
            attribution = narrative_attribution(section)
            lines += ["", f"## {NARRATIVE_HEADING.format(attribution=attribution)}", ""]
            lines.extend(
                render_sentence_line(sentence, block=block) for sentence in section.sentences
            )
            continue

        if block in {"family_context", "connections"}:
            lines += ["", f"## {BLOCK_HEADINGS['family_context']}", ""]
            if block == "connections":
                lines[-2] = f"## {BLOCK_HEADINGS['connections']}"
            lines.extend(
                render_sentence_line(sentence, block=block) for sentence in section.sentences
            )
            lines.extend(
                render_row_line(
                    row,
                    show_provenance=doc.provenance_glyphs,
                    citation_marker=(
                        registry.get_marker(row.source_url) if registry and row.source_url else None
                    ),
                )
                for row in section.rows
            )
            continue

        if block == "sources":
            lines += ["", f"## {BLOCK_HEADINGS['sources']}", ""]
            if registry is not None and len(registry) > 0:
                for idx, url in registry.items():
                    lines.append(f"- [{idx}] {url}")
            else:
                lines.extend(render_source_line(url) for url in section.sources)
            continue

        heading = BLOCK_HEADINGS.get(block)
        if heading is None:
            raise ValueError(
                f"{section.name!r} is not one of the fixed dossier blocks {DOSSIER_BLOCKS}; "
                "the md template is fixed and has no room for a new section (MVP §5.4, F7.5)"
            )
        lines += ["", f"## {heading}", ""]
        lines.extend(render_sentence_line(sentence, block=block) for sentence in section.sentences)
        lines.extend(render_source_line(url) for url in section.sources)

    return "\n".join(lines).rstrip() + "\n"


def dossier_filename(household: HouseholdId, on: date) -> str:
    """``<household>-<date>.md`` (MVP step 7)."""
    return f"{household}-{on.isoformat()}.md"


def digest_filename(on: date) -> str:
    """``digest-<date>.md`` (Step 3.3)."""
    return f"digest-{on.isoformat()}.md"


__all__ = [
    "BLOCK_HEADINGS",
    "AUDIT_RENDER_NOTE",
    "BIRTH_DATE_AUDIT_HEADING",
    "CORROBORATION",
    "CONTACT_AUDIT_HEADING",
    "DIGEST_HEADINGS",
    "NARRATIVE_HEADING",
    "OPERATOR_SOURCE",
    "HOUSEHOLD_PROJECTION_HEADING",
    "PROFILE_HEADING",
    "PROFILE_OVERVIEW_HEADING",
    "digest_filename",
    "dossier_filename",
    "family_title",
    "heading_vocabulary",
    "narrative_attribution",
    "profile_section_heading",
    "redact_contact_details",
    "render_coverage_matrix",
    "render_birth_date_audit_line",
    "render_contact_audit_line",
    "render_markdown",
    "render_review_status_audit_line",
    "render_row_line",
    "render_sentence_line",
    "render_source_line",
]
