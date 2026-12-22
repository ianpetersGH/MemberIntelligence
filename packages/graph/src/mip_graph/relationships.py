"""Relationship-edge precedence (ADR-0020 Open Point 7, condition 3).

the operator's third binding condition: **at the graph layer, a first-party edge outranks a
research-derived edge for the same pair.** This module is that rule, and nothing else.

Two things it deliberately is not:

* **It is not part of the Phase 8.6 edge set.** ``graph_core_edge`` carries no relationship
  type at any layer (F5.3), and this file does not give it one. It writes no row, reads no
  store and is not called by :class:`~mip_graph.engine.GraphEngine`. The nightly rebuild is
  byte-identical with and without it.
* **It is not a producer.** ADR-0020 Open Point 3 is passive ingress only and Open Point 1
  is no automatic candidate spin-off, so nothing here searches, promotes, or queues. It is
  a pure function over edges someone else has already stored, sitting ready for the
  #252–#254 slice that will have edges to hand it.

**Why precedence is per pair rather than per (pair, type).** A club record saying Freddie
is ``PARENT`` of Sam and a web page saying Sam is ``CHILD`` of Freddie are one relationship
read from two ends, not two relationships. Keying on the type as well would let the
research reading survive alongside the club's and be counted twice by anything that
aggregates. Keying on the unordered pair means the club's record replaces the web's
reading of the same tie, whatever direction either was written in — which is what "the
club's record wins" has to mean to be worth stating.

**What losing means.** A demoted edge is *not* deleted and not hidden. It is returned in
:attr:`RelationshipResolution.demoted`, so an audit can always answer "what did research
say about this pair, and why is it not what the graph used?". ADR-0020 §6.3 asks the same
of supersession, and for the same reason: the store keeps tombstoned provenance.
"""

from __future__ import annotations

from collections.abc import Iterable

from mip_contracts.connection_projection import (
    RelationshipPrecedence as RelationshipResolution,
)
from mip_contracts.connection_projection import (
    resolve_household_relationships as _resolve_household_relationships,
)
from mip_contracts.connection_projection import (
    resolve_relationship_precedence,
)
from mip_contracts.first_party import FamilyRelationshipFact
from mip_contracts.relationships import (
    RelationshipEdge,
    ResearchRelationshipFact,
)


def resolve_relationship_edges(
    edges: Iterable[RelationshipEdge],
) -> RelationshipResolution:
    """Apply supersession, then first-party precedence, to one edge set.

    Order matters and it is this: supersession first, precedence second. A superseded
    first-party edge must not go on outranking a live research edge merely because it was
    once the club's record — the club stopped saying it.
    """

    return resolve_relationship_precedence(edges)


def resolve_household_relationships(
    *,
    first_party: Iterable[FamilyRelationshipFact] = (),
    research: Iterable[ResearchRelationshipFact] = (),
    superseded_first_party_ids: frozenset[str] = frozenset(),
) -> RelationshipResolution:
    """Project both stored shapes into the graph vocabulary and resolve them.

    ``superseded_first_party_ids`` is a parameter rather than something read off the row
    because the first-party path supersedes through canonical revisions, which this layer
    has no business walking. A caller that knows nothing about first-party supersession
    passes nothing and gets the conservative reading: every club edge is live, so every
    club edge outranks.

    Research supersession is *not* a parameter: an edge retired by a later row never
    reaches this function, because the store's default read already excludes it (ADR-0020
    §6.3). Pass ``include_superseded=True`` reads here only if you want the tombstones in
    :attr:`RelationshipResolution.superseded`, and they are marked as such by the caller.
    """

    return _resolve_household_relationships(
        first_party=first_party,
        research=research,
        superseded_first_party_ids=superseded_first_party_ids,
    )


__all__ = [
    "RelationshipResolution",
    "resolve_household_relationships",
    "resolve_relationship_edges",
]
