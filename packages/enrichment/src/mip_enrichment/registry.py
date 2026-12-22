"""The connector registry and the cheapest-first ordering (F3.1, Architecture G.1).

A new vendor is a new :class:`~mip_contracts.connectors.EnrichmentConnector` plus a config
row; the waterfall picks it up by cost order. Nothing in the planner knows any connector's
name — which is the whole reason six connector agents can land in parallel behind this
module without touching it.

**Ordering.** Cheapest first, and then, among equals, by expected value:

1. ``cost_per_call`` ascending — the waterfall's first principle. A free public feed is
   always asked before a paid append, whatever either promises;
2. **expected completeness gain × current strength** descending (F3.5) — of two connectors
   that cost the same, ask the one that would close more of *this* record's open picture,
   weighted by how much evidence the record already carries. Spending on a record that has
   shown nothing is how a budget evaporates;
3. tier order, then ``source_id`` — so the walk is deterministic and a plan is a diffable
   artifact rather than a set.

``research`` is deliberately not a tier here: the research pass has its own protocol and
is not a Connector (Tech §3).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mip_contracts.connectors import EnrichmentConnector

#: Cheapest-first tier ordering. The planner walks tiers in this order and stops at the
#: first confident hit (F3.1); ``research`` is deliberately absent — it is not a tier here.
TIER_ORDER: tuple[str, ...] = (
    "internal",
    "public",
    "paid_append",
    "person_research",
    "wealth",
)

#: The free tiers. ``enrich_free`` runs exactly these, and only at zero marginal cost —
#: "free" is checked against ``cost_per_call``, not merely declared by tier (Phase 2 §1 H4).
FREE_TIERS: frozenset[str] = frozenset({"internal", "public"})

#: The waterfall, as data. Empty here; each Phase 2 connector registers one entry.
#: Populated by the composition root from config, never by import side effects.
CONNECTOR_REGISTRY: dict[str, EnrichmentConnector] = {}


def tier_index(connector: Any) -> int:
    """Position in the cheapest-first tier order; unknown tiers sort last."""
    try:
        return TIER_ORDER.index(connector.tier)
    except ValueError:
        return len(TIER_ORDER)


def is_free(connector: Any) -> bool:
    """Free means *zero marginal cost*, not merely a free-sounding tier (F9.3, Phase 2 §1)."""
    return connector.tier in FREE_TIERS and float(connector.cost_per_call) == 0.0


def may_run(connector: Any) -> tuple[bool, str]:
    """F9.3: a paid connector refuses to run until its licence is confirmed.

    Returns ``(allowed, reason)`` rather than raising, because a connector the operator has
    not licensed yet is a configuration state, not an error — the waterfall walks past it
    and says so in the field log.
    """
    if connector.tier not in FREE_TIERS and not connector.license_confirmed:
        return False, "license_not_confirmed"
    return True, ""


@dataclass(frozen=True)
class RegisteredConnector:
    """A registry entry: the config name plus the connector it points at."""

    name: str
    connector: EnrichmentConnector

    @property
    def source_id(self) -> str:
        return self.connector.source_id

    @property
    def provides(self) -> frozenset[str]:
        return frozenset(self.connector.provides)


def entries(
    registry: dict[str, EnrichmentConnector] | None = None,
    *,
    free_only: bool = False,
) -> list[RegisteredConnector]:
    """The registry as a list, optionally narrowed to the free tiers."""
    source = CONNECTOR_REGISTRY if registry is None else registry
    return [
        RegisteredConnector(name=name, connector=connector)
        for name, connector in source.items()
        if not free_only or is_free(connector)
    ]


def order(
    registered: list[RegisteredConnector],
    *,
    priority: dict[str, float] | None = None,
) -> list[RegisteredConnector]:
    """Cheapest first, then highest expected value, then tier, then name.

    ``priority`` is the F3.5 term — expected completeness gain × current strength, computed
    per record by the planner. Absent it (a registry-shaped question with no record in
    hand) the ordering is still total and still deterministic.
    """
    scores = priority or {}
    return sorted(
        registered,
        key=lambda item: (
            float(item.connector.cost_per_call),
            -scores.get(item.name, 0.0),
            tier_index(item.connector),
            item.name,
        ),
    )


__all__ = [
    "CONNECTOR_REGISTRY",
    "FREE_TIERS",
    "TIER_ORDER",
    "RegisteredConnector",
    "entries",
    "is_free",
    "may_run",
    "order",
    "tier_index",
]
