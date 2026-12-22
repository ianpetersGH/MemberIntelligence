"""The Phase 8.6 graph engine: rebuild, expiry, and the deterministic tie queries."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

from mip_contracts.config import AppConfig, GraphConfig
from mip_contracts.domain import TieSummary
from mip_contracts.graph_core import (
    SIGNAL_TO_TIE_KIND,
    TIE_EVIDENCE_PHRASE,
    GraphCoreEdge,
    GraphExpiryReason,
    GraphRebuildReceipt,
    GraphRebuildSkip,
    GraphSignalKind,
    GraphSkipReason,
    far_endpoint,
    graph_edge_set_checksum,
    tie_evidence,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.source_chassis import EvidenceScope

from .copresence import build_copresence_edges
from .inputs import GraphInputs, collect_inputs
from .signals import build_employer_edges, build_neighbor_edges, build_party_edges


def rebuild_version_for(as_of: datetime) -> str:
    """Deterministic from the as-of instant, so a rebuild's identity is reproducible.

    Reproducible, not reusable: a version names exactly one rebuild, and committing a
    second under the same version is refused by both stores. Replaying an as-of instant
    is a new rebuild and needs a new instant.
    """

    return f"graph-rebuild-{as_of.astimezone(UTC):%Y%m%dT%H%M%S}Z"


class GraphEngine:
    """Durable, deterministic graph over the three core signals plus gated co-presence.

    The engine informs ranking and routing only (F9.8). It never writes a fact, never
    resolves an identity, and the evidence behind an edge never leaves the store — the
    only thing a reader gets is a :class:`~mip_contracts.domain.TieSummary` with counts
    and a fixed phrase.
    """

    def __init__(
        self,
        *,
        store: Any,
        config: AppConfig,
        clock: Any = lambda: datetime.now(tz=UTC),
    ) -> None:
        self.store = store
        self.config = config
        self.graph_config: GraphConfig = config.graph
        self.clock = clock

    # ----------------------------------------------------------------------------------
    # Rebuild
    # ----------------------------------------------------------------------------------

    def rebuild(
        self,
        *,
        as_of: datetime | None = None,
        inputs: GraphInputs | None = None,
        scope: EvidenceScope = EvidenceScope.production,
    ) -> GraphRebuildReceipt:
        """Deterministic nightly substrate job.

        The same store state produces a byte-identical edge set and the same
        ``content_checksum`` in memory and in PostgreSQL. Everything that varies between
        runs — wall-clock timings, iteration order — is either excluded from the checksum
        or sorted before it reaches one.

        Co-presence runs only when the corpus is explicitly supplied (a fixture proof) or
        the ``access_rfid`` capability is active with every gate affirmative. Otherwise it
        is not merely skipped, it is not attempted, and the receipt records that.

        The whole job — read, build, count, commit — happens inside the lease. Building
        outside it and committing inside would let a second rebuild change the store
        between the two, so ``expired_count`` would describe a world that no longer
        existed by the time the receipt claimed it.
        """

        moment = as_of or self.clock()
        version = rebuild_version_for(moment)
        with self.store.graph_rebuild_lease(rebuild_version=version):
            edges, receipt = self._build(moment, version, inputs=inputs, scope=scope)
            return self.store.commit_graph_rebuild(
                edges=edges,
                receipt=receipt,
                expiry_reason=GraphExpiryReason.superseded_by_rebuild,
            )

    def _build(
        self,
        moment: datetime,
        version: str,
        *,
        inputs: GraphInputs | None,
        scope: EvidenceScope,
    ) -> tuple[list[GraphCoreEdge], GraphRebuildReceipt]:
        """Read the store, run every builder, and describe the result. Writes nothing."""

        collected = (
            inputs if inputs is not None else collect_inputs(self.store, as_of=moment, scope=scope)
        )

        edges: list[GraphCoreEdge] = []
        skips: list[GraphSkipReason] = list(collected.collection_skips)
        for builder in (build_neighbor_edges, build_employer_edges, build_party_edges):
            built, reasons = builder(
                collected,
                config=self.graph_config,
                as_of=moment,
                rebuild_version=version,
            )
            edges.extend(built)
            skips.extend(reasons)

        copresence_allowed = bool(self.store.copresence_capability_active())
        include_copresence = copresence_allowed or scope is EvidenceScope.fixture
        # The caller's scope wins. A fixture-scope rebuild reads fixture-scope scans, so
        # its edges are fixture-scope too — even with every gate open. Deriving the scope
        # from the capability alone let a synthetic corpus write production edges into the
        # flat projection the dossier and the digest read, which is the one failure this
        # module exists to make impossible.
        copresence_scope = (
            EvidenceScope.production
            if copresence_allowed and scope is EvidenceScope.production
            else EvidenceScope.fixture
        )
        if include_copresence and collected.scans:
            built, reasons = build_copresence_edges(
                collected,
                config=self.graph_config,
                as_of=moment,
                rebuild_version=version,
                scope=copresence_scope,
            )
            edges.extend(built)
            skips.extend(reasons)

        edges.sort(key=lambda edge: edge.edge_id)
        expired_count = self._expiring_count(edges)
        receipt = GraphRebuildReceipt(
            rebuild_version=version,
            as_of=moment,
            edge_count=len(edges),
            expired_count=expired_count,
            by_signal=tuple(
                (kind, count)
                for kind, count in sorted(
                    Counter(edge.signal_kind for edge in edges).items(),
                    key=lambda item: item[0].value,
                )
            ),
            skips=tuple(
                GraphRebuildSkip(reason=reason, count=count)
                for reason, count in sorted(Counter(skips).items(), key=lambda item: item[0].value)
            ),
            content_checksum=graph_edge_set_checksum(edges),
            copresence_included=any(
                edge.signal_kind is GraphSignalKind.rfid_copresence for edge in edges
            ),
            copresence_gated=not copresence_allowed,
        )
        return edges, receipt

    def _expiring_count(self, edges: list[GraphCoreEdge]) -> int:
        """How many currently stored edges this rebuild will retire.

        Counted before the commit so the receipt states it rather than reporting the
        commit back to itself. An edge survives only by being rebuilt: evidence that no
        longer stands produces no edge, and the old row moves to history.
        """

        incoming = {edge.edge_id for edge in edges}
        return sum(1 for edge in self.store.current_graph_edges() if edge.edge_id not in incoming)

    # ----------------------------------------------------------------------------------
    # Queries
    # ----------------------------------------------------------------------------------

    def ties(self, household: HouseholdId) -> list[TieSummary]:
        """Every readable member tie for ``household``, strongest first.

        Deterministic: strength descending, then ``(signal_kind, edge_id)``. Co-presence
        edges are dropped whenever the capability is not active — the read-path layer of
        the gate, so even a forged row cannot be read into a render.
        """

        allow_copresence = bool(self.store.copresence_capability_active())
        summaries: list[tuple[float, str, str, TieSummary]] = []
        for edge in self.store.graph_edges_for(household, scope=EvidenceScope.production):
            if edge.signal_kind is GraphSignalKind.rfid_copresence and not allow_copresence:
                continue
            far = far_endpoint(edge, household)
            if far is None or not far.is_member or far.person_id is None:
                continue
            summaries.append(
                (
                    -edge.strength,
                    edge.signal_kind.value,
                    edge.edge_id,
                    TieSummary(
                        member_id=far.person_id,
                        kind=SIGNAL_TO_TIE_KIND[edge.signal_kind],
                        normalized_weight=edge.strength,
                        evidence=tie_evidence(edge),
                        evidence_phrase=TIE_EVIDENCE_PHRASE[edge.signal_kind],
                        edge_id=edge.edge_id,
                    ),
                )
            )
        summaries.sort(key=lambda row: (row[0], row[1], row[2]))
        return [row[3] for row in summaries]

    def strongest_member_tie(self, household: HouseholdId) -> TieSummary | None:
        """The strongest readable member tie, or ``None``.

        ``None`` is an answer: a missing tie is UNKNOWN, so the scorer applies no boost
        and — the half that matters — no penalty (F4.4).
        """

        found = self.ties(household)
        return found[0] if found else None


__all__ = ["GraphEngine", "rebuild_version_for"]
