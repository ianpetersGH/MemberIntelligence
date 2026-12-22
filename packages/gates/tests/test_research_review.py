"""Research review = code assertions + the adversarial reviewer (F8.2/F8.2a).

Built and tested against ``FakeLLMService`` from ``contracts``: this component depends on
the ``LLMService`` *protocol*, never on ``mip_llm`` (Architecture E.1). The real service
lands in parallel and neither side has to know.
"""

from __future__ import annotations

import pytest

from mip_contracts.enums import ReviewState, TaskKind
from mip_contracts.errors import GateInfrastructureFailure
from mip_contracts.ids import ModelRef
from mip_contracts.testing import (
    ADVERSARIAL_RESEARCH_RUNS,
    GOLDEN_RESEARCH_RUNS,
    FakeLLMService,
    InMemoryStore,
)
from mip_contracts.testing.golden import PRODUCER_MODEL, REVIEWER_MODEL
from mip_gates import ResearchReviewRequest, ReviewGates, persist_research_verdict
from mip_gates.rubric import RESEARCH_REVIEW_RUBRIC

CONFIRMED = GOLDEN_RESEARCH_RUNS["confirmed_substantial"]


def reviewer(**response: object) -> FakeLLMService:
    """A fake whose ``research_review`` answer is whatever the test needs.

    Without this the fake would serve the golden *research* payload for any task starting
    ``research_r`` — including ``research_review``. A reviewer that answers with a research
    run is exactly the confusion F8.2b exists to prevent, and the schema catches it.
    """
    body: dict[str, object] = {
        "findings": [],
        "grounding_ok": True,
        "identity_discipline_ok": True,
        "tone_ok": True,
        "unknowns_complete": True,
        "notes": "",
    }
    body.update(response)
    return FakeLLMService(responses={TaskKind.research_review: body})


def gates(llm: FakeLLMService | None = None) -> ReviewGates:
    return ReviewGates(llm, reviewer_model=REVIEWER_MODEL)


def test_a_clean_run_reaches_the_adversarial_reviewer_and_passes() -> None:
    llm = reviewer()
    verdict = gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)

    assert verdict.passed is True
    assert verdict.reviewer_model == str(REVIEWER_MODEL)
    assert [task for task, _ in llm.calls] == [TaskKind.research_review]


def test_the_reviewer_can_reject_what_the_code_assertions_let_through() -> None:
    """The reason both layers exist: a keyword screen cannot see an implication, and a
    model cannot be trusted to be the only check."""
    llm = reviewer(
        findings=[
            {
                "code": "narrative_assertion_unbacked",
                "detail": "the narrative infers a valuation no claim states",
                "claim_index": 1,
            }
        ],
        grounding_ok=False,
    )
    verdict = gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)

    assert verdict.passed is False
    assert [reason.code for reason in verdict.reasons] == ["narrative_assertion_unbacked"]
    assert verdict.reasons[0].claim_id == CONFIRMED.record.claims[1].claim_id
    assert verdict.reasons[0].detail.startswith("adversarial reviewer:")


def test_the_reviewer_sees_the_rubric_the_output_and_nothing_about_the_producer() -> None:
    """F8.2b's structural reinforcement: the reviewer grades the work, not the worker. The
    payload carries no producing model, no household id and no cost — which also keeps the
    review payload minimal (F9.10)."""
    llm = reviewer()
    gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)

    _task, payload = llm.calls[0]
    assert isinstance(payload, ResearchReviewRequest)
    assert payload.rubric == RESEARCH_REVIEW_RUBRIC
    assert len(payload.subject.claims) == len(CONFIRMED.record.claims)
    serialised = payload.model_dump_json()
    assert str(PRODUCER_MODEL) not in serialised
    assert CONFIRMED.record.household_id not in serialised
    assert not hasattr(payload.subject, "model")


def test_an_undated_claim_reaches_the_reviewer_as_the_literal_undated() -> None:
    """F3.18 — the reviewer must be able to tell "the page carries no date" from a broken
    run, which means the payload has to carry the distinction the schema draws."""
    llm = reviewer()
    gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)

    _task, payload = llm.calls[0]
    dates = [claim.source_date for claim in payload.subject.claims]
    assert "undated" in dates
    assert "2023-04-11" in dates


def test_a_run_rejected_by_the_code_assertions_never_reaches_the_reviewer() -> None:
    """Cost rail: the code layer is free and the model layer is not. A run already known
    to be bad does not get paid for twice."""
    llm = reviewer()
    fixture = ADVERSARIAL_RESEARCH_RUNS["reject_missing_source_url"]
    verdict = gates(llm).review_research(fixture.record, fixture.record.claims)

    assert verdict.passed is False
    assert llm.calls == []


def test_a_run_with_no_claims_is_not_sent_for_review() -> None:
    """AMBIGUOUS, NOT_FOUND and refused runs return nothing that can resolve a slot, so
    there is no evidence to grade and no decision the spend would inform."""
    llm = reviewer()
    review = gates(llm)
    for name in ("ambiguous_common_name", "not_found_private", "refused_policy"):
        fixture = GOLDEN_RESEARCH_RUNS[name]
        assert review.review_research(fixture.record, fixture.record.claims).passed is True
    assert llm.calls == []


def test_tone_and_unknowns_findings_are_recorded_without_blocking() -> None:
    """Flagged deliberately: the frozen reject-code registry has no code for either, so
    they ride on the outcome as reviewer-loop signal (F8.6) rather than being smuggled into
    a code that means something else — or forcing a contracts change."""
    llm = reviewer(tone_ok=False, unknowns_complete=False, notes="reads like a pitch")
    review = gates(llm)
    verdict = review.review_research(CONFIRMED.record, CONFIRMED.record.claims)

    assert verdict.passed is True
    outcome = review.last_research_review
    assert outcome is not None
    assert outcome.reviewer_called is True
    assert outcome.tone_ok is False
    assert outcome.unknowns_complete is False
    assert len(outcome.advisory) == 2
    assert outcome.notes == "reads like a pitch"


def test_an_unreachable_reviewer_holds_the_run_rather_than_passing_it() -> None:
    """Gates never raise on content; infrastructure is the exception (Architecture C.7).
    A silent pass is the one outcome worse than no gate at all."""
    llm = FakeLLMService(refuse_tasks={TaskKind.research_review})
    with pytest.raises(GateInfrastructureFailure):
        gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)


def test_a_reviewer_answering_with_the_wrong_shape_is_an_infrastructure_failure() -> None:
    """The trap this fake sets on purpose: ``research_review`` starts with ``research_r``,
    so an unconfigured fake answers a review request with a research run. The typed
    response schema is what turns that into a loud failure instead of a passed run."""
    with pytest.raises(GateInfrastructureFailure):
        gates(FakeLLMService()).review_research(CONFIRMED.record, CONFIRMED.record.claims)


def test_a_reviewer_inventing_a_reject_code_is_not_allowed_to_widen_the_vocabulary() -> None:
    """The reason-code registry is the vocabulary the reviewer loop tunes against (F8.6);
    a model that invents one produces a schema error, not a new code."""
    llm = reviewer(findings=[{"code": "vibes_were_off", "detail": "I did not care for it"}])
    with pytest.raises(GateInfrastructureFailure):
        gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)


def test_a_current_reviewer_cannot_emit_the_historical_domain_reject_code() -> None:
    """#465 retains old verdict readability without accepting domain rejection live."""
    llm = reviewer(
        findings=[
            {
                "code": "source_url_blocklisted",
                "detail": "the source hostname is on a retired list",
                "claim_index": 0,
            }
        ]
    )
    with pytest.raises(GateInfrastructureFailure):
        gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)


def test_a_gate_without_an_llm_performs_code_validation_only_and_says_so() -> None:
    verdict = ReviewGates().review_research(CONFIRMED.record, CONFIRMED.record.claims)
    assert verdict.passed is True
    assert verdict.reviewer_model == "code-validation-only"


def test_the_reviewer_verdict_persists_through_the_store_protocol() -> None:
    store = InMemoryStore()
    llm = reviewer(
        findings=[{"code": "claim_missing_source_url", "detail": "claim 0 has no source URL"}]
    )
    verdict = gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)

    reviewed = persist_research_verdict(store, CONFIRMED.record, verdict)

    assert reviewed.review_state is ReviewState.rejected
    assert [
        reason.model_dump()
        for reason in store.research_runs[CONFIRMED.record.run_id].review_reasons
    ] == [
        {
            "code": "claim_missing_source_url",
            "detail": "adversarial reviewer: claim 0 has no source URL",
            "claim_id": None,
            "sentence_idx": None,
        }
    ]


def test_the_reviewer_model_is_named_on_every_verdict() -> None:
    """F8.2b — a verdict that does not name its reviewer cannot be audited against the
    no-self-grading rule."""
    review = ReviewGates(reviewer(), reviewer_model=ModelRef("google/gemini-2.5-pro"))
    verdict = review.review_research(CONFIRMED.record, CONFIRMED.record.claims)
    assert verdict.reviewer_model == "google/gemini-2.5-pro"


def test_the_research_review_call_carries_the_rubric_as_its_prompt() -> None:
    """``gates`` owns the review rubric and ``llm`` owns no prompt content (Architecture
    B.3), so the reviewer's prompt is rendered here and handed over. Without it the real
    service raises ``NotInMVP`` and the gate fails closed on infrastructure — loudly, but
    for the wrong reason, and only in production, because the fake never needed one."""
    llm = reviewer()
    gates(llm).review_research(CONFIRMED.record, CONFIRMED.record.claims)

    prompt = llm.prompts[0]
    assert prompt is not None, "llm.complete(research_review) was called without a prompt"
    assert prompt.system == RESEARCH_REVIEW_RUBRIC
    assert prompt.version
