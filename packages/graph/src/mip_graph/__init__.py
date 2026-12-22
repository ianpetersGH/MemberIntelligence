"""``graph`` — social ties and referral routes (Architecture B.10).

**Phase 8.6 depth: real.** The MVP-era ``StubGraph`` answered ``None`` and ``[]`` because
that was the honest MVP answer; :class:`~mip_graph.engine.GraphEngine` now answers from a
durable, deterministic edge set built nightly from three always-on signals — neighbour
proximity, shared employer, and source-declared booking party — plus the full RFID
co-presence algorithm behind an unbypassable disabled gate.

What did *not* change is the shape of the answer. An undetected tie is still UNKNOWN and
never a negative (F4.4, F5.4), so a scorer reading ``None`` applies no boost and no
penalty; a tie still carries no relationship type, at any layer (F5.3); and the graph
still informs ranking and routing only (F9.8) — edge evidence never leaves the store, and
a legacy snapshot retains a conservative phrase filler; S6 will make staff renders consume
the richer ``NamedConnection`` projection, which preserves the named member and evidence.

RFID co-presence stays off until the Phase 8.1 ``access_rfid`` capability is active with
all four gates affirmative (F5.1). Turning it on is a gate flip, not a build: the
algorithm, its synthetic proof, and the three refusal layers that keep it out of
production all ship here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mip_contracts.affiliation import AffiliationRebuildReceipt
from mip_contracts.config import AppConfig
from mip_contracts.graph_core import GraphRebuildReceipt

from .affiliations import (
    AffiliationEngine,
)
from .affiliations import (
    rebuild_version_for as affiliation_rebuild_version_for,
)
from .copresence import build_copresence_edges, lift_for, resolve_media, season_of
from .engine import GraphEngine, rebuild_version_for
from .inputs import GraphInputs, collect_inputs
from .relationships import (
    RelationshipResolution,
    resolve_household_relationships,
    resolve_relationship_edges,
)
from .signals import (
    build_employer_edges,
    build_neighbor_edges,
    build_party_edges,
    normalize_employer,
)
from .synthetic import SYNTHETIC_CORPORA

#: F5.1's gates, now named by the Phase 8.1 activation vocabulary rather than by prose.
#: All four affirmative or the co-presence module is off; the other three signals run.
COPRESENCE_GATES: tuple[str, ...] = (
    "source_contract",
    "identity_map",
    "data_granularity_retention",
    "privacy_basis",
)


def build_graph_engine(*, store: Any, config: AppConfig, clock: Any = None) -> GraphEngine:
    """Composition-root factory. Named in ``runtime.graph_engine``."""

    return GraphEngine(
        store=store,
        config=config,
        clock=clock or (lambda: datetime.now(tz=UTC)),
    )


def rebuild_graph(
    *,
    store: Any,
    config: AppConfig,
    clock: Any = lambda: datetime.now(tz=UTC),
) -> GraphRebuildReceipt:
    """The nightly substrate job, as the cadence loads it by name."""

    return build_graph_engine(store=store, config=config, clock=clock).rebuild()


def build_affiliation_engine(
    *, store: Any, config: AppConfig, clock: Any = None
) -> AffiliationEngine:
    """Composition-root factory for the #257 temporal affiliation rebuild."""

    return AffiliationEngine(
        store=store,
        config=config,
        clock=clock or (lambda: datetime.now(tz=UTC)),
    )


def rebuild_affiliations(
    *,
    store: Any,
    config: AppConfig,
    clock: Any = lambda: datetime.now(tz=UTC),
) -> AffiliationRebuildReceipt:
    """The nightly temporal-affiliation job loaded by the orchestrator."""

    return build_affiliation_engine(store=store, config=config, clock=clock).rebuild()


__all__ = [
    "COPRESENCE_GATES",
    "SYNTHETIC_CORPORA",
    "AffiliationEngine",
    "GraphEngine",
    "GraphInputs",
    "RelationshipResolution",
    "affiliation_rebuild_version_for",
    "build_affiliation_engine",
    "build_copresence_edges",
    "build_employer_edges",
    "build_graph_engine",
    "build_neighbor_edges",
    "build_party_edges",
    "collect_inputs",
    "lift_for",
    "normalize_employer",
    "rebuild_graph",
    "rebuild_affiliations",
    "rebuild_version_for",
    "resolve_household_relationships",
    "resolve_relationship_edges",
    "resolve_media",
    "season_of",
]
