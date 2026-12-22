"""In-memory Phase 8.6 graph-core repository.

The reference half of the conformance pair. Everything the PostgreSQL repository has to
prove — atomic swap, append-only history with an expiry reason, one rebuild owner, and
the co-presence gate refusal — is implemented here first, so a store that diverges fails
the shared suite rather than the reviewer's attention.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import RLock, get_ident
from typing import TYPE_CHECKING

from mip_contracts.activation import CAPABILITY_REQUIREMENTS, CapabilityKey
from mip_contracts.domain import GraphEdge as LegacyGraphEdge
from mip_contracts.enums import (
    ActivationState,
    CapabilityKind,
    CapabilityState,
    RequirementPredicateKind,
)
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
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


_ACCESS_RFID = CapabilityKey(kind=CapabilityKind.access_rfid)


def _now() -> datetime:
    return datetime.now(tz=UTC)


class GraphCoreRepo(_InMemoryBase):
    """Durable graph edges, their history, and the rebuild receipts."""

    def _graph_core_state(self) -> None:
        if hasattr(self, "_graph_current_edges"):
            return
        self._graph_current_edges: dict[str, GraphCoreEdge] = {}
        self._graph_edge_history: list[ExpiredGraphEdge] = []
        self._graph_receipts: list[GraphRebuildReceipt] = []
        self._graph_lock = RLock()
        self._graph_lease_owner: tuple[int, str] | None = None

    # ----------------------------------------------------------------------------------
    # Activation
    # ----------------------------------------------------------------------------------

    def copresence_capability_active(self) -> bool:
        """``access_rfid`` is active and every current predicate is affirmative.

        Both halves are required. An ``active`` transition recorded before a predicate was
        later revoked, or before the observed state was suspended, must not keep co-presence
        alive, which is why this re-reads the latest observation per predicate.
        """

        transition = self.latest_activation_transition(_ACCESS_RFID)
        if (
            transition is None
            or transition.new_state is not ActivationState.active
            or transition.observed_state is not CapabilityState.active
            or transition.capability_fingerprint is None
        ):
            return False
        now = _now()
        for predicate in CAPABILITY_REQUIREMENTS[CapabilityKind.access_rfid][
            ActivationState.active
        ]:
            observation = self.latest_requirement_observation(_ACCESS_RFID, predicate)
            if (
                observation is None
                or observation.inspected is not True
                or observation.satisfied is not True
                or observation.observed_at > now
            ):
                return False
            if predicate is RequirementPredicateKind.source_use_terms_recorded:
                terms = self.latest_source_use_terms(_ACCESS_RFID)
                if (
                    terms is None
                    or not terms.is_affirmative
                    or terms.recorded_at > now
                    or observation.subject != terms.terms_ref
                    or observation.observed_at != terms.recorded_at
                ):
                    return False
        return True

    def _refuse_ungated_copresence(self, edges: list[GraphCoreEdge]) -> None:
        production = [
            edge
            for edge in edges
            if edge.signal_kind is GraphSignalKind.rfid_copresence
            and edge.scope is not EvidenceScope.fixture
        ]
        if production and not self.copresence_capability_active():
            raise CoPresenceGateClosed(
                f"{len(production)} production rfid_copresence edge(s) refused: the "
                "access_rfid capability is not active with every predicate affirmative (F5.1)"
            )

    # ----------------------------------------------------------------------------------
    # Lease
    # ----------------------------------------------------------------------------------

    @contextmanager
    def graph_rebuild_lease(self, *, rebuild_version: str) -> Iterator[None]:
        self._graph_core_state()
        with self._graph_lock:
            if self._graph_lease_owner is not None:
                raise GraphRebuildConcurrent(
                    f"graph rebuild {self._graph_lease_owner[1]} already owns the lease"
                )
            self._graph_lease_owner = (get_ident(), rebuild_version)
        try:
            yield
        finally:
            with self._graph_lock:
                self._graph_lease_owner = None

    def _require_graph_lease(self, rebuild_version: str) -> None:
        owner = self._graph_lease_owner
        if owner is None or owner[1] != rebuild_version:
            raise GraphRebuildNotLeased(
                f"graph rebuild {rebuild_version} committed without holding its lease"
            )

    def _require_unclaimed_version(self, rebuild_version: str) -> None:
        """A version names one rebuild. PostgreSQL's primary key says so; so does this.

        Without it the reference store would accept a replay that the real store refuses,
        which is the direction of drift the conformance suite exists to catch.
        """

        if any(row.rebuild_version == rebuild_version for row in self._graph_receipts):
            raise GraphRebuildVersionReused(
                f"graph rebuild version {rebuild_version} already names a recorded rebuild"
            )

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
        """Swap the current set, retire the rest to history, record the receipt.

        The whole body runs under one lock, so a reader that interleaves sees either the
        prior edge set or the new one — never a half-written mixture.
        """

        self._graph_core_state()
        self._require_graph_lease(receipt.rebuild_version)
        self._require_unclaimed_version(receipt.rebuild_version)
        self._refuse_ungated_copresence(edges)
        incoming = {edge.edge_id: edge for edge in edges}
        if len(incoming) != len(edges):
            raise ValueError("edge ids are deterministic and must be unique within a rebuild")
        with self._graph_lock:
            at = _now()
            retired = [
                ExpiredGraphEdge(
                    edge=edge,
                    expired_at=at,
                    expiry_reason=expiry_reason,
                    expired_by_rebuild=receipt.rebuild_version,
                )
                for edge_id, edge in sorted(self._graph_current_edges.items())
                if edge_id not in incoming
            ]
            self._graph_edge_history.extend(retired)
            self._graph_current_edges = dict(sorted(incoming.items()))
            self._graph_receipts.append(receipt)
            self.replace_edges(self._legacy_projection())
        return receipt

    def _legacy_projection(self) -> list[LegacyGraphEdge]:
        """The flat ``graph_edge`` rows the household snapshot reads.

        The store owns this rather than the caller, so the snapshot can never disagree
        with the durable edge set it is supposedly derived from. The derivation itself is
        :func:`mip_contracts.graph_core.snapshot_projection`, shared with PostgreSQL.
        """

        return snapshot_projection(
            self._graph_current_edges.values(),
            allow_copresence=self.copresence_capability_active(),
        )

    # ----------------------------------------------------------------------------------
    # Read
    # ----------------------------------------------------------------------------------

    def current_graph_edges(self, *, scope: EvidenceScope | None = None) -> list[GraphCoreEdge]:
        self._graph_core_state()
        return [
            edge
            for edge in sorted(self._graph_current_edges.values(), key=lambda item: item.edge_id)
            if scope is None or edge.scope is scope
        ]

    def graph_edges_for(
        self, household: HouseholdId, *, scope: EvidenceScope | None = None
    ) -> list[GraphCoreEdge]:
        return [
            edge
            for edge in self.current_graph_edges(scope=scope)
            if household in (edge.endpoint_a.household_id, edge.endpoint_b.household_id)
        ]

    def expired_graph_edges(self) -> list[ExpiredGraphEdge]:
        self._graph_core_state()
        return list(self._graph_edge_history)

    def graph_rebuild_receipts(self) -> list[GraphRebuildReceipt]:
        self._graph_core_state()
        return list(self._graph_receipts)
