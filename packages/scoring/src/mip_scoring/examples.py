"""Worked examples A–D (Functional §4) as snapshots — the canonical acceptance fixtures.

Architecture B.9 names these four the acceptance fixtures for this component, and the
Functional table is canonical across all three spec layers, so they ship *with* the engine
rather than hiding in a test file: step 9's bench and step 7's dossier read the same four.

The table records fit and outcome:

======  =============================  ================================================
Case    Profile                        Fit -> outcome
======  =============================  ================================================
**A**   4 mi away, ~$6M HH,            **74 -> A**
        3 family passes
**B**   ~$25M HH, CA, one day pass,    **37 -> C** (nearly 4x wealthier, correctly lower)
        no local ties
**C**   A + two doors from a member,   **100 -> top of digest + referral route**
        20+ persistent co-scans
**D**   $8M+ deed, trust-held,         **~40 -> C-Watch, ceiling armed; crosses into the
        zero first-party history       behavioural pool the day a linked person buys**
======  =============================  ================================================

The absolute numbers are tuning (MVP §4 AC); what these fixtures pin is the **ordering**
C > A > D > B and each case's quadrant. Two of the four are the point of the whole
construction: B is nearly four times wealthier than A and correctly scores lower, and D is
high-capacity with a thin picture and lands top-left rather than buried.

Note what the model deliberately cannot see: a slot carries a *state*, not a magnitude, so
"$25M" and "$6M" are the same CONFIRMED capacity read. B scores below A because its
evidence is narrow, not because the engine ranked two net worths.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from mip_contracts.domain import (
    EntryContext,
    GraphSummary,
    HouseholdSnapshot,
    Person,
    Slot,
    TieEvidence,
    TieSummary,
)
from mip_contracts.enums import EntryKind, PersonKind, ResolvedBy, SlotState, TieKind
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

#: A fixed clock: these fixtures must be byte-stable, like every other golden.
AT = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)

_D = ResolvedBy.deterministic
_R = ResolvedBy.research


def _slots(
    household: HouseholdId,
    resolutions: dict[str, tuple[SlotState, ResolvedBy]],
) -> list[Slot]:
    """The full inventory, UNKNOWN by default, with the named slots resolved.

    Every slot exists from record creation — a slot is never implicitly empty and never
    implicitly zero (F2.6, "the most likely bug in the whole system").
    """
    unknown = set(resolutions) - {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}
    if unknown:
        raise ValueError(f"unknown slot(s) in fixture: {sorted(unknown)}")
    out: list[Slot] = []
    for spec in DEFAULT_SLOT_INVENTORY:
        state, resolved_by = resolutions.get(spec.slot_name, (SlotState.UNKNOWN, _D))
        resolved = state is not SlotState.UNKNOWN
        out.append(
            Slot(
                household_id=household,
                slot_name=spec.slot_name,
                family=spec.family,
                state=state,
                value_weight=spec.value_weight,
                as_of=AT if resolved else None,
                resolved_by=resolved_by if resolved else None,
                research_contributed=resolved and resolved_by is _R,
            )
        )
    return out


def _snapshot(
    household: str,
    label: str,
    *,
    resolutions: dict[str, tuple[SlotState, ResolvedBy]],
    entry: EntryContext,
    graph: GraphSummary | None = None,
) -> HouseholdSnapshot:
    hh = HouseholdId(household)
    return HouseholdSnapshot(
        household_id=hh,
        label=label,
        people=[
            Person(
                person_id=PersonId(f"{hh}-p1"),
                household_id=hh,
                full_name=label,
                kind=PersonKind.candidate,
                age_band="40s",
            )
        ],
        slots=_slots(hh, resolutions),
        graph=graph or GraphSummary(),
        entry=entry,
    )


# --------------------------------------------------------------------------------------
# A · Westchester family — 4 mi away, ~$6M HH, 3 family passes
# --------------------------------------------------------------------------------------

_A_RESOLUTIONS: dict[str, tuple[SlotState, ResolvedBy]] = {
    "capacity_band": (SlotState.CONFIRMED, _D),
    "exec_or_founder_role": (SlotState.CONFIRMED, _R),
    "regional_property_tie": (SlotState.CONFIRMED, _D),
    "second_home_owner": (SlotState.CONFIRMED, _D),
    "visit_frequency": (SlotState.CONFIRMED, _D),
    "pass_or_ticket_tier": (SlotState.CONFIRMED, _D),
    "ancillary_spend_level": (SlotState.CONFIRMED, _D),
    "household_has_children": (SlotState.CONFIRMED, _D),
}

EXAMPLE_A = _snapshot(
    "hh-westchester-family",
    "Westchester Family",
    resolutions=_A_RESOLUTIONS,
    entry=EntryContext(
        kind=EntryKind.season_pass,
        strength=0.7,
        surfaced_by="Three family season passes on one household",
        fired_at=AT,
    ),
)


# --------------------------------------------------------------------------------------
# B · Rich tourist — ~$25M HH, CA, one day pass, no local ties
#
# The ABSENT reads are what make B honest: the county sources ARE complete for property,
# so "not there" is a finding rather than a gap. Everything else stays UNKNOWN.
# --------------------------------------------------------------------------------------

EXAMPLE_B = _snapshot(
    "hh-rich-tourist",
    "Rich Tourist Household",
    resolutions={
        "capacity_band": (SlotState.CONFIRMED, _D),
        "liquidity_event": (SlotState.CONFIRMED, _R),
        "pass_or_ticket_tier": (SlotState.CONFIRMED, _D),
        # Checked against sources known complete, and genuinely not there.
        "regional_property_tie": (SlotState.ABSENT, _D),
        "second_home_owner": (SlotState.ABSENT, _D),
        "household_has_children": (SlotState.ABSENT, _D),
        "club_or_membership_affiliation": (SlotState.ABSENT, _D),
    },
    entry=EntryContext(
        kind=EntryKind.premium_ticket,
        strength=0.4,
        surfaced_by="Single premium day ticket",
        fired_at=AT,
    ),
)


# --------------------------------------------------------------------------------------
# C · Connected neighbour — A, plus a detected member tie
# --------------------------------------------------------------------------------------

EXAMPLE_C = _snapshot(
    "hh-connected-neighbor",
    "Connected Neighbour Household",
    resolutions={**_A_RESOLUTIONS, "member_social_tie": (SlotState.CONFIRMED, _D)},
    entry=EntryContext(
        kind=EntryKind.copresence_tie,
        strength=0.8,
        surfaced_by="Persistent co-presence with a current member",
        fired_at=AT,
    ),
    graph=GraphSummary(
        strongest_tie=TieSummary(
            member_id=PersonId("member-0001"),
            kind=TieKind.copresence,
            normalized_weight=0.72,
            # Evidence counts only. The system never asserts a relationship type (F5.3).
            evidence=TieEvidence(co_scans=24, days=12, seasons=2),
        ),
        tie_count=3,
    ),
)


# --------------------------------------------------------------------------------------
# D · Entity purchase (territorial) — $8M+ deed, trust-held, zero first-party history
# --------------------------------------------------------------------------------------

_D_RESOLUTIONS: dict[str, tuple[SlotState, ResolvedBy]] = {
    "capacity_band": (SlotState.CONFIRMED, _D),
    "regional_property_tie": (SlotState.CONFIRMED, _D),
    "second_home_owner": (SlotState.CONFIRMED, _D),
}

EXAMPLE_D = _snapshot(
    "hh-entity-purchase",
    "Hemlock Ridge Holdings Household",
    resolutions=_D_RESOLUTIONS,
    entry=EntryContext(
        kind=EntryKind.territorial,
        strength=0.6,
        surfaced_by="Qualifying deed recorded in the territory",
        fired_at=AT,
        territorial_ceiling_armed=True,
    ),
)

#: D on the day a linked person buys a ticket: the same evidence, the ceiling condition
#: cleared by ``entry`` (Functional §2, Architecture D.2). Nothing in ``scoring`` changes.
EXAMPLE_D_CROSSED = EXAMPLE_D.model_copy(
    update={
        "entry": EXAMPLE_D.entry.model_copy(  # type: ignore[union-attr]
            update={"crossed_into_behavioral": True}
        )
    }
)


@dataclass(frozen=True)
class WorkedExample:
    key: str
    label: str
    snapshot: HouseholdSnapshot
    #: The Functional §4 table's fit, kept as documentation of intent. The tests assert
    #: ordering and quadrant, never these numbers — calibration is a step-9/10 job.
    canonical_fit: float


WORKED_EXAMPLES: dict[str, WorkedExample] = {
    "A": WorkedExample("A", "Westchester family", EXAMPLE_A, 74.0),
    "B": WorkedExample("B", "Rich tourist", EXAMPLE_B, 37.0),
    "C": WorkedExample("C", "Connected neighbour", EXAMPLE_C, 100.0),
    "D": WorkedExample("D", "Entity purchase (territorial)", EXAMPLE_D, 40.0),
}

#: The ordering the Functional table pins, best first.
CANONICAL_ORDER: tuple[str, ...] = ("C", "A", "D", "B")

__all__ = [
    "AT",
    "CANONICAL_ORDER",
    "EXAMPLE_A",
    "EXAMPLE_B",
    "EXAMPLE_C",
    "EXAMPLE_D",
    "EXAMPLE_D_CROSSED",
    "WORKED_EXAMPLES",
    "WorkedExample",
]
