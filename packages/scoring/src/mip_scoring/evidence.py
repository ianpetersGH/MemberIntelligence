"""The four-state evidence model: applicability, E, C, and the capacity curve.

This module is the Functional §4 state table in code:

===============  ==========================  ==================
State            Evidence strength           Completeness
===============  ==========================  ==================
``CONFIRMED``    adds                        resolves the slot
``ABSENT``       zero, or slightly negative  resolves the slot
                 where presence was likely
``UNKNOWN``      **zero, never negative**    leaves it open
``CONTRADICTED`` subtracts                   resolves the slot
===============  ==========================  ==================

Everything E touches runs over *resolved* slots only. An UNKNOWN slot is not in the
resolved set, so it cannot reach E by any path — it can only lower C by sitting in the
denominator. That is the whole rail: "missing data never reads as negative" (F4.5) is
structural here, not a rule someone remembered to apply.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from mip_contracts.coverage import RESOLVED_SLOT_STATES, evaluate_applicability
from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import SignalFamily, SlotState
from mip_contracts.slots import ALWAYS, DEFAULT_SLOT_INVENTORY, SlotSpec

from .params import EngineParams

#: Kept as a ``scoring`` name because every scoring call site reads it, but it *is*
#: :data:`mip_contracts.coverage.RESOLVED_SLOT_STATES` — the dossier coverage panel and the
#: completeness denominator resolve slots by one definition or they do not agree (Issue #71).
RESOLVED_STATES = RESOLVED_SLOT_STATES


def saturate(mass: float, k: float) -> float:
    """``1 - exp(-x/k)`` — diminishing returns, bounded at 1 (F4.1, Tech §4).

    Sign-preserving, so a family whose net evidence is negative saturates downward at the
    same rate it would have risen.
    """
    if mass == 0.0:
        return 0.0
    magnitude = 1.0 - math.exp(-abs(mass) / k)
    return magnitude if mass > 0 else -magnitude


@dataclass(frozen=True)
class SlotView:
    """A slot paired with its signed evidence contribution."""

    slot: Slot
    contribution: float

    @property
    def name(self) -> str:
        return self.slot.slot_name

    @property
    def family(self) -> SignalFamily:
        return self.slot.family

    @property
    def state(self) -> SlotState:
        return self.slot.state


def contribution_of(slot: Slot, params: EngineParams) -> float:
    """The signed evidence a single resolved slot carries."""
    if slot.state is SlotState.CONFIRMED:
        return slot.value_weight
    if slot.state is SlotState.CONTRADICTED:
        return -slot.value_weight * params.contradicted_multiplier
    if slot.state is SlotState.ABSENT:
        if params.presence_was_likely(slot.slot_name):
            return -slot.value_weight * params.absent_multiplier
        return 0.0
    return 0.0  # UNKNOWN never reaches here; kept explicit rather than assumed.


@dataclass(frozen=True)
class EvidenceView:
    """Everything the score is computed from, derived once per (snapshot, variant).

    ``applicable`` and ``resolved`` are both already filtered by the ``include_research``
    variant, which is what keeps the completeness denominator honest: excluding research
    features must not *penalise* completeness for the exclusion (F4.9, Tech §4).
    """

    applicable: tuple[Slot, ...]
    resolved: tuple[SlotView, ...]
    include_research: bool

    def by_family(self, family: SignalFamily) -> tuple[SlotView, ...]:
        return tuple(view for view in self.resolved if view.family is family)

    def by_name(self, slot_name: str) -> SlotView | None:
        for view in self.resolved:
            if view.name == slot_name:
                return view
        return None

    def confirmed_families(self) -> frozenset[SignalFamily]:
        """Families carrying at least one CONFIRMED slot.

        The breadth gate asks for *confirmed* evidence across families (Functional §4), so
        a family evidenced only by an ABSENT or CONTRADICTED read does not count toward it.
        """
        return frozenset(view.family for view in self.resolved if view.state is SlotState.CONFIRMED)


def _inventory_index(inventory: tuple[SlotSpec, ...]) -> dict[str, SlotSpec]:
    return {spec.slot_name: spec for spec in inventory}


def build_evidence(
    snapshot: HouseholdSnapshot,
    params: EngineParams,
    *,
    include_research: bool,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> EvidenceView:
    """Filter, then resolve. Order matters: the variant filter runs first so it lands on
    the denominator as well as the numerator (Tech §4)."""
    index = _inventory_index(inventory)
    applicable: list[Slot] = []
    resolved: list[SlotView] = []
    for slot in snapshot.slots:
        if not include_research and slot.research_contributed:
            continue
        if not slot.applicable:
            continue
        spec = index.get(slot.slot_name)
        predicate = spec.applicability if spec is not None else ALWAYS
        if not evaluate_applicability(predicate, snapshot):
            continue
        applicable.append(slot)
        if slot.state in RESOLVED_STATES:
            resolved.append(SlotView(slot=slot, contribution=contribution_of(slot, params)))
    return EvidenceView(
        applicable=tuple(applicable),
        resolved=tuple(resolved),
        include_research=include_research,
    )


def completeness(view: EvidenceView) -> float:
    """Value-weighted share of *applicable* slots resolved. UNKNOWN lowers C only."""
    denominator = sum(slot.value_weight for slot in view.applicable)
    if denominator <= 0.0:
        return 0.0
    numerator = sum(item.slot.value_weight for item in view.resolved)
    return min(1.0, numerator / denominator)


def family_score(view: EvidenceView, family: SignalFamily, params: EngineParams) -> float:
    """Sub-linear aggregation within one family (Tech §4)."""
    net = sum(item.contribution for item in view.by_family(family))
    return saturate(net, params.family_saturation_k)


def evidence_strength(view: EvidenceView, params: EngineParams) -> float:
    """E on 0–100, over resolved factors only.

    A family with nothing resolved contributes *zero*, not a penalty — which is how
    "UNKNOWN drops out; it lowers C, never E" stays true while the aggregate remains
    monotone in the resolved set. (A weighted average over evidenced families would not
    be: dropping a weakly-evidenced family could raise the mean.)
    """
    total = sum(
        params.family_weight(family) * family_score(view, family, params) for family in SignalFamily
    )
    return max(0.0, min(100.0, 100.0 * total / params.evidence_full_scale))


def capacity_norm(view: EvidenceView, params: EngineParams, *, k: float) -> float:
    """Saturating capacity over resolved capacity signals (F4.1).

    Below-floor is a real, meaningful state, so a household with no resolved capacity
    evidence reads 0.0 here and the caller's floor check will zero the fit. That is the
    floor working, not a missing value pretending to be one.
    """
    net = sum(item.contribution for item in view.by_family(SignalFamily.capacity))
    return max(0.0, saturate(net, k))


__all__ = [
    "RESOLVED_STATES",
    "EvidenceView",
    "SlotView",
    "build_evidence",
    "capacity_norm",
    "completeness",
    "contribution_of",
    "evaluate_applicability",
    "evidence_strength",
    "family_score",
    "saturate",
]
