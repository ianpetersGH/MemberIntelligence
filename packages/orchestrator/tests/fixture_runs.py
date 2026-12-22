"""The run fixtures the operator tools are tested against.

The important one is :func:`thornbury_run` — the case ``mip rereview`` exists for
(Phase 2 §3 step 2.10). Its shape is the one that actually happened:

* identity CONFIRMED, a full claim array, every claim sourced and dated;
* a narrative that names the subject as ``Phil (Philip W.) Thornbury`` while the claims and
  anchors spell the name without the middle initial;
* ``review_state='rejected'`` with ``narrative_assertion_unbacked``, because the pre-#13
  narrative-backing matcher extracted the bare token ``l`` and found it in no claim.

PR #13 fixed the matcher. Nothing could re-verdict the cached run, so sixteen claims sat in
the store unreachable behind a rejection that no longer reproduced, and the only route to
them was paying for the research again. That is the whole motivation, and the fixture holds
it so the recovery path cannot regress into "re-run it".

ADR-0026 Wave 3 adds :func:`prentiss_replay_run`. The original Prentiss database row no longer
survives in any retained dump or Docker volume, so this fixture deliberately does *not* claim
to recreate the whole packet. It carries the exact persisted rejection code and the exact
claim that triggered it, copied from the committed issue-166 hand-check. That is the smallest
honest replay of the retired category gate through the real ``mip rereview`` CLI path.
"""

from __future__ import annotations

from datetime import date

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    ReviewState,
    RunOutcome,
)
from mip_contracts.ids import ClaimId, HouseholdId, ModelRef, Money, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord

#: The narrative sentence that did it. The middle initial appears here and nowhere in the
#: claims — which is exactly the asymmetry the old matcher read as an invented assertion.
THORNBURY_NARRATIVE = (
    "Phil (Philip W.) Thornbury founded Halcyon Partners in 2019. "
    "He owns property in Alderbrook and sits on the Hilltop Foundation board."
)

#: What the gate said at the time, persisted on the run.
ORIGINAL_REJECTION = "narrative_assertion_unbacked"

#: The example Prentiss run was rejected solely because this public lineage claim contains
#: ``daughter``. ADR-0026 retired that category gate. The source text and URL are preserved in
#: the replayed run below.
PRENTISS_RUN_ID = RunId("run-2f6353104116-wave3-replay")
PRENTISS_ORIGINAL_REJECTION = "excluded_category_content"
PRENTISS_LINEAGE_CLAIM = (
    "The village almanac describes her as the daughter of retired postmaster Gideon "
    "Haldane and as a longtime keeper of the town clock."
)
PRENTISS_LINEAGE_SOURCE = "https://example.org/almanac/keepers"

#: Category, claim, source URL, and the slot the claim establishes (`12` §2 rule 8). The
#: slot is part of the fixture because it is part of a producer's output from 12-v1.1 on:
#: a category names a family and several slots accept the same one, so the mapper resolves
#: nothing from a category alone (F3.17).
_CLAIMS: tuple[tuple[ClaimCategory, str, str, str], ...] = (
    (
        ClaimCategory.career,
        "Philip Thornbury founded Halcyon Partners in 2019 and serves as managing partner.",
        "https://example.org/halcyon/leadership",
        "exec_or_founder_role",
    ),
    (
        ClaimCategory.regional,
        "Philip Thornbury owns a second home in Alderbrook, New York.",
        "https://example.org/alderbrook/news/thornbury",
        "second_home_owner",
    ),
    (
        ClaimCategory.affiliation,
        "Philip Thornbury sits on the Hilltop Foundation board.",
        "https://example.org/hilltop/board",
        "club_or_membership_affiliation",
    ),
    (
        ClaimCategory.public_profile,
        "Philip Thornbury is quoted regularly in regional business coverage.",
        "https://example.org/press/thornbury-profile",
        "public_profile_prominence",
    ),
)


def thornbury_claims(run_id: RunId) -> list[ResearchClaim]:
    return [
        ResearchClaim(
            claim_id=ClaimId(f"{run_id}-c{index}"),
            run_id=run_id,
            category=category,
            state=ResearchClaimState.CONFIRMED,
            claim=text,
            source_url=url,
            source_date=date(2026, 5, 12),
            date_status=DateStatus.dated,
            confidence=ClaimConfidence.high,
            anchors=["Philip Thornbury", "Halcyon Partners", "Alderbrook"],
            slot=slot,
        )
        for index, (category, text, url, slot) in enumerate(_CLAIMS, start=1)
    ]


def thornbury_run(
    household: HouseholdId,
    *,
    run_id: str = "run-thornbury-r2",
    review_state: ReviewState = ReviewState.rejected,
    reasons: tuple[str, ...] = (ORIGINAL_REJECTION,),
    narrative: str = THORNBURY_NARRATIVE,
    claims: list[ResearchClaim] | None = None,
) -> ResearchRunRecord:
    """A persisted run whose rejection no longer reproduces under today's gate."""
    rid = RunId(run_id)
    return ResearchRunRecord(
        run_id=rid,
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12.v1",
        model=ModelRef("anthropic/claude-opus-5"),
        gateway="openrouter",
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=["Alderbrook", "Halcyon Partners"],
        outcome=RunOutcome.completed,
        searches_used=6,
        tokens_in=8_000,
        tokens_out=2_400,
        cost=Money("1.53"),
        claims=thornbury_claims(rid) if claims is None else claims,
        claims_returned=len(_CLAIMS) if claims is None else len(claims),
        claims_mapped=0,
        review_state=review_state,
        review_reasons=list(reasons),
        cache_key=f"{household}:R2:12.v1:mvp:current",
        narrative=narrative,
    )


def prentiss_replay_run(household: HouseholdId) -> ResearchRunRecord:
    """The minimal committed extract of Prentiss's retired category-gate rejection.

    The lineage claim remains evidence but deliberately maps no household-children slot: it
    describes the researched adult's own ancestry, not whether the household has children.
    A successful rereview is therefore ``passed`` with one ordinary mapper quarantine, which
    proves the category word no longer rejects the run without weakening slot semantics.
    """
    claim = ResearchClaim(
        claim_id=ClaimId(f"{PRENTISS_RUN_ID}-c10"),
        run_id=PRENTISS_RUN_ID,
        category=ClaimCategory.family,
        state=ResearchClaimState.CONFIRMED,
        claim=PRENTISS_LINEAGE_CLAIM,
        source_url=PRENTISS_LINEAGE_SOURCE,
        source_date=date(2025, 12, 16),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.medium,
        anchors=["Beatrice Haldane", "Alfred Prentiss", "Gideon Haldane"],
    )
    return ResearchRunRecord(
        run_id=PRENTISS_RUN_ID,
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12-v1.3",
        model=ModelRef("anthropic/claude-opus-5"),
        gateway="openrouter",
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=[
            "name+spouse (Beatrice Haldane / Alfred Prentiss)",
            "name+geography (New York City)",
        ],
        outcome=RunOutcome.truncated,
        searches_used=9,
        tokens_in=252_282,
        tokens_out=13_220,
        cost=Money("1.6819"),
        claims=[claim],
        claims_returned=1,
        claims_mapped=0,
        review_state=ReviewState.rejected,
        review_reasons=[PRENTISS_ORIGINAL_REJECTION],
        cache_key=f"{household}:R2:12-v1.3:wave3-prentiss-replay",
        narrative=PRENTISS_LINEAGE_CLAIM,
    )


def unrecoverable_run(household: HouseholdId, *, run_id: str = "run-unsourced-r2"):
    """A rejection that still reproduces: a claim with no source URL.

    ``claim_missing_source_url`` is not a matcher subtlety, it is `12` §2 rule 4 — a claim
    you cannot source does not get recorded. No gate fix will ever make this one pass, which
    is why it is the fixture for "the rejection stands".
    """
    rid = RunId(run_id)
    claims = [
        ResearchClaim(
            claim_id=ClaimId(f"{rid}-c1"),
            run_id=rid,
            category=ClaimCategory.career,
            state=ResearchClaimState.CONFIRMED,
            claim="Philip Thornbury founded Halcyon Partners.",
            slot="exec_or_founder_role",
            source_url="",
            source_date=date(2026, 5, 12),
            date_status=DateStatus.dated,
            confidence=ClaimConfidence.medium,
        )
    ]
    return thornbury_run(
        household,
        run_id=run_id,
        reasons=("claim_missing_source_url",),
        narrative="",
        claims=claims,
    )


__all__ = [
    "PRENTISS_LINEAGE_CLAIM",
    "PRENTISS_ORIGINAL_REJECTION",
    "PRENTISS_RUN_ID",
    "THORNBURY_NARRATIVE",
    "ORIGINAL_REJECTION",
    "prentiss_replay_run",
    "thornbury_claims",
    "thornbury_run",
    "unrecoverable_run",
]
