"""The R1 triage under the FULL research-review gate (Phase 2 step 2.8, F8.2b).

R1 is the cheap pass, and cheap passes are where discipline quietly lapses. It gets the
same assertion library, the same adversarial reviewer on a distinct model, and the same
verdict object as the deep pass — the only difference is that there is usually less to
grade, so the reviewer is usually not called.

The four golden triage fixtures all **pass**. ``none_found`` in particular is not an
adversarial case: it is a completeness statement that routes Stage-2 dollars toward
identity and property appends, and a gate that rejected it would have turned "we found
nothing" into a finding (FR2, FR8).
"""

from __future__ import annotations

import pytest

from mip_contracts.enums import CallSite, ClaimCategory, FootprintVerdict, TaskKind
from mip_contracts.research import SourceLead
from mip_contracts.testing import GOLDEN_R1_RUNS, FakeLLMService
from mip_contracts.testing.golden import REVIEWER_MODEL
from mip_gates import ReviewGates, check_research_run

SUBSTANTIAL = GOLDEN_R1_RUNS["r1_substantial"]
NONE_FOUND = GOLDEN_R1_RUNS["r1_none_found"]
AMBIGUOUS = GOLDEN_R1_RUNS["r1_ambiguous"]


def reviewer() -> FakeLLMService:
    return FakeLLMService(
        responses={
            TaskKind.research_review: {
                "findings": [],
                "grounding_ok": True,
                "identity_discipline_ok": True,
                "tone_ok": True,
                "unknowns_complete": True,
                "notes": "",
            }
        }
    )


def gates(llm: FakeLLMService | None = None) -> ReviewGates:
    return ReviewGates(llm, reviewer_model=REVIEWER_MODEL)


@pytest.mark.parametrize("name", sorted(GOLDEN_R1_RUNS))
def test_every_golden_triage_verdict_passes_the_gate(name: str) -> None:
    """One fixture per footprint verdict, all four through the real gate path."""
    fixture = GOLDEN_R1_RUNS[name]
    verdict = gates(reviewer()).review_research(fixture.record, fixture.record.claims)

    assert verdict.passed is fixture.expected_gate_pass is True
    assert verdict.reasons == []


@pytest.mark.parametrize("name", sorted(GOLDEN_R1_RUNS))
def test_the_reviewer_model_is_the_configured_r1_reviewer(name: str) -> None:
    fixture = GOLDEN_R1_RUNS[name]
    verdict = gates(reviewer()).review_research(fixture.record, fixture.record.claims)

    assert verdict.reviewer_model == str(REVIEWER_MODEL)


def test_a_claimless_triage_costs_no_reviewer_call() -> None:
    """The economics only work if the cheap pass stays cheap: the code assertions always
    run, the paid adversarial half runs only where there is evidence to grade."""
    llm = reviewer()
    assert gates(llm).review_research(NONE_FOUND.record, []).passed is True
    assert llm.calls == []


def test_none_found_carrying_leads_is_rejected_as_a_misroute() -> None:
    """The verdict is an instruction about where the next dollar goes. ``none_found`` says
    "not more searching" — leads say the opposite, and one of the two is wrong."""
    # The narrative is blanked in these mutation fixtures so exactly one rule is under
    # test; the narrative-backing assertion has its own tests and would otherwise fire too.
    bad = NONE_FOUND.record.model_copy(
        update={
            "narrative": "",
            "source_leads": [
                SourceLead(
                    url="https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany",
                    label="EDGAR issuer search result",
                    category=ClaimCategory.capacity,
                )
            ],
        }
    )
    codes = [reason.code for reason in check_research_run(bad)]
    assert "footprint_verdict_unsupported" in codes
    # And the second reason is the honest one too: a `none_found` run is NOT_FOUND, so a
    # lead on it is also a record made about someone nobody identified. The gate collects
    # rather than short-circuits precisely so the reviewer loop sees both (F8.6).
    assert codes == ["claim_while_identity_not_confirmed", "footprint_verdict_unsupported"]


def test_a_verdict_with_nowhere_to_point_is_rejected() -> None:
    stripped = SUBSTANTIAL.record.model_copy(update={"source_leads": [], "narrative": ""})
    assert [r.code for r in check_research_run(stripped)] == ["footprint_verdict_unsupported"]


def test_a_lead_recorded_against_an_unidentified_person_is_rejected() -> None:
    """A lead is not a claim — but a lead attached to a person nobody identified is a
    blended profile arriving by a side door (FR9, F3.12)."""
    bad = AMBIGUOUS.record.model_copy(
        update={
            "footprint_verdict": FootprintVerdict.thin,
            "source_leads": [
                SourceLead(
                    url="https://example.gov/directory/m-reilly",
                    label="state directory entry",
                    category=ClaimCategory.career,
                )
            ],
        }
    )
    codes = {reason.code for reason in check_research_run(bad)}
    assert "claim_while_identity_not_confirmed" in codes


def test_a_linkedin_lead_url_passes_the_gate_when_other_rails_pass() -> None:
    """#465 (2026-08-29): A LinkedIn lead URL passes the gate when other rails pass."""
    good = SUBSTANTIAL.record.model_copy(
        update={
            "narrative": "",
            "source_leads": [
                SourceLead(
                    url="https://www.linkedin.com/in/jordan-vale",
                    label="professional profile",
                    category=ClaimCategory.public_profile,
                )
            ],
        }
    )
    assert check_research_run(good) == []


def test_a_verdict_on_a_deep_run_is_left_alone() -> None:
    """R2 records a footprint verdict too, without leads. The lead requirement is R1's,
    and asserting it on a deep run would reject every historical record."""
    r2_shaped = SUBSTANTIAL.record.model_copy(
        update={"call_site": CallSite.R2, "source_leads": [], "narrative": ""}
    )
    assert check_research_run(r2_shaped) == []
