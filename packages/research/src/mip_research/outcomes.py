"""The identity-outcome state machine (FR9, F3.12, F3.13) — pure, and therefore testable.

Four outcomes, and the whole point of this module is that the middle two are **never
conflated**:

===============  ==========================  =========================================
Outcome          Household afterwards        Why
===============  ==========================  =========================================
CONFIRMED        gate → mapper → slots       the only path by which research moves a score
AMBIGUOUS        parked, candidates kept     two real people match; more models would only
                                             add confidence, never anchors (F3.16)
NOT_FOUND        **in normal rotation**      "hard to find online" is not evidence; parking
                                             here is the never-ABSENT failure in a hat
refused/exhausted ``research_exhausted``     operational, never a finding about the person
===============  ==========================  =========================================

Consumers branch on ``outcome`` **before** ``identity_status``: a refused run carries a
NOT_FOUND-shaped payload because the `12` §4 schema offers no other value, and reading it
as a finding would re-import the never-ABSENT failure through the back door.
"""

from __future__ import annotations

from dataclasses import dataclass

from mip_contracts.domain import ResearchFlags
from mip_contracts.enums import IdentityStatus, RunOutcome
from mip_contracts.research import ResearchRunRecord

#: Outcomes that are operational rather than evidential (F3.13).
NON_EVIDENTIAL_OUTCOMES: frozenset[RunOutcome] = frozenset(
    {RunOutcome.refused, RunOutcome.exhausted, RunOutcome.error}
)


@dataclass(frozen=True)
class OutcomeDecision:
    """What a run's identity outcome means for the household."""

    #: May the mapper run at all? Only ever true for a CONFIRMED, gate-passed run.
    evidential: bool
    #: Parked pending a disambiguating anchor (F3.12). AMBIGUOUS only.
    parked: bool
    #: Still eligible for the normal rotation. NOT_FOUND stays true — deliberately.
    in_rotation: bool
    flags: ResearchFlags
    #: The reason code the dossier and the score row read back (F4.6). One of the
    #: ``research_*`` entries in the frozen reason-code registry.
    reason_code: str | None
    note: str


def decide(run: ResearchRunRecord, previous: ResearchFlags | None = None) -> OutcomeDecision:
    """Map a persisted run onto its household consequences."""
    prior = previous or ResearchFlags()

    if run.outcome in NON_EVIDENTIAL_OUTCOMES:
        return OutcomeDecision(
            evidential=False,
            parked=False,
            in_rotation=True,
            flags=prior.model_copy(update={"research_exhausted": True, "last_run_id": run.run_id}),
            reason_code="research_exhausted",
            note=(
                "Every tier of the routing chain declined or could not answer. Slots stay "
                "UNKNOWN; this is completeness information, not evidence (F3.13)."
            ),
        )

    if run.identity_status is IdentityStatus.AMBIGUOUS:
        return OutcomeDecision(
            evidential=False,
            parked=True,
            in_rotation=False,
            flags=prior.model_copy(
                update={"research_blocked_ambiguous": True, "last_run_id": run.run_id}
            ),
            reason_code="research_blocked_ambiguous",
            note=(
                "Two or more real people plausibly match the seed. Zero facts, zero slots, "
                "candidate identities retained; parked pending a disambiguating anchor — a "
                "municipality, an employer hint, a spouse name or a street address (F3.12, "
                "ADR-0029)."
            ),
        )

    if run.identity_status is IdentityStatus.NOT_FOUND:
        return OutcomeDecision(
            evidential=False,
            parked=False,
            #: No flag and no parking. A household is never parked for being private.
            in_rotation=True,
            flags=prior.model_copy(update={"last_run_id": run.run_id}),
            reason_code="research_absent_run",
            note=(
                "No public footprint was located. Zero facts, completeness lowered, no "
                "flag — the household stays in normal rotation (F3.12). This is a "
                "statement about the public web, not about the household."
            ),
        )

    return OutcomeDecision(
        evidential=True,
        parked=False,
        in_rotation=True,
        # A CONFIRMED run clears both flags: the park exists to wait for exactly this
        # (D.5 — anchor arrives, re-run resolves, normal ladder resumes).
        flags=prior.model_copy(
            update={
                "research_blocked_ambiguous": False,
                "research_exhausted": False,
                "last_run_id": run.run_id,
            }
        ),
        reason_code=("research_truncated" if run.outcome is RunOutcome.truncated else None),
        note=(
            "Identity confirmed. Claims go to the review gate; only gate-passed claims "
            "reach the mapper (F8.2a)."
            + (
                " The run hit its ceiling and returned what it had; truncation lowers "
                "completeness and says so in 'what we don't know' (F3.14, F7.10)."
                if run.outcome is RunOutcome.truncated
                else ""
            )
        ),
    )


__all__ = ["NON_EVIDENTIAL_OUTCOMES", "OutcomeDecision", "decide"]
