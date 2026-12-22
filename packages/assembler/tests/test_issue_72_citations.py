"""Frozen acceptance tests for Issue #72: footnote citations and source register."""

from __future__ import annotations

from io import BytesIO

from pypdf import PdfReader

from mip_assembler import (
    CitationRegistry,
    render_html,
    render_markdown,
    render_pdf,
    trace_markdown,
)
from mip_assembler.markdown import OPERATOR_SOURCE
from mip_contracts.enums import (
    RenderKind,
    SentenceKind,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.render import GroundedSentence, RenderDoc, RenderLine, RenderSection
from mip_gates import assert_html_render_compliance
from mip_gates.assertions import assert_render_lines_sourced_and_dated


def _fixture_doc() -> RenderDoc:
    """Build a multi-section RenderDoc with shared and distinct URLs and operator lines."""
    hh = HouseholdId("hh-test-cit")
    return RenderDoc(
        kind=RenderKind.dossier,
        household=hh,
        title="Test Household — B · E 70/100 · C 50% · strong",
        sections=(
            RenderSection(
                name="header",
                sentences=(
                    GroundedSentence(
                        text="Surfaced by: Seeded by operator",
                        kind=SentenceKind.boilerplate,
                    ),
                ),
            ),
            RenderSection(
                name="evidence:capacity",
                rows=[
                    RenderLine(
                        slot="capacity.foundation",
                        text="Capacity confirmed from sale",
                        state_glyph="✓",
                        source_url="https://example.com/sec-filing",
                        source_date="2025-03-12",
                        provenance="research",
                        corroborating_models=2,
                    ),
                    RenderLine(
                        slot="capacity.exec_or_founder_role",
                        text="Co-founder and CEO",
                        state_glyph="✓",
                        source_url="https://example.com/press-release",
                        source_date="2025-03-12",
                        provenance="research",
                    ),
                    RenderLine(
                        slot="capacity.philanthropic_capacity",
                        text="No public contribution record",
                        state_glyph="∅",
                        source_url="https://example.com/fec-query",
                        source_date="2026-07-30",
                        provenance="research",
                    ),
                ],
            ),
            RenderSection(
                name="evidence:affinity",
                rows=[
                    RenderLine(
                        slot="affinity.regional_property_tie",
                        text="Larkspur County parcel deed",
                        state_glyph="✓",
                        source_url="https://example.com/deed-registry",
                        source_date="2026-07-18",
                        provenance="enrichment",
                    ),
                    RenderLine(
                        slot="affinity.club_or_membership_affiliation",
                        text="Member of local association",
                        state_glyph="✓",
                        source_url="https://example.com/press-release",  # duplicate URL across sections
                        source_date="2025-03-12",
                        provenance="research",
                    ),
                    RenderLine(
                        slot="affinity.member_social_tie",
                        text="Skis with member family per operator",
                        state_glyph="✓",
                        source_url=None,  # operator line
                        source_date="2026-08-01",
                        provenance="operator",
                    ),
                ],
            ),
            RenderSection(
                name="sources",
                sources=[
                    "https://example.com/sec-filing",
                    "https://example.com/press-release",
                    "https://example.com/fec-query",
                    "https://example.com/deed-registry",
                ],
            ),
        ),
        provenance_glyphs=True,
    )


def test_dossier_rows_render_numbered_markers_and_no_inline_raw_url() -> None:
    doc = _fixture_doc()
    md = render_markdown(doc)

    # Evidence lines have numbered markers [1], [2], etc., not raw URLs inline
    assert (
        "✓ Capacity confirmed from sale — [1] (2025-03-12) [research] · corroborated by 2 independent research runs"
        in md
    )
    assert "✓ Co-founder and CEO — [2] (2025-03-12) [research]" in md
    assert "∅ No public contribution record — [3] (2026-07-30) [research]" in md
    assert "✓ Larkspur County parcel deed — [4] (2026-07-18) [enrichment]" in md

    # Raw URLs do NOT appear on the evidence lines
    lines = md.splitlines()
    evidence_lines = [
        l for l in lines if l.startswith("✓") or l.startswith("∅") or l.startswith("×")
    ]
    for line in evidence_lines:
        assert "https://" not in line


def test_duplicate_urls_reuse_the_first_occurrence_number_across_sections() -> None:
    doc = _fixture_doc()
    md = render_markdown(doc)

    # press-release appeared first on CEO line as [2]
    # on club_or_membership_affiliation line, it must reuse [2]
    assert "✓ Member of local association — [2] (2025-03-12) [research]" in md


def test_source_register_order_is_first_claim_appearance_and_each_url_renders_once() -> None:
    doc = _fixture_doc()
    md = render_markdown(doc)

    assert "## Sources" in md
    assert "- [1] https://example.com/sec-filing" in md
    assert "- [2] https://example.com/press-release" in md
    assert "- [3] https://example.com/fec-query" in md
    assert "- [4] https://example.com/deed-registry" in md

    # Each unique URL appears exactly once in the Sources section
    for url in [
        "https://example.com/sec-filing",
        "https://example.com/press-release",
        "https://example.com/fec-query",
        "https://example.com/deed-registry",
    ]:
        assert md.count(url) == 1


def test_source_date_provenance_and_corroboration_remain_adjacent_to_the_claim() -> None:
    doc = _fixture_doc()
    md = render_markdown(doc)

    assert "— [1] (2025-03-12) [research] · corroborated by 2 independent research runs" in md


def test_operator_assertion_has_no_marker_and_keeps_explicit_source_label() -> None:
    doc = _fixture_doc()
    md = render_markdown(doc)

    assert (
        f"✓ Skis with member family per operator — {OPERATOR_SOURCE} (2026-08-01) [operator]" in md
    )


def test_research_url_is_still_required_on_render_line_when_visually_footnoted() -> None:
    doc = _fixture_doc()
    # If we forge a RenderLine by dropping source_url on a research line:
    bad_section = doc.sections[1].model_copy(
        update={"rows": [doc.sections[1].rows[0].model_copy(update={"source_url": None})]}
    )
    bad_doc = doc.model_copy(update={"sections": (doc.sections[0], bad_section, *doc.sections[2:])})

    reason = assert_render_lines_sourced_and_dated(bad_doc)
    assert reason is not None
    assert reason.code == "render_missing_source_or_date"


def test_forged_marker_or_register_entry_cannot_satisfy_the_source_gate() -> None:
    doc = _fixture_doc()
    bad_row = doc.sections[1].rows[0].model_copy(update={"source_url": None})
    bad_section = doc.sections[1].model_copy(update={"rows": [bad_row]})
    bad_doc = doc.model_copy(update={"sections": (doc.sections[0], bad_section, *doc.sections[2:])})

    # Gate checks the underlying RenderDoc structure, which fails
    assert assert_render_lines_sourced_and_dated(bad_doc) is not None


def test_markdown_html_and_pdf_share_one_citation_map_and_identical_claim_content() -> None:
    doc = _fixture_doc()
    md = render_markdown(doc)
    html = render_html(doc)
    pdf = render_pdf(doc)

    reader = PdfReader(BytesIO(pdf))
    pdf_text = " ".join(page.extract_text() for page in reader.pages)

    # Key claims and markers are present in all three representations
    for claim, marker in [
        ("Capacity confirmed from sale", "[1]"),
        ("Co-founder and CEO", "[2]"),
        ("No public contribution record", "[3]"),
        ("Larkspur County parcel deed", "[4]"),
        ("Skis with member family per operator", OPERATOR_SOURCE),
    ]:
        client_marker = "no public source" if marker == OPERATOR_SOURCE else marker
        assert claim in md
        assert claim in html
        assert claim in pdf_text
        assert client_marker in html
        assert client_marker in pdf_text

    for url in [
        "https://example.com/sec-filing",
        "https://example.com/press-release",
        "https://example.com/fec-query",
        "https://example.com/deed-registry",
    ]:
        assert url in md
        assert url in html
        assert url not in pdf_text
    assert pdf_text.count("example.com") >= 4


def test_html_citation_links_are_autoescaped_http_only_and_noreferrer() -> None:
    doc = _fixture_doc()
    html = render_html(doc)

    reasons = assert_html_render_compliance(html)
    assert not reasons


def test_markdown_trace_accepts_citation_markers_and_rejects_untraceable_prose() -> None:
    doc = _fixture_doc()
    md = render_markdown(doc)

    traces = trace_markdown(doc, md)
    untraceable = [t for t in traces if t.kind == "untraceable"]
    assert not untraceable, f"Found untraceable traces: {untraceable}"


def test_legacy_dossier_rows_receive_deterministic_citations_at_serialization() -> None:
    doc = _fixture_doc()
    registry = CitationRegistry(doc)
    assert len(registry) == 4
    assert registry.get_index("https://example.com/sec-filing") == 1
    assert registry.get_index("https://example.com/press-release") == 2
    assert registry.get_index("https://example.com/fec-query") == 3
    assert registry.get_index("https://example.com/deed-registry") == 4


def test_digest_and_alert_inline_source_behavior_is_unchanged() -> None:
    """AC: digest rendering does NOT use footnote citations and retains inline URLs/provenance."""
    digest_doc = RenderDoc(
        kind=RenderKind.digest,
        household=HouseholdId("digest"),
        title="Weekly Intelligence Digest — 2026-08-16",
        sections=(
            RenderSection(
                name="rated_inbound",
                sentences=(
                    GroundedSentence(
                        text="3 leads surfaced this week",
                        kind=SentenceKind.boilerplate,
                    ),
                ),
                rows=[
                    RenderLine(
                        slot="capacity.foundation",
                        text="Jordan Vale ($42M exit)",
                        state_glyph="✓",
                        source_url="https://example.com/sec",
                        source_date="2026-08-10",
                        provenance="research",
                    ),
                ],
            ),
        ),
    )
    md = render_markdown(digest_doc)
    # Inline URL appears directly on the digest row
    assert "✓ Jordan Vale ($42M exit) — https://example.com/sec (2026-08-10) [research]" in md
    assert "[1]" not in md
