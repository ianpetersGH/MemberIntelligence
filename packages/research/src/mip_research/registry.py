"""The call-site registry — one contract, four call sites (Core, Architecture B.8).

The MVP wired R2 and only R2; Phase 2 step 2.8 made R1 real, Phase 4.3 opened R3's
generate-only entity-hypothesis lane, and Phase 4.5 opened R4 for the watch sweep.

R1 and R2 differ in what they are *for*, not in how carefully they are handled. R1 is
bounded to a search or three and answers "is there a footprint, and where", and its verdict
routes Stage-2/3 dollars (F3.9). It goes through the same review gate, under the same
reviewer discipline (F8.2b), and it never cuts a record: ``none_found`` steers spend toward
identity and property appends, and is never a negative signal (FR2, FR8).

The historical footprint-only panel predicate remains for cached MVP callers; Phase 4.4's
complete trigger and executable fan-out live in :mod:`mip_research.panel`.
"""

from __future__ import annotations

from dataclasses import dataclass

from mip_contracts.config import AppConfig
from mip_contracts.enums import CallSite, FootprintVerdict, IdentityStatus, TaskKind
from mip_contracts.errors import NotInMVP
from mip_contracts.research import ResearchRunRecord


@dataclass(frozen=True)
class CallSiteSpec:
    """One rung of the capability: what it asks, how deep, and whether it is wired."""

    call_site: CallSite
    task: TaskKind
    question: str
    depth: str
    in_mvp: bool
    arrives_at: str | None = None


CALL_SITE_REGISTRY: dict[CallSite, CallSiteSpec] = {
    CallSite.R1: CallSiteSpec(
        call_site=CallSite.R1,
        task=TaskKind.research_r1,
        question="Is there a public footprint here at all, and where does it live?",
        depth="1–3 searches, no dossier; routes Stage-2/3 spend rather than cutting records",
        in_mvp=True,
    ),
    CallSite.R2: CallSiteSpec(
        call_site=CallSite.R2,
        task=TaskKind.research_r2,
        question="The full `12` pass — career, capacity, regional, affiliation, "
        "life-stage, public profile.",
        depth="bounded agentic run, cited JSON, frontier chain with fallback",
        in_mvp=True,
    ),
    CallSite.R3: CallSiteSpec(
        call_site=CallSite.R3,
        task=TaskKind.research_r3,
        question="Name-semantics leads on LLC/trust grantees — generate only, never confirm.",
        depth="small; a hypothesis has no evidentiary weight and never writes a fact",
        in_mvp=True,
    ),
    CallSite.R4: CallSiteSpec(
        call_site=CallSite.R4,
        task=TaskKind.research_r4,
        question="Anything new on this known person, against their folio anchors?",
        depth="small, recurring; identity pre-CONFIRMED, so anchor drift is the risk",
        in_mvp=True,
    ),
}

#: The call sites this build actually executes.
MVP_CALL_SITES: tuple[CallSite, ...] = tuple(
    spec.call_site for spec in CALL_SITE_REGISTRY.values() if spec.in_mvp
)


def require(call_site: CallSite) -> CallSiteSpec:
    """Return the spec, or refuse loudly for a call site this build does not wire."""
    if call_site is CallSite.RETRIEVAL:
        raise NotInMVP(
            "research call site RETRIEVAL",
            "the retrieval promotion bridge (never ResearchPass)",
        )
    spec = CALL_SITE_REGISTRY[call_site]
    if not spec.in_mvp:
        raise NotInMVP(f"research call site {call_site.value}", spec.arrives_at)
    return spec


def should_fan_out(run: ResearchRunRecord, config: AppConfig) -> bool:
    """The panel policy (F3.16), stated in code even though the MVP never enables it.

    Fires only on a **completeness** condition — a thin or none-found footprint — and
    **never** on ``AMBIGUOUS``: F3.12's short-circuit would discard everything a panel
    returned anyway, and the household is waiting for an anchor, not for more opinions.
    """
    if run.identity_status is IdentityStatus.AMBIGUOUS:
        return False
    if not config.research.panel_enabled:
        return False
    return run.footprint_verdict in {FootprintVerdict.thin, FootprintVerdict.none_found}


__all__ = [
    "CALL_SITE_REGISTRY",
    "MVP_CALL_SITES",
    "CallSiteSpec",
    "require",
    "should_fan_out",
]
