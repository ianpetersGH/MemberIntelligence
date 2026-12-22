"""Graph API (Architecture C.9).

``TieSummary`` lives in :mod:`mip_contracts.domain` beside the other persisted shapes; it
is re-exported here so the seam reads as one contract. It carries a normalised weight and
evidence counts and **has no relationship-type field** — the system never asserts that a
tie is a friendship (F5.3). Absence of a tie is UNKNOWN, never a negative (F4.4, F5.4).

Phase 8.6 adds :class:`GraphEngine` beside the MVP-era :class:`GraphService`. The
difference is that an engine *rebuilds against a stated as-of* and hands back a receipt
whose checksum is the determinism proof, where the MVP service only reported a count.
The read half of the two protocols is deliberately identical: everything downstream of
the graph — the household snapshot, ``social_boost``, the digest's referral rank — was
written against ``strongest_member_tie``/``ties`` and did not have to change.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from .domain import GraphEdge, TieEvidence, TieSummary
from .graph_core import GraphCoreEdge, GraphRebuildReceipt
from .ids import HouseholdId


@runtime_checkable
class GraphService(Protocol):
    def rebuild(self) -> int:
        """Nightly substrate job. Returns the edge count written."""
        ...

    def strongest_member_tie(self, household: HouseholdId) -> TieSummary | None: ...

    def ties(self, household: HouseholdId) -> list[TieSummary]: ...


@runtime_checkable
class GraphEngine(Protocol):
    """Phase 8.6. ``None`` and ``[]`` stay answers, never failures (F4.4, F5.4)."""

    def rebuild(self, *, as_of: datetime) -> GraphRebuildReceipt: ...

    def strongest_member_tie(self, household: HouseholdId) -> TieSummary | None: ...

    def ties(self, household: HouseholdId) -> list[TieSummary]: ...


__all__ = [
    "GraphCoreEdge",
    "GraphEdge",
    "GraphEngine",
    "GraphRebuildReceipt",
    "GraphService",
    "TieEvidence",
    "TieSummary",
]
