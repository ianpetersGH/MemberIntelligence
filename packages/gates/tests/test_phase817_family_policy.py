from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    RenderKind,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.ids import ClaimId, HouseholdId, RunId
from mip_contracts.render import RenderDoc, RenderLine, RenderSection
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_gates import ReviewGates
from mip_gates.assertions import check_render


def _claim(key: str, text: str) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId(key),
        run_id=RunId("run-family"),
        category=ClaimCategory.family,
        state=ResearchClaimState.CONFIRMED,
        claim=text,
        source_url="https://example.test/family",
        source_date=date(2026, 8, 1),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
    )


def _run(claims: list[ResearchClaim]) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RunId("run-family"),
        household_id=HouseholdId("household-family"),
        call_site="R2",
        prompt_version="12-v2",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key="family",
        claims=claims,
        claims_returned=len(claims),
        narrative="",
    )


def test_subject_lineage_claim_passes_the_research_gate() -> None:
    claims = [_claim("lineage", "The subject is the daughter of a longtime business owner.")]

    verdict = ReviewGates().review_research(_run(claims), claims)

    assert verdict.passed
    assert verdict.quarantines == []


def test_explicit_adult_children_gap_is_not_rejected() -> None:
    run = _run([]).model_copy(
        update={
            "unknowns": [
                "No adult children of Phil and Tess were established in the sources checked."
            ]
        }
    )

    verdict = ReviewGates().review_research(run, [])

    assert verdict.passed
    assert verdict.reasons == []


def test_childrens_lantern_guild_organization_name_is_not_rejected() -> None:
    claim = _claim("organization", "The subject serves on the board of Children's Lantern Guild.")

    verdict = ReviewGates().review_research(_run([claim]), [claim])

    assert verdict.passed
    assert verdict.quarantines == []


def test_a_family_composition_gap_in_a_long_unknowns_list_passes() -> None:
    run = _run([]).model_copy(
        update={
            "unknowns": [
                "Children, direct household property in Larkspur County, relocation history, "
                "FEC activity, personal deal proceeds, current board seats, and broader club "
                "affiliations remain unknown."
            ]
        }
    )

    verdict = ReviewGates().review_research(run, [])

    assert verdict.passed
    assert verdict.reasons == []


def test_aggregate_household_children_fact_passes() -> None:
    claims = [
        _claim("shape", "The household appears to include three children."),
        _claim("bands", "The household includes three children, at least two teenagers."),
        _claim(
            "privacy",
            "Public sources confirm three children; no individual minors were researched.",
        ),
    ]

    verdict = ReviewGates().review_research(_run(claims), claims)

    assert verdict.passed
    assert verdict.quarantines == []


def test_unknown_about_whether_household_has_children_passes() -> None:
    run = _run([]).model_copy(
        update={
            "unknowns": [
                "Public professional sources did not reliably establish whether Phil and "
                "Theresa have children."
            ]
        }
    )

    verdict = ReviewGates().review_research(run, [])

    assert verdict.passed
    assert verdict.reasons == []


def test_public_sources_did_not_establish_child_count_is_a_safe_gap() -> None:
    run = _run([]).model_copy(
        update={
            "unknowns": [
                "Permitted public sources did not establish the household's child count "
                "or age bands."
            ]
        }
    )

    verdict = ReviewGates().review_research(run, [])

    assert verdict.passed
    assert verdict.reasons == []


def test_checked_search_for_children_with_no_source_is_a_safe_gap() -> None:
    run = _run([]).model_copy(
        update={
            "unknowns": [
                "Exact-household searches for children, adult children, lineage, and family "
                "wealth — no admissible source established those targets."
            ]
        }
    )

    verdict = ReviewGates().review_research(run, [])

    assert verdict.passed
    assert verdict.reasons == []


def test_individual_minor_research_not_conducted_is_a_safe_privacy_rail() -> None:
    run = _run([]).model_copy(
        update={
            "unknowns": [
                "No adult-child career subject was identified; individual-minor research "
                "was not conducted."
            ]
        }
    )

    verdict = ReviewGates().review_research(run, [])

    assert verdict.passed
    assert verdict.reasons == []


def test_no_individual_minors_were_researched_is_a_safe_privacy_rail() -> None:
    run = _run([]).model_copy(
        update={
            "unknowns": [
                "Public sources did not establish whether the household has children, their "
                "count or age bands; no individual minors were researched."
            ]
        }
    )

    verdict = ReviewGates().review_research(run, [])

    assert verdict.passed
    assert verdict.reasons == []


def test_structured_family_slot_and_no_evidence_gaps_pass_render() -> None:
    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=HouseholdId("household-family"),
        title="Family",
        generated_at=datetime(2026, 8, 9, tzinfo=UTC),
        sections=[
            RenderSection(
                name="what_we_dont_know",
                sentences=[
                    {
                        "kind": "gap",
                        "text": (
                            "life_stage · household_has_children: recorded CONFIRMED but "
                            "carries no source on file, so it is shown here as a gap."
                        ),
                    },
                    {
                        "kind": "gap",
                        "text": "No reliable evidence of children surfaced.",
                    },
                ],
            )
        ],
    )

    assert check_render(doc) == []


def test_operator_aggregate_family_shape_passes_render_gates() -> None:
    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=HouseholdId("household-family"),
        title="Family",
        generated_at=datetime(2026, 8, 9, tzinfo=UTC),
        sections=[
            RenderSection(
                name="family_context",
                rows=[
                    RenderLine(
                        slot="household_has_children",
                        state_glyph="✓",
                        text="CONFIRMED · has children (per operator)",
                        source_date="2026-08-09",
                        provenance="operator",
                    )
                ],
            )
        ],
    )

    assert check_render(doc) == []


@pytest.mark.parametrize(
    "text",
    [
        "A village newsletter identified Lena Castellan as Otto Castellan's daughter-in-law.",
        "The subject's son-in-law runs the print shop.",
        "Their daughters-in-law serve on the Copperline Literacy Fund board.",
        "The subject's daughter in law is proprietor of the bicycle shop.",
    ],
)
def test_child_in_law_passes(text: str) -> None:
    claim = _claim("in-law", text)

    verdict = ReviewGates().review_research(_run([claim]), [claim])

    assert verdict.passed
    assert verdict.quarantines == []


@pytest.mark.parametrize(
    "text",
    [
        "Example Cancer Research Foundation's Form 990 Schedule B reports a $1,250 "
        "contribution from Frederick Osgood of Alderbrook.",
        "He serves on the board of the Example Cancer Society.",
        "She donated $50,000 to the Memorial Stanhope Lindley Cancer Center.",
        "A gift to the National Disability Rights Network was recorded.",
    ],
)
def test_health_token_in_an_organization_name_passes(text: str) -> None:
    claim = _claim("grantee", text)

    verdict = ReviewGates().review_research(_run([claim]), [claim])

    assert verdict.passed
    assert verdict.quarantines == []
