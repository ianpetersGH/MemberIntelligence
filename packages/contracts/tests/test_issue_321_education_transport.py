"""Issue #321 — the transport that carries a producer's typed schooling.

#256 §8.2 item 6 ruled that "no producer writes an education payload, exactly as #252–#254
left theirs unwritten", on the grounds that typing the schooling is "a producer judgment
about institution, degree and dates that the mapper has a category and a sentence for and no
more". The reasoning is right; the conclusion drawn from it was that nobody should type the
schooling at all, and what followed was a coverage report whose central measure was
unmeasurable the day it merged.

:class:`~mip_contracts.research.ResearchEducation` is the other conclusion: the judgment
belongs to the producer that read the page, so it gets a field to put it in. These tests
assert the two properties that makes worth having — the payload the producer returns is the
payload that gets stored, and a payload the #256 contract refuses raises here rather than
being quietly repaired downstream.
"""

from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    EducationSourceKind,
)
from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.ids import ClaimId, RunId
from mip_contracts.research import ResearchClaim, ResearchEducation, ResearchOutput
from mip_contracts.roles import DatePrecision
from mip_contracts.schemas import research_output_schema

ANCHOR = EducationIdentityAnchor(
    kind=EducationAnchorKind.employer,
    value="the Halyard Robotics leadership bio carrying this degree names Duncan Rutledge",
)


def _payload(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "subtype": EducationRecordSubtype.undergraduate_study,
        "institution_name": "Harvard College",
        "identity_anchor": ANCHOR,
    }
    fields.update(overrides)
    return fields


def _wire_claim(education: dict[str, object] | None) -> dict[str, object]:
    claim: dict[str, object] = {
        "category": "education",
        "state": "CONFIRMED",
        "claim": "The leadership page says he holds a BA in geology from Harvard College.",
        "source_url": "https://halyardrobotics.example.org/leadership/duncan-rutledge",
        "source_date": "2026-02-01",
        "confidence": "high",
    }
    if education is not None:
        claim["education"] = education
    return claim


def test_the_payload_a_producer_returns_is_the_payload_that_gets_stored() -> None:
    """No re-typing, no normalization of the producer's words, one derived field each way."""
    detail = ResearchEducation(
        **_payload(
            school_or_division="Harvard College",
            degree_or_program="BA, Geology",
            degree_level=DegreeLevel.bachelor,
            graduation_year=1998,
            source_kind=EducationSourceKind.firm_or_company_bio,
        )
    ).to_detail()

    assert detail.institution_name == "Harvard College"
    assert detail.degree_or_program == "BA, Geology"
    assert detail.identity_anchor == ANCHOR
    # Two fields the producer never supplies, because neither is a judgment: the key is the
    # normalization of the name, and the precision is a year when there is a year.
    assert detail.institution_key == "harvard-college"
    assert detail.date_precision is DatePrecision.year


def test_a_payload_with_no_year_states_no_precision() -> None:
    detail = ResearchEducation(**_payload()).to_detail()

    assert detail.has_any_year is False
    assert detail.date_precision is DatePrecision.unknown


def test_an_estimated_span_must_name_the_year_it_was_projected_from() -> None:
    """Ground Rule 4's mechanical half, raised at the boundary rather than repaired past it.

    "attended 2004–2008" projected from "graduated 2008" is representable only when the
    producer says both halves out loud. A projection whose origin is not recorded cannot be
    checked by anyone, so it is not an estimate — it is an invention.
    """
    with pytest.raises(ValueError, match="projection whose origin is not recorded"):
        ResearchEducation(
            **_payload(
                attendance_start_year=1994,
                attendance_end_year=1998,
                date_basis=EducationDateBasis.estimated,
            )
        ).to_detail()

    honest = ResearchEducation(
        **_payload(
            attendance_start_year=1994,
            attendance_end_year=1998,
            graduation_year=1998,
            date_basis=EducationDateBasis.estimated,
        )
    ).to_detail()
    assert honest.is_estimated is True
    assert honest.has_stated_year is False


def test_an_honorary_degree_may_not_be_recorded_as_a_studied_one() -> None:
    """The one way this vocabulary could quietly overstate somebody (#256 §2.2)."""
    with pytest.raises(ValueError, match="conferred degree recorded as a studied one"):
        ResearchEducation(
            **_payload(
                subtype=EducationRecordSubtype.honorary_degree,
                degree_level=DegreeLevel.doctorate,
            )
        ).to_detail()


def test_a_payload_carrying_a_contact_detail_is_admitted() -> None:
    contact = ResearchEducation(
        **_payload(institution_name="Harvard College, admissions 617-555-0142")
    ).to_detail()
    assert "617-555-0142" in contact.institution_name
    detail = ResearchEducation(
        **_payload(institution_name="Harvard College, 86 Brattle Street")
    ).to_detail()
    assert detail.institution_name == "Harvard College, 86 Brattle Street"


def test_only_an_education_claim_may_carry_the_payload() -> None:
    """A career claim with an institution and a degree has no reading a consumer could
    trust: the record it produces is filed under the claim's own category, and the two would
    be reconciled by whichever field the reader happened to look at first."""
    with pytest.raises(ValidationError, match="carries an education payload"):
        ResearchClaim(
            claim_id=ClaimId("c1"),
            run_id=RunId("r1"),
            category=ClaimCategory.career,
            state=ResearchClaimState.CONFIRMED,
            claim="He is a co-founder of Halyard Robotics.",
            source_url="https://halyardrobotics.example.org/leadership/duncan-rutledge",
            date_status=DateStatus.undated,
            confidence=ClaimConfidence.high,
            education=ResearchEducation(**_payload()),
        )


def test_the_wire_schema_accepts_the_payload_and_the_pydantic_mirror_parses_it() -> None:
    """The two halves ``llm.complete`` validates against must agree (Architecture B.1)."""
    validator = Draft202012Validator(research_output_schema())
    document = {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": ["name+employer (Duncan Rutledge / Halyard Robotics co-founder)"],
        "claims": [
            _wire_claim(
                {
                    "subtype": "undergraduate_study",
                    "institution_name": "Harvard College",
                    "identity_anchor": {"kind": "employer", "value": ANCHOR.value},
                    "degree_or_program": "BA, Geology",
                    "degree_level": "bachelor",
                    "graduation_year": 1998,
                    "date_basis": "stated",
                    "source_kind": "firm_or_company_bio",
                }
            )
        ],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }

    assert sorted(validator.iter_errors(document), key=str) == []
    parsed = ResearchOutput.model_validate(document)
    assert parsed.claims[0].education is not None
    assert parsed.claims[0].education.institution_name == "Harvard College"


def test_the_wire_schema_still_accepts_a_claim_with_no_payload() -> None:
    """Every run cached under `12-v2.3` and earlier must still parse (F3.15)."""
    validator = Draft202012Validator(research_output_schema())
    document = {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": ["name+employer (Duncan Rutledge / Halyard Robotics co-founder)"],
        "claims": [_wire_claim(None)],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }

    assert sorted(validator.iter_errors(document), key=str) == []
    assert ResearchOutput.model_validate(document).claims[0].education is None


def test_the_wire_schema_requires_an_anchor_on_every_payload() -> None:
    """§3.2 as a transport rail. A bare alumni-list match has no field to arrive in."""
    validator = Draft202012Validator(research_output_schema())
    document = {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": ["name+employer (Duncan Rutledge / Halyard Robotics co-founder)"],
        "claims": [
            _wire_claim({"subtype": "undergraduate_study", "institution_name": "Harvard College"})
        ],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }

    assert sorted(validator.iter_errors(document), key=str) != []
    # And there is no anchor kind a name match could be filed under, in either half.
    kinds = research_output_schema()["properties"]["claims"]["items"]["properties"]["education"][
        "properties"
    ]["identity_anchor"]["properties"]["kind"]["enum"]
    assert "name" not in kinds and "name_match" not in kinds
    assert kinds == [kind.value for kind in EducationAnchorKind]


def test_a_claim_round_trips_through_json_with_its_payload_intact() -> None:
    """The claim is persisted and re-read by ``mip remap``; a payload that did not survive
    the round trip would make a replay write a different record than the first mapping."""
    claim = ResearchClaim(
        claim_id=ClaimId("c1"),
        run_id=RunId("r1"),
        category=ClaimCategory.education,
        state=ResearchClaimState.CONFIRMED,
        claim="The leadership page says he holds a BA in geology from Harvard College.",
        source_url="https://halyardrobotics.example.org/leadership/duncan-rutledge",
        date_status=DateStatus.undated,
        confidence=ClaimConfidence.high,
        education=ResearchEducation(**_payload(graduation_year=1998)),
    )

    revived = ResearchClaim.model_validate(json.loads(claim.model_dump_json()))

    assert revived == claim
    assert revived.education is not None
    assert revived.education.to_detail() == claim.education.to_detail()
