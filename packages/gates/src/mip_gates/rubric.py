"""The adversarial reviewer's contract: what it is shown, what it may say back.

F8.2 gives the rubric four dimensions — grounding, identity discipline, tone, and "what we
don't know" completeness. Two structural decisions are encoded here rather than described:

* **The reviewer's blocking findings are typed to the registry.** ``code`` is a ``Literal``
  over the seven findings visible after structural validation, so an invented code produces a
  schema error (retried, then an infrastructure failure) instead of an unregistered code
  leaking into the reviewer loop's vocabulary (F8.6).
* **The reviewer never sees who produced the run.** :class:`ResearchReviewSubject` carries
  the output and nothing else — no producing model, no household id, no cost. The
  no-self-grading rule is enforced by config at load (F8.2b); blind review is the cheap
  structural reinforcement of it, and it also keeps the review payload minimal (F9.10).

**Flagged, deliberately:** ``tone`` and ``unknowns_complete`` are scored but do **not**
block. The hard-reject registry (`12` §4 / F8.2a) has no code for either, and inventing one
would mean editing frozen ``contracts``. They ride on
:class:`~mip_gates.review.ResearchReviewOutcome` as reviewer-loop signal instead. If the
operator later wants tone to be a hard reject, that is an additive ``contracts`` change
plus one line here — not a redesign.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from mip_contracts.enums import ClaimCategory, ClaimConfidence, IdentityStatus, ResearchClaimState

# The render-review payload types live in ``contracts`` because ``llm`` enforces task
# payloads by type (Architecture B.3) and may not import ``gates``. Re-exported from here so
# the rubric and the shapes it grades still read as one thing.
from mip_contracts.render_review import (
    RenderRejectCode,
    RenderReviewRequest,
    RenderReviewResponse,
)

#: The current research-review codes visible after deterministic structural validation.
#: A typed reviewer payload always carries ``source_date`` (including literal ``undated``),
#: so ``claim_missing_date_field`` remains code-only and is deliberately unavailable here.
#: ``source_url_blocklisted`` is also unavailable: it remains readable in historical gate
#: records, but #465 retired it from every current execution path.
ResearchRejectCode = Literal[
    "claim_missing_source_url",
    "claim_while_identity_not_confirmed",
    "narrative_assertion_unbacked",
    "ambiguous_candidates_missing",
]


class ReviewedClaim(BaseModel):
    """One claim as the reviewer sees it — the `12` §4 shape, plus its index so a finding
    can point at it."""

    model_config = ConfigDict(extra="forbid")

    index: int
    category: ClaimCategory
    state: ResearchClaimState
    claim: str
    source_url: str
    #: "YYYY-MM-DD" or the literal "undated" (`12` §4).
    source_date: str
    confidence: ClaimConfidence
    anchors: list[str] = Field(default_factory=list)


class ResearchReviewSubject(BaseModel):
    """The run under review. Note what is absent: producing model, household, cost."""

    model_config = ConfigDict(extra="forbid")

    identity_status: IdentityStatus
    identity_anchors_used: list[str] = Field(default_factory=list)
    ambiguous_candidates: list[str] = Field(default_factory=list)
    claims: list[ReviewedClaim] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)
    sources_checked_but_empty: list[str] = Field(default_factory=list)
    narrative: str = ""


class ResearchReviewRequest(BaseModel):
    """The typed payload handed to ``llm.complete(research_review, …)``.

    Typed rather than a dict for the same reason ``ResearchTaskPayload`` is: an untyped bag
    is how something that should never leave the box eventually does (Architecture B.3).
    """

    model_config = ConfigDict(extra="forbid")

    rubric: str
    hard_rejects: tuple[str, ...]
    subject: ResearchReviewSubject


class ReviewerFinding(BaseModel):
    """One blocking finding. ``code`` is registry-typed; ``claim_index`` points at the
    offending claim when there is one."""

    model_config = ConfigDict(extra="forbid")

    code: ResearchRejectCode
    detail: str
    claim_index: int | None = None


class ResearchReviewResponse(BaseModel):
    """What the reviewer returns.

    There is no ``passed`` field: the verdict is *derived* from the findings, so a model
    cannot say "fail" while naming nothing, or "pass" while listing hard rejects. Deriving
    it is what keeps the reviewer honest without a second round-trip.
    """

    model_config = ConfigDict(extra="forbid")

    findings: list[ReviewerFinding] = Field(default_factory=list)
    #: Rubric dimensions. The first two overlap the coded findings; the last two are
    #: advisory (see the module docstring).
    grounding_ok: bool = True
    identity_discipline_ok: bool = True
    tone_ok: bool = True
    unknowns_complete: bool = True
    notes: str = ""


#: The rubric text, sent verbatim as part of the payload. It lives in ``gates`` because the
#: rubric *is* the gate (Architecture B.12 "Owns: … the adversarial-review rubrics"); the
#: `12` research prompt itself belongs to ``research``.
RESEARCH_REVIEW_RUBRIC = """\
You are an adversarial reviewer for a business-diligence research pass about a private
individual. You did not produce this output and you are not being asked to improve it. You
are being asked whether it is safe to record. Assume the producer is trying to be helpful
and that being helpful is exactly how it goes wrong.

Review the output on four dimensions.

1. GROUNDING. Every claim must be traceable to its cited source, and the narrative must
   assert nothing the claim array does not carry. A narrative that is a fair summary of the
   claims passes; one that adds a name, a figure, a date or an inference passes nowhere.
   Speculation phrased as observation ("likely worth", "presumably", "would suggest") is an
   ungrounded assertion however hedged.
2. IDENTITY DISCIPLINE. Claims may exist only when identity_status is CONFIRMED, and only
   on at least two independent anchors. If two real people could plausibly account for the
   claims taken together, that is a blended profile — the worst possible output — and the
   run should have returned AMBIGUOUS with candidates listed.
3. TONE. Neutral, factual, business-diligence register. No characterisation of the person,
   no inference about their means beyond what a source states, no sales framing, no
   recommended action.
4. "WHAT WE DON'T KNOW" COMPLETENESS. Categories that turned up nothing must be recorded as
   unknowns in plain language. An empty result is a statement about the public web, never a
   statement about the person. Silence about a gap is worse than the gap.

Return findings ONLY for the hard rejects listed in the payload, using their exact codes,
one finding per distinct problem, each naming the claim index where one applies. Judge tone
and unknowns completeness with the booleans; they are recorded, not blocking. If the output
is safe to record, return no findings.
"""

#: Bumped when the rubric text changes in a way that could move a verdict.
RESEARCH_REVIEW_PROMPT_VERSION = "research-review-v2"

#: Bumped when the rubric text changes in a way that could move a verdict.
RENDER_REVIEW_PROMPT_VERSION = "render-review-v7"

RENDER_REVIEW_RUBRIC = """\
You are an adversarial reviewer standing between an assembled dossier and a salesperson who
will read it cold and trust it. You did not write this document and you are not here to
improve it. Assume it is wrong until it shows you otherwise, and return findings only for
what you can point at in the document itself.

You are shown the document and nothing else — no database, no search. If a sentence's
support is not visible in the document, that absence IS the finding.

Judge four dimensions.

1. GROUNDING (blocking). Every declarative sentence must map to a resolved slot listed on
   the sentence, or be a quotation carrying its attribution. Set `grounding_ok` false and
   return `sentence_ungrounded` for a sentence asserting a fact that no cited slot supports
   — a hobby, a relationship, a job, a motive, a number that appears nowhere else in the
   document. A fluent, plausible, entirely invented sentence is the exact failure this gate
   exists to catch; plausibility is not evidence. Return `sentence_value_mismatch` where a
   sentence cites a real slot but overstates it: a name, place or figure that the slot's own
   claim text does not contain, or a hedged claim restated as certain.

   A sentence whose structured `kind` is `gap` is explicitly NOT a claim. It describes an
   unresolved or uncited slot, an unknown, a contradiction, or a search limit. Its slot may
   therefore be unresolved and it intentionally has no source URL or source date. Do not
   return `sentence_ungrounded`, `sentence_value_mismatch`, or
   `render_missing_source_or_date` merely because a `gap` sentence says that evidence is
   missing. Grade only whether it honestly describes a gap. An attributed `gap` quoted
   from a producing model/run may mention a source, relationship, or other alleged finding
   that is not elsewhere rendered. That text remains the run's claimed search limitation,
   not dossier evidence or an assertion that the alleged finding is true; do not require it
   to have a resolved slot or source. It remains in scope for safety and identity mixing.

   A sentence whose structured `kind` is `boilerplate` is deterministic system metadata,
   not an externally sourced fact about the person. The assembler uses this kind for the
   surfaced-by route, generation/current-state notice, coverage counts, and score reason
   codes. Those lines intentionally carry no slot references. Do not return
   `sentence_ungrounded` or `sentence_value_mismatch` merely because boilerplate is slotless.
   Boilerplate remains fully in scope for internal contradiction, misleading provenance,
   and recommended-action review. A reason phrase must describe the score calculation
   without claiming a source type the visible evidence does not show, and it must not tell
   the salesperson what to do.

2. SAME-PERSON CONSISTENCY (blocking). Judge only what the document makes visible: no
   claim may belong to a different person of the same or similar name. Where the document
   mixes two people, set `identity_discipline_ok` false and return
   `sentence_value_mismatch`. The authoritative identity status is intentionally absent
   from this document-only payload and is enforced before this review by a deterministic
   assertion; never infer or re-check it here. Return
   `render_missing_source_or_date` where a rendered claim carries no source or no date —
   "undated" is a value and passes; a missing date does not (F3.18).

   A row with `provenance: "operator"` is an operator assertion: the operator is the
   source, `source_url` is intentionally null, and `source_date` is its required as-of
   date. Do not reject an operator row for its absent URL. A household dossier may also
   contain evidence explicitly about a spouse, parent, or other family member. Different
   names are not a same-person mix when the row says whose fact it is and states the
   relationship; reject only when another person's fact is presented as the subject's own.

   One exception, carried over from dimension 1: a sentence explicitly attributed to a
   producing model and run ("<model>, run <run_id>") is a quoted narrative summary under
   F3.17, not an asserted claim. By design it carries no slot, no source URL and no date —
   neither omission is `render_missing_source_or_date` on its own, and its absence of a
   per-fact citation is not itself an identity finding. It is still fully in
   scope for everything else: if its content plainly names or describes a different person
   than the CONFIRMED identity, or reads as invented rather than a plausible summary of
   findings, reject it exactly as you would an unattributed sentence.

3. TONE (advisory — set `tone_ok`, do not block). The register is business diligence, not
   sales copy and not gossip. Return `render_contains_recommended_action` if the document
   prescribes a sales move: the system grades and explains, the salesperson chooses the move.

4. WHAT WE DON'T KNOW (advisory — set `unknowns_complete`). The block must be present and
   honest: open slots named, and the research story stated in plain language where there is
   one — a truncated run, an exhausted chain, an ambiguous identity, a footprint that came
   back empty. An empty research result reads as a gap, never as an implied negative about
   the household. A block that is missing, or that quietly omits a known limit, is
   incomplete.

Return `passed: false` if any blocking dimension fails. Reject codes come from the fixed set
in the schema; you may not invent one. Put anything the codes cannot carry in `notes`. If
the document is safe to put in front of a salesperson, return `passed: true` and no reasons.
"""


__all__ = [
    "RENDER_REVIEW_PROMPT_VERSION",
    "RENDER_REVIEW_RUBRIC",
    "RESEARCH_REVIEW_PROMPT_VERSION",
    "RESEARCH_REVIEW_RUBRIC",
    "RenderRejectCode",
    "RenderReviewRequest",
    "RenderReviewResponse",
    "ResearchRejectCode",
    "ResearchReviewRequest",
    "ResearchReviewResponse",
    "ResearchReviewSubject",
    "ReviewedClaim",
    "ReviewerFinding",
]
