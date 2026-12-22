"""The within-stage waterfall planner (F3.1, F3.5, Architecture B.7).

Four decisions, in this order:

1. **Field needs.** The needs are the household's *open applicable* slots — UNKNOWN, and
   applicable to this record. Nothing else is a need. A resolved slot is not re-bought, and
   an inapplicable slot is not a gap. This is where "UNKNOWN lowers C, never E" becomes an
   instruction rather than a sentiment: the planner spends on C.
2. **Coverage.** A connector is a candidate only if it ``provides`` at least one open need.
   The field vocabulary crossing this seam is slot names from the frozen inventory — Phase 2
   adds no slots, so a connector maps its own fields onto the existing fifteen and declares
   the mapping in its module docstring.
3. **Order.** Cheapest first, ties broken by expected completeness gain × current strength
   (:mod:`mip_enrichment.registry`).
4. **Stop at first confident hit.** A field leaves the need set the moment a connector
   answers it confidently. Later connectors are asked only for what is still open, which is
   what makes the second and third providers of a field a *fallback chain* rather than a
   corroboration budget.

:func:`plan` is the intent, before any spend — exposed for audit and backtest exactly as
Architecture C.4 says. It is the optimistic projection of the same walk
:mod:`mip_enrichment.service` executes: it claims each field for the cheapest connector
that provides it, because that is what happens when nothing misses. The pessimistic case
(a miss, an outage) is a *runtime* fact and shows up in the field log, not the plan.
"""

from __future__ import annotations

from dataclasses import dataclass

from mip_contracts.connectors import PlannedCall
from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.enums import CallSite, FootprintVerdict, SlotState
from mip_contracts.ids import HouseholdId, Money
from mip_contracts.research import SourceLead
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from mip_contracts.store import ResearchRunReader

from .registry import RegisteredConnector, may_run, order

#: Confidence at or above which a hit *stops* the waterfall for that field (F3.1). Below
#: it, the fact is still recorded — evidence accrues — but the field stays open to a better
#: source. A default, not a finding; it is a config setting on the stage.
CONFIDENT_HIT = 0.7

#: The strength floor a record with no confirmed evidence yet is credited with, so the
#: F3.5 product is never identically zero. A fresh seed has to be *reachable* by the
#: waterfall or the free tiers never run and H4 can never be tested.
STRENGTH_FLOOR = 0.25


@dataclass(frozen=True)
class FieldNeed:
    """One open applicable slot, with the weight it carries in the C denominator."""

    slot_name: str
    value_weight: float


def _inventory_index(inventory: tuple[SlotSpec, ...]) -> dict[str, SlotSpec]:
    return {spec.slot_name: spec for spec in inventory}


def open_needs(
    snapshot: HouseholdSnapshot,
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> tuple[FieldNeed, ...]:
    """The record's open applicable slots, in inventory order.

    Applicability is read off the persisted slot row rather than re-evaluated here:
    ``scoring`` owns predicate evaluation (Architecture E.10) and a second evaluator would
    be a second opinion about which slots exist.
    """
    index = _inventory_index(inventory)
    needs: list[FieldNeed] = []
    for slot in snapshot.slots:
        if not slot.applicable or slot.state is not SlotState.UNKNOWN:
            continue
        if slot.slot_name not in index:
            continue
        needs.append(FieldNeed(slot_name=slot.slot_name, value_weight=float(slot.value_weight)))
    return tuple(sorted(needs, key=lambda need: need.slot_name))


def applicable_weight(
    snapshot: HouseholdSnapshot,
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> float:
    """The completeness denominator: total value weight of applicable slots."""
    index = _inventory_index(inventory)
    return sum(
        float(slot.value_weight)
        for slot in snapshot.slots
        if slot.applicable and slot.slot_name in index
    )


def current_strength(
    snapshot: HouseholdSnapshot,
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> float:
    """How much this record has already shown, on 0–1 (the F3.5 multiplier).

    A local, deliberately crude proxy — the value-weighted share of applicable slots
    carrying CONFIRMED evidence — and *not* a call into ``scoring``. ``enrichment`` depends
    on ``contracts`` and nothing else (Architecture E.1), and a planner that imported the
    scoring engine to decide what to buy would couple spend to a model version.

    Floored at :data:`STRENGTH_FLOOR`, or at the entry strength when that is higher: a
    record that has shown nothing *yet* is the whole population the free tiers exist to
    move, so a zero here would switch the waterfall off at exactly the wrong moment.
    """
    denominator = applicable_weight(snapshot, inventory=inventory)
    confirmed = sum(
        float(slot.value_weight)
        for slot in snapshot.slots
        if slot.applicable and slot.state is SlotState.CONFIRMED
    )
    share = 0.0 if denominator <= 0.0 else min(1.0, confirmed / denominator)
    floor = STRENGTH_FLOOR
    if snapshot.entry is not None:
        floor = max(floor, float(snapshot.entry.strength))
    return max(share, min(1.0, floor))


def expected_completeness_gain(
    fields: frozenset[str],
    needs: tuple[FieldNeed, ...],
    denominator: float,
) -> float:
    """Share of the C denominator these fields would close if they all resolved."""
    if denominator <= 0.0:
        return 0.0
    gain = sum(need.value_weight for need in needs if need.slot_name in fields)
    return min(1.0, gain / denominator)


def priorities(
    snapshot: HouseholdSnapshot,
    registered: list[RegisteredConnector],
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> dict[str, float]:
    """F3.5, per connector: expected completeness gain × current strength."""
    needs = open_needs(snapshot, inventory=inventory)
    denominator = applicable_weight(snapshot, inventory=inventory)
    strength = current_strength(snapshot, inventory=inventory)
    open_names = {need.slot_name for need in needs}
    return {
        item.name: expected_completeness_gain(item.provides & open_names, needs, denominator)
        * strength
        for item in registered
    }


def walk(
    snapshot: HouseholdSnapshot,
    registered: list[RegisteredConnector],
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> list[RegisteredConnector]:
    """The ordered waterfall for this record: candidates only, cheapest-first (F3.1)."""
    needs = {need.slot_name for need in open_needs(snapshot, inventory=inventory)}
    candidates = [
        item for item in registered if item.provides & needs and may_run(item.connector)[0]
    ]
    return order(candidates, priority=priorities(snapshot, candidates, inventory=inventory))


def plan(
    snapshot: HouseholdSnapshot,
    *,
    registered: list[RegisteredConnector],
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> list[PlannedCall]:
    """The waterfall's intent, before any spend (Architecture C.4).

    Each field is claimed by the cheapest connector that provides it, so the plan reads as
    the path taken when nothing misses. Its ``expected_cost`` sums to the pass's ceiling and
    its ``expected_completeness_gain`` sums to at most 1.0 — both are budget inputs, and
    both would be nonsense if two calls claimed the same field.
    """
    needs = open_needs(snapshot, inventory=inventory)
    denominator = applicable_weight(snapshot, inventory=inventory)
    unclaimed = {need.slot_name for need in needs}

    calls: list[PlannedCall] = []
    for item in walk(snapshot, registered, inventory=inventory):
        fields = item.provides & unclaimed
        if not fields:
            continue
        unclaimed -= fields
        calls.append(
            PlannedCall(
                connector=item.name,
                fields=sorted(fields),
                expected_cost=Money(str(item.connector.cost_per_call)),
                expected_completeness_gain=expected_completeness_gain(fields, needs, denominator),
            )
        )
    return calls


def footprint_verdict(store: ResearchRunReader, household: HouseholdId) -> FootprintVerdict | None:
    """R1's verdict for this household, read from the store **as data** (Architecture B.7).

    This function is the whole of ``enrichment``'s relationship with the research pass, and
    its shape is the point: a store read of ``research_run.footprint_verdict``, not a call
    into ``research``. The dependency runs one way — ``enrichment`` → ``store`` — so the
    two components can be built, tested and deployed without either importing the other
    (Functional §3 "targeted by R1's verdict, not blind"; F3.9).

    Two ``None``-shaped answers that are not the same thing, and neither is a negative:

    * **No R1 run** → ``None``. The triage has not happened; that is a gap in the
      pipeline's coverage, never a statement about the household.
    * **A run with no verdict** → ``None`` too. A refused or exhausted chain records no
      verdict precisely so that an outage cannot be read as ``none_found`` (F3.13).

    And ``none_found`` itself routes rather than cuts: it says the next dollar belongs to
    identity and property appends rather than to more searching (FR2, FR8).
    """
    run = store.latest_run(household, CallSite.R1)
    return run.footprint_verdict if run is not None else None


def footprint_leads(store: ResearchRunReader, household: HouseholdId) -> tuple[SourceLead, ...]:
    """The leads behind the verdict — where the footprint lives, for targeting (F3.9)."""
    run = store.latest_run(household, CallSite.R1)
    return tuple(run.source_leads) if run is not None else ()


__all__ = [
    "CONFIDENT_HIT",
    "STRENGTH_FLOOR",
    "FieldNeed",
    "applicable_weight",
    "current_strength",
    "expected_completeness_gain",
    "footprint_leads",
    "footprint_verdict",
    "open_needs",
    "plan",
    "priorities",
    "walk",
]
