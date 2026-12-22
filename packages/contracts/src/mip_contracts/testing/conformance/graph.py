"""Shared conformance checks for Phase 8.6 graph stores.

One suite, two stores. Determinism, ordering, expiry semantics, fixture/production scope
isolation, lease exclusivity and the typed failures have to behave identically in
``InMemoryStore`` and ``PostgresStore``, so this module is the only place those
expectations are written down. PostgreSQL additionally proves what only it can — that
raw SQL cannot walk around the co-presence guard — in its own suite.

Every edge built here is deliberately minimal and hand-constructed rather than produced
by ``mip_graph``: a conformance suite that used the engine to build its fixtures would
pass for a store that agreed with a broken engine.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.errors import (
    CoPresenceGateClosed,
    GraphRebuildConcurrent,
    GraphRebuildNotLeased,
    GraphRebuildVersionReused,
)
from mip_contracts.graph_core import (
    GRAPH_ENGINE_VERSION,
    CoPresenceEvidence,
    GraphCoreEdge,
    GraphEndpoint,
    GraphEndpointKind,
    GraphExpiryReason,
    GraphRebuildReceipt,
    GraphSignalKind,
    NeighborBand,
    NeighborEvidence,
    SharedEmployerEvidence,
    canonical_endpoints,
    graph_edge_id,
    graph_edge_set_checksum,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope

_AS_OF = datetime(2026, 2, 1, tzinfo=UTC)
_HASH = "a" * 64


def household_endpoint(name: str) -> GraphEndpoint:
    return GraphEndpoint(
        endpoint_kind=GraphEndpointKind.household,
        household_id=HouseholdId(name),
        identity_provenance=f"household:{name}",
    )


def member_endpoint(name: str) -> GraphEndpoint:
    return GraphEndpoint(
        endpoint_kind=GraphEndpointKind.person,
        household_id=HouseholdId(f"hh-{name}"),
        person_id=PersonId(name),
        is_member=True,
        identity_provenance=f"household-roster:hh-{name}",
    )


def neighbor_edge(
    *,
    candidate: str = "hh-candidate",
    member: str = "member-1",
    band: NeighborBand = NeighborBand.same_street,
    version: str = "graph-rebuild-1",
    as_of: datetime = _AS_OF,
) -> GraphCoreEdge:
    end_a, end_b = canonical_endpoints(household_endpoint(candidate), member_endpoint(member))
    refs = ("anchor:person-a:residence_geo", "anchor:person-b:residence_geo")
    return GraphCoreEdge(
        edge_id=graph_edge_id(
            signal_kind=GraphSignalKind.neighbor_proximity,
            endpoint_a=end_a,
            endpoint_b=end_b,
            evidence_key=band.value,
        ),
        signal_kind=GraphSignalKind.neighbor_proximity,
        endpoint_a=end_a,
        endpoint_b=end_b,
        evidence=NeighborEvidence(band=band, distance_meters=100, anchor_refs=refs),
        strength=0.45,
        as_of=as_of,
        expires_at=as_of + timedelta(days=30),
        source_records=refs,
        rebuild_version=version,
    )


def employer_edge(
    *,
    candidate: str = "hh-other",
    member: str = "member-2",
    version: str = "graph-rebuild-1",
    as_of: datetime = _AS_OF,
) -> GraphCoreEdge:
    end_a, end_b = canonical_endpoints(household_endpoint(candidate), member_endpoint(member))
    facts = ("fact-1", "fact-2")
    return GraphCoreEdge(
        edge_id=graph_edge_id(
            signal_kind=GraphSignalKind.shared_employer,
            endpoint_a=end_a,
            endpoint_b=end_b,
            evidence_key=_HASH,
        ),
        signal_kind=GraphSignalKind.shared_employer,
        endpoint_a=end_a,
        endpoint_b=end_b,
        evidence=SharedEmployerEvidence(
            normalized_employer_hash=_HASH,
            normalization_rule="employer-normalization-v1",
            fact_refs=facts,
        ),
        strength=0.35,
        as_of=as_of,
        expires_at=as_of + timedelta(days=180),
        source_records=facts,
        rebuild_version=version,
    )


def copresence_edge(
    *,
    scope: EvidenceScope,
    version: str = "graph-rebuild-1",
    as_of: datetime = _AS_OF,
) -> GraphCoreEdge:
    end_a, end_b = canonical_endpoints(member_endpoint("member-3"), member_endpoint("guest-9"))
    refs = ("first-party-revision-" + "0" * 64,)
    return GraphCoreEdge(
        edge_id=graph_edge_id(
            signal_kind=GraphSignalKind.rfid_copresence,
            endpoint_a=end_a,
            endpoint_b=end_b,
            evidence_key="2025-2026",
        ),
        signal_kind=GraphSignalKind.rfid_copresence,
        endpoint_a=end_a,
        endpoint_b=end_b,
        evidence=CoPresenceEvidence(
            co_scans=6,
            distinct_days=4,
            seasons=("2025-2026",),
            lift=4.0,
            scan_refs=refs,
        ),
        strength=0.4,
        as_of=as_of,
        expires_at=as_of + timedelta(days=90),
        source_records=refs,
        rebuild_version=version,
        scope=scope,
    )


def receipt_for(
    edges: list[GraphCoreEdge],
    *,
    version: str = "graph-rebuild-1",
    expired: int = 0,
    as_of: datetime = _AS_OF,
) -> GraphRebuildReceipt:
    from collections import Counter

    counts = Counter(edge.signal_kind for edge in edges)
    return GraphRebuildReceipt(
        rebuild_version=version,
        engine_version=GRAPH_ENGINE_VERSION,
        as_of=as_of,
        edge_count=len(edges),
        expired_count=expired,
        by_signal=tuple(
            (kind, counts[kind]) for kind in sorted(counts, key=lambda item: item.value)
        ),
        content_checksum=graph_edge_set_checksum(edges),
        copresence_included=any(
            edge.signal_kind is GraphSignalKind.rfid_copresence for edge in edges
        ),
    )


#: Every household an edge in this module can name. The flat projection carries a real
#: foreign key to ``household``, so a conformance store has to hold these before a commit
#: — which is also the honest case: an edge endpoint that is not a household is not a
#: situation the graph is ever in.
CONFORMANCE_HOUSEHOLDS: tuple[tuple[str, str, bool], ...] = (
    ("hh-candidate", "person-candidate", False),
    ("hh-other", "person-other", False),
    ("hh-member-1", "member-1", True),
    ("hh-member-2", "member-2", True),
    ("hh-member-3", "member-3", True),
    ("hh-guest-9", "guest-9", True),
)


def seed_conformance_households(store) -> None:
    for household, person, is_member in CONFORMANCE_HOUSEHOLDS:
        store.create_household(
            HouseholdId(household),
            household,
            people=[
                Person(
                    person_id=PersonId(person),
                    household_id=HouseholdId(household),
                    full_name=person.replace("-", " ").title(),
                    kind=PersonKind.member if is_member else PersonKind.candidate,
                )
            ],
        )


def commit(store, edges: list[GraphCoreEdge], *, version: str, expired: int = 0):
    """Commit an edge set as the work of one named rebuild.

    Each edge is stamped with the committing version: an edge belongs to the rebuild that
    wrote it, and PostgreSQL enforces exactly that with a foreign key from the edge to its
    receipt.
    """

    stamped = [edge.model_copy(update={"rebuild_version": version}) for edge in edges]
    receipt = receipt_for(stamped, version=version, expired=expired)
    with store.graph_rebuild_lease(rebuild_version=version):
        return store.commit_graph_rebuild(edges=stamped, receipt=receipt)


# ---------------------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------------------


def check_graph_rebuild_round_trips(store) -> None:
    """An edge set survives a commit unchanged, in edge-id order, with its receipt."""

    seed_conformance_households(store)
    edges = [neighbor_edge(), employer_edge()]
    receipt = commit(store, edges, version="graph-rebuild-1")
    stored = store.current_graph_edges()
    assert [edge.edge_id for edge in stored] == sorted(edge.edge_id for edge in edges)
    assert graph_edge_set_checksum(stored) == receipt.content_checksum
    assert [row.rebuild_version for row in store.graph_rebuild_receipts()] == ["graph-rebuild-1"]
    # Reading the same store twice returns the same bytes: nothing is regenerated on read.
    assert graph_edge_set_checksum(store.current_graph_edges()) == receipt.content_checksum


def check_graph_rebuild_expires_and_retains_history(store) -> None:
    """A rebuild that drops an edge retires it to append-only history with a reason."""

    seed_conformance_households(store)
    first = [neighbor_edge(), employer_edge()]
    commit(store, first, version="graph-rebuild-1")
    kept = [neighbor_edge(version="graph-rebuild-2")]
    commit(store, kept, version="graph-rebuild-2", expired=1)

    assert [edge.edge_id for edge in store.current_graph_edges()] == [kept[0].edge_id]
    history = store.expired_graph_edges()
    assert [row.edge.edge_id for row in history] == [first[1].edge_id]
    assert history[0].expiry_reason is GraphExpiryReason.superseded_by_rebuild
    assert history[0].expired_by_rebuild == "graph-rebuild-2"


def check_graph_edges_for_household_is_incident_only(store) -> None:
    seed_conformance_households(store)
    edges = [neighbor_edge(), employer_edge()]
    commit(store, edges, version="graph-rebuild-1")
    incident = store.graph_edges_for(HouseholdId("hh-candidate"))
    assert [edge.signal_kind for edge in incident] == [GraphSignalKind.neighbor_proximity]
    assert store.graph_edges_for(HouseholdId("hh-nobody")) == []


def check_graph_rebuild_requires_its_lease(store) -> None:
    """Committing outside the lease is refused by name, not by a bare failure."""

    seed_conformance_households(store)
    edges = [neighbor_edge()]
    receipt = receipt_for(edges, version="graph-rebuild-1")
    try:
        store.commit_graph_rebuild(edges=edges, receipt=receipt)
    except GraphRebuildNotLeased:
        pass
    else:  # pragma: no cover - the failure path is the assertion
        raise AssertionError("an unleased commit must be refused")
    assert store.current_graph_edges() == []


def check_graph_rebuild_lease_is_exclusive(store) -> None:
    """One owner. The loser is refused rather than queued behind the winner."""

    seed_conformance_households(store)
    with store.graph_rebuild_lease(rebuild_version="graph-rebuild-1"):
        try:
            with store.graph_rebuild_lease(rebuild_version="graph-rebuild-2"):
                raise AssertionError("a second rebuild must not acquire the lease")
        except GraphRebuildConcurrent:
            pass
    # Released on exit, so the next rebuild proceeds normally.
    commit(store, [neighbor_edge()], version="graph-rebuild-3")
    assert len(store.current_graph_edges()) == 1


def check_graph_rebuild_version_is_claimed_once(store) -> None:
    """A replayed ``rebuild_version`` is refused by both stores, identically.

    PostgreSQL refuses it with a primary key whatever the repository does, so the store
    that could silently drift is the in-memory one. That is exactly the drift worth a
    conformance check: the permissive store is the reference implementation, so a gap here
    would let a replay path pass its tests and fail in production.
    """

    seed_conformance_households(store)
    commit(store, [neighbor_edge()], version="graph-rebuild-1")
    try:
        commit(store, [employer_edge()], version="graph-rebuild-1")
    except GraphRebuildVersionReused:
        pass
    else:  # pragma: no cover - the failure path is the assertion
        raise AssertionError("a rebuild version names exactly one rebuild")

    # Refused before anything was written: the first rebuild's edge set is untouched.
    assert [edge.signal_kind for edge in store.current_graph_edges()] == [
        GraphSignalKind.neighbor_proximity
    ]
    assert [row.rebuild_version for row in store.graph_rebuild_receipts()] == ["graph-rebuild-1"]


def check_production_copresence_is_refused_while_gated(store) -> None:
    """A production co-presence edge is refused; the fixture-scoped one is kept apart."""

    seed_conformance_households(store)
    assert store.copresence_capability_active() is False
    try:
        commit(store, [copresence_edge(scope=EvidenceScope.production)], version="gc-1")
    except CoPresenceGateClosed:
        pass
    else:  # pragma: no cover - the failure path is the assertion
        raise AssertionError("a gated production co-presence edge must be refused")
    assert store.current_graph_edges() == []

    fixture = copresence_edge(scope=EvidenceScope.fixture)
    commit(store, [fixture], version="gc-2")
    assert [edge.edge_id for edge in store.current_graph_edges()] == [fixture.edge_id]
    assert store.current_graph_edges(scope=EvidenceScope.production) == []
    assert len(store.current_graph_edges(scope=EvidenceScope.fixture)) == 1


def check_fixture_scope_never_reaches_the_snapshot(store) -> None:
    """A fixture co-presence edge is durable but unreadable by the household snapshot."""

    seed_conformance_households(store)
    commit(store, [copresence_edge(scope=EvidenceScope.fixture)], version="gc-1")
    snapshot = store.snapshot(HouseholdId("hh-member-3"))
    assert snapshot.graph.strongest_tie is None
    assert snapshot.graph.tie_count == 0


GRAPH_CORE_CHECKS = (
    check_graph_rebuild_round_trips,
    check_graph_rebuild_expires_and_retains_history,
    check_graph_edges_for_household_is_incident_only,
    check_graph_rebuild_requires_its_lease,
    check_graph_rebuild_lease_is_exclusive,
    check_graph_rebuild_version_is_claimed_once,
    check_production_copresence_is_refused_while_gated,
    check_fixture_scope_never_reaches_the_snapshot,
)


__all__ = [
    "GRAPH_CORE_CHECKS",
    "check_fixture_scope_never_reaches_the_snapshot",
    "check_graph_edges_for_household_is_incident_only",
    "check_graph_rebuild_expires_and_retains_history",
    "check_graph_rebuild_lease_is_exclusive",
    "check_graph_rebuild_requires_its_lease",
    "check_graph_rebuild_round_trips",
    "check_graph_rebuild_version_is_claimed_once",
    "check_production_copresence_is_refused_while_gated",
    "CONFORMANCE_HOUSEHOLDS",
    "commit",
    "copresence_edge",
    "employer_edge",
    "household_endpoint",
    "member_endpoint",
    "neighbor_edge",
    "receipt_for",
    "seed_conformance_households",
]
