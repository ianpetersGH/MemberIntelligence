"""The assertion library — one pure, individually-named function per hard reject.

Signature convention (Architecture C.7)::

    assert_x(model) -> RejectReason | None

``model`` is always a plain ``contracts`` model, never a store handle: that purity is the
whole reason the ``promptfoo`` bench, CI and the production gate can share these functions
by *import* rather than by copy (Functional §8 "the bench assertions become the production
gate rather than being written twice"; Architecture E.6).

A few assertions accept a union of the models their rule applies to — a claim *and* the
run that returned it, or a research run *and* a render doc — because the rule is one rule.
"No phone/email anywhere" is not two rules just because it fires at two
depths. :data:`ASSERTIONS_BY_CODE` still holds exactly one function per registry code.

Every assertion is total: it returns ``None`` when the rule holds and a
:class:`~mip_contracts.gates.RejectReason` when it does not. None of them raise, and none
of them decide anything — quarantining, parking and state transitions belong to callers.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence

from mip_contracts.config import ComplianceConfig
from mip_contracts.coverage import build_panel as build_coverage_panel
from mip_contracts.coverage import coverage_slots, weighted_completeness
from mip_contracts.domain import Fact, HouseholdSnapshot, ScoreRow, Slot
from mip_contracts.enums import (
    CallSite,
    DateStatus,
    FootprintVerdict,
    IdentityStatus,
    RenderKind,
    RenderStatus,
    ResolvedBy,
    SentenceKind,
    SlotState,
)
from mip_contracts.gates import GATE_REJECT_CODES, RejectReason
from mip_contracts.ids import PersonId, RunId
from mip_contracts.notes import NoteMeasurementReceipt
from mip_contracts.render import (
    ALERT_BANNER,
    CoveragePanel,
    GroundedSentence,
    RenderDoc,
    RenderLine,
)
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from mip_contracts.store import RENDER_TRANSITIONS

from .text import (
    corpus_tokens,
    expansion_acronyms,
    find_recommended_action,
    natural_date_tokens,
    significant_tokens,
    split_sentences,
    unsupported_tokens,
)

#: Locked-empty compatibility value for callers that still construct the historical
#: assertion signature. Domain-based rejection is retired per #465; gates do not enforce it.
DEFAULT_BLOCKLIST: tuple[str, ...] = ComplianceConfig().no_scrape_blocklist

#: Substring of the provenance marking that means "the web produced this line". The
#: assembler writes ``research`` / ``research: <model>`` for an ``llm_research`` fact and
#: the raw ``SourceKind`` value otherwise, so ``person_research`` and ``llm_research`` are
#: caught by the same substring (F7.10).
RESEARCH_PROVENANCE = "research"

#: Prefix of the provenance marking that means "the operator asserted this at seed time"
#: (MVP §4 step 3: ``{value, source:"operator", as_of, confidence}``). The md template
#: prints ``operator-asserted, no public source`` where a research line prints its URL
#: (MVP §5.4).
OPERATOR_PROVENANCE = "operator"


#: The run fields the narrative gate accepts as backing, keyed by the name each is known
#: by in the research output, and mapped to the strings that field contributes to the
#: backing corpus. This mapping *is* the corpus builder — the names are not a parallel
#: list to be kept in step by hand, they are the keys the builder iterates
#: (:func:`assert_narrative_backed_by_claims`).
#:
#: The `12` §2 rule 9 half of this contract enumerates a **subset** of these names; that
#: asymmetry is deliberate and is enforced by a test, not by convention. See
#: :data:`~mip_research.prompts.NARRATIVE_BACKING_IN_RULE_9`.
_NARRATIVE_BACKING: dict[str, Callable[[ResearchRunRecord], list[str]]] = {
    "claim": lambda run: [claim.claim for claim in run.claims],
    "source_url": lambda run: [claim.source_url for claim in run.claims],
    "source_date": lambda run: [
        claim.source_date.isoformat() for claim in run.claims if claim.source_date
    ],
    "anchors": lambda run: [anchor for claim in run.claims for anchor in claim.anchors],
    "unknowns": lambda run: list(run.unknowns),
    "contradictions": lambda run: list(run.contradictions),
    "sources_checked_but_empty": lambda run: list(run.sources_checked_but_empty),
    "ambiguous_candidates": lambda run: list(run.ambiguous_candidates),
    "identity_anchors_used": lambda run: list(run.identity_anchors_used),
    # An R1 narrative's job is to say where the footprint is, so its leads are backing
    # for it exactly as a claim is (F3.9).
    "source_leads": lambda run: [
        text for lead in run.source_leads for text in (lead.url, lead.label, lead.as_of)
    ],
}

#: The names of the fields a narrative sentence may draw on. The producer half of the
#: contract is checked against this set, so a field dropped here fails the build rather
#: than turning a compliant run into a reject.
NARRATIVE_BACKING_FIELDS: frozenset[str] = frozenset(_NARRATIVE_BACKING)


def _reason(code: str, detail: str, **extra: object) -> RejectReason:
    """Build a reason whose code is guaranteed to be in the registry.

    The registry is a stable vocabulary the reviewer loop tunes against (F8.6); an
    unregistered code would be a silent hole in that loop.
    """
    if code not in GATE_REJECT_CODES:
        raise KeyError(f"{code!r} is not in GATE_REJECT_CODES")
    return RejectReason(code=code, detail=detail, **extra)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# Research review (F8.2a, `12` §4 hard rejects)
# --------------------------------------------------------------------------------------


def assert_claim_has_source_url(claim: ResearchClaim) -> RejectReason | None:
    """`12` §2 rule 4 — "a claim you cannot source does not get recorded"."""
    if not claim.source_url.strip():
        return _reason(
            "claim_missing_source_url",
            f"claim {claim.claim_id!r} carries no source URL: {claim.claim[:80]!r}",
            claim_id=claim.claim_id,
        )
    return None


def assert_claim_has_date_field(
    model: ResearchClaim | ResearchRunRecord,
) -> RejectReason | None:
    """F3.18 — a *missing date field* is a broken run; an explicit ``undated`` is not.

    Two shapes, one rule. On a claim: a claim declaring itself dated with no date is the
    broken-run case. On a run: a claim that was returned but never became a record is a
    claim the parser could not date — the only reason a well-formed `12` §4 claim fails to
    materialise — and the run witnesses it as ``claims_returned > len(claims)``.
    """
    if isinstance(model, ResearchRunRecord):
        missing = model.claims_returned - len(model.claims)
        if missing > 0:
            return _reason(
                "claim_missing_date_field",
                f"{missing} of {model.claims_returned} returned claim(s) carried no date "
                "field and never became records; a missing field is a broken run, distinct "
                "from an explicitly undated source (F3.18)",
            )
        return None
    if model.source_date is None and model.date_status is DateStatus.dated:
        return _reason(
            "claim_missing_date_field",
            f"claim {model.claim_id!r} declares date_status='dated' but carries no date",
            claim_id=model.claim_id,
        )
    return None


def assert_no_claim_while_identity_unconfirmed(
    run: ResearchRunRecord,
) -> RejectReason | None:
    """FR9 / `12` §2 rule 3 — ambiguity writes nothing. A blended profile is the worst
    possible output, so the claim array must be empty unless identity is CONFIRMED."""
    if run.identity_status is IdentityStatus.CONFIRMED:
        return None
    recorded = max(len(run.claims), run.claims_returned)
    if recorded:
        return _reason(
            "claim_while_identity_not_confirmed",
            f"{recorded} claim(s) recorded while identity_status={run.identity_status}; "
            "nothing is recorded about a person who has not been identified (FR9)",
            claim_id=run.claims[0].claim_id if run.claims else None,
        )
    # One rule, two shapes. An R1 source lead is not a claim — but a lead attached to a
    # person nobody identified is the blended profile arriving by a side door, so it is
    # the same reject (F3.9, F3.12).
    if run.source_leads:
        return _reason(
            "claim_while_identity_not_confirmed",
            f"{len(run.source_leads)} source lead(s) recorded while identity_status="
            f"{run.identity_status}; a lead pointed at an unidentified person is an "
            "unattributed footprint, not a route for spend (FR9, F3.9)",
        )
    return None


def assert_ambiguous_run_records_candidates(
    run: ResearchRunRecord,
) -> RejectReason | None:
    """F3.12 — an AMBIGUOUS run parks the household *pending a disambiguating anchor*.
    Without the candidate identities the operator has nothing to disambiguate with, and
    the park becomes a dead end."""
    if run.identity_status is IdentityStatus.AMBIGUOUS and not run.ambiguous_candidates:
        return _reason(
            "ambiguous_candidates_missing",
            "an AMBIGUOUS run recorded no candidate identities; the operator cannot supply "
            "the anchor that unparks the household (F3.12)",
        )
    return None


def assert_footprint_verdict_supported(run: ResearchRunRecord) -> RejectReason | None:
    """F3.9 — the R1 verdict must match what the run actually recorded.

    The verdict is not a summary; it is the instruction that routes Stage-2 and Stage-3
    dollars. ``none_found`` says "spend on identity and property appends instead", so a
    ``none_found`` carrying leads sends the money to a place the verdict claims does not
    exist, and a ``substantial`` pointing nowhere sends it looking for a footprint no one
    located. Neither is a *negative* finding — both are misrouting, which is why this
    rejects the run rather than downgrading the household (FR2, FR8).
    """
    if run.footprint_verdict is None:
        return None
    if run.footprint_verdict is FootprintVerdict.none_found and run.source_leads:
        return _reason(
            "footprint_verdict_unsupported",
            f"run {run.run_id!r} reports 'none_found' while carrying "
            f"{len(run.source_leads)} source lead(s)",
        )
    if (
        run.footprint_verdict in {FootprintVerdict.substantial, FootprintVerdict.thin}
        and run.call_site is CallSite.R1
        and not run.source_leads
        and not run.claims
    ):
        return _reason(
            "footprint_verdict_unsupported",
            f"run {run.run_id!r} reports {run.footprint_verdict.value!r} but names no "
            "source lead and no claim; a verdict with nowhere to point routes nothing",
        )
    return None


def assert_source_url_not_blocklisted(
    model: ResearchClaim | ResearchRunRecord | str,
    *,
    blocklist: Sequence[str] = DEFAULT_BLOCKLIST,
) -> RejectReason | None:
    """Historical assertion retired per #465 (2026-08-29).

    No research or retrieval source is rejected or confidence-reduced based on its
    hostname or domain. Returns None unconditionally so current execution paths
    cannot emit source_url_blocklisted.
    """
    return None


def assert_narrative_backed_by_claims(run: ResearchRunRecord) -> RejectReason | None:
    """`12` §4 — no narrative assertion unbacked by a claim in the array.

    Heuristic, deliberately: every proper noun and number in a narrative sentence must
    appear somewhere in the run's own claims, sources, dates or admitted gaps. Paraphrase
    is free; invention is not. The adversarial reviewer is the layer that catches an
    unbacked assertion made entirely out of common words (F8.2).

    An acronym is backed by its expansion (:func:`~mip_gates.text.expansion_acronyms`):
    "Nasdaq-listed BDC" over a claim saying "business development company" is paraphrase,
    the same false-positive class as PR #13's bare initial and PR #28's possessive. That
    widening is backing-only — it never manufactures an entity and no other assertion is
    given the acronym index.

    A noun is backed by its ``-ship`` form and the reverse
    (:func:`~mip_gates.text._derivational_forms`): a claim saying "the 2009 class of Harold
    Crane Fellows" backs a narrative saying "the 2009 Harold Crane Fellowship", which is one
    named programme in the two grammatical shapes English wants in the two sentence
    positions (issue #175). One suffix, both directions, composed with the number rule
    above; every other derivation is left rejecting, because it names a different thing
    rather than the same thing differently. Backing-only again, and digits still never
    derive.

    A decade expression is not a year assertion (:func:`~mip_gates.text.strip_decades`):
    "the mid-2010s" points at an era, and the run that motivated that fix went on, in the
    same sentence, to say the sources disagreed about the year (issue #166). A *bare* year
    is unaffected and still has to be backed — the rule is about the decade form, never
    about digits.

    **The producer half is deliberately stricter.** `12` §2 rule 9 (from 12-v1.3) tells
    the model its narrative may draw on a claim, an anchor, an unknown, a contradiction or
    a ``sources_checked_but_empty`` entry — five of the ten fields in
    :data:`NARRATIVE_BACKING_FIELDS`. The gate additionally accepts source URLs and dates,
    ``ambiguous_candidates``, ``identity_anchors_used`` and the R1 source leads, because
    those are backing that exists in the run whether or not the model was told to lean on
    it. Strict-producer / generous-gate is the safe direction: a run that obeys rule 9
    cannot fail this assertion. It is not safe by accident, though — narrowing this
    mapping or widening rule 9's enumeration would invert it and turn compliance into
    rejects, so the containment is asserted in ``research``'s prompt tests (issue #167).
    """
    if not run.narrative.strip():
        return None
    backing_parts = [part for extract in _NARRATIVE_BACKING.values() for part in extract(run)]
    corpus = corpus_tokens(backing_parts)
    for claim in run.claims:
        if claim.source_date:
            corpus |= natural_date_tokens(claim.source_date.isoformat())
    for lead in run.source_leads:
        if lead.as_of != "undated":
            corpus |= natural_date_tokens(lead.as_of)
    acronyms = expansion_acronyms(backing_parts)
    for index, sentence in enumerate(split_sentences(run.narrative)):
        unsupported = list(unsupported_tokens(sentence, corpus, acronyms=acronyms))
        if unsupported:
            return _reason(
                "narrative_assertion_unbacked",
                f"narrative sentence {index} asserts {unsupported!r}, which appears in no "
                "claim, source or admitted gap in the run",
                sentence_idx=index,
            )
    return None


# --------------------------------------------------------------------------------------
# Render review (F8.1, Tech §8 code validation)
# --------------------------------------------------------------------------------------


class RenderContext:
    """What the render assertions need beyond the document itself.

    Not a ``contracts`` model on purpose: it is scaffolding for *this component's*
    functions, assembled by the caller from its own store reads. Keeping it here rather
    than in the frozen vocabulary is what stops "the gate needs one more field" from
    becoming a contracts change.

    Absent context, grounding cannot be verified and the grounding assertion fails
    closed — an unverifiable sentence is an ungrounded sentence.
    """

    __slots__ = (
        "facts",
        "identity_status",
        "inventory",
        "note_qualifications",
        "profile_slots",
        "render_status",
        "score",
        "slots",
        "snapshot",
        "suppressed_research_run_id",
        "target_status",
    )

    def __init__(
        self,
        *,
        slots: Sequence[Slot] = (),
        facts: Sequence[Fact] = (),
        identity_status: IdentityStatus | None = None,
        render_status: RenderStatus = RenderStatus.review_pending,
        target_status: RenderStatus = RenderStatus.review_passed,
        score: ScoreRow | None = None,
        snapshot: HouseholdSnapshot | None = None,
        inventory: Sequence[SlotSpec] = DEFAULT_SLOT_INVENTORY,
        suppressed_research_run_id: RunId | None = None,
        profile_slots: Mapping[PersonId | str, Sequence[Slot]] | None = None,
        note_qualifications: Mapping[str, NoteMeasurementReceipt] | None = None,
    ) -> None:
        self.slots = {slot.slot_name: slot for slot in slots}
        # #283 profile dossier sections retain the existing canonical slot *name* for
        # readable prose, so the section namespace supplies the missing person key at
        # review time. A household-level ``dict[slot_name, Slot]`` alone would let Alice's
        # confirmed ``capacity_band`` ground Bob's identically named, UNKNOWN slot.
        self.profile_slots = {
            str(person_id): {slot.slot_name: slot for slot in scoped_slots}
            for person_id, scoped_slots in (profile_slots or {}).items()
        }
        self.facts = {fact.fact_id: fact for fact in facts}
        self.identity_status = identity_status
        self.render_status = render_status
        self.target_status = target_status
        self.score = score
        #: The snapshot the document was assembled from. Needed — not merely convenient —
        #: because ``SlotSpec.applicability`` predicates read ``entry`` and ``attributes``,
        #: and a gate that cannot evaluate them derives a different applicable set from the
        #: assembler and rejects legitimate renders.
        self.snapshot = snapshot
        self.inventory = tuple(inventory)
        #: The current NOT_FOUND research run, if any. Supplied rather than inferred so the
        #: gate applies the panel's suppression rule instead of weakening the check.
        self.suppressed_research_run_id = suppressed_research_run_id
        #: Qualification receipts keyed by the digest in ``vault://note-source/<digest>``.
        self.note_qualifications = (
            None if note_qualifications is None else dict(note_qualifications)
        )

    @staticmethod
    def profile_person_for_section(section_name: str | None) -> str | None:
        """Return the explicit profile owner encoded by a parallel dossier section."""

        if section_name is None:
            return None
        parts = section_name.split(":", maxsplit=2)
        if len(parts) == 3 and parts[0] == "profile" and parts[1]:
            return parts[1]
        return None

    def slot_for(self, slot_name: str, *, section_name: str | None = None) -> Slot | None:
        """Read a section's own slot surface, falling back to legacy household lookup."""

        person_id = self.profile_person_for_section(section_name)
        if person_id is not None:
            return self.profile_slots.get(person_id, {}).get(slot_name)
        return self.slots.get(slot_name)

    def expected_coverage_panel(
        self,
        *,
        include_research: bool,
        scored: bool,
        section_name: str | None = None,
    ) -> CoveragePanel:
        """Re-derive the panel this document should carry.

        The identical ``contracts`` function the assembler projected from, over the
        identical inputs: applicability predicates, score variant, suppression seam and
        ordering all included. Verification is then a comparison against one recomputation,
        not a list of hand-maintained checks that can each forget a rule.
        """
        person_id = self.profile_person_for_section(section_name)
        scoped_slots = (
            self.profile_slots.get(person_id, {}).values()
            if person_id is not None
            else self.slots.values()
        )
        return build_coverage_panel(
            scoped_slots,
            include_research=include_research,
            scored=scored,
            inventory=self.inventory,
            snapshot=self.snapshot,
            facts=tuple(self.facts.values()),
            suppressed_run_id=self.suppressed_research_run_id,
        )

    def evidence_text(
        self,
        doc: RenderDoc,
        slot_name: str,
        *,
        section_name: str | None = None,
    ) -> str:
        """Every value the document is allowed to say about one slot: the rendered line
        text plus the body of the fact the slot resolved from."""
        parts = [
            line.text
            for section in doc.sections
            for line in section.rows
            if line.slot == slot_name and (section_name is None or section.name == section_name)
        ]
        slot = self.slot_for(slot_name, section_name=section_name)
        if slot is not None and slot.fact_ref is not None:
            fact = self.facts.get(slot.fact_ref)
            if fact is not None:
                parts.extend(str(value) for value in fact.body.values())
        return " ".join(parts)


def assert_render_sentences_grounded(
    doc: RenderDoc, *, context: RenderContext | None = None
) -> RejectReason | None:
    """Tech §6 grounding layer 2 — grounding *by construction*, re-checked.

    A declarative sentence must cite at least one slot, the slot must exist for this
    household, and it must be resolved. "The slot exists" is layer 1 (a pydantic
    validator on :class:`~mip_contracts.render.GroundedSentence`); "the slot resolved"
    can only be checked here, against the household's actual slot states.
    """
    for index, section, sentence in _claim_sentences(doc):
        if not sentence.slot_refs:
            return _reason(
                "sentence_ungrounded",
                f"sentence {index} is declarative and cites no slot",
                sentence_idx=index,
            )
        if context is None:
            return _reason(
                "sentence_ungrounded",
                f"sentence {index} cites {[ref.slot for ref in sentence.slot_refs]} but no "
                "slot state was supplied to the gate; an unverifiable sentence is an "
                "ungrounded sentence",
                sentence_idx=index,
            )
        for ref in sentence.slot_refs:
            if doc.household is not None and ref.household != doc.household:
                return _reason(
                    "sentence_ungrounded",
                    f"sentence {index} cites slot {ref.slot!r} of household "
                    f"{ref.household!r}, which is not this document's household",
                    sentence_idx=index,
                )
            slot = context.slot_for(ref.slot, section_name=section)
            if slot is None:
                return _reason(
                    "sentence_ungrounded",
                    f"sentence {index} cites slot {ref.slot!r}, which does not exist for "
                    "this household",
                    sentence_idx=index,
                )
            if slot.state is SlotState.UNKNOWN:
                return _reason(
                    "sentence_ungrounded",
                    f"sentence {index} cites slot {ref.slot!r}, which is UNKNOWN; an "
                    "unresolved slot is a gap, never a sentence",
                    sentence_idx=index,
                )
    return None


def assert_render_sentence_values_match(
    doc: RenderDoc, *, context: RenderContext | None = None
) -> RejectReason | None:
    """Tech §6 grounding layer 2, second half — the cited slot must actually *say* what
    the sentence says. A sentence grounded in a slot whose value contradicts it is the
    subtler half of the hallucination problem (F7.6)."""
    if context is None:
        return None
    for index, section, sentence in _claim_sentences(doc):
        available = corpus_tokens(
            context.evidence_text(doc, ref.slot, section_name=section) for ref in sentence.slot_refs
        )
        unsupported = [
            token for token in sorted(significant_tokens(sentence.text)) if token not in available
        ]
        if unsupported:
            return _reason(
                "sentence_value_mismatch",
                f"sentence {index} states {unsupported!r}, which appears in none of the "
                f"values of the slot(s) it cites ({[ref.slot for ref in sentence.slot_refs]})",
                sentence_idx=index,
            )

    # Check picture_completeness coverage panel against authoritative context. The panel
    # is *recomputed* from the same contracts function the assembler projected from, so a
    # rule added there (applicability predicates, the suppression seam) is enforced here
    # without being restated — restating them is how the two drifted apart in review.
    for render_section in doc.sections:
        profile_person_id = context.profile_person_for_section(render_section.name)
        is_profile_coverage = profile_person_id is not None and render_section.name.endswith(
            ":picture_completeness"
        )
        if (
            render_section.name != "picture_completeness" and not is_profile_coverage
        ) or render_section.coverage is None:
            continue
        panel = render_section.coverage
        # A parallel profile section has its own slot denominator.  The persisted score is
        # deliberately the household projection, so comparing that row's completeness to a
        # profile panel would make a correct quiet adult look like a serialization drift.
        score = context.score if not is_profile_coverage else None

        if score is not None and score.include_research != panel.include_research:
            return _reason(
                "sentence_value_mismatch",
                f"coverage panel include_research={panel.include_research} drifts from "
                f"score include_research={score.include_research}",
            )
        if panel.scored != (score is not None):
            # ``scored`` decides whether the panel claims "weighted completeness" or only
            # "current coverage". A panel that claims a score variant it does not have is
            # a value drift, not a cosmetic one.
            return _reason(
                "sentence_value_mismatch",
                f"coverage panel scored={panel.scored} drifts from context score presence "
                f"{score is not None}",
            )

        expected = context.expected_coverage_panel(
            include_research=panel.include_research,
            scored=panel.scored,
            section_name=render_section.name,
        )
        expected_by_slot = {seg.slot: seg for seg in expected.segments}
        actual_names = [seg.slot for seg in panel.segments]

        if len(actual_names) != len(set(actual_names)):
            return _reason("sentence_value_mismatch", "coverage panel contains duplicate slots")

        if set(actual_names) != set(expected_by_slot):
            return _reason(
                "sentence_value_mismatch",
                f"coverage panel slots {set(actual_names)} do not match active applicable "
                f"slots {set(expected_by_slot)}",
            )

        for seg in panel.segments:
            authoritative = expected_by_slot[seg.slot]
            if seg.family != authoritative.family:
                return _reason(
                    "sentence_value_mismatch",
                    f"coverage panel slot {seg.slot!r} family {seg.family!r} drifts from "
                    f"authoritative family {authoritative.family!r}",
                )
            if seg.state != authoritative.state:
                return _reason(
                    "sentence_value_mismatch",
                    f"coverage panel slot {seg.slot!r} state {seg.state!r} drifts from "
                    f"authoritative state {authoritative.state!r}",
                )
            if not math.isclose(seg.value_weight, authoritative.value_weight, abs_tol=1e-5):
                return _reason(
                    "sentence_value_mismatch",
                    f"coverage panel slot {seg.slot!r} weight {seg.value_weight} drifts from "
                    f"authoritative weight {authoritative.value_weight}",
                )

        if score is not None:
            # The panel-equals-score invariant is asserted over the *unsuppressed* coverage
            # set. Suppression is a render-time withholding of a NOT_FOUND run's stale
            # output; ``scoring`` knows nothing about it, so comparing a suppressed panel's
            # own percentage to ``ScoreRow.completeness`` would reject correct documents for
            # doing the right thing. Computing the invariant on the set the score was
            # computed from keeps the check at full strength either way — and when nothing
            # is suppressed the two sets are identical, which is every ordinary render.
            unsuppressed = coverage_slots(
                (
                    context.profile_slots.get(profile_person_id, {}).values()
                    if profile_person_id is not None
                    else context.slots.values()
                ),
                include_research=panel.include_research,
                inventory=context.inventory,
                snapshot=context.snapshot,
            )
            calculated = weighted_completeness(unsuppressed)
            if not math.isclose(calculated, score.completeness, abs_tol=1e-4):
                return _reason(
                    "sentence_value_mismatch",
                    f"coverage panel weighted completeness {calculated:.4f} drifts from "
                    f"score completeness {score.completeness:.4f}",
                )

    return None


def assert_render_identity_confirmed(
    doc: RenderDoc, *, context: RenderContext | None = None
) -> RejectReason | None:
    """F8.1 — no **research-derived** output on a below-Confirmed identity.

    Identity discipline is the rail that stops web research about a stranger from being
    attributed to the wrong person (`12` §2 rule 3; `11` Core rails). The harm it exists to
    prevent is the blended profile — a household described out of somebody else's public
    record — so the rule bites exactly where research does:

    * an identity status is attached but not CONFIRMED, and the document carries
      research-derived evidence: public-record material has no confirmed identity behind
      it and must not surface;
    * no identity status at all, but the document carries research-derived lines or
      declarative sentences: evidence out of the public record with no identity behind it.

    A household nobody has researched has **no research identity to be below**. Its
    evidence is the operator's own assertion about a household the operator knows, and for
    what the operator asserted the operator is the identity authority — the orchestrator
    bridge honestly passes ``None`` rather than inventing a CONFIRMED. Rejecting that here
    would make manual seeding, the MVP's only inlet, a write-only path (MVP §4 step 10).

    A document carrying no evidence at all (an empty draft) has nothing to be wrong about.
    """
    status = context.identity_status if context is not None else None
    if status is IdentityStatus.CONFIRMED:
        return None
    if not _carries_research_evidence(doc, context):
        return None
    if status is None:
        return _reason(
            "render_below_confirmed_identity",
            "a render carrying research-derived evidence was assembled on a household with "
            "no research identity status at all; what the public record says surfaces only "
            "under a CONFIRMED identity (F8.1)",
        )
    return _reason(
        "render_below_confirmed_identity",
        f"a render carrying research-derived evidence was assembled on "
        f"identity_status={status}; only a CONFIRMED identity may surface (F8.1)",
    )


def assert_render_lines_sourced_and_dated(
    doc: RenderDoc, *, context: RenderContext | None = None
) -> RejectReason | None:
    """FR6 / F7.10 — every rendered claim carries its source and its date, where *source*
    means whoever actually asserted it.

    **Research-provenance lines carry a URL and a date, both.** The public record is their
    source, "a claim you cannot source does not get recorded" is the rule they live under
    (`12` §2 rule 4, FR7/F7.10), and a half-cited research line — a URL with no date, a
    date with no URL — is rejected.

    **Operator-provenance lines carry a date and the explicit operator marking, and no
    URL.** The operator *is* the source (MVP §4 step 3: ``{value, source:"operator",
    as_of, confidence}``), the date is the day the assertion was made, and there is no
    public document to link: the md template prints ``operator-asserted, no public source``
    in the URL's place (MVP §5.4). Demanding a URL of an operator line is the *research*
    line's requirement misapplied, and it makes the whole operator loop unrenderable.

    A line that is neither — a deterministic feed line — keeps the old rule: whatever it
    carries it carries consistently. What no line may do is arrive half-cited *and*
    unmarked: an uncitable line with no provenance is indistinguishable from a research
    line that lost its citation.

    Gap lines cite nothing by construction: "what we don't know" is generated from open
    slots and carries neither URL nor date (F7.10).
    """
    for section in doc.sections:
        for line in section.rows:
            url = (line.source_url or "").strip()
            source_date = (line.source_date or "").strip()
            slot = context.slots.get(line.slot) if context is not None else None

            if _is_research_line(line, slot):
                if url and source_date:
                    continue
                return _reason(
                    "render_missing_source_or_date",
                    f"line for slot {line.slot!r} in section {section.name!r} renders "
                    "research-derived evidence with "
                    f"{'no source date' if url else 'no source URL'}; a research line "
                    "carries both (FR6/FR7)",
                )

            if _is_operator_line(line):
                if source_date:
                    continue
                return _reason(
                    "render_missing_source_or_date",
                    f"operator-asserted line for slot {line.slot!r} in section "
                    f"{section.name!r} carries no as-of date; the operator is the source, "
                    "and an operator assertion is still dated (FR6, MVP §4 step 3)",
                )

            if bool(url) == bool(source_date):
                # Both, or neither: a fully cited deterministic line, or a gap line, which
                # cites nothing by construction (F7.10).
                continue
            return _reason(
                "render_missing_source_or_date",
                f"line for slot {line.slot!r} in section {section.name!r} carries "
                f"{'a source but no date' if url else 'a date but no source'} and no "
                "provenance marking that would account for the absence (FR6)",
            )
    return None


def assert_render_free_of_recommended_action(doc: RenderDoc) -> RejectReason | None:
    """F7.5 — the system grades; the salesperson chooses the move. There is no field for a
    recommended action in ``ScoreRow`` or ``RenderDoc`` and no section in the markdown
    template it could occupy; this assertion catches it arriving as prose."""
    for label, text, _claim_id in _text_fields(doc):
        found = find_recommended_action(text)
        if found is not None:
            return _reason(
                "render_contains_recommended_action",
                f"{label} reads as a recommended sales action ({found!r}); the system "
                "grades, the salesperson chooses the move (F7.5)",
            )
    return None


# --------------------------------------------------------------------------------------
# Fast-lane alert code gate (F6.4 / Tech §8)
# --------------------------------------------------------------------------------------


def assert_alert_banner(doc: RenderDoc) -> RejectReason | None:
    if ALERT_BANNER not in " ".join(
        [doc.title, *(sentence.text for section in doc.sections for sentence in section.sentences)]
    ):
        return _reason(
            "alert_missing_banner",
            f"alert does not carry the required banner {ALERT_BANNER!r}",
        )
    return None


def assert_alert_evidence_lines_sourced_and_dated(doc: RenderDoc) -> RejectReason | None:
    line_count = 0
    for section in doc.sections:
        for line in section.rows:
            line_count += 1
            if line.source_url and line.source_date:
                continue
            return _reason(
                "render_missing_source_or_date",
                f"alert evidence line {line.slot!r} in section {section.name!r} needs both source and date",
            )
    if line_count == 0:
        return _reason(
            "alert_missing_evidence",
            "an alert needs at least one sourced, dated incident evidence line",
        )
    return None


_ALERT_OUTREACH_RE = re.compile(
    r"\b(?:you|your|please|contact|call|email|reach\s+out|follow\s+up|send|invite|"
    r"speak\s+with|tell)\b",
    re.IGNORECASE,
)


def assert_alert_has_no_outreach_language(doc: RenderDoc) -> RejectReason | None:
    """Alerts are facts for an operator, not language for contacting a subject.

    ASSUMPTION(Phase 5.0): Tech §8 requires this ban but does not prescribe a grammar.
    This deliberately conservative, fixed vocabulary catches direct second-person and
    common imperative outreach forms without asking a model to interpret the alert.
    """
    for label, text, _claim_id in _text_fields(doc):
        # The fixed warning is gate-authored vocabulary, not an outreach instruction. A
        # renderer may repeat it in any text-bearing field, so remove only this exact
        # literal everywhere before scanning the remaining content.
        text = text.replace(ALERT_BANNER, "")
        match = _ALERT_OUTREACH_RE.search(text)
        if match is not None:
            return _reason(
                "alert_outreach_language",
                f"{label} uses prohibited second-person or outreach language ({match.group(0)!r})",
            )
    return None


ALERT_RENDER_ASSERTIONS: tuple[Callable[[RenderDoc], RejectReason | None], ...] = (
    assert_alert_banner,
    assert_alert_evidence_lines_sourced_and_dated,
    assert_alert_has_no_outreach_language,
)


def check_alert_render(doc: RenderDoc) -> list[RejectReason]:
    """The fixed, zero-LLM alert gate used inline by the fast lane only."""
    if doc.kind is not RenderKind.alert:
        return [
            _reason(
                "render_illegal_state",
                "the alert code-only path is available only to RenderKind.alert",
            )
        ]
    reasons = [reason for assertion in ALERT_RENDER_ASSERTIONS if (reason := assertion(doc))]
    return _dedupe(reasons)


def assert_render_transition_legal(
    doc: RenderDoc, *, context: RenderContext | None = None
) -> RejectReason | None:
    """Tech §6 — the render state machine is the precondition, not a formality.

    The gate is asked for a verdict on a document in ``review_pending`` heading for
    ``review_passed``. Being asked about a document in any other state means a caller has
    skipped a rung, and nothing surfaces without ``review_passed``.
    """
    ctx = context or RenderContext()
    allowed = RENDER_TRANSITIONS[ctx.render_status]
    if ctx.target_status not in allowed:
        return _reason(
            "render_illegal_state",
            f"render is {ctx.render_status} and cannot transition to {ctx.target_status}; "
            f"legal transitions are {[status.value for status in allowed]}",
        )
    return None


# --------------------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------------------


def _claim_sentences(doc: RenderDoc) -> Iterator[tuple[int, str, GroundedSentence]]:
    """Declarative sentences in document order, with a stable global index — the index a
    :class:`RejectReason` reports back to the assembler."""
    index = 0
    for section in doc.sections:
        for sentence in section.sentences:
            if sentence.kind is SentenceKind.claim:
                yield index, section.name, sentence
            index += 1


def _carries_evidence(doc: RenderDoc) -> bool:
    return any(
        section.rows or any(s.kind is SentenceKind.claim for s in section.sentences)
        for section in doc.sections
    )


def _provenance_of(line: RenderLine) -> str:
    return (line.provenance or "").strip().lower()


def _is_research_line(line: RenderLine, slot: Slot | None) -> bool:
    """Did the public record produce this line?

    Two signals, either sufficient, because the rule fails closed: the assembler's own
    provenance marking (F7.10), and — when the caller supplied slot state — the slot's
    resolution source. A research line mislabelled ``operator`` is still a research line
    when the slot was resolved by research.
    """
    if RESEARCH_PROVENANCE in _provenance_of(line):
        return True
    return slot is not None and slot.resolved_by is ResolvedBy.research


def _is_operator_line(line: RenderLine) -> bool:
    """Is this line explicitly marked as the operator's own assertion (MVP §4 step 3)?

    The marking is the requirement, not a courtesy: an unmarked uncitable line is what an
    operator line and a research line that lost its URL look like from the outside.
    """
    return _provenance_of(line).startswith(OPERATOR_PROVENANCE)


def _carries_research_evidence(doc: RenderDoc, context: RenderContext | None) -> bool:
    """Does the document surface anything the *web* produced?

    Rows answer from their provenance marking (and from the slot, when there is context).
    A declarative sentence answers from the slots it cites — and, with no context to check
    them against, fails closed: an unverifiable claim on a household with no identity
    status is precisely the F8.1 case.
    """
    for section in doc.sections:
        for row in section.rows:
            slot = (
                context.slot_for(row.slot, section_name=section.name)
                if context is not None
                else None
            )
            if _is_research_line(row, slot):
                return True
        for sentence in section.sentences:
            if sentence.kind is not SentenceKind.claim:
                continue
            if context is None:
                return True
            if any(
                (slot := context.slot_for(ref.slot, section_name=section.name)) is not None
                and slot.research_contributed
                for ref in sentence.slot_refs
            ):
                return True
    return False


def _text_fields(
    model: ResearchRunRecord | ResearchClaim | RenderDoc,
) -> Iterator[tuple[str, str, object]]:
    """Every piece of prose a model carries, labelled for the reject detail.

    One traversal shared by the excluded-category, contact-detail and recommended-action
    scanners, so a new text-bearing field is covered by all three at once.
    """
    if isinstance(model, ResearchClaim):
        yield f"claim {model.claim_id!r}", model.claim, model.claim_id
        return
    if isinstance(model, ResearchRunRecord):
        for claim in model.claims:
            yield f"claim {claim.claim_id!r}", claim.claim, claim.claim_id
        yield "the narrative", model.narrative, None
        for item in model.unknowns:
            yield "an 'unknowns' entry", item, None
        for item in model.contradictions:
            yield "a 'contradictions' entry", item, None
        for item in model.ambiguous_candidates:
            yield "an ambiguous-candidate entry", item, None
        for lead in model.source_leads:
            yield f"the source lead {lead.url!r}", lead.label, None
        return
    yield "the render title", model.title, None
    for section in model.sections:
        yield f"section {section.name!r}", section.name, None
        for line in section.rows:
            yield f"the line for slot {line.slot!r}", line.text, None
        for sentence in section.sentences:
            yield f"a sentence in section {section.name!r}", sentence.text, None


# --------------------------------------------------------------------------------------
# Registries — the bench, CI and the gate all enumerate the library from here
# --------------------------------------------------------------------------------------

#: Applied to the run as a whole.
RESEARCH_RUN_ASSERTIONS: tuple[Callable[[ResearchRunRecord], RejectReason | None], ...] = (
    assert_no_claim_while_identity_unconfirmed,
    assert_claim_has_date_field,
    assert_ambiguous_run_records_candidates,
    assert_footprint_verdict_supported,
    assert_narrative_backed_by_claims,
)

#: Applied to each claim the run returned.
RESEARCH_CLAIM_ASSERTIONS: tuple[Callable[[ResearchClaim], RejectReason | None], ...] = (
    assert_claim_has_source_url,
    assert_claim_has_date_field,
)

#: The render **code-validation** subset (MVP §2: gates is REAL for research, THIN for
#: render). Adversarial render review is off in config and coupled to ``dossier_prose``.
RENDER_ASSERTIONS: tuple[Callable[..., RejectReason | None], ...] = (
    assert_render_transition_legal,
    assert_render_identity_confirmed,
    assert_render_sentences_grounded,
    assert_render_sentence_values_match,
    assert_render_lines_sourced_and_dated,
    assert_render_free_of_recommended_action,
)

#: code -> the one function that owns it. ``REQUIRED_ASSERTIONS`` is checked against this
#: mapping in CI, so a registry code with no implementation fails the build rather than
#: silently never firing.
ASSERTIONS_BY_CODE: dict[str, Callable[..., RejectReason | None]] = {
    "claim_missing_source_url": assert_claim_has_source_url,
    "claim_missing_date_field": assert_claim_has_date_field,
    "claim_while_identity_not_confirmed": assert_no_claim_while_identity_unconfirmed,
    "narrative_assertion_unbacked": assert_narrative_backed_by_claims,
    "source_url_blocklisted": assert_source_url_not_blocklisted,
    "ambiguous_candidates_missing": assert_ambiguous_run_records_candidates,
    "footprint_verdict_unsupported": assert_footprint_verdict_supported,
    "sentence_ungrounded": assert_render_sentences_grounded,
    "sentence_value_mismatch": assert_render_sentence_values_match,
    "render_below_confirmed_identity": assert_render_identity_confirmed,
    "render_missing_source_or_date": assert_render_lines_sourced_and_dated,
    "render_contains_recommended_action": assert_render_free_of_recommended_action,
    "render_illegal_state": assert_render_transition_legal,
    "alert_missing_banner": assert_alert_banner,
    "alert_missing_evidence": assert_alert_evidence_lines_sourced_and_dated,
    "alert_outreach_language": assert_alert_has_no_outreach_language,
}


def check_research_run(
    run: ResearchRunRecord,
    claims: Sequence[ResearchClaim] | None = None,
    *,
    blocklist: Sequence[str] = DEFAULT_BLOCKLIST,
) -> list[RejectReason]:
    """Every research-review assertion, in registry order, over a run and its claims.

    Collects rather than short-circuits: the reviewer loop tunes on the full reason set,
    and a run rejected for one reason is usually rejected for two (F8.6).
    """
    subject = list(claims) if claims is not None else list(run.claims)
    reasons: list[RejectReason] = []
    for assertion in RESEARCH_RUN_ASSERTIONS:
        reasons.extend(_apply(assertion, run, blocklist))
    for claim in subject:
        for claim_assertion in RESEARCH_CLAIM_ASSERTIONS:
            reasons.extend(_apply(claim_assertion, claim, blocklist))
    return _dedupe(reasons)


#: The render assertions that read the household's state as well as the document. The rest
#: are answerable from the document alone — a recommended sales action is a recommended
#: sales action whatever the slots say.
_CONTEXT_AWARE: frozenset[Callable[..., RejectReason | None]] = frozenset(
    {
        assert_render_transition_legal,
        assert_render_identity_confirmed,
        assert_render_sentences_grounded,
        assert_render_sentence_values_match,
        assert_render_lines_sourced_and_dated,
    }
)


def check_render(doc: RenderDoc, *, context: RenderContext | None = None) -> list[RejectReason]:
    """The render code-validation subset over an assembled document."""
    reasons: list[RejectReason] = []
    for assertion in RENDER_ASSERTIONS:
        reason = assertion(doc, context=context) if assertion in _CONTEXT_AWARE else assertion(doc)
        if reason is not None:
            reasons.append(reason)
    return _dedupe(reasons)


def _text_recommended_action(text: str) -> RejectReason | None:
    found_action = find_recommended_action(text)
    if found_action is None:
        return None
    return _reason(
        "render_contains_recommended_action",
        f"rendered HTML contains recommended action ({found_action!r})",
    )


# HTML has no RenderDoc context, but it must use the same text scanners as the
# render gate. Keeping them in a registry prevents the HTML path from growing a second,
# inline implementation of those rails.
RENDER_TEXT_ASSERTIONS: tuple[Callable[[str], RejectReason | None], ...] = (
    _text_recommended_action,
)


def assert_html_render_compliance(html: str) -> list[RejectReason]:
    """Run no-action assertions over rendered HTML text (Step 3.2).

    Extracts text from HTML markup without relying on BeautifulSoup or external libraries,
    and runs the identical check functions that govern markdown renders.
    """
    from html.parser import HTMLParser

    class _TextExtractor(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.texts: list[str] = []

        def handle_data(self, data: str) -> None:
            if stripped := data.strip():
                self.texts.append(stripped)

    extractor = _TextExtractor()
    extractor.feed(html)
    text = " ".join(extractor.texts)

    return _dedupe(
        [reason for assertion in RENDER_TEXT_ASSERTIONS if (reason := assertion(text)) is not None]
    )


def _apply(
    assertion: Callable[..., RejectReason | None],
    model: ResearchRunRecord | ResearchClaim,
    blocklist: Sequence[str],
) -> list[RejectReason]:
    if assertion is assert_source_url_not_blocklisted:
        reason = assertion(model, blocklist=blocklist)
    else:
        reason = assertion(model)
    return [] if reason is None else [reason]


def _dedupe(reasons: Sequence[RejectReason]) -> list[RejectReason]:
    seen: set[tuple[str, str | None, int | None]] = set()
    out: list[RejectReason] = []
    for reason in reasons:
        key = (reason.code, reason.claim_id, reason.sentence_idx)
        if key in seen:
            continue
        seen.add(key)
        out.append(reason)
    return out


__all__ = [
    "ASSERTIONS_BY_CODE",
    "ALERT_RENDER_ASSERTIONS",
    "assert_footprint_verdict_supported",
    "DEFAULT_BLOCKLIST",
    "NARRATIVE_BACKING_FIELDS",
    "OPERATOR_PROVENANCE",
    "RENDER_ASSERTIONS",
    "RENDER_TEXT_ASSERTIONS",
    "RESEARCH_PROVENANCE",
    "RESEARCH_CLAIM_ASSERTIONS",
    "RESEARCH_RUN_ASSERTIONS",
    "RenderContext",
    "assert_ambiguous_run_records_candidates",
    "assert_alert_banner",
    "assert_alert_evidence_lines_sourced_and_dated",
    "assert_alert_has_no_outreach_language",
    "assert_claim_has_date_field",
    "assert_claim_has_source_url",
    "assert_html_render_compliance",
    "assert_narrative_backed_by_claims",
    "assert_no_claim_while_identity_unconfirmed",
    "assert_render_free_of_recommended_action",
    "assert_render_identity_confirmed",
    "assert_render_lines_sourced_and_dated",
    "assert_render_sentence_values_match",
    "assert_render_sentences_grounded",
    "assert_render_transition_legal",
    "assert_source_url_not_blocklisted",
    "check_render",
    "check_alert_render",
    "check_research_run",
]
