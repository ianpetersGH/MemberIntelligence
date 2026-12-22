"""Render review — the code-validation subset (MVP §2: gates is THIN at render).

Adversarial render review is off in config and *coupled* to ``dossier_prose``: the md
dossier is a slot dump plus an attributed quote, so there is no free LLM prose to review
(MVP §6). The coupling is executable here, not just documented — see the last two tests.
"""

from __future__ import annotations

from typing import get_args

import pytest
from pydantic import ValidationError

from mip_contracts.config import AppConfig
from mip_contracts.domain import Slot
from mip_contracts.enums import (
    IdentityStatus,
    RenderKind,
    RenderStatus,
    ResolvedBy,
    SentenceKind,
    SignalFamily,
    SlotState,
    TaskKind,
)
from mip_contracts.errors import ConfigError
from mip_contracts.gates import GATE_REJECT_CODES
from mip_contracts.render import GroundedSentence, RenderDoc, RenderLine, RenderSection, SlotRef
from mip_contracts.render_review import RenderRejectCode, RenderReviewRequest, RenderReviewResponse
from mip_contracts.research import PersistedRejectReason
from mip_contracts.schemas import render_review_schema
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.fakes import FakeLLMService
from mip_contracts.testing.golden import HH_JORDAN
from mip_gates import RenderContext, ReviewGates, check_render, persist_render_verdict
from mip_gates.rubric import RENDER_REVIEW_PROMPT_VERSION, RENDER_REVIEW_RUBRIC

CAPACITY_TEXT = "Vale Payments was acquired for a reported $180M."


def resolved_slot(
    name: str = "capacity_band",
    state: SlotState = SlotState.CONFIRMED,
    *,
    research: bool = True,
) -> Slot:
    return Slot(
        household_id=HH_JORDAN,
        slot_name=name,
        family=SignalFamily.capacity,
        state=state,
        resolved_by=ResolvedBy.research if research else ResolvedBy.deterministic,
        research_contributed=research,
    )


def dossier(
    *,
    sentences: list[GroundedSentence] | None = None,
    rows: list[RenderLine] | None = None,
    title: str = "Jordan Vale Household — B · E 61/100 · C 22% · promising_thin",
) -> RenderDoc:
    return RenderDoc(
        kind=RenderKind.dossier,
        household=HH_JORDAN,
        title=title,
        sections=[
            RenderSection(
                name="Capacity",
                rows=rows if rows is not None else [evidence_line()],
                sentences=sentences or [],
            )
        ],
    )


def evidence_line(**overrides: object) -> RenderLine:
    line: dict[str, object] = {
        "slot": "capacity_band",
        "state_glyph": "✓",
        "text": CAPACITY_TEXT,
        "source_url": "https://www.sec.gov/Archives/edgar/data/1/2.htm",
        "source_date": "2024-02-20",
        "provenance": "research",
    }
    line.update(overrides)
    return RenderLine(**line)  # type: ignore[arg-type]


def operator_slot(state: SlotState = SlotState.CONFIRMED) -> Slot:
    """A slot an operator asserted at seed time: deterministic-tier, never
    ``research_contributed`` (MVP §4 step 3; ``ingest.seed`` resolves it exactly so)."""
    return Slot(
        household_id=HH_JORDAN,
        slot_name="second_home_owner",
        family=SignalFamily.intent,
        state=state,
        resolved_by=ResolvedBy.deterministic,
        research_contributed=False,
    )


def operator_line(**overrides: object) -> RenderLine:
    """What the assembler renders for an operator-seeded fact: the assertion date, the
    operator marking, and no URL — there is no public document to link (MVP §5.4)."""
    line: dict[str, object] = {
        "slot": "second_home_owner",
        "state_glyph": "✓",
        "text": "CONFIRMED · Closing on an Alderbrook property in June, per the operator.",
        "source_url": None,
        "source_date": "2026-07-30",
        "provenance": "operator",
    }
    line.update(overrides)
    return RenderLine(**line)  # type: ignore[arg-type]


def absent_slot() -> Slot:
    """A slot resolved ABSENT by a declared-complete feed — deterministic, never research
    (FR8: research cannot establish absence, so it cannot be the source of one)."""
    return Slot(
        household_id=HH_JORDAN,
        slot_name="philanthropic_capacity",
        family=SignalFamily.capacity,
        state=SlotState.ABSENT,
        resolved_by=ResolvedBy.deterministic,
        research_contributed=False,
    )


def absent_line(**overrides: object) -> RenderLine:
    """What the assembler renders for a checked absence: the query that was checked, the
    day it was checked, and the feed's own source kind as the provenance marking."""
    line: dict[str, object] = {
        "slot": "philanthropic_capacity",
        "state_glyph": "∅",
        "text": (
            "ABSENT · philanthropic_capacity: checked against fec_individual, a feed "
            "declared complete for what it covers — no record found."
        ),
        "source_url": (
            "https://api.open.fec.gov/v1/schedules/schedule_a/?contributor_name=Jordan+Vale"
        ),
        "source_date": "2026-07-30",
        "provenance": "enrichment",
    }
    line.update(overrides)
    return RenderLine(**line)  # type: ignore[arg-type]


def claim_sentence(text: str = CAPACITY_TEXT, slot: str = "capacity_band") -> GroundedSentence:
    return GroundedSentence(
        text=text,
        kind=SentenceKind.claim,
        slot_refs=[SlotRef(household=HH_JORDAN, slot=slot)],
    )


def context(**overrides: object) -> RenderContext:
    kwargs: dict[str, object] = {
        "slots": [resolved_slot()],
        "identity_status": IdentityStatus.CONFIRMED,
    }
    kwargs.update(overrides)
    return RenderContext(**kwargs)  # type: ignore[arg-type]


def codes(doc: RenderDoc, ctx: RenderContext | None) -> set[str]:
    return {reason.code for reason in check_render(doc, context=ctx)}


# --------------------------------------------------------------------------------------
# Grounding by construction
# --------------------------------------------------------------------------------------


def test_a_grounded_dossier_passes() -> None:
    verdict = ReviewGates().review_render(dossier(sentences=[claim_sentence()]), context=context())
    assert verdict.passed is True, [r.detail for r in verdict.reasons]


def test_a_sentence_citing_a_slot_the_household_does_not_have_is_ungrounded() -> None:
    doc = dossier(sentences=[claim_sentence(slot="member_social_tie")], rows=[])
    assert "sentence_ungrounded" in codes(doc, context())


def test_a_sentence_citing_an_unresolved_slot_is_ungrounded() -> None:
    """An UNKNOWN slot is a gap, never a sentence (F7.10). This is the check the pydantic
    validator cannot make: it can see that a slot was cited, not that it resolved."""
    doc = dossier(sentences=[claim_sentence()], rows=[])
    ctx = context(slots=[resolved_slot(state=SlotState.UNKNOWN)])
    assert "sentence_ungrounded" in codes(doc, ctx)


def test_grounding_fails_closed_when_no_slot_state_is_supplied() -> None:
    """An unverifiable sentence is an ungrounded sentence. A gate that shrugged here would
    pass every render assembled by a caller that forgot to hand over its slots."""
    doc = dossier(sentences=[claim_sentence()])
    assert "sentence_ungrounded" in codes(doc, None)


def test_a_sentence_whose_numbers_are_not_in_the_slot_values_is_a_value_mismatch() -> None:
    """The subtler half of the hallucination problem: grounded in a real slot, and wrong
    about it anyway (F7.6)."""
    doc = dossier(sentences=[claim_sentence("Vale Payments was acquired for $140M.")])
    assert "sentence_value_mismatch" in codes(doc, context())


def test_an_empty_draft_has_nothing_to_be_wrong_about() -> None:
    assert check_render(RenderDoc(kind=RenderKind.dossier, household=HH_JORDAN)) == []


# --------------------------------------------------------------------------------------
# Identity, sourcing, PII, sales actions, state
# --------------------------------------------------------------------------------------


def test_a_render_on_a_below_confirmed_identity_is_rejected() -> None:
    doc = dossier(sentences=[claim_sentence()])
    ctx = context(identity_status=IdentityStatus.AMBIGUOUS)
    assert "render_below_confirmed_identity" in codes(doc, ctx)


def test_research_claims_under_an_ambiguous_identity_are_still_rejected() -> None:
    """Rail 2 empties the claim array before this ever runs; the assertion is the belt.

    A household that *was* researched and came back AMBIGUOUS has a research identity, and
    it is below CONFIRMED — so nothing it carries surfaces, evidence rows included.
    """
    doc = dossier(sentences=[claim_sentence()], rows=[evidence_line()])
    ctx = context(identity_status=IdentityStatus.AMBIGUOUS)
    assert "render_below_confirmed_identity" in codes(doc, ctx)

    not_found = context(identity_status=IdentityStatus.NOT_FOUND)
    assert "render_below_confirmed_identity" in codes(doc, not_found)


def test_a_research_line_with_no_source_or_date_is_rejected() -> None:
    doc = dossier(rows=[evidence_line(source_url=None, source_date=None)])
    assert "render_missing_source_or_date" in codes(doc, context())


def test_a_research_line_with_no_source_url_is_rejected_even_though_it_is_dated() -> None:
    """The operator exemption below is FR7's *research*-line requirement staying put: a
    claim out of the public record that cannot be linked does not get rendered
    (`12` §2 rule 4)."""
    doc = dossier(rows=[evidence_line(source_url=None)])
    assert "render_missing_source_or_date" in codes(doc, context())


def test_a_half_cited_line_is_rejected_whatever_resolved_it() -> None:
    doc = dossier(rows=[evidence_line(source_date=None)])
    assert "render_missing_source_or_date" in codes(doc, context())


# --------------------------------------------------------------------------------------
# A checked absence (Functional §4 / Phase 2 H6)
# --------------------------------------------------------------------------------------


def test_a_cited_absence_passes_the_render_gate_under_the_existing_rule() -> None:
    """H6 delivered: the first production ABSENT, rendered.

    Nothing here is a new exemption. An absence's source is the query that was checked and
    its date is the day it was checked, so the line arrives with **both** — and clears the
    deterministic both-or-neither rule that has always been there. The gate was right; it
    was the fact that used to carry ``source_url=NULL``.
    """
    doc = dossier(rows=[absent_line()])
    ctx = context(slots=[absent_slot()], identity_status=None)
    verdict = ReviewGates().review_render(doc, context=ctx)
    assert verdict.passed is True, [reason.detail for reason in verdict.reasons]


def test_an_absence_that_lost_its_query_url_is_still_rejected() -> None:
    """The rule that caught the bug, kept. A dated negative with no source is exactly the
    half-cited line the gate exists to refuse — the fix belongs upstream in the data."""
    doc = dossier(rows=[absent_line(source_url=None)])
    ctx = context(slots=[absent_slot()], identity_status=None)
    assert "render_missing_source_or_date" in codes(doc, ctx)


def test_a_cited_absence_is_not_read_as_a_research_line() -> None:
    """Research can never establish absence (FR8), so an ABSENT line's slot is never
    ``research_contributed`` and the line is judged by the deterministic rule."""
    doc = dossier(rows=[absent_line()])
    ctx = context(slots=[absent_slot()], identity_status=None)
    assert absent_slot().research_contributed is False
    assert "render_below_confirmed_identity" not in codes(doc, ctx)


# --------------------------------------------------------------------------------------
# The operator's own assertion (MVP §4 steps 3 and 10)
# --------------------------------------------------------------------------------------


def test_an_operator_seeded_dossier_passes_the_render_gate() -> None:
    """The step-10 loop, at the gate: seed → run → read the dossier.

    A manually seeded, never-researched household has no research identity status (the
    orchestrator bridge honestly passes ``None``) and its evidence line carries a date and
    the operator marking but no URL. Both are correct, and a gate that rejected either
    would make the MVP's only inlet a write-only path.
    """
    doc = dossier(rows=[operator_line()], title="Jane Doe Household — watch · E 19/100")
    ctx = context(slots=[operator_slot()], identity_status=None)
    verdict = ReviewGates().review_render(doc, context=ctx)
    assert verdict.passed is True, [reason.detail for reason in verdict.reasons]


def test_an_operator_line_still_carries_its_as_of_date() -> None:
    """The exemption is from the *URL*, not from the date. An operator assertion is dated:
    it is as-of the day the operator made it (MVP §4 step 3, F2.6)."""
    doc = dossier(rows=[operator_line(source_date=None)])
    ctx = context(slots=[operator_slot()], identity_status=None)
    assert "render_missing_source_or_date" in codes(doc, ctx)


def test_an_uncited_line_with_no_provenance_marking_is_rejected() -> None:
    """What the operator marking buys is the difference between "the operator said so" and
    "a research line lost its URL". An unmarked, uncitable line is the second."""
    doc = dossier(rows=[operator_line(provenance=None)])
    ctx = context(slots=[operator_slot()], identity_status=None)
    assert "render_missing_source_or_date" in codes(doc, ctx)


def test_a_research_line_mislabelled_as_operator_is_still_a_research_line() -> None:
    """The rule fails closed: the marking is one signal, the slot's ``research_contributed``
    flag is the other, and either is enough to demand a URL."""
    doc = dossier(rows=[operator_line(provenance="operator", slot="capacity_band")])
    assert "render_missing_source_or_date" in codes(doc, context())


def test_operator_and_deterministic_evidence_pass_after_not_found() -> None:
    """Issue #106: NOT_FOUND blocks public research, not safe non-research evidence."""
    doc = dossier(rows=[operator_line(), absent_line()])
    ctx = context(slots=[operator_slot(), absent_slot()], identity_status=IdentityStatus.NOT_FOUND)
    verdict = ReviewGates().review_render(doc, context=ctx)
    assert verdict.passed is True, [reason.detail for reason in verdict.reasons]


def test_a_gap_line_for_an_unknown_slot_needs_no_source() -> None:
    """ "What we don't know" is generated from open slots and cites nothing by
    construction (F7.10). Demanding a source there would make the honest half of the
    dossier unrenderable."""
    doc = dossier(
        rows=[RenderLine(slot="visit_frequency", state_glyph="?", text="Visit frequency: unknown")]
    )
    ctx = context(slots=[resolved_slot("visit_frequency", SlotState.UNKNOWN, research=False)])
    assert "render_missing_source_or_date" not in codes(doc, ctx)


def test_a_recommended_sales_action_is_rejected() -> None:
    """F7.5 — the system grades; the salesperson chooses the move. No field for it exists
    in ScoreRow or RenderDoc and no section in the md template; this catches it as prose."""
    doc = dossier(
        rows=[evidence_line(text="Strong fit — we recommend a tour invitation this month.")]
    )
    assert "render_contains_recommended_action" in codes(doc, context())


def test_a_render_not_in_review_pending_cannot_be_passed() -> None:
    doc = dossier(sentences=[claim_sentence()])
    ctx = context(render_status=RenderStatus.draft)
    assert "render_illegal_state" in codes(doc, ctx)


# --------------------------------------------------------------------------------------
# Verdict persistence and the state machine
# --------------------------------------------------------------------------------------


def test_a_passing_render_moves_to_review_passed_and_a_failing_one_returns_to_draft() -> None:
    store = InMemoryStore()
    doc = dossier(sentences=[claim_sentence()])

    render_id = store.create_draft(doc)
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    persist_render_verdict(store, render_id, ReviewGates().review_render(doc, context=context()))
    assert store.render_status(render_id) is RenderStatus.review_passed

    bad_id = store.create_draft(doc)
    store.transition(bad_id, RenderStatus.review_pending, "assembler")
    bad = dossier(
        rows=[evidence_line(text="Strong fit — we recommend a tour invitation this month.")]
    )
    persist_render_verdict(store, bad_id, ReviewGates().review_render(bad, context=context()))
    assert store.render_status(bad_id) is RenderStatus.draft


# --------------------------------------------------------------------------------------
# The dossier_prose coupling (MVP §6)
# --------------------------------------------------------------------------------------


def test_adversarial_render_review_is_off_in_the_mvp_config() -> None:
    config = AppConfig()
    assert config.dossier_prose_enabled is False
    assert config.adversarial_render_review_enabled is False
    assert ReviewGates(config=config).review_render(dossier(), context=context()).passed is True


def test_turning_prose_on_forces_the_render_gate_on_with_it() -> None:
    """MVP §6's coupling, executable at both ends: contracts refuses the config where prose
    is on and the gate is off, and this component refuses to construct a gate whose
    adversarial half has nothing behind it. "Enable it later and forget" is unavailable."""
    with pytest.raises(ValueError, match="dossier_prose"):
        AppConfig(dossier_prose_enabled=True, adversarial_render_review_enabled=False)

    with pytest.raises(ConfigError, match="without an llm"):
        ReviewGates(config=AppConfig(adversarial_render_review_enabled=True))

    gates = ReviewGates(llm=FakeLLMService(), config=REVIEW_ON)
    assert gates.last_render_review is None


# --------------------------------------------------------------------------------------
# The adversarial half (F8.2, Phase 3 step 3.1)
# --------------------------------------------------------------------------------------

REVIEW_ON = AppConfig(dossier_prose_enabled=True, adversarial_render_review_enabled=True)


def reviewing_gate(**response: object) -> tuple[ReviewGates, FakeLLMService]:
    """A gate whose reviewer returns exactly the response the test names."""
    llm = FakeLLMService()
    llm.register(TaskKind.render_review, RenderReviewResponse(**response))  # type: ignore[arg-type]
    return ReviewGates(llm=llm, config=REVIEW_ON), llm


def test_the_separate_model_reviewer_sees_no_evidence_side_channel() -> None:
    """F8.2: the separate-model path receives the render and rubric, while S1's typed
    evidence carrier remains empty; no snapshot, score, or raw vault note is exposed."""
    gates, llm = reviewing_gate(passed=True)
    gates.review_render(dossier(sentences=[claim_sentence()]), context=context())

    assert [call[0] for call in llm.calls] == [TaskKind.render_review]
    request = llm.calls[0][1]
    assert isinstance(request, RenderReviewRequest)
    assert request.doc.household == HH_JORDAN
    assert set(RenderReviewRequest.model_fields) == {"rubric", "doc", "evidence"}
    assert request.evidence is None


def test_a_reviewer_rejection_blocks_the_render_and_persists_its_reason() -> None:
    """The AC's other half: a rejected render never delivers, and the reason is recorded in
    the system's own vocabulary so it can tune a prompt (F8.6)."""
    gates, _llm = reviewing_gate(
        passed=False,
        grounding_ok=False,
        reasons=["sentence_ungrounded"],
        notes="'He is a keen sailor' is backed by no slot on this household.",
    )
    verdict = gates.review_render(dossier(sentences=[claim_sentence()]), context=context())

    assert verdict.passed is False
    assert [r.code for r in verdict.reasons] == ["sentence_ungrounded"]
    assert gates.last_render_review is not None
    assert gates.last_render_review.reviewer_called is True
    assert gates.last_render_review.grounding_ok is False


def test_a_reviewer_may_not_invent_the_vocabulary_its_verdict_is_recorded_in() -> None:
    """The response schema restricts ``reasons`` to the frozen registry, so the model cannot
    return a code the system never defined — the belt to that braces is that the gate would
    refuse to record one either. Both matter: these reasons are persisted (F8.6), and a
    fabricated code would make the reviewer loop unreadable."""
    with pytest.raises(ValidationError):
        RenderReviewResponse(passed=False, reasons=["render_sales_pitch"])  # type: ignore[list-item]

    assert set(get_args(RenderRejectCode)) <= set(GATE_REJECT_CODES)


def test_the_live_reviewer_cannot_emit_the_deterministic_identity_code() -> None:
    with pytest.raises(ValidationError):
        RenderReviewResponse(passed=False, reasons=["render_below_confirmed_identity"])  # type: ignore[list-item]
    assert "render_below_confirmed_identity" not in get_args(RenderRejectCode)
    assert (
        "render_below_confirmed_identity"
        not in render_review_schema()["properties"]["reasons"]["items"]["enum"]
    )

    # Historical verdict rows use the generic persisted-reason contract, not the live
    # reviewer response schema, and therefore remain readable after the live narrowing.
    historical = PersistedRejectReason.from_value(
        {"code": "render_below_confirmed_identity", "detail": "historical verdict"}
    )
    assert historical.code == "render_below_confirmed_identity"


def test_a_rejection_that_names_no_reason_still_rejects() -> None:
    """A reviewer saying "no" without saying why is a rejection whose reason is that it gave
    none. Failing open here would be the one outcome worse than no gate."""
    gates, _llm = reviewing_gate(passed=False)
    verdict = gates.review_render(dossier(sentences=[claim_sentence()]), context=context())

    assert verdict.passed is False
    assert verdict.reasons, "a rejection always carries a reason on the record"


def test_a_blocking_dimension_flag_rejects_even_when_the_reviewer_named_no_code() -> None:
    """The compatibility flag now means visible same-person consistency only."""
    gates, _llm = reviewing_gate(passed=False, identity_discipline_ok=False)
    verdict = gates.review_render(dossier(sentences=[claim_sentence()]), context=context())

    assert {r.code for r in verdict.reasons} == {"sentence_value_mismatch"}


def test_the_code_assertions_run_first_and_spend_nothing_when_they_fail() -> None:
    """Cheap first: a document the code layer already rejects never reaches a paid model.

    Note how hard the seeded hallucination is to even construct — ``GroundedSentence``
    refuses a claim sentence citing no slot at all, so the nearest reachable form is one
    citing a slot this household does not hold.
    """
    with pytest.raises(ValidationError, match="must cite at least one slot"):
        GroundedSentence(text="He is a keen sailor.", kind=SentenceKind.claim)

    gates, llm = reviewing_gate(passed=True)
    ungrounded = dossier(sentences=[claim_sentence(slot="keen_sailor")], rows=[])
    verdict = gates.review_render(ungrounded, context=context())

    assert verdict.passed is False
    assert "sentence_ungrounded" in {r.code for r in verdict.reasons}
    assert llm.calls == [], "the reviewer is not called for a document code validation failed"


def test_the_advisory_dimensions_are_recorded_and_do_not_block() -> None:
    """Tone and "what we don't know" completeness are the same non-blocking split the
    research reviewer already makes (F8.6 signal, not a gate)."""
    gates, _llm = reviewing_gate(passed=True, tone_ok=False, unknowns_complete=False)
    verdict = gates.review_render(dossier(sentences=[claim_sentence()]), context=context())

    assert verdict.passed is True
    assert gates.last_render_review is not None
    assert len(gates.last_render_review.advisory) == 2


def test_the_rubric_names_all_four_dimensions_and_forbids_inventing_a_code() -> None:
    """The rubric is the reviewer's whole instruction; a stub prompt is a stub gate."""
    lowered = RENDER_REVIEW_RUBRIC.lower()
    for dimension in ("grounding", "same-person consistency", "tone", "what we don't know"):
        assert dimension in lowered
    assert "never infer or re-check" in lowered
    assert "render_below_confirmed_identity" not in set(get_args(RenderRejectCode))
    assert "may not invent" in lowered
    for code in get_args(RenderRejectCode):
        assert code in RENDER_REVIEW_RUBRIC


def test_the_rubric_exempts_attributed_narrative_from_per_fact_sourcing() -> None:
    """F3.17's quoted-narrative channel carries no slot, no source URL and no date by
    design (see ``dossier._narrative_section``). Without an explicit carve-out here, the
    reviewer judges that block against the same bar as an asserted claim and rejects every
    dossier with a narrative section on `sentence_ungrounded`, `render_missing_source_or_date`
    and `render_below_confirmed_identity` — reproduced live on both seeded households
    (2026-08-01) regardless of which model produced the narrative."""
    lowered = RENDER_REVIEW_RUBRIC.lower()
    assert "f3.17" in lowered
    assert "attributed" in lowered and "run" in lowered
    assert "not itself" in lowered or "not a finding on its own" in lowered


def test_the_rubric_exempts_gap_operator_and_explicit_family_context_shapes() -> None:
    lowered = RENDER_REVIEW_RUBRIC.lower()
    assert "structured `kind` is `gap`" in lowered
    assert 'provenance: "operator"' in lowered
    assert "spouse, parent, or other family member" in lowered


def test_the_rubric_distinguishes_deterministic_boilerplate_from_person_claims() -> None:
    lowered = RENDER_REVIEW_RUBRIC.lower()
    assert "structured `kind` is `boilerplate`" in lowered
    assert "deterministic system metadata" in lowered
    assert "intentionally carry no slot references" in lowered
    assert "misleading provenance" in lowered
    assert "recommended-action" in lowered
    assert RENDER_REVIEW_PROMPT_VERSION == "render-review-v7"


def test_the_rubric_does_not_promote_an_attributed_gap_to_dossier_evidence() -> None:
    lowered = RENDER_REVIEW_RUBRIC.lower()
    assert "attributed `gap`" in lowered
    assert "not dossier evidence" in lowered
    assert "do not require it" in lowered and "resolved slot or source" in lowered


def test_the_render_review_call_carries_the_rubric_as_its_prompt() -> None:
    """``gates`` owns the review rubric and ``llm`` owns no prompt content (Architecture
    B.3), so the reviewer's prompt is rendered here and handed over. Without it the real
    service raises ``NotInMVP`` and the gate fails closed on infrastructure — loudly, but
    for the wrong reason, and only in production, because the fake never needed one."""
    gates, llm = reviewing_gate(passed=True)
    gates.review_render(dossier(sentences=[claim_sentence()]), context=context())

    prompt = llm.prompts[0]
    assert prompt is not None, "llm.complete(render_review) was called without a prompt"
    assert prompt.system == RENDER_REVIEW_RUBRIC
    assert HH_JORDAN in prompt.user, "the reviewer is shown the document it is grading"
    assert prompt.version


def test_a_blocking_render_reason_retains_the_reviewers_actionable_note() -> None:
    gates, _llm = reviewing_gate(
        passed=False,
        grounding_ok=False,
        reasons=["sentence_ungrounded"],
        notes="The short version cites an unresolved family slot.",
    )

    verdict = gates.review_render(dossier(sentences=[claim_sentence()]), context=context())

    assert "unresolved family slot" in verdict.reasons[0].detail
