"""Contract tests for ResearchAnchor, effective_anchors, and anchor_digest (issue #429)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.research_anchor import (
    AnchorClass,
    AnchorOrigin,
    ResearchAnchor,
    anchor_digest,
    derive_anchor_id,
    effective_anchors,
)

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)
HH = HouseholdId("hh-test-anchor")
PERSON = PersonId("person-alice")
PROFILE = ProfileId("profile-alice")


def _make_anchor(**kwargs: object) -> ResearchAnchor:
    base: dict[str, object] = {
        "household_id": HH,
        "person_id": PERSON,
        "profile_id": PROFILE,
        "anchor_class": AnchorClass.municipality,
        "anchor_value": "Denver, CO",
        "origin": AnchorOrigin.operator,
        "origin_ref": "ticket-101",
        "recorded_by": "operator@example.com",
        "recorded_at": NOW,
    }
    base.update(kwargs)
    return ResearchAnchor.model_validate(base)


def test_derive_anchor_id_is_deterministic() -> None:
    id1 = derive_anchor_id("profile-1", AnchorClass.municipality, "denver, co", "ticket-1")
    id2 = derive_anchor_id("profile-1", "municipality", "denver, co", "ticket-1")
    id3 = derive_anchor_id("profile-1", AnchorClass.municipality, "boulder, co", "ticket-1")

    assert id1 == id2
    assert id1 != id3
    assert id1.startswith("anchor-")
    assert len(id1) == 31  # "anchor-" (7) + 24 hex chars


def test_derive_anchor_id_cannot_confuse_colons_between_tuple_fields() -> None:
    left = derive_anchor_id("profile-1", AnchorClass.municipality, "x:y", "z")
    right = derive_anchor_id("profile-1", AnchorClass.municipality, "x", "y:z")

    assert left != right


def test_anchor_id_automatically_derived_when_omitted() -> None:
    anchor = _make_anchor(anchor_id=None)
    expected = derive_anchor_id(str(PROFILE), AnchorClass.municipality, "denver, co", "ticket-101")
    assert anchor.anchor_id == expected


def test_anchor_id_mismatch_raises_validation_error() -> None:
    with pytest.raises(ValidationError, match="anchor_id mismatch"):
        _make_anchor(anchor_id="anchor-111122223333444455556666")


def test_anchor_cannot_supersede_itself() -> None:
    anchor_id = derive_anchor_id(str(PROFILE), AnchorClass.municipality, "denver, co", "ticket-101")
    with pytest.raises(ValidationError, match="cannot supersede itself"):
        _make_anchor(supersedes_anchor_id=anchor_id)


def test_anchor_value_length_and_empty_validation() -> None:
    with pytest.raises(ValidationError, match="anchor_value cannot be empty"):
        _make_anchor(anchor_value="   ")

    with pytest.raises(ValidationError, match="exceeds limit of 120 characters"):
        _make_anchor(anchor_value="A" * 121)

    # Exactly 120 chars is valid
    anchor = _make_anchor(
        anchor_class=AnchorClass.occupation_hint,
        anchor_value="A" * 120,
    )
    assert len(anchor.anchor_value) == 120


def test_contact_anchor_classes_require_their_typed_shape() -> None:
    phone = _make_anchor(anchor_class=AnchorClass.phone, anchor_value="202-555-0142")
    email = _make_anchor(anchor_class=AnchorClass.email, anchor_value="Dana@Example.com")
    assert phone.anchor_value_norm == "+12025550142"
    assert email.anchor_value_norm == "dana@example.com"
    with pytest.raises(ValidationError, match="recognized phone"):
        _make_anchor(anchor_class=AnchorClass.phone, anchor_value="five one eight")
    with pytest.raises(ValidationError, match="recognized email"):
        _make_anchor(anchor_class=AnchorClass.email, anchor_value="test.example.com")

    # Incidental contact text is admitted on other sourced anchor values.
    anchor = _make_anchor(
        anchor_class=AnchorClass.occupation_hint,
        anchor_value="Call the broker at 303-555-1234",
    )
    assert "303-555-1234" in anchor.anchor_value

    # A street address is not a contact detail (ADR-0029): it passes the scan and has
    # its own anchor class.
    anchor = _make_anchor(
        anchor_class=AnchorClass.occupation_hint,
        anchor_value="Broker at 123 Main Street Suite 400",
    )
    assert anchor.anchor_value == "Broker at 123 Main Street Suite 400"


def test_contact_anchor_label_is_optional_typed_metadata() -> None:
    unlabeled = _make_anchor(anchor_class=AnchorClass.phone, anchor_value="202-555-0142")
    legacy_wire = unlabeled.model_dump_json()
    labelled = _make_anchor(
        anchor_class=AnchorClass.phone,
        anchor_value="202-555-0142",
        label="office",
    )

    assert '"label"' not in legacy_wire
    assert labelled.label == "office"
    assert labelled.anchor_id == unlabeled.anchor_id
    assert anchor_digest({AnchorClass.phone: labelled}) == anchor_digest(
        {AnchorClass.phone: unlabeled}
    )
    with pytest.raises(ValidationError, match="only for phone and email"):
        _make_anchor(label="home")
    with pytest.raises(ValidationError, match="cannot be blank"):
        _make_anchor(anchor_class=AnchorClass.email, anchor_value="a@example.com", label="   ")


def test_contact_anchor_withdrawal_keeps_the_legacy_literal_shape() -> None:
    original = _make_anchor(anchor_class=AnchorClass.phone, anchor_value="202-555-0142")
    withdrawn = _make_anchor(
        anchor_class=AnchorClass.phone,
        anchor_value="none",
        origin_ref="ticket-withdraw-phone",
        supersedes_anchor_id=original.anchor_id,
    )

    assert withdrawn.is_withdrawal is True
    assert withdrawn.anchor_value_norm == "none"


def test_a_street_address_is_the_fourth_anchor_class() -> None:
    """ADR-0029 (issue #589): an operator may anchor a parked identity on an address."""
    anchor = _make_anchor(
        anchor_class=AnchorClass.street_address,
        anchor_value="638 Juniper Meadow Road, Alderbrook NY",
    )
    assert anchor.anchor_class is AnchorClass.street_address
    assert anchor.anchor_value_norm == "638 juniper meadow road, alderbrook ny"
    assert set(AnchorClass) == {
        AnchorClass.municipality,
        AnchorClass.occupation_hint,
        AnchorClass.spouse_name,
        AnchorClass.street_address,
        AnchorClass.phone,
        AnchorClass.email,
        AnchorClass.birth_date,
        AnchorClass.alias,
    }


def test_municipality_validation() -> None:
    # Valid municipality (City, ST)
    anchor = _make_anchor(
        anchor_class=AnchorClass.municipality,
        anchor_value="Aspen, CO",
    )
    assert anchor.anchor_value == "Aspen, CO"
    assert anchor.anchor_value_norm == "aspen, co"

    # Invalid municipality: street address shape rejected by validate_municipality
    with pytest.raises(ValidationError, match="looks like a street address"):
        _make_anchor(
            anchor_class=AnchorClass.municipality,
            anchor_value="456 Oak Avenue",
        )


def test_spouse_name_validation() -> None:
    # Valid spouse name: 2 alphabetic tokens
    anchor = _make_anchor(
        anchor_class=AnchorClass.spouse_name,
        anchor_value="Jane Doe",
    )
    assert anchor.anchor_value == "Jane Doe"
    assert anchor.anchor_value_norm == "jane doe"

    # Valid spouse name: hyphenated / middle name
    anchor_hyphen = _make_anchor(
        anchor_class=AnchorClass.spouse_name,
        anchor_value="Mary-Jane Watson",
    )
    assert anchor_hyphen.anchor_value == "Mary-Jane Watson"

    # Invalid spouse name: digits
    with pytest.raises(ValidationError, match="cannot contain digits"):
        _make_anchor(
            anchor_class=AnchorClass.spouse_name,
            anchor_value="Jane Doe 2nd",
        )

    # Invalid spouse name: single token
    with pytest.raises(ValidationError, match="at least two alphabetic tokens"):
        _make_anchor(
            anchor_class=AnchorClass.spouse_name,
            anchor_value="Madonna",
        )

    # Withdrawal sentinel 'none' is valid despite single token, but only in its
    # exact operator supersession shape.
    anchor_none = _make_anchor(
        anchor_class=AnchorClass.spouse_name,
        anchor_value="none",
        supersedes_anchor_id="anchor-111111111111111111111111",
    )
    assert anchor_none.anchor_value_norm == "none"
    assert anchor_none.is_withdrawal


@pytest.mark.parametrize("value", ["none", "NONE", "None", " none "])
def test_withdrawal_requires_exact_operator_supersession_shape(value: str) -> None:
    with pytest.raises(ValidationError, match="permitted only"):
        _make_anchor(anchor_class=AnchorClass.occupation_hint, anchor_value=value)

    if value != "none":
        with pytest.raises(ValidationError, match="permitted only"):
            _make_anchor(
                anchor_class=AnchorClass.occupation_hint,
                anchor_value=value,
                supersedes_anchor_id="anchor-111111111111111111111111",
            )

    with pytest.raises(ValidationError, match="permitted only"):
        _make_anchor(
            anchor_class=AnchorClass.occupation_hint,
            anchor_value=value,
            origin=AnchorOrigin.retrieval,
            source_url="https://example.test/source",
            supersedes_anchor_id="anchor-111111111111111111111111",
        )


def test_origin_and_source_url_pairing() -> None:
    # Operator origin must NOT have source_url
    with pytest.raises(ValidationError, match="operator origin must not carry source_url"):
        _make_anchor(
            origin=AnchorOrigin.operator,
            source_url="https://example.com/page",
        )

    # Non-operator origin REQUIRES source_url
    with pytest.raises(ValidationError, match="retrieval origin requires non-empty source_url"):
        _make_anchor(
            origin=AnchorOrigin.retrieval,
            source_url=None,
        )

    with pytest.raises(ValidationError, match="first_party origin requires non-empty source_url"):
        _make_anchor(
            origin=AnchorOrigin.first_party,
            source_url="   ",
        )

    # Valid non-operator with source_url and optional source_date
    retrieval_anchor = _make_anchor(
        origin=AnchorOrigin.retrieval,
        source_url="https://sec.gov/filing/123",
        source_date=date(2026, 1, 15),
    )
    assert retrieval_anchor.source_url == "https://sec.gov/filing/123"
    assert retrieval_anchor.source_date == date(2026, 1, 15)


def test_origin_ref_and_recorded_by_cannot_be_empty() -> None:
    with pytest.raises(ValidationError, match="origin_ref cannot be empty"):
        _make_anchor(origin_ref="   ")

    with pytest.raises(ValidationError, match="recorded_by cannot be empty"):
        _make_anchor(recorded_by="   ")


def test_effective_anchors_and_supersession() -> None:
    t1 = NOW + timedelta(minutes=1)
    t2 = NOW + timedelta(minutes=2)
    t3 = NOW + timedelta(minutes=3)
    t4 = NOW + timedelta(minutes=4)

    a1 = _make_anchor(
        anchor_class=AnchorClass.municipality,
        anchor_value="Austin, TX",
        origin_ref="ref-1",
        recorded_at=t1,
    )
    a2 = _make_anchor(
        anchor_class=AnchorClass.municipality,
        anchor_value="Dallas, TX",
        origin_ref="ref-2",
        recorded_at=t2,
        supersedes_anchor_id=a1.anchor_id,
    )
    a3 = _make_anchor(
        anchor_class=AnchorClass.occupation_hint,
        anchor_value="Chief Technology Officer",
        origin_ref="ref-3",
        recorded_at=t3,
    )

    effective = effective_anchors([a1, a2, a3])
    assert len(effective) == 2
    assert effective[AnchorClass.municipality] == a2
    assert effective[AnchorClass.occupation_hint] == a3

    # Withdrawing occupation_hint with 'none'
    a4 = _make_anchor(
        anchor_class=AnchorClass.occupation_hint,
        anchor_value="none",
        origin_ref="ref-4",
        recorded_at=t4,
        supersedes_anchor_id=a3.anchor_id,
    )
    effective_after = effective_anchors([a1, a2, a3, a4])
    assert len(effective_after) == 1
    assert AnchorClass.occupation_hint not in effective_after
    assert effective_after[AnchorClass.municipality] == a2


def test_anchor_digest_determinism_and_order_independence() -> None:
    a1 = _make_anchor(
        anchor_class=AnchorClass.municipality,
        anchor_value="Denver, CO",
        origin_ref="ref-1",
    )
    a2 = _make_anchor(
        anchor_class=AnchorClass.spouse_name,
        anchor_value="Jane Doe",
        origin_ref="ref-2",
    )

    digest_1 = anchor_digest({AnchorClass.municipality: a1, AnchorClass.spouse_name: a2})
    digest_2 = anchor_digest({AnchorClass.spouse_name: a2, AnchorClass.municipality: a1})

    assert digest_1 is not None
    assert len(digest_1) == 12
    assert digest_1 == digest_2

    phone = _make_anchor(
        anchor_class=AnchorClass.phone,
        anchor_value="202-555-0142",
        origin_ref="ref-phone",
    )
    with_phone = anchor_digest(
        {
            AnchorClass.spouse_name: a2,
            AnchorClass.phone: phone,
            AnchorClass.municipality: a1,
        }
    )
    assert with_phone != digest_1
    assert with_phone == anchor_digest(
        {
            AnchorClass.municipality: a1,
            AnchorClass.spouse_name: a2,
            AnchorClass.phone: phone,
        }
    )

    # None on empty
    assert anchor_digest({}) is None


def test_effective_anchor_tie_break_is_deterministic() -> None:
    first = _make_anchor(
        anchor_class=AnchorClass.municipality,
        anchor_value="Denver, CO",
        origin_ref="same-time-first",
    )
    second = _make_anchor(
        anchor_class=AnchorClass.municipality,
        anchor_value="Boulder, CO",
        origin_ref="same-time-second",
    )
    expected = max((first, second), key=lambda row: row.anchor_id)
    assert effective_anchors((first, second))[AnchorClass.municipality] == expected
    assert effective_anchors((second, first))[AnchorClass.municipality] == expected
