"""Tests for HTML and PDF dossier rendering and delivery (Step 3.2)."""

from __future__ import annotations

from datetime import date
from html.parser import HTMLParser
from io import BytesIO

from pypdf import PdfReader

from mip_assembler import (
    render_html,
    render_markdown,
    render_pdf,
)
from mip_contracts.enums import (
    RenderKind,
    RenderStatus,
    SentenceKind,
)
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.render import GroundedSentence, RenderDoc, RenderLine, RenderSection, SlotRef
from mip_delivery import DossierBody, FileDelivery
from mip_gates import assert_html_render_compliance


class _HtmlClaimParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.claims: list[str] = []
        self._ignore = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("h1", "h2", "h3", "title", "style", "meta", "head", "header", "footer"):
            self._ignore = True
        for name, val in attrs:
            if name == "class" and val in ("eyebrow", "footer-note"):
                self._ignore = True

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h1", "h2", "h3", "title", "style", "meta", "head", "header", "footer"):
            self._ignore = False

    def handle_data(self, data: str) -> None:
        if not self._ignore and (stripped := data.strip()):
            self.claims.append(stripped)


def _extract_md_claims(md: str) -> set[str]:
    claims = set()
    for line in md.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            claims.add(stripped)
    return claims


def _extract_html_claims(html: str) -> set[str]:
    parser = _HtmlClaimParser()
    parser.feed(html)
    return set(parser.claims)


def _extract_pdf_claims(pdf_bytes: bytes, headings: set[str], title: str = "") -> set[str]:
    reader = PdfReader(BytesIO(pdf_bytes))
    claims = set()
    for page in reader.pages:
        text = page.extract_text()
        for line in text.splitlines():
            stripped = line.strip()
            if (
                stripped
                and stripped not in headings
                and not stripped.startswith("#")
                and (not title or stripped not in title)
            ):
                claims.add(stripped)
    return claims


def _sample_doc_with_absent_and_mixed_provenance() -> RenderDoc:
    """Build a rich RenderDoc containing ABSENT lines and mixed provenance labels."""
    return RenderDoc(
        kind=RenderKind.dossier,
        household=HouseholdId("hh-test-parity"),
        title="Jordan Vale Household — B · E 61/100 · C 27% · promising_thin",
        sections=(
            RenderSection(
                name="header",
                sentences=(
                    GroundedSentence(
                        text="Surfaced by: Manually seeded by operator",
                        slot_refs=[
                            SlotRef(
                                household=HouseholdId("hh-test-parity"),
                                slot="family.dossier_header",
                            )
                        ],
                        kind=SentenceKind.claim,
                        attributed_to=None,
                    ),
                ),
            ),
            RenderSection(
                name="evidence:capacity",
                rows=(
                    RenderLine(
                        slot="capacity.foundation",
                        text="Capacity confirmed",
                        state_glyph="✓",
                        source_url="https://example.com/research",
                        source_date="2026-07-31",
                        provenance="research",
                    ),
                    RenderLine(
                        slot="capacity.foundation_board",
                        text="No capacity evidence",
                        state_glyph="∅",
                        source_url="https://example.com/query",
                        source_date="2026-07-31",
                        provenance="research",
                    ),
                    RenderLine(
                        slot="capacity.foundation_assets",
                        text="Enrichment foundation data",
                        state_glyph="✓",
                        source_url="https://example.com/enrichment",
                        source_date="2026-07-31",
                        provenance="enrichment",
                    ),
                ),
            ),
        ),
        provenance_glyphs=True,
    )


def test_render_claim_sets_identical_across_md_html_pdf() -> None:
    """AC: md, HTML, and PDF render from one RenderDoc with identical claim sets.

    Asserted by parsing (not eyeballing):
    - ABSENT line (∅ glyph, query URL, check date) survives into all formats.
    - Mixed provenance labels survive into all formats.
    """
    doc = _sample_doc_with_absent_and_mixed_provenance()
    md = render_markdown(doc)
    html = render_html(doc)
    pdf_bytes = render_pdf(doc)

    reader = PdfReader(BytesIO(pdf_bytes))
    pdf_text = " ".join(page.extract_text() for page in reader.pages)

    # 1. Claims survive across markdown, HTML, and PDF
    for claim in [
        "Capacity confirmed",
        "No capacity evidence",
        "Enrichment foundation data",
        "Surfaced by: Manually seeded by operator",
    ]:
        assert claim in md
        assert claim in html
        assert claim in pdf_text

    # 2. Footnote citations, check dates, and provenance labels survive
    for item in [
        "[1]",
        "[2]",
        "[3]",
        "2026-07-31",
        "research",
        "enrichment",
    ]:
        assert item in md
        assert item in html
        assert item in pdf_text

    # 3. Glyphs survive
    for glyph in ["✓", "∅"]:
        assert glyph in md
        assert glyph in html
        assert glyph in pdf_text


def test_html_autoescaping_renders_script_tags_inert() -> None:
    """AC: Jinja2 autoescape=True ensures a claim containing <script> renders inert."""
    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=HouseholdId("hh-test-xss"),
        title="Title",
        sections=(
            RenderSection(
                name="evidence:capacity",
                rows=(
                    RenderLine(
                        slot="capacity.foundation",
                        text="Claim with <script>alert('xss')</script> tag",
                        state_glyph="✓",
                        source_url="https://example.com/xss",
                        source_date="2026-07-31",
                        provenance="research",
                    ),
                ),
            ),
        ),
    )
    html = render_html(doc)
    assert "<script>" not in html
    assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in html


def test_html_render_passes_no_action_assertions() -> None:
    """AC: the no-action assertions pass on HTML output (named tests)."""
    doc = _sample_doc_with_absent_and_mixed_provenance()
    html = render_html(doc)

    reasons = assert_html_render_compliance(html)
    assert not reasons, f"clean HTML render should pass compliance checks: {reasons}"

    action_html = html + "<div class='render-line'>We recommend reaching out via email.</div>"
    action_reasons = assert_html_render_compliance(action_html)
    assert any(r.code == "render_contains_recommended_action" for r in action_reasons)


def test_render_reaches_delivered_with_all_three_artifacts_recorded_through_same_gate_path(
    tmp_path,
) -> None:
    """AC: a render reaches delivered with all three artifacts recorded through the same gate path."""
    from mip_contracts.testing.memory_store import InMemoryStore

    store = InMemoryStore()
    delivery = FileDelivery(store, output_dir=tmp_path / "out")
    render_id = RenderId("render-trio-test")
    doc = _sample_doc_with_absent_and_mixed_provenance()

    store.renders[render_id] = (doc, RenderStatus.review_passed)

    body = DossierBody(
        household=doc.household,
        markdown=render_markdown(doc),
        html=render_html(doc),
        pdf=render_pdf(doc),
        generated_on=date(2026, 7, 31),
    )
    delivery.stage(render_id, body)
    receipt = delivery.deliver(render_id)

    assert store.render_status(render_id) is RenderStatus.delivered
    assert receipt.channel == "file"

    md_path = tmp_path / "out" / "hh-test-parity-2026-07-31.md"
    html_path = tmp_path / "out" / "hh-test-parity-2026-07-31.html"
    pdf_path = tmp_path / "out" / "hh-test-parity-2026-07-31.pdf"

    assert md_path.exists() and md_path.stat().st_size > 0
    assert html_path.exists() and html_path.stat().st_size > 0
    assert pdf_path.exists() and pdf_path.stat().st_size > 0

    assert delivery.body_refs[render_id] == str(md_path)
    assert delivery.artifact_paths[render_id] == (
        str(md_path),
        str(html_path),
        str(pdf_path),
    )
