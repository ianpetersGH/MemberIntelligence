"""Legacy slot inventory -> six-dimension measurements (#596 S1, #601 contract).

This adapter exists so the six-dimension engine is usable **today**, on the data the MVP
actually has: fifteen four-state slots, an entry context, a graph summary and the research
flags.  #618's producers emit the same :class:`~mip_contracts.assessment.DimensionMeasurement`
type from richer evidence; when a snapshot already carries measurements this module is not
called at all.  Everything it emits is stamped ``kind=provisional_heuristic`` so no
consumer can mistake a slot-derived band for a fitted measurement.

The one rule the whole module is built around: **a slot that was never resolved produces a
measurement in an unknown state, never a zero value.**  ``unknown`` is excluded from the
opportunity mean upstream, so absence of evidence cannot read as poor opportunity (#596
S01).  ``unavailable`` says something different and is emitted deliberately: the club has
no connected source for this dimension, so the gap is the system's, not the household's.

The module is pure: no clock, no I/O, no randomness.  ``as_of`` is copied from the slots
that already carry it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from types import MappingProxyType

from mip_contracts.assessment import (
    DEFAULT_PROVISIONAL_WEIGHTS,
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    MeasurementKind,
    ProvisionalWeights,
    ReadinessState,
)
from mip_contracts.config import AppConfig
from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.enums import EntryKind, SlotState
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

from .evidence import EvidenceView, SlotView, build_evidence, saturate
from .params import DEFAULT_PARAMS, EngineParams

PRODUCER = "mip_scoring.legacy_measurements"
PRODUCER_VERSION = "1.0.0"

#: Which of the fifteen MVP slots speaks to which of the six dimensions.  The mapping is
#: total: every slot appears exactly once, so no slot silently stops counting.  It is a
#: *reading* of the inventory, not a re-weighting of it — the within-dimension arithmetic
#: still uses each slot's own ``value_weight``.
DIMENSION_SLOTS: Mapping[AssessmentDimension, tuple[str, ...]] = MappingProxyType(
    {
        AssessmentDimension.capacity: (
            "capacity_band",
            "liquidity_event",
            "exec_or_founder_role",
            "philanthropic_capacity",
        ),
        AssessmentDimension.engagement: (
            "visit_frequency",
            "pass_or_ticket_tier",
            "ancillary_spend_level",
        ),
        AssessmentDimension.use_case_fit: (
            "household_has_children",
            "recent_life_milestone",
            "club_or_membership_affiliation",
            "public_profile_prominence",
        ),
        AssessmentDimension.regional_attachment: (
            "regional_property_tie",
            "second_home_owner",
            "relocation_signal",
        ),
        AssessmentDimension.member_relationships: ("member_social_tie",),
        AssessmentDimension.buying_readiness: (),
    }
)

#: A slot whose measurement is carried for *context* and never scored.  A quiet public
#: footprint is a statement about the web, not about the household, so it is published as
#: a measurement (the dossier still shows it) and excluded from the mean upstream by the
#: #601 context-only rule, which keys on this producer suffix.
CONTEXT_ONLY_SLOTS: frozenset[str] = frozenset({"public_profile_prominence"})

#: Entry kinds that are themselves first-party engagement evidence.  With no connected
#: engagement feed these are the only observable engagement the club has, so they read as
#: a thin positive rather than as "no source" (#596 S05: the optionality buyer stays
#: reachable, and a missing engagement feed never blocks a household).
ENGAGEMENT_ENTRY_KINDS: frozenset[EntryKind] = frozenset(
    {
        EntryKind.season_pass,
        EntryKind.premium_ticket,
        EntryKind.lodging,
        EntryKind.tied_passholder,
    }
)

#: A confirmed direct tie to a member sits in the upper half of the relationship scale and
#: its normalised weight places it inside that half; an unconfirmed introduction path is
#: capped by the weight set (0.40 by default) and so can never reach it.  The band is what
#: makes "a detected tie only ever boosts, an undetected tie is neutral" (F4.4) survive the
#: move from a multiplicative boost to a stated dimension weight (#596 S08).
CONFIRMED_TIE_FLOOR = 0.5

#: Within-dimension saturation constant.  ``k=1.0``: the second confirmation in a dimension
#: is worth less than the first, exactly as it is inside a signal family.
DIMENSION_SATURATION_K = 1.0

_CONTRADICTED_VALUE = 0.1
_ABSENT_LIKELY_VALUE = 0.2
_CONTRADICTED_CONFIDENCE = 0.6
_ABSENT_LIKELY_CONFIDENCE = 0.4
_ENTRY_CONFIDENCE = 0.25
_UNITS = "saturated_slot_weight"
_DENOMINATOR = "legacy_slot_inventory"


def _producer(suffix: str) -> str:
    return f"{PRODUCER}.{suffix}"


def _primary_person(snapshot: HouseholdSnapshot) -> PersonId | None:
    """The candidate a person-scoped measurement is attributed to.

    Relationship measurements cannot be household-joint under the #601 contract: a tie is
    one person's tie.  A household with no profiled adult therefore has no candidate to
    carry one, and the dimension stays ``unknown`` — neutral — rather than being attached
    to the wrong person.  Claim-to-slot discipline outranks completeness here.
    """
    if not snapshot.people:
        return None
    return sorted((person.person_id for person in snapshot.people), key=str)[0]


def _row(
    *,
    dimension: AssessmentDimension,
    household_id: HouseholdId,
    state: AvailabilityState,
    value: float | None,
    confidence: float,
    suffix: str,
    attribution: Attribution = Attribution.household_joint,
    person_id: PersonId | None = None,
    readiness_state: ReadinessState | None = None,
    as_of: datetime | None = None,
) -> DimensionMeasurement:
    return DimensionMeasurement(
        dimension=dimension,
        person_id=person_id,
        household_id=household_id,
        state=state,
        value=value,
        units=_UNITS,
        denominator=_DENOMINATOR,
        as_of=as_of,
        confidence=confidence,
        attribution=attribution,
        kind=MeasurementKind.provisional_heuristic,
        producer=_producer(suffix),
        producer_version=PRODUCER_VERSION,
        readiness_state=readiness_state,
    )


def _latest_as_of(views: Sequence[SlotView]) -> datetime | None:
    stamps = [view.slot.as_of for view in views if view.slot.as_of is not None]
    return max(stamps) if stamps else None


def _slot_state(
    views: Sequence[SlotView],
    params: EngineParams,
) -> tuple[AvailabilityState, float | None, float]:
    """The §3.2 item 5 state table, over the resolved slots of one dimension.

    Returns ``(state, value, confidence)``.  Note what is *not* here: there is no branch
    that turns "nothing resolved" into a numeric zero.
    """
    confirmed = [view for view in views if view.state is SlotState.CONFIRMED]
    contradicted = [view for view in views if view.state is SlotState.CONTRADICTED]
    absent_likely = [
        view
        for view in views
        if view.state is SlotState.ABSENT and params.presence_was_likely(view.name)
    ]
    if confirmed:
        mass = sum(view.slot.value_weight for view in confirmed)
        value = min(1.0, max(0.0, saturate(mass, DIMENSION_SATURATION_K)))
        confidence = value
        if contradicted:
            # Both a confirming and a disconfirming read: say so.  #601 shrinks the value
            # for the conflict; the state carries the disagreement into the explanation.
            return AvailabilityState.conflicting, value, confidence
        return AvailabilityState.observed, value, confidence
    if contradicted:
        return AvailabilityState.confirmed_low, _CONTRADICTED_VALUE, _CONTRADICTED_CONFIDENCE
    if absent_likely:
        # Checked against a source known complete, and genuinely not there.  Low, but
        # assessed — B's honesty depends on this being distinguishable from "not checked".
        return AvailabilityState.confirmed_low, _ABSENT_LIKELY_VALUE, _ABSENT_LIKELY_CONFIDENCE
    return AvailabilityState.unknown, None, 0.0


def _engagement_rows(
    snapshot: HouseholdSnapshot,
    views: Sequence[SlotView],
    params: EngineParams,
    *,
    first_party_configured: bool,
) -> list[DimensionMeasurement]:
    state, value, confidence = _slot_state(views, params)
    if state is not AvailabilityState.unknown:
        return [
            _row(
                dimension=AssessmentDimension.engagement,
                household_id=snapshot.household_id,
                state=state,
                value=value,
                confidence=confidence,
                suffix="engagement_slots",
                as_of=_latest_as_of(views),
            )
        ]
    entry = snapshot.entry
    if entry is not None and entry.kind in ENGAGEMENT_ENTRY_KINDS:
        return [
            _row(
                dimension=AssessmentDimension.engagement,
                household_id=snapshot.household_id,
                state=AvailabilityState.sparse_positive,
                value=min(1.0, max(0.0, entry.strength)),
                confidence=_ENTRY_CONFIDENCE,
                suffix="engagement_entry",
            )
        ]
    if not first_party_configured:
        # No connected engagement feed: the club cannot see this, so the dimension is
        # unavailable rather than unknown.  Both are excluded from the mean; the
        # difference is whose gap it is, and the dossier says which.
        return [
            _row(
                dimension=AssessmentDimension.engagement,
                household_id=snapshot.household_id,
                state=AvailabilityState.unavailable,
                value=None,
                confidence=0.0,
                suffix="engagement_unavailable",
            )
        ]
    return [
        _row(
            dimension=AssessmentDimension.engagement,
            household_id=snapshot.household_id,
            state=AvailabilityState.unknown,
            value=None,
            confidence=0.0,
            suffix="engagement_slots",
        )
    ]


def _relationship_rows(
    snapshot: HouseholdSnapshot,
    views: Sequence[SlotView],
    params: EngineParams,
    weights: ProvisionalWeights,
) -> list[DimensionMeasurement]:
    person_id = _primary_person(snapshot)
    tie = snapshot.graph.strongest_tie
    if person_id is None or (tie is None and not views):
        return [
            _row(
                dimension=AssessmentDimension.member_relationships,
                household_id=snapshot.household_id,
                state=AvailabilityState.unknown,
                value=None,
                confidence=0.0,
                suffix="relationships",
            )
        ]
    rows: list[DimensionMeasurement] = []
    if tie is not None:
        rows.append(
            _row(
                dimension=AssessmentDimension.member_relationships,
                household_id=snapshot.household_id,
                state=AvailabilityState.observed,
                value=min(
                    1.0,
                    CONFIRMED_TIE_FLOOR + (1.0 - CONFIRMED_TIE_FLOOR) * tie.normalized_weight,
                ),
                confidence=tie.normalized_weight,
                suffix="graph_tie",
                attribution=Attribution.confirmed_direct,
                person_id=person_id,
            )
        )
    state, value, confidence = _slot_state(views, params)
    if state in {AvailabilityState.observed, AvailabilityState.conflicting} and value is not None:
        # A slot says a tie is plausible; the graph has not confirmed one.  That is an
        # introduction path, not a relationship, and the weight set caps it accordingly.
        rows.append(
            _row(
                dimension=AssessmentDimension.member_relationships,
                household_id=snapshot.household_id,
                state=AvailabilityState.sparse_positive,
                value=min(weights.possible_path_max, value),
                confidence=confidence,
                suffix="member_tie_slot",
                attribution=Attribution.possible_path,
                person_id=person_id,
                as_of=_latest_as_of(views),
            )
        )
    if not rows:
        rows.append(
            _row(
                dimension=AssessmentDimension.member_relationships,
                household_id=snapshot.household_id,
                state=AvailabilityState.unknown,
                value=None,
                confidence=0.0,
                suffix="relationships",
            )
        )
    return rows


def _readiness_rows(
    snapshot: HouseholdSnapshot,
    *,
    pipeline_configured: bool,
) -> list[DimensionMeasurement]:
    rows: list[DimensionMeasurement] = []
    entry = snapshot.entry
    if entry is None:
        rows.append(
            _row(
                dimension=AssessmentDimension.buying_readiness,
                household_id=snapshot.household_id,
                state=AvailabilityState.unknown,
                value=None,
                confidence=0.0,
                suffix="readiness_entry",
            )
        )
    else:
        readiness_state = {
            EntryKind.inbound_lead: ReadinessState.active_consideration,
            EntryKind.lapsed_reactivated: ReadinessState.signal,
        }.get(entry.kind, ReadinessState.none_observed)
        rows.append(
            _row(
                dimension=AssessmentDimension.buying_readiness,
                household_id=snapshot.household_id,
                state=AvailabilityState.observed,
                value=min(1.0, max(0.0, entry.strength)),
                confidence=_ENTRY_CONFIDENCE,
                suffix="readiness_entry",
                readiness_state=readiness_state,
            )
        )
    if not pipeline_configured:
        # No membership-pipeline feed is connected, so "already in the pipeline" is not
        # observable.  The entry-derived measurement above still runs; only this
        # sub-measure is unavailable.
        rows.append(
            _row(
                dimension=AssessmentDimension.buying_readiness,
                household_id=snapshot.household_id,
                state=AvailabilityState.unavailable,
                value=None,
                confidence=0.0,
                suffix="readiness_pipeline",
            )
        )
    return rows


def _context_only_rows(
    snapshot: HouseholdSnapshot,
    views: Sequence[SlotView],
    params: EngineParams,
) -> list[DimensionMeasurement]:
    rows: list[DimensionMeasurement] = []
    for view in views:
        state, value, confidence = _slot_state([view], params)
        if value is None:
            continue
        rows.append(
            _row(
                dimension=AssessmentDimension.use_case_fit,
                household_id=snapshot.household_id,
                state=state,
                value=value,
                confidence=confidence,
                suffix=f"{view.name}_slot",
                as_of=_latest_as_of([view]),
            )
        )
    return rows


def build_legacy_measurements(
    snapshot: HouseholdSnapshot,
    *,
    config: AppConfig | None = None,
    params: EngineParams = DEFAULT_PARAMS,
    weights: ProvisionalWeights = DEFAULT_PROVISIONAL_WEIGHTS,
    include_research: bool = True,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> tuple[DimensionMeasurement, ...]:
    """One provisional measurement set for ``snapshot``, from slots alone.

    ``include_research`` is honoured through :func:`~mip_scoring.evidence.build_evidence`,
    so the research-excluded variant sees exactly the slots it should.
    """
    settings = config or AppConfig()
    view: EvidenceView = build_evidence(
        snapshot,
        params,
        include_research=include_research,
        inventory=inventory,
    )
    by_name = {item.name: item for item in view.resolved}
    first_party_configured = bool(settings.first_party.rules)
    rows: list[DimensionMeasurement] = []

    for dimension, slot_names in DIMENSION_SLOTS.items():
        scored = [by_name[name] for name in slot_names if name in by_name]
        context = [item for item in scored if item.name in CONTEXT_ONLY_SLOTS]
        scored = [item for item in scored if item.name not in CONTEXT_ONLY_SLOTS]
        if dimension is AssessmentDimension.buying_readiness:
            rows.extend(_readiness_rows(snapshot, pipeline_configured=first_party_configured))
            continue
        if dimension is AssessmentDimension.engagement:
            rows.extend(
                _engagement_rows(
                    snapshot,
                    scored,
                    params,
                    first_party_configured=first_party_configured,
                )
            )
            continue
        if dimension is AssessmentDimension.member_relationships:
            rows.extend(_relationship_rows(snapshot, scored, params, weights))
            continue
        state, value, confidence = _slot_state(scored, params)
        rows.append(
            _row(
                dimension=dimension,
                household_id=snapshot.household_id,
                state=state,
                value=value,
                confidence=confidence,
                suffix=f"{dimension.value}_slots",
                as_of=_latest_as_of(scored),
            )
        )
        rows.extend(_context_only_rows(snapshot, context, params))
    return tuple(rows)


def group_by_candidate(
    measurements: Sequence[DimensionMeasurement],
) -> tuple[tuple[DimensionMeasurement, ...], ...]:
    """Split measurements into the per-person / joint groups #601's aggregate expects."""
    joint = tuple(row for row in measurements if row.attribution is Attribution.household_joint)
    people: dict[PersonId, list[DimensionMeasurement]] = {}
    for row in measurements:
        if row.attribution is Attribution.household_joint:
            continue
        if row.person_id is None:  # pragma: no cover - the contract forbids this shape
            raise ValueError("a non-joint measurement must name a person")
        people.setdefault(row.person_id, []).append(row)
    groups: list[tuple[DimensionMeasurement, ...]] = [
        tuple(rows) for _, rows in sorted(people.items(), key=lambda item: str(item[0]))
    ]
    if joint:
        groups.append(joint)
    return tuple(groups)


__all__ = [
    "CONFIRMED_TIE_FLOOR",
    "CONTEXT_ONLY_SLOTS",
    "DIMENSION_SATURATION_K",
    "DIMENSION_SLOTS",
    "ENGAGEMENT_ENTRY_KINDS",
    "PRODUCER",
    "PRODUCER_VERSION",
    "build_legacy_measurements",
    "group_by_candidate",
]
