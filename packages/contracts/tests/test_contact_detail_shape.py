"""The F9.6 contact-detail shape, and the rails that must read it alike.

Issue #190 was not a regex bug. It was a *drift* bug: the shape was written out three times
— in ``gates``, in ``research``'s mapper, in ``assembler``'s grounding walk — and #202 fixed
one of them, leaving the other two strictly weaker than the rail they exist to double-check.
So this file asserts both halves: the shape gets its cases right, and every rail answers
the same question the same way, which is the property that broke.

ADR-0029 (issue #589, 2026-09-07) removed the street-address half of the shape. The #190
and #202 fixtures — an ordinal street name, a dwelling on an unnumbered street — are kept
here as the *positive* corpus: they are ordinary public-record sentences now, and every
rail must let them through. Nothing may keep them as negatives.
"""

from __future__ import annotations

import pytest

from mip_contracts.privacy import (
    EMAIL,
    PHONE,
    ContactDetail,
    find_contact_details,
    first_contact_detail,
    redact_contact_details,
)

# --------------------------------------------------------------------------------------
# The corpus. Every string below is invented, in the shapes that research claims
# usually take.
# --------------------------------------------------------------------------------------

#: Formerly issue #190 defect 1 — a house number and a street type. Admissible since
#: ADR-0029: a recorded purchase is public-record evidence, and the deed inlet stores the
#: same address the sentence names.
NUMBERED = [
    "In 2009, Alan Example and his wife, Beth Example, purchased a townhouse at "
    "77 Sample Street in Springfield for $1.2 million.",
    "His residence at 1 West 57th Street.",
    "The deed lists 8120 Route 900 in Alderbrook.",
    "Owns 638 Juniper Meadow Road, Alderbrook NY.",
    "The brick farmhouse at 500 Example Drive was listed.",
    "Write to P.O. Box 418.",
]

#: Formerly issue #190 defect 2 — a street name with no house number, governed by a
#: dwelling noun. Admissible for the same reason; "a $1.4 million home on Heron Lane,
#: Alderbrook" is the sentence the printed digest exists to say.
RESIDENTIAL = [
    "He and his wife, named in the listing as Carol Example, purchased a property off "
    "Placeholder Road in Sampleton, New York, comprising an approximately 2,400-square-foot "
    "house with a barn, three bedrooms and two baths on 3.5 acres, and listed "
    "it for sale the next spring.",
    "The family bought a house on Ocean Avenue in Southampton.",
    "Their home sits on Fern Pond Lane.",
    "Recorded purchase of a $1.4 million home on Heron Lane, Alderbrook, in December.",
]

#: Firms, metonyms and ordinary nouns. These were never contact details and still are not.
NOT_ADDRESSES = [
    "A Fieldstone Library newsletter identified Freddie Osgood as a volunteer who "
    "ran the Pell Street book sale in Alderbrook with other "
    "local volunteers.",
    "An Example Choir spring concert program lists "
    '"Frederick Osgood" on the EXC Board of Trustees, with the organizational '
    'affiliation "Mill Street Plumbing" printed beside his name.',
    "Before opening the bakery, Example worked on Wall Street as a courier.",
    "Court filings reported in March 2019 state that in June 2018 ACME acquired "
    "a 12% stake in the operating company managing Bluegate's delivery vans.",
    "The OPAL craft fair was described by The Example Times as one of Wall "
    "Street's quieter lunchtime events.",
    "He owns a home and works at Jane Street.",
    "The firm invests in real estate on Wall Street.",
    "His home is near the Supreme Court.",
    "On 5 May 2026 Court filings showed the transfer.",
    "Purchased a property in Alderbrook, Larkspur County NY, per county deed records.",
    "He grew up on Fifth Avenue.",
    "A deed record at https://larkspurcounty.example/clerk/records/2024-000123 shows it.",
]

#: What the rule still forbids.
CONTACT = [
    "Reachable on 555-0142.",
    "call 917-555-0142 now",
    "Reach her at jane@example.com for the listing.",
    "Multiple contacts: (202) 555-0142 or info@example.com at 100 Main Street.",
]


# --------------------------------------------------------------------------------------
# The shape
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", NUMBERED + RESIDENTIAL)
def test_a_street_address_is_admissible_content_not_a_contact_detail(text: str) -> None:
    """ADR-0029: the #190 / #202 fixtures are positive cases now."""
    assert find_contact_details(text) == []
    assert redact_contact_details(text) == text


@pytest.mark.parametrize("text", NOT_ADDRESSES)
def test_firm_names_metonyms_and_ordinary_nouns_are_not_contact_details(text: str) -> None:
    assert find_contact_details(text) == []


@pytest.mark.parametrize("text", CONTACT)
def test_a_phone_number_or_email_is_still_a_contact_detail(text: str) -> None:
    found = first_contact_detail(text)
    assert found is not None
    assert found.kind in {EMAIL, PHONE}


def test_a_source_url_is_a_citation_not_a_contact_detail() -> None:
    assert find_contact_details("https://larkspurcounty.example/clerk/records/2024-000123") == []


def test_phones_and_emails_are_found_and_named() -> None:
    assert first_contact_detail("Reachable on 555-0142.") == ContactDetail(PHONE, "555-0142")
    assert first_contact_detail("call 917-555-0142 now") == ContactDetail(PHONE, "917-555-0142")
    assert first_contact_detail("jane@example.com") == ContactDetail(EMAIL, "jane@example.com")


def test_an_overlapping_match_is_reported_once() -> None:
    """A ten-digit number contains a seven-digit one. It is one phone number, not two."""
    assert find_contact_details("call 917-555-0142 now") == [ContactDetail(PHONE, "917-555-0142")]


def test_every_hit_is_returned_in_kind_priority_order() -> None:
    text = "Write jane@example.com, call 917-555-0142, or visit 638 Juniper Meadow Road."
    assert [found.kind for found in find_contact_details(text)] == [EMAIL, PHONE]


def test_redaction_leaves_the_street_and_rewrites_the_rest() -> None:
    text = "Multiple contacts: (202) 555-0142 or info@example.com at 100 Main Street."
    assert (
        redact_contact_details(text)
        == "Multiple contacts: [redacted] or [redacted] at 100 Main Street."
    )


def test_empty_text_is_not_a_contact_detail() -> None:
    assert find_contact_details("") == []
    assert first_contact_detail("") is None


# --------------------------------------------------------------------------------------
# The anti-drift assertion: every enforcement point, one shape
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", NUMBERED + RESIDENTIAL + NOT_ADDRESSES + CONTACT)
def test_surviving_contact_detector_keeps_the_shared_shape(text: str) -> None:
    """The shared detector remains available to typing and policy consumers."""
    from mip_assembler.grounding import find_contact_details as assembler_scan

    expected = bool(find_contact_details(text))

    assert bool(assembler_scan(text)) is expected


@pytest.mark.parametrize("text", NUMBERED + RESIDENTIAL)
def test_no_rail_keeps_the_190_fixtures_as_negatives(text: str) -> None:
    """Scope item 6 of #589: the ordinal-street and unnumbered-street fixtures are positive
    cases everywhere, so a rail that quietly kept its own copy of the old shape shows here."""
    from mip_assembler.grounding import find_contact_details as assembler_scan

    assert assembler_scan(text) == []


def test_research_mapper_no_longer_defines_a_contact_veto() -> None:
    import mip_research.mapper as mapper

    assert not hasattr(mapper, "check_no_contact_detail")
