"""Gate contracts (Architecture C.7).

Gates never raise on *content* — only on infrastructure failure. A verdict goes in and a
verdict comes out; what happens next belongs to the caller (``research`` quarantines,
``assembler``/``delivery`` obey the render state machine via ``store``).

The gate fires twice, at two depths (F8.2a): research review runs *before* any claim
resolves a slot, render review runs before anything surfaces.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from .ids import ClaimId
from .render import RenderDoc
from .render_review import ReviewAttempt, ReviewDepth
from .research import ResearchClaim, ResearchRunRecord


class RejectReason(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    detail: str
    claim_id: ClaimId | None = None
    sentence_idx: int | None = None


class GateVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: bool
    reasons: list[RejectReason] = Field(default_factory=list)
    #: Claim-scoped findings which do not reject the run. The mapper must quarantine the
    #: named claims before any fact/slot write (ADR-0015); reasons remain run blockers.
    quarantines: list[RejectReason] = Field(default_factory=list)
    reviewer_model: str
    at: datetime
    depth: ReviewDepth = ReviewDepth.full
    attempts: tuple[ReviewAttempt, ...] = ()


@runtime_checkable
class Gates(Protocol):
    def review_research(self, run: ResearchRunRecord, claims: list[ResearchClaim]) -> GateVerdict:
        """Pre-mapper (F8.2a). Nothing a research pass returns touches a score until this
        passes."""
        ...

    def review_render(self, doc: RenderDoc) -> GateVerdict:
        """Pre-delivery."""
        ...


#: The reason-code registry for the gate. Data, not code — ``gates`` implements one pure,
#: individually-named assertion function per entry, and the ``promptfoo`` bench imports the
#: same functions rather than restating them (Functional §8, Architecture E.6).
GATE_REJECT_CODES: dict[str, str] = {
    # --- research review (F8.2a, `12` §4 hard rejects) ---
    "claim_missing_source_url": "A claim was recorded without a source URL.",
    "claim_missing_date_field": (
        "A claim carried no date field at all — distinct from an explicitly 'undated' "
        "source, which passes at capped confidence (F3.18)."
    ),
    "claim_while_identity_not_confirmed": (
        "A claim was recorded while identity_status != CONFIRMED (FR9)."
    ),
    "narrative_assertion_unbacked": (
        "The narrative asserted something not backed by a claim in the array."
    ),
    "source_url_blocklisted": (
        "A source URL's domain was on the legacy no-scrape blocklist (retired per #465). "
        "Retained for historical record readability; current execution paths cannot emit this reason."
    ),
    "ambiguous_candidates_missing": "An AMBIGUOUS run did not record its candidate identities.",
    "footprint_verdict_unsupported": (
        "An R1 footprint verdict contradicts what the run recorded — `none_found` carrying "
        "source leads, or a `substantial`/`thin` verdict pointing nowhere. The verdict "
        "routes Stage-2 spend (F3.9), so a verdict that does not match the leads routes it "
        "wrongly."
    ),
    # --- render review (F8.1, Tech §8) ---
    "sentence_ungrounded": "A declarative sentence cited a slot that is missing or unresolved.",
    "sentence_value_mismatch": "A sentence's entities or numbers do not appear in the slot values.",
    "render_below_confirmed_identity": "A render was assembled on a below-Confirmed identity.",
    "render_missing_source_or_date": "A rendered claim carried no source or no date (FR6).",
    "render_contains_recommended_action": (
        "A render contained a recommended sales action. The system grades; the salesperson "
        "chooses the move (F7.5)."
    ),
    "render_illegal_state": "The render was not in a state permitting this transition.",
    # --- fast-lane alert code gate (F6.4 / Tech §8) ---
    "alert_missing_banner": "An alert omitted the fixed UNVERIFIED confirmation banner.",
    "alert_missing_evidence": "An alert contained no sourced, dated evidence line.",
    "alert_outreach_language": (
        "An alert used second-person or imperative outreach language; it may surface facts, "
        "never script the operator's contact."
    ),
    # --- stub-era ---
    "gate_not_implemented": (
        "This gate is a step-0 stub and fails closed. A stub that passed everything would "
        "be worse than one that passes nothing."
    ),
}

__all__ = [
    "GATE_REJECT_CODES",
    "GateVerdict",
    "Gates",
    "RejectReason",
]
