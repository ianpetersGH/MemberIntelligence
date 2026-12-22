"""The frozen fixture cohort for #596 (missing-aware six-dimension scoring).

Epic #614, issue #596, slice S0. This module is deliberately inert: it builds
:class:`~mip_contracts.domain.HouseholdSnapshot` values from the same primitives
``examples.py`` uses (slots, entry, graph — never the S1 assessment engine, which does
not exist on this branch), so it can be frozen *before* any engine enrichment and stay
byte-stable underneath both the legacy engine and, later, the six-dimension engine.

Every row exists to distinguish one state the missing-aware engine must tell apart —
"missing" from "poor" from "not applicable" — never to hit a particular score. See
``COHORT_INTENT`` for what each row proves. Rows are consumed downstream by:

* S1 (assessment engine core) — behavioural fixtures for the new engine.
* S4 (digest lanes) — lane-boundary fixtures.
* S5 (before/after rank-change report) — the "before" is this module's row set scored by
  the legacy engine (``sixdim_cohort_legacy.json``, this slice); the "after" replays the
  same rows through the six-dimension engine once S1 lands.
* #519 (render fixtures) and #622 (comparison fixtures) — reused as-is.

Nothing outside ``mip_scoring.fixtures`` and ``scripts/assessment_rank_report.py`` (S5)
may import this module (enforced by
``test_sixdim_cohort_legacy_snapshot.py::test_cohort_is_not_imported_outside_its_own_package_or_the_s5_script``).
"""

from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.domain import (
    EntryContext,
    Fact,
    GraphSummary,
    HouseholdSnapshot,
    Person,
    Slot,
    TieEvidence,
    TieSummary,
)
from mip_contracts.enums import (
    DateStatus,
    EntryKind,
    PersonKind,
    ResolvedBy,
    Sensitivity,
    SlotState,
    SourceKind,
    TieKind,
)
from mip_contracts.ids import FactId, HouseholdId, PersonId
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

#: A fixed clock, exactly like ``examples.py`` — this cohort must be byte-stable under
#: the legacy engine (no wall-clock read, no randomness) so the golden file never drifts
#: for a reason other than a real engine change.
AT = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)

_D = ResolvedBy.deterministic
_R = ResolvedBy.research

_ENGAGEMENT_SLOTS = ("visit_frequency", "pass_or_ticket_tier", "ancillary_spend_level")
_CAPACITY_SLOTS = (
    "capacity_band",
    "liquidity_event",
    "exec_or_founder_role",
    "philanthropic_capacity",
)


def _slots(
    household: HouseholdId,
    resolutions: dict[str, tuple[SlotState, ResolvedBy]],
    *,
    fact_ref_by_slot: dict[str, FactId] | None = None,
    person_id: PersonId | None = None,
) -> list[Slot]:
    """The full inventory, UNKNOWN by default, with the named slots resolved.

    Mirrors ``examples.py::_slots`` exactly (same validation, same defaulting) so a
    reviewer diffing the two modules sees no behavioural drift — only the addition of an
    optional ``fact_ref``/``person_id`` for the joint-instrument row.
    """
    unknown = set(resolutions) - {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}
    if unknown:
        raise ValueError(f"unknown slot(s) in fixture: {sorted(unknown)}")
    fact_refs = fact_ref_by_slot or {}
    out: list[Slot] = []
    for spec in DEFAULT_SLOT_INVENTORY:
        state, resolved_by = resolutions.get(spec.slot_name, (SlotState.UNKNOWN, _D))
        resolved = state is not SlotState.UNKNOWN
        out.append(
            Slot(
                household_id=household,
                person_id=person_id,
                slot_name=spec.slot_name,
                family=spec.family,
                state=state,
                value_weight=spec.value_weight,
                fact_ref=fact_refs.get(spec.slot_name) if resolved else None,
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
    entry: EntryContext | None,
    graph: GraphSummary | None = None,
    attributes: dict[str, object] | None = None,
    people: list[Person] | None = None,
    slots: list[Slot] | None = None,
    facts: list[Fact] | None = None,
) -> HouseholdSnapshot:
    hh = HouseholdId(household)
    return HouseholdSnapshot(
        household_id=hh,
        label=label,
        people=people
        or [
            Person(
                person_id=PersonId(f"{hh}-p1"),
                household_id=hh,
                full_name=label,
                kind=PersonKind.candidate,
                age_band="40s",
            )
        ],
        slots=slots if slots is not None else _slots(hh, resolutions),
        facts=facts or [],
        graph=graph or GraphSummary(),
        entry=entry,
        attributes=attributes or {},
    )


def _default_entry(kind: EntryKind = EntryKind.manual_seed) -> EntryContext:
    return EntryContext(
        kind=kind,
        strength=0.5,
        surfaced_by="Fixture cohort row (#596 S0)",
        fired_at=AT,
    )


# ----------------------------------------------------------------------------------------
# A-derived rows — the household from ``examples.EXAMPLE_A``, mutated one axis at a time.
# ----------------------------------------------------------------------------------------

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

_A_ENTRY = EntryContext(
    kind=EntryKind.season_pass,
    strength=0.7,
    surfaced_by="Three family season passes on one household",
    fired_at=AT,
)

A_FULL = _snapshot(
    "hh-596-a-full",
    "A Full (Westchester Family)",
    resolutions=_A_RESOLUTIONS,
    entry=_A_ENTRY,
)

A_CAPACITY_UNKNOWN = _snapshot(
    "hh-596-a-capacity-unknown",
    "A Capacity Unknown",
    # A_full has two resolved capacity-family slots (capacity_band, exec_or_founder_role);
    # both must go UNKNOWN for capacity_norm to hit 0.0 and trip the capacity floor —
    # dropping only capacity_band still leaves exec_or_founder_role carrying the family.
    resolutions={k: v for k, v in _A_RESOLUTIONS.items() if k not in _CAPACITY_SLOTS},
    entry=_A_ENTRY,
)

A_ENGAGEMENT_UNKNOWN = _snapshot(
    "hh-596-a-engagement-unknown",
    "A Engagement Unknown",
    resolutions={k: v for k, v in _A_RESOLUTIONS.items() if k not in _ENGAGEMENT_SLOTS},
    entry=_A_ENTRY,
)

# Same slot shape as A_ENGAGEMENT_UNKNOWN (engagement left UNKNOWN, nothing observed yet);
# the only difference is the attribute the S1 legacy adapter reads to tell "not observed"
# apart from "no first-party producer configured for this household" (recommended default
# #5 in 596 §3.2). No engine on this branch reads this attribute yet — it is inert here.
A_ENGAGEMENT_UNAVAILABLE = _snapshot(
    "hh-596-a-engagement-unavailable",
    "A Engagement Unavailable",
    resolutions={k: v for k, v in _A_RESOLUTIONS.items() if k not in _ENGAGEMENT_SLOTS},
    entry=_A_ENTRY,
    attributes={"engagement_producer": "unavailable"},
)

A_ENGAGEMENT_CONFIRMED_LOW = _snapshot(
    "hh-596-a-engagement-confirmed-low",
    "A Engagement Confirmed Low",
    resolutions={
        **{k: v for k, v in _A_RESOLUTIONS.items() if k not in _ENGAGEMENT_SLOTS},
        **{name: (SlotState.CONTRADICTED, _D) for name in _ENGAGEMENT_SLOTS},
    },
    entry=_A_ENTRY,
)

INBOUND_LEAD_READY = _snapshot(
    "hh-596-inbound-lead-ready",
    "Inbound Lead Ready",
    resolutions=_A_RESOLUTIONS,
    entry=EntryContext(
        kind=EntryKind.inbound_lead,
        strength=0.9,
        surfaced_by="Household submitted a membership inquiry form",
        fired_at=AT,
    ),
)

# ----------------------------------------------------------------------------------------
# Capacity-only variants — fresh seeds, isolating the capacity dimension's state machine.
# ----------------------------------------------------------------------------------------

CAPACITY_CONFIRMED_LOW = _snapshot(
    "hh-596-capacity-confirmed-low",
    "Capacity Confirmed Low",
    resolutions={"capacity_band": (SlotState.CONTRADICTED, _D)},
    entry=_default_entry(),
)

CAPACITY_CONFLICTING = _snapshot(
    "hh-596-capacity-conflicting",
    "Capacity Conflicting",
    resolutions={
        "capacity_band": (SlotState.CONFIRMED, _D),
        "liquidity_event": (SlotState.CONTRADICTED, _R),
    },
    entry=_default_entry(),
)

# ----------------------------------------------------------------------------------------
# Sparse-positive rows — one CONFIRMED slot, nothing else. Proves the engine cannot award
# a full/perfect score off a single lit-up signal (the "no sparse perfect score" subject).
# ----------------------------------------------------------------------------------------

SPARSE_POSITIVE_REGIONAL = _snapshot(
    "hh-596-sparse-positive-regional",
    "Sparse Positive Regional",
    resolutions={"regional_property_tie": (SlotState.CONFIRMED, _D)},
    entry=_default_entry(),
)

SPARSE_POSITIVE_CAPACITY_ONLY = _snapshot(
    "hh-596-sparse-positive-capacity-only",
    "Sparse Positive Capacity Only",
    resolutions={"capacity_band": (SlotState.CONFIRMED, _D)},
    entry=_default_entry(),
)

# ----------------------------------------------------------------------------------------
# All-unknown — a fresh seed with nothing resolved and no entry. The floor case: every
# dimension must read "unknown", never zero-as-negative.
# ----------------------------------------------------------------------------------------

ALL_UNKNOWN = _snapshot(
    "hh-596-all-unknown",
    "All Unknown (Fresh Seed)",
    resolutions={},
    entry=None,
)

# ----------------------------------------------------------------------------------------
# B / D / C — the worked examples, renamed into the cohort namespace so S5's report has a
# consistent row set without importing ``examples`` directly (Reachability, S0 §done-when).
# ----------------------------------------------------------------------------------------

B_ABSENT_READS = _snapshot(
    "hh-596-b-absent-reads",
    "B Absent Reads (Rich Tourist)",
    resolutions={
        "capacity_band": (SlotState.CONFIRMED, _D),
        "liquidity_event": (SlotState.CONFIRMED, _R),
        "pass_or_ticket_tier": (SlotState.CONFIRMED, _D),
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

_D_RESOLUTIONS: dict[str, tuple[SlotState, ResolvedBy]] = {
    "capacity_band": (SlotState.CONFIRMED, _D),
    "regional_property_tie": (SlotState.CONFIRMED, _D),
    "second_home_owner": (SlotState.CONFIRMED, _D),
}

_D_ENTRY = EntryContext(
    kind=EntryKind.territorial,
    strength=0.6,
    surfaced_by="Qualifying deed recorded in the territory",
    fired_at=AT,
    territorial_ceiling_armed=True,
)

D_TERRITORIAL = _snapshot(
    "hh-596-d-territorial",
    "D Territorial (Entity Purchase)",
    resolutions=_D_RESOLUTIONS,
    entry=_D_ENTRY,
)

D_CROSSED = D_TERRITORIAL.model_copy(
    update={
        "entry": D_TERRITORIAL.entry.model_copy(  # type: ignore[union-attr]
            update={"crossed_into_behavioral": True}
        )
    }
)

C_CONFIRMED_TIE = _snapshot(
    "hh-596-c-confirmed-tie",
    "C Confirmed Tie (Connected Neighbour)",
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
            evidence=TieEvidence(co_scans=24, days=12, seasons=2),
        ),
        tie_count=3,
    ),
)

# ----------------------------------------------------------------------------------------
# possible_path_only — no detected graph tie; only a soft, unconfirmed path weight on the
# household attributes (never a slot, never a score input for the legacy engine — it
# proves the six-dimension engine's member_relationships dimension distinguishes "a
# possible, unconfirmed path exists" from "no tie" once it reads this attribute).
# ----------------------------------------------------------------------------------------

POSSIBLE_PATH_ONLY = _snapshot(
    "hh-596-possible-path-only",
    "Possible Path Only",
    resolutions={"capacity_band": (SlotState.CONFIRMED, _D)},
    entry=_default_entry(),
    attributes={"possible_path_weight": 0.6},
)

# ----------------------------------------------------------------------------------------
# publicity_only — only public_profile_prominence CONFIRMED, at "prominent". The slot
# contract (mip_contracts.slots) does not carry a band value on the Slot row itself (only
# state); the band choice is recorded as an attribute for the S1 adapter to read, the same
# pattern as ``engagement_producer`` and ``possible_path_weight`` above. Recorded as a
# decision in docs/decisions/LOG.md.
# ----------------------------------------------------------------------------------------

PUBLICITY_ONLY = _snapshot(
    "hh-596-publicity-only",
    "Publicity Only",
    resolutions={"public_profile_prominence": (SlotState.CONFIRMED, _D)},
    entry=_default_entry(),
    attributes={"public_profile_band": "prominent"},
)

# ----------------------------------------------------------------------------------------
# joint_instrument_two_adults — two adults on one household whose capacity evidence
# traces to a single underlying fact (one event, shared ``fact_ref``), for S3's household
# roll-up dedup test (ADR-0023: the roll-up must not double-count one instrument credited
# to two people). The contract's only shared key available at this layer is
# ``Slot.fact_ref``; S1's ``DimensionMeasurement.contributing_event_keys`` is derived from
# it once the legacy adapter exists. Recorded as a decision in docs/decisions/LOG.md.
# ----------------------------------------------------------------------------------------

_JOINT_HOUSEHOLD = HouseholdId("hh-596-joint-instrument-two-adults")
_JOINT_FACT_ID = FactId("fact-596-joint-liquidity-event")
_JOINT_PERSON_1 = PersonId(f"{_JOINT_HOUSEHOLD}-p1")
_JOINT_PERSON_2 = PersonId(f"{_JOINT_HOUSEHOLD}-p2")

_JOINT_FACT = Fact(
    fact_id=_JOINT_FACT_ID,
    household_id=_JOINT_HOUSEHOLD,
    person_id=None,
    category="capacity",
    sensitivity=Sensitivity.none,
    body={"event_key": "evt-596-joint-liquidity-1", "description": "Joint liquidity event"},
    source_kind=SourceKind.person_research,
    source_url="https://example.invalid/joint-liquidity-event",
    confidence=0.7,
    source_date=AT.date(),
    date_status=DateStatus.dated,
    created_by="fixtures.sixdim_cohort",
    valid_from=AT,
    retrieved_at=AT,
)

_JOINT_PEOPLE = [
    Person(
        person_id=_JOINT_PERSON_1,
        household_id=_JOINT_HOUSEHOLD,
        full_name="Joint Instrument Adult One",
        kind=PersonKind.candidate,
        age_band="50s",
    ),
    Person(
        person_id=_JOINT_PERSON_2,
        household_id=_JOINT_HOUSEHOLD,
        full_name="Joint Instrument Adult Two",
        kind=PersonKind.candidate,
        age_band="50s",
    ),
]


def _joint_slots() -> list[Slot]:
    """One CONFIRMED ``capacity_band`` slot per adult, both pointing at the same fact —
    the shared-event shape S3 must roll up to one credited instrument, not two."""
    slots = _slots(
        _JOINT_HOUSEHOLD,
        {"capacity_band": (SlotState.CONFIRMED, _D)},
        fact_ref_by_slot={"capacity_band": _JOINT_FACT_ID},
        person_id=_JOINT_PERSON_1,
    )
    second = _slots(
        _JOINT_HOUSEHOLD,
        {"capacity_band": (SlotState.CONFIRMED, _D)},
        fact_ref_by_slot={"capacity_band": _JOINT_FACT_ID},
        person_id=_JOINT_PERSON_2,
    )
    # Only the shared capacity_band row is duplicated per person; the rest of the
    # inventory (still UNKNOWN, household-addressed) comes from the first pass only.
    unknown_rest = [s for s in slots if s.slot_name != "capacity_band"]
    confirmed_pair = [s for s in slots + second if s.slot_name == "capacity_band"]
    return unknown_rest + confirmed_pair


JOINT_INSTRUMENT_TWO_ADULTS = _snapshot(
    "hh-596-joint-instrument-two-adults",
    "Joint Instrument, Two Adults",
    resolutions={},
    entry=_default_entry(),
    people=_JOINT_PEOPLE,
    slots=_joint_slots(),
    facts=[_JOINT_FACT],
)


#: The cohort: name -> snapshot. Keys are the stable identifiers every downstream slice
#: (S1, S4, S5, #519, #622) and this slice's golden file address rows by.
SIXDIM_COHORT: dict[str, HouseholdSnapshot] = {
    "A_full": A_FULL,
    "A_capacity_unknown": A_CAPACITY_UNKNOWN,
    "A_engagement_unknown": A_ENGAGEMENT_UNKNOWN,
    "A_engagement_unavailable": A_ENGAGEMENT_UNAVAILABLE,
    "A_engagement_confirmed_low": A_ENGAGEMENT_CONFIRMED_LOW,
    "capacity_confirmed_low": CAPACITY_CONFIRMED_LOW,
    "capacity_conflicting": CAPACITY_CONFLICTING,
    "sparse_positive_regional": SPARSE_POSITIVE_REGIONAL,
    "sparse_positive_capacity_only": SPARSE_POSITIVE_CAPACITY_ONLY,
    "all_unknown": ALL_UNKNOWN,
    "B_absent_reads": B_ABSENT_READS,
    "D_territorial": D_TERRITORIAL,
    "D_crossed": D_CROSSED,
    "C_confirmed_tie": C_CONFIRMED_TIE,
    "possible_path_only": POSSIBLE_PATH_ONLY,
    "inbound_lead_ready": INBOUND_LEAD_READY,
    "joint_instrument_two_adults": JOINT_INSTRUMENT_TWO_ADULTS,
    "publicity_only": PUBLICITY_ONLY,
}

#: What each row proves — one line, plain language, no numbers (numbers are tuning; see
#: ``examples.py``'s own warning). Consumed by S5's report as row annotations.
COHORT_INTENT: dict[str, str] = {
    "A_full": "Baseline: A's full slot set, unchanged from examples.EXAMPLE_A.",
    "A_capacity_unknown": (
        "The 96.7->0 regression subject: capacity_band UNKNOWN with everything else "
        "identical to A_full. Missing capacity must read as 'unknown', not as a floor "
        "breach that zeroes the household."
    ),
    "A_engagement_unknown": (
        "Engagement slots UNKNOWN (never observed yet) with everything else identical "
        "to A_full. Distinguishes 'not observed' from A_engagement_unavailable's "
        "'no producer configured'."
    ),
    "A_engagement_unavailable": (
        "Same slot shape as A_engagement_unknown; attributes['engagement_producer']="
        "'unavailable' marks 'no first-party producer configured for this household', "
        "which the six-dimension engine must render as unavailable, not unknown."
    ),
    "A_engagement_confirmed_low": (
        "Engagement slots CONTRADICTED (observed disengagement), not merely UNKNOWN. "
        "The engine must tell 'confirmed absent behaviour' apart from 'never checked'."
    ),
    "capacity_confirmed_low": (
        "A fresh household with only capacity_band CONTRADICTED. Isolates the "
        "single-CONTRADICTED-slot capacity state from the conflicting-evidence state below."
    ),
    "capacity_conflicting": (
        "One capacity slot CONFIRMED, one CONTRADICTED (capacity_band vs. liquidity_event). "
        "The dimension must read as genuinely conflicting, not average out silently."
    ),
    "sparse_positive_regional": (
        "Only regional_property_tie CONFIRMED, nothing else resolved. One lit-up signal "
        "must not manufacture a full picture."
    ),
    "sparse_positive_capacity_only": (
        "Only capacity_band CONFIRMED. The 'no sparse perfect score' subject: a single "
        "confirmed capacity slot alone must not score as a complete, top-tier household."
    ),
    "all_unknown": (
        "Fresh seed, nothing resolved, no entry. The floor: every dimension must read "
        "'unknown', never zero-as-negative, and the household must not be discarded."
    ),
    "B_absent_reads": (
        "examples.EXAMPLE_B, renamed into the cohort. ABSENT reads from sources known "
        "complete — 'checked and not there', distinguishable from UNKNOWN."
    ),
    "D_territorial": (
        "examples.EXAMPLE_D. High capacity, thin first-party picture, territorial "
        "ceiling armed — must not be buried by a blended score."
    ),
    "D_crossed": (
        "D_territorial with crossed_into_behavioral=True. Same evidence, ceiling "
        "cleared — the score must not move, only the ceiling."
    ),
    "C_confirmed_tie": (
        "examples.EXAMPLE_C. A confirmed member tie on top of A's evidence: the top of "
        "the digest, with a referral route."
    ),
    "possible_path_only": (
        "No detected graph tie; only a soft, unconfirmed path weight on attributes. "
        "member_relationships must distinguish 'a possible path exists, unconfirmed' "
        "from both 'confirmed tie' and 'no tie / unknown'."
    ),
    "inbound_lead_ready": (
        "A's slot set with EntryKind.inbound_lead. buying_readiness must read "
        "active_consideration from the entry alone, independent of the other five "
        "dimensions."
    ),
    "joint_instrument_two_adults": (
        "Two adults on one household, one capacity slot each, both pointing at the same "
        "underlying fact (shared fact_ref / event). The household roll-up (ADR-0023) "
        "must credit this once, not twice, when S3 lands."
    ),
    "publicity_only": (
        "Only public_profile_prominence CONFIRMED at the 'prominent' band. Isolates a "
        "single affinity signal with no capacity, engagement, or relationship evidence "
        "at all."
    ),
}

__all__ = [
    "AT",
    "COHORT_INTENT",
    "SIXDIM_COHORT",
]
