"""PostgreSQL repository for the Phase 8.6 graph core.

Reads are plain SQL. The single write goes through the baseline's ``graph_commit_rebuild``
function, which does the whole swap — retire, replace, project, receipt — inside one
function, so a reader interleaving with a rebuild sees the prior consistent version or
the new one and never a half-written set.

The co-presence refusal is *not* implemented here. It lives in a trigger on
``graph_core_edge``, so a caller that skips this repository and writes raw SQL is refused
by the database with a named error. What this module adds is the same refusal raised as
the typed :class:`~mip_contracts.errors.CoPresenceGateClosed` before the round trip, so
the two stores fail identically under one conformance suite.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mip_contracts.errors import (
    CoPresenceGateClosed,
    GraphRebuildConcurrent,
    GraphRebuildNotLeased,
    GraphRebuildVersionReused,
)
from mip_contracts.graph_core import (
    ExpiredGraphEdge,
    GraphCoreEdge,
    GraphExpiryReason,
    GraphRebuildReceipt,
    GraphSignalKind,
    snapshot_projection,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.source_chassis import EvidenceScope

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


#: Advisory-lock key for the graph rebuild. Arbitrary but fixed forever: every process
#: that rebuilds this graph must name the same number to contend for the same lock.
GRAPH_REBUILD_LOCK_KEY = 8_600_517_240_913_772


def _model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(json.dumps(document, default=str))


class GraphCoreRepo(_PostgresBase):
    """Durable graph edges, their append-only history, and the rebuild receipts."""

    #: The rebuild this connection currently holds the lease for, or ``None``.
    _graph_lease_version: str | None = None

    # ----------------------------------------------------------------------------------
    # Activation
    # ----------------------------------------------------------------------------------

    def copresence_capability_active(self) -> bool:
        """The database's own answer, not a second implementation of the same rule.

        Asking ``graph_copresence_gates_open()`` rather than re-deriving the predicate state
        in Python is deliberate: the trigger that refuses a forged row consults that
        function, so a read path that disagreed with it would be the bug.
        """

        row = self._fetchone("SELECT graph_copresence_gates_open() AS open")
        return bool(row and row["open"])

    # ----------------------------------------------------------------------------------
    # Lease
    # ----------------------------------------------------------------------------------

    @contextmanager
    def graph_rebuild_lease(self, *, rebuild_version: str) -> Iterator[None]:
        """One owner per rebuild. The loser is refused, never queued behind the winner.

        ``pg_try_advisory_lock`` and not the blocking form: a second nightly rebuild that
        waited would eventually run against a store the first one already changed, and
        produce a second receipt for the same as-of instant.
        """

        # Two layers, because a PostgreSQL session-level advisory lock is re-entrant: the
        # same connection would happily acquire it twice. The in-process flag catches a
        # nested claim; the advisory lock catches the one that matters, a second process.
        if self._graph_lease_version is not None:
            raise GraphRebuildConcurrent(
                f"graph rebuild {self._graph_lease_version} already owns the lease"
            )
        row = self._fetchone(
            "SELECT pg_try_advisory_lock(%s) AS acquired", (GRAPH_REBUILD_LOCK_KEY,)
        )
        if not (row and row["acquired"]):
            raise GraphRebuildConcurrent(
                f"graph rebuild {rebuild_version} refused: another rebuild holds the lease"
            )
        self._graph_lease_version = rebuild_version
        try:
            yield
        finally:
            self._graph_lease_version = None
            self._conn.execute("SELECT pg_advisory_unlock(%s)", (GRAPH_REBUILD_LOCK_KEY,))

    # ----------------------------------------------------------------------------------
    # Write
    # ----------------------------------------------------------------------------------

    def commit_graph_rebuild(
        self,
        *,
        edges: list[GraphCoreEdge],
        receipt: GraphRebuildReceipt,
        expiry_reason: GraphExpiryReason = GraphExpiryReason.superseded_by_rebuild,
    ) -> GraphRebuildReceipt:
        if self._graph_lease_version != receipt.rebuild_version:
            raise GraphRebuildNotLeased(
                f"graph rebuild {receipt.rebuild_version} committed without holding its lease"
            )
        # `graph_rebuild_receipt.rebuild_version` is a primary key, so a replay fails here
        # regardless. Checking first turns a driver-level UniqueViolation — which also
        # poisons the transaction — into the same typed refusal the memory store raises.
        claimed = self._fetchone(
            "SELECT 1 AS found FROM graph_rebuild_receipt WHERE rebuild_version=%s",
            (receipt.rebuild_version,),
        )
        if claimed:
            raise GraphRebuildVersionReused(
                f"graph rebuild version {receipt.rebuild_version} already names a recorded rebuild"
            )
        incoming = {edge.edge_id for edge in edges}
        if len(incoming) != len(edges):
            raise ValueError("edge ids are deterministic and must be unique within a rebuild")

        production_copresence = [
            edge
            for edge in edges
            if edge.signal_kind is GraphSignalKind.rfid_copresence
            and edge.scope is not EvidenceScope.fixture
        ]
        if production_copresence and not self.copresence_capability_active():
            raise CoPresenceGateClosed(
                f"{len(production_copresence)} production rfid_copresence edge(s) refused: "
                "the access_rfid capability is not active with every predicate affirmative (F5.1)"
            )

        projection = snapshot_projection(
            edges,
            allow_copresence=self.copresence_capability_active(),
        )
        self._conn.execute(
            "SELECT graph_commit_rebuild(%s,%s,%s::graph_expiry_reason,%s)",
            (
                Jsonb(receipt.model_dump(mode="json")),
                Jsonb([edge.model_dump(mode="json") for edge in edges]),
                expiry_reason.value,
                Jsonb([row.model_dump(mode="json") for row in projection]),
            ),
        )
        return receipt

    # ----------------------------------------------------------------------------------
    # Read
    # ----------------------------------------------------------------------------------

    def current_graph_edges(self, *, scope: EvidenceScope | None = None) -> list[GraphCoreEdge]:
        rows = self._fetchall(
            """SELECT edge_json FROM graph_core_edge
               WHERE (%s::evidence_scope IS NULL OR scope=%s::evidence_scope)
               ORDER BY edge_id""",
            (scope.value if scope else None, scope.value if scope else None),
        )
        return [_model(GraphCoreEdge, row["edge_json"]) for row in rows]

    def graph_edges_for(
        self, household: HouseholdId, *, scope: EvidenceScope | None = None
    ) -> list[GraphCoreEdge]:
        rows = self._fetchall(
            """SELECT edge_json FROM graph_core_edge
               WHERE (endpoint_a_household=%s OR endpoint_b_household=%s)
                 AND (%s::evidence_scope IS NULL OR scope=%s::evidence_scope)
               ORDER BY edge_id""",
            (
                str(household),
                str(household),
                scope.value if scope else None,
                scope.value if scope else None,
            ),
        )
        return [_model(GraphCoreEdge, row["edge_json"]) for row in rows]

    def expired_graph_edges(self) -> list[ExpiredGraphEdge]:
        rows = self._fetchall(
            """SELECT edge_json,expired_at,expiry_reason,expired_by_rebuild
                 FROM graph_edge_history ORDER BY history_seq"""
        )
        return [
            ExpiredGraphEdge(
                edge=_model(GraphCoreEdge, row["edge_json"]),
                expired_at=row["expired_at"],
                expiry_reason=GraphExpiryReason(row["expiry_reason"]),
                expired_by_rebuild=row["expired_by_rebuild"],
            )
            for row in rows
        ]

    def graph_rebuild_receipts(self) -> list[GraphRebuildReceipt]:
        rows = self._fetchall(
            "SELECT receipt_json FROM graph_rebuild_receipt ORDER BY as_of,rebuild_version"
        )
        return [_model(GraphRebuildReceipt, row["receipt_json"]) for row in rows]


__all__ = ["GRAPH_REBUILD_LOCK_KEY", "GraphCoreRepo"]
