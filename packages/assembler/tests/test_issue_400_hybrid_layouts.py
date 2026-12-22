"""Concept-10 hybrid dossier layouts (issue #400)."""

from __future__ import annotations

from mip_assembler import render_html, render_markdown, render_pdf
from mip_contracts.enums import Quadrant, RenderKind, SentenceKind, SignalFamily, SlotState
from mip_contracts.ids import HouseholdId
from mip_contracts.render import (
    CoveragePanel,
    CoverageSegment,
    GroundedSentence,
    RenderDoc,
    RenderHeader,
    RenderLine,
    RenderSection,
    SlotRef,
)

HOUSEHOLD = HouseholdId("hh-issue-400-synthetic")
SOURCE = "https://example.com/synthetic-company-record"


def _coverage(*, quiet: bool = False) -> CoveragePanel:
    return CoveragePanel(
        scored=True,
        segments=[
            CoverageSegment(
                slot="capacity_band",
                label="Capacity band",
                family=SignalFamily.capacity,
                state=SlotState.UNKNOWN if quiet else SlotState.CONFIRMED,
                value_weight=1.0,
            ),
            CoverageSegment(
                slot="member_social_tie",
                label="Member social tie",
                family=SignalFamily.affinity,
                state=SlotState.UNKNOWN,
                value_weight=0.8,
            ),
        ],
    )


def _rich_single_profile_doc(*, kind: RenderKind = RenderKind.dossier) -> RenderDoc:
    header = RenderHeader(
        title="Avery North Household",
        tier="A",
        evidence_strength=82.0,
        completeness=0.556,
        quadrant=Quadrant.strong,
    )
    return RenderDoc(
        kind=kind,
        household=HOUSEHOLD,
        title="Avery North Household — A · E 82/100 · C 55.6% · strong",
        sections=[
            RenderSection(
                name="header",
                header=header,
                sentences=[
                    GroundedSentence(
                        text="Surfaced by: Synthetic Alderbrook season fixture",
                        kind=SentenceKind.boilerplate,
                    ),
                    GroundedSentence(
                        text="Generated: 2026-08-20 · renders current slot state, not a point-in-time record.",
                        kind=SentenceKind.boilerplate,
                    ),
                    GroundedSentence(
                        text="Coverage: 1 of 2 applicable slots resolved, across 1 of 2 signal families.",
                        kind=SentenceKind.boilerplate,
                    ),
                    GroundedSentence(
                        text="Reason codes: capacity_confirmed (Capacity signal confirmed); member_tie_unknown (No tie detected — unknown, not absent)",
                        kind=SentenceKind.boilerplate,
                    ),
                ],
            ),
            RenderSection(name="picture_completeness", coverage=_coverage()),
            RenderSection(
                name="short_version",
                sentences=[
                    GroundedSentence(
                        text="A confirmed operating-company record establishes capacity; the social picture remains open.",
                        kind=SentenceKind.claim,
                        slot_refs=[SlotRef(household=HOUSEHOLD, slot="capacity_band")],
                    )
                ],
            ),
            RenderSection(
                name="evidence:capacity",
                rows=[
                    RenderLine(
                        slot="capacity_band",
                        text="CONFIRMED · Founded a synthetic operating company in 2018.",
                        state_glyph="✓",
                        source_url=SOURCE,
                        source_title="Synthetic company record",
                        source_date="2026-08-19",
                        provenance="research",
                    )
                ],
            ),
            RenderSection(
                name="research_narrative",
                sentences=[
                    GroundedSentence(
                        text="The public record is narrow but consistent with the resolved capacity signal.",
                        kind=SentenceKind.boilerplate,
                        attributed_to="synthetic fixture model",
                    )
                ],
            ),
            RenderSection(
                name="what_we_dont_know",
                sentences=[
                    GroundedSentence(
                        text="affinity · member_social_tie: open, nothing has resolved it.",
                        kind=SentenceKind.gap,
                    )
                ],
            ),
            RenderSection(name="sources", sources=[SOURCE]),
        ],
    )


def _profile_sections(
    person_id: str,
    name: str,
    *,
    quiet: bool,
) -> list[RenderSection]:
    sections = [
        RenderSection(
            name=f"profile:{person_id}:identity",
            sentences=[GroundedSentence(text=f"Profile: {name}", kind=SentenceKind.boilerplate)],
        ),
        RenderSection(
            name=f"profile:{person_id}:header",
            sentences=[
                GroundedSentence(
                    text=f"Coverage: {'0' if quiet else '1'} of 2 applicable slots resolved, across {'0' if quiet else '1'} of 2 signal families.",
                    kind=SentenceKind.boilerplate,
                )
            ],
        ),
        RenderSection(
            name=f"profile:{person_id}:picture_completeness",
            coverage=_coverage(quiet=quiet),
        ),
    ]
    if not quiet:
        sections.append(
            RenderSection(
                name=f"profile:{person_id}:evidence:capacity",
                rows=[
                    RenderLine(
                        slot="capacity_band",
                        text=f"CONFIRMED · {name} has a synthetic confirmed capacity signal.",
                        state_glyph="✓",
                        source_url=SOURCE,
                        source_date="2026-08-19",
                        provenance="research",
                    )
                ],
            )
        )
    sections.extend(
        [
            RenderSection(
                name=f"profile:{person_id}:what_we_dont_know",
                sentences=[
                    GroundedSentence(
                        text=(
                            "capacity · capacity_band: open for this profile."
                            if quiet
                            else "affinity · member_social_tie: open for this profile."
                        ),
                        kind=SentenceKind.gap,
                    )
                ],
            ),
            RenderSection(name=f"profile:{person_id}:sources", sources=[SOURCE]),
        ]
    )
    return sections


def _quiet_second_profile_doc() -> RenderDoc:
    return RenderDoc(
        kind=RenderKind.dossier,
        household=HOUSEHOLD,
        title="North–Vale Household — A · E 82/100 · C 55.6% · strong",
        sections=[
            *_profile_sections("alice", "Alice North", quiet=False),
            *_profile_sections("bob", "Bob Vale", quiet=True),
            RenderSection(
                name="household_projection",
                sentences=[
                    GroundedSentence(
                        text="Household projection uses max/OR over named profile surfaces; no both-strong bonus is applied.",
                        kind=SentenceKind.boilerplate,
                    ),
                    GroundedSentence(
                        text="· Alice North: capacity_band",
                        kind=SentenceKind.boilerplate,
                    ),
                    GroundedSentence(text="· Bob Vale: quiet", kind=SentenceKind.boilerplate),
                ],
            ),
        ],
    )


def test_default_render_preserves_claim_citation_and_audit_inventory_content() -> None:
    doc = _rich_single_profile_doc()
    md = render_markdown(doc)
    html = render_html(doc)

    shared_content = (
        "Founded a synthetic operating company in 2018.",
        "[1]",
        "Capacity band",
        "Member social tie",
    )
    for value in shared_content:
        assert value in md
        if value != "Capacity band" and value != "Member social tie":
            assert value in html

    assert "capacity_band" not in html
    assert "member_social_tie" not in html

    assert "Member Intelligence" in html
    assert "Variant A · household-first" in html
    assert "Evidence" in html
    assert "Capacity confirmed" in html
    assert "Slot inventory appendix" not in html
    assert "Picture completeness" not in html
    assert "Quoted, not evidence" in html
    assert "&ldquo;" in html and "&rdquo;" in html


def test_default_render_renders_parallel_profiles_and_the_household_projection() -> None:
    html = render_html(_quiet_second_profile_doc())

    assert "Alice North" in html
    assert "Bob Vale" in html
    assert "capacity band remains open" not in html
    assert "Household projection" in html
    assert "Little on public record." in html
    assert "subtract" not in html.lower()
    assert html.count('<div class="profile-kicker">Profile</div>') == 2
    assert "Picture completeness" not in html
    assert "Slot inventory appendix" not in html


def test_pdf_smoke_for_default_render_on_the_two_profile_fixture() -> None:
    pdf = render_pdf(_quiet_second_profile_doc())
    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 5_000


def test_pretour_dossier_inherits_variant_a_without_special_casing() -> None:
    doc = _rich_single_profile_doc(kind=RenderKind.pretour_dossier)
    html = render_html(doc)
    assert "Avery North Household" in html
    assert "Founded a synthetic operating company in 2018." in html
