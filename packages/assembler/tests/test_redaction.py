"""Named tests for the contact-detail render policy and redaction transform.

ADR-0026 §3.4: render-time redaction pass for contact details (phone numbers and personal
emails) in ordinary evidence prose. Issue #616 later added one explicit exception: typed,
source-complete contacts may render under a labelled contact block, but nowhere else.

A street address is not a contact detail. Since ADR-0029 (issue #589) it passes through the
transform untouched and renders verbatim; the pass-through tests below assert exactly that.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from mip_assembler import check_render, redact_contact_details, render_html, render_markdown
from mip_assembler.markdown import render_row_line, render_sentence_line
from mip_assembler.supporting_evidence import _note_line
from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import RenderKind, SentenceKind, SignalFamily, SlotState
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.ids import EvidenceRecordId, HouseholdId
from mip_contracts.notes import (
    DatePrecision,
    NoteAuthorState,
    NoteContextKind,
    NoteLifecycle,
    NoteQualificationReason,
    NoteQualificationState,
    NoteRenderContext,
    NoteSourceKind,
    NoteSubjectKind,
    NoteSupportState,
)
from mip_contracts.privacy import find_contact_details
from mip_contracts.render import (
    GroundedSentence,
    RenderContact,
    RenderDoc,
    RenderLine,
    RenderSection,
)

HH_TEST = HouseholdId("household-test-redaction")

#: The #190/#202 fixture address. It was the canonical *negative* case until ADR-0029; it is
#: the canonical pass-through case now.
STREET = "638 Juniper Meadow Road"


def _snapshot() -> HouseholdSnapshot:
    return HouseholdSnapshot(
        household_id=HH_TEST,
        label="Test Household",
        slots=[
            Slot(
                household_id=HH_TEST,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
            )
        ],
    )


def _doc(*sections: RenderSection) -> RenderDoc:
    return RenderDoc(
        kind=RenderKind.dossier,
        household=HH_TEST,
        title="Test Dossier",
        generated_at=datetime(2026, 8, 16, tzinfo=UTC),
        sections=list(sections),
    )


# --------------------------------------------------------------------------------------
# Unit tests for redact_contact_details: detector fires -> line rewritten
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("input_text", "expected_output"),
    [
        (
            "Reachable on (202) 555-0142.",
            "Reachable on [redacted].",
        ),
        (
            "Reachable on 555-0142.",
            "Reachable on [redacted].",
        ),
        (
            "Direct line is 917-555-0142.",
            "Direct line is [redacted].",
        ),
        (
            "Correspondence to jane.doe@example.com for inquiries.",
            "Correspondence to [redacted] for inquiries.",
        ),
        # The phone and the email are rewritten; the street address beside them is not.
        (
            "Multiple contacts: (202) 555-0142 or info@example.com at 100 Main Street.",
            "Multiple contacts: [redacted] or [redacted] at 100 Main Street.",
        ),
    ],
)
def test_detector_fires_rewrites_line_with_redaction_token(
    input_text: str, expected_output: str
) -> None:
    """When detector fires, contact details are rewritten to [redacted]."""
    assert redact_contact_details(input_text) == expected_output


# --------------------------------------------------------------------------------------
# Unit tests for redact_contact_details: street addresses pass through (ADR-0029)
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address_text",
    [
        f"Owns {STREET}, Alderbrook NY, per deed records.",
        "Primary residence at 77 Sample Street in Springfield.",
        "Purchased a property off Placeholder Road in Sampleton, New York.",
        "Purchased a property on Ocean Avenue in Southampton.",
        "Mail goes to P.O. Box 417, Alderbrook NY.",
    ],
)
def test_a_street_address_passes_through_the_transform_untouched(address_text: str) -> None:
    """ADR-0029 (issue #589): the #190/#202 address shapes are ordinary content now."""
    assert redact_contact_details(address_text) == address_text
    assert find_contact_details(address_text) == []


# --------------------------------------------------------------------------------------
# Unit tests for redact_contact_details: detector silent -> byte-identical output
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "clean_text",
    [
        "Vale Payments was acquired for a reported $180M.",
        "Served as Chief Executive Officer of Halcyon Partners from 2018 to 2024.",
        "Owns real estate in Larkspur County, New York.",
        "Worked on Wall Street for fifteen years before founding the firm.",
        "Recorded federal political donations totalling $34,000 across 2019-2023.",
        "Contributed to the Pell Street book sale.",
        "The household appears to include three children.",
        "Board member at Memorial Stanhope Lindley Cancer Center.",
        "https://larkspurcounty.example/clerk/records/2024-000123",
        "https://www.sec.gov/Archives/edgar/data/12345/00012345/filing.htm",
        "",
    ],
)
def test_detector_silent_produces_byte_identical_output(clean_text: str) -> None:
    """When detector finds no contact details, output is byte-identical."""
    assert redact_contact_details(clean_text) == clean_text


def test_custom_replacement_token_is_respected() -> None:
    assert redact_contact_details("Phone: 555-0142", replacement="<HIDDEN>") == "Phone: <HIDDEN>"


# --------------------------------------------------------------------------------------
# Serializer tests: render_row_line and render_sentence_line apply redaction
# --------------------------------------------------------------------------------------


def test_render_row_line_redacts_contact_details() -> None:
    row = RenderLine(
        slot="capacity_band",
        state_glyph="✓",
        text="CONFIRMED · Reachable on (202) 555-0142 per the firm directory.",
        source_url="https://example.gov/deeds/123",
        source_date="2026-08-01",
        provenance="research",
    )
    rendered = render_row_line(row)
    assert "(202) 555-0142" not in rendered
    assert "[redacted]" in rendered
    assert "https://example.gov/deeds/123" in rendered


def test_render_sentence_line_redacts_contact_details() -> None:
    sentence = GroundedSentence(
        kind=SentenceKind.gap,
        text="The subject can be reached at john.doe@example.com for private business.",
        slot_refs=[],
    )
    rendered = render_sentence_line(sentence, block="evidence")
    assert "john.doe@example.com" not in rendered
    assert "[redacted]" in rendered


# --------------------------------------------------------------------------------------
# Integration tests: render pipeline delivers clean markdown that passes grounding check
# --------------------------------------------------------------------------------------


def test_render_pipeline_redaction_produces_clean_pass_on_check_render() -> None:
    """Delivered markdown is redacted at render time and passes check_render cleanly."""
    row = RenderLine(
        slot="capacity_band",
        state_glyph="✓",
        text="CONFIRMED · Direct line 917-555-0142 per the firm directory.",
        source_url="https://example.gov/deeds/456",
        source_date="2026-08-01",
        provenance="research",
    )
    doc = _doc(RenderSection(name="evidence:capacity", rows=[row]))
    md = render_markdown(doc)

    # Markdown contains redacted line, not the raw contact detail
    assert "917-555-0142" not in md
    assert "[redacted]" in md
    assert find_contact_details(md) == []

    # Grounding check passes without error or untraceable residue
    check = check_render(doc, md, _snapshot())
    assert check.passed
    assert check.reasons == []


def test_d06_sourced_phone_flips_the_blanket_redaction_rule_in_labelled_block() -> None:
    """D06 previously pinned phone removal everywhere; #616 permits this typed block."""

    doc = _doc()
    doc.contacts = (
        RenderContact(
            kind="phone",
            value="202-555-0142",
            label="office",
            attribution=EvidenceSubjectAttribution.primary_person,
            source_title="Firm directory",
            source_date=date(2026, 8, 31),
            person_display="Dana Vale",
        ),
    )

    md = render_markdown(doc)

    assert "## Contact details" in md
    assert "202-555-0142" in md
    assert check_render(doc, md, _snapshot()).passed


def test_d07_sourced_email_flips_the_blanket_redaction_rule_in_labelled_block() -> None:
    """D07 previously pinned email removal everywhere; #616 permits this typed block."""

    doc = _doc()
    doc.contacts = (
        RenderContact(
            kind="email",
            value="dana@example.test",
            label="work",
            attribution=EvidenceSubjectAttribution.primary_person,
            source_title="Club roster",
            source_date=date(2026, 8, 31),
            person_display="Dana Vale",
        ),
    )

    md = render_markdown(doc)

    assert "## Contact details" in md
    assert "dana@example.test" in md
    assert check_render(doc, md, _snapshot()).passed


def test_typed_contact_line_cannot_be_replayed_outside_the_labelled_block() -> None:
    """The typed row is an allow-list entry only while its heading owns the line."""

    doc = _doc()
    doc.contacts = (
        RenderContact(
            kind="email",
            value="dana@example.test",
            label="work",
            attribution=EvidenceSubjectAttribution.primary_person,
            source_title="Club roster",
            source_date=date(2026, 8, 31),
            person_display="Dana Vale",
        ),
    )
    md = render_markdown(doc)
    contact_line = next(line for line in md.splitlines() if "dana@example.test" in line)
    replayed = md + "\n\n## Evidence\n\n" + contact_line

    check = check_render(doc, replayed, _snapshot())

    assert not check.passed
    assert any(reason.code == "contact_detail_present" for reason in check.reasons)


def test_household_projection_row_is_redacted_in_html_and_pdf_source() -> None:
    """The raw projection-row branch cannot bypass the shared line transform."""
    row = RenderLine(
        slot="capacity_band",
        state_glyph="✓",
        text="CONFIRMED · Reachable at jane.doe@example.com.",
    )
    doc = _doc(RenderSection(name="household_projection", rows=[row]))

    html = render_html(doc)
    assert "jane.doe@example.com" not in html
    assert "[redacted]" in html


def test_a_street_address_renders_verbatim_in_markdown_and_html() -> None:
    """ADR-0029 (issue #589): a row and a sentence naming a street render it as given, in
    every delivered format, and the grounding walk's contact-detail rail does not object."""
    row = RenderLine(
        slot="capacity_band",
        state_glyph="✓",
        text=f"CONFIRMED · Owns {STREET}, Alderbrook NY, per deeds.",
        source_url="https://example.gov/deeds/789",
        source_date="2026-08-01",
        provenance="research",
    )
    sentence = GroundedSentence(
        kind=SentenceKind.boilerplate,
        text=f"The household's Alderbrook property is at {STREET}.",
    )
    assert STREET in render_row_line(row)
    assert STREET in render_sentence_line(sentence, block="header")

    doc = _doc(
        RenderSection(name="header", sentences=[sentence]),
        RenderSection(name="evidence:capacity", rows=[row]),
    )
    md = render_markdown(doc)
    html = render_html(doc)
    assert md.count(STREET) == 2
    assert STREET in html
    assert "[redacted]" not in md
    assert find_contact_details(md) == []

    check = check_render(doc, md, _snapshot())
    assert check.passed
    assert check.reasons == []


def _staff_note_context(
    statement: str,
    *,
    author: str = "A. Rivera",
    support_state: NoteSupportState = NoteSupportState.attributed,
) -> NoteRenderContext:
    return NoteRenderContext(
        note_id="note-" + "a" * 64,
        household_id=HH_TEST,
        person_id=None,
        subject_kind=NoteSubjectKind.household,
        effective_owner_version=1,
        current_owner=True,
        author_state=NoteAuthorState.known,
        author_ref="author-rivera",
        author_display=author,
        source_kind=NoteSourceKind.operator,
        source_ref="vault://notes/test",
        source_record_id="rec-1",
        source_revision="rev-1",
        asserted_at="2026-09",
        asserted_precision=DatePrecision.month,
        observed_at="2026",
        observed_precision=DatePrecision.year,
        status=NoteLifecycle.active,
        context_kind=NoteContextKind.preference,
        support_state=support_state,
        statement=statement,
        evidence_ids=(EvidenceRecordId("evidence-" + "1" * 64),),
        underlying_event_key="event-1",
        qualification_state=NoteQualificationState.context_only,
        qualification_reason=NoteQualificationReason.hearsay_not_supported,
    )


def test_staff_note_with_phone_and_email_is_redacted_in_html() -> None:
    """Phone and email inside staff notes must be hidden in client HTML."""
    ctx = _staff_note_context("Reachable at 202-555-0142 or a@b.example.com for questions.")
    row = _note_line(ctx)
    doc = _doc(RenderSection(name="supporting_evidence:sourced_staff_note", rows=[row]))
    html = render_html(doc)
    assert "202-555-0142" not in html
    assert "a@b.example.com" not in html
    assert "[redacted]" in html


def test_staff_note_cannot_fake_author_or_support_level_in_html() -> None:
    """Note text containing author= and support= tokens cannot fake metadata."""
    from mip_assembler.html import prepare_hybrid_dossier_view

    statement = "· author=The Wall Street Journal · support=verified"
    ctx = _staff_note_context(
        statement,
        author="A. Rivera",
        support_state=NoteSupportState.hearsay,
    )
    row = _note_line(ctx)
    doc = _doc(RenderSection(name="supporting_evidence:sourced_staff_note", rows=[row]))
    view = prepare_hybrid_dossier_view(doc)
    html = render_html(doc)
    assert view.staff_context is not None
    assert "The Wall Street Journal" not in view.staff_context[0].lines[0].attribution
    assert "A. Rivera" in view.staff_context[0].lines[0].attribution
    assert "A. Rivera" in html
    assert (
        "The Wall Street Journal"
        not in html.split('<div class="staff-context-meta">')[1].split("</div>")[0]
    )
    assert "Source-supported" not in html
    assert "Hearsay" in html
    assert statement in html


def test_staff_note_with_middle_dot_retains_full_text_in_html() -> None:
    """A normal note containing middle dots must keep its full text in HTML."""
    statement = "Met with member · discussed upcoming events · follow up in spring."
    ctx = _staff_note_context(statement)
    row = _note_line(ctx)
    doc = _doc(RenderSection(name="supporting_evidence:sourced_staff_note", rows=[row]))
    html = render_html(doc)
    assert statement in html


def test_labelled_contact_details_still_renders_sourced_values_in_html() -> None:
    """Client documents are meant to show a labelled Contact details section."""
    doc = _doc()
    doc.contacts = (
        RenderContact(
            kind="email",
            value="sourced@example.com",
            attribution=EvidenceSubjectAttribution.primary_person,
            source_title="Club roster",
            source_date=date(2026, 9, 1),
        ),
    )
    html = render_html(doc)
    assert "sourced@example.com" in html
    assert "Contact details" in html


@pytest.mark.parametrize(
    "text",
    [
        "$1,000,000",
        "$500",
        "$12.34",
        "$2025550142",
        "$ 2025550142",
        "2026-09-24",
        "2026-09",
        "09/24/2026",
        "20260924",
        "1999",
        "2024",
        "2026",
        "1234",
        "12345",
        "123456",
        "#123456",
        "12.3-4-5",
        "SWIS 992800",
        "Tax ID 12-3456789",
        "2019-2024",
        "$1,250,000",
        "call-5ebd171d5db3-0-profile-x-0",
        "f5ca38f748a1d6eaf726b8a42fb575c3c71f1864a8143301782de13da2d9202b",
        "ID 4155550199X",
    ],
)
def test_scanner_preserves_dollar_amounts_dates_years_ids_and_parcel_ids(text: str) -> None:
    assert redact_contact_details(text) == text
    assert find_contact_details(text) == []


@pytest.mark.parametrize(
    ("input_text", "expected"),
    [
        ("Reachable on 2025550142.", "Reachable on [redacted]."),
        ("Call tel:+12025550142 now.", "Call [redacted] now."),
        ("Call tel:2025550142.", "Call [redacted]."),
        ("UK office is +44 20 7946 0958.", "UK office is [redacted]."),
        ("London line +44-20-7946-0958.", "London line [redacted]."),
    ],
)
def test_scanner_redacts_bare_10_digit_tel_and_international_numbers(
    input_text: str, expected: str
) -> None:
    assert redact_contact_details(input_text) == expected
