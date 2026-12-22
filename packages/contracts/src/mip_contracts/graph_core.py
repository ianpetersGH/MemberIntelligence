"""Frozen contracts for the Phase 8.6 graph core and gated co-presence engine.

Three structural facts live here rather than in the engine, because an engine can be
rewritten and a contract cannot be quietly widened:

* **No relationship type is representable.** ``friend``, ``family`` and ``colleague`` are
  not discouraged strings — there is no field they could be written to (F5.3). The tie
  vocabulary is *how a tie was detected*, never *what the tie is*.
* **Evidence is closed per signal kind.** Every kind has its own model with ``extra
  ="forbid"``; there is no free dictionary an implementer could tuck a raw scan row or a
  precise coordinate into. The neighbour model additionally refuses a precise coordinate
  in its anchor references (§3 of the spec), because an exact point beside a coarse
  distance is the de-anonymising pair the band exists to avoid. A street address is not
  refused (ADR-0029, issue #589): anchor references are opaque handles, and the address
  the household lives at is stored on its deed row, not on a graph edge.
* **An edge with no source-backed evidence is unconstructible.** ``source_records`` is
  non-empty by validator on every kind.

The legacy MVP :class:`mip_contracts.domain.GraphEdge` (the flat
``household/member/kind/weight`` projection the household snapshot and scoring already
read) is untouched and remains the *projection* of this richer record. The Phase 8.6
durable record is named :class:`GraphCoreEdge` for that reason — a deviation from the
spec's bare ``GraphEdge``, taken because the older name is exported from the contracts
root and shadowing it would make two different shapes answer to one name.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal, TypeAlias

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from pydantic_core import to_jsonable_python

from .enums import TieKind
from .ids import HouseholdId, PersonId
from .source_chassis import EvidenceScope, canonical_json
from .timeutil import require_aware

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .domain import GraphEdge, TieEvidence

AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
NonBlank = Annotated[str, Field(min_length=1)]

#: Stamped into every rebuild receipt. Bumping it means "these edges were produced by
#: different mechanics", which is exactly when a stored edge set should stop comparing
#: equal to a freshly rebuilt one.
GRAPH_ENGINE_VERSION = "graph-engine-8.6.0"


class GraphSignalKind(StrEnum):
    """How a tie was detected. Deliberately *not* a relationship type (F5.3)."""

    neighbor_proximity = "neighbor_proximity"
    shared_employer = "shared_employer"
    household_party = "household_party"
    rfid_copresence = "rfid_copresence"


#: The Phase 8.6 signal kind projected onto the MVP ``TieKind`` the snapshot, the scorer
#: and the assembler already speak. One-to-one and total, so the projection never invents.
SIGNAL_TO_TIE_KIND: dict[GraphSignalKind, TieKind] = {
    GraphSignalKind.neighbor_proximity: TieKind.neighbor,
    GraphSignalKind.shared_employer: TieKind.employer,
    GraphSignalKind.household_party: TieKind.party,
    GraphSignalKind.rfid_copresence: TieKind.copresence,
}


#: Legacy audit fillers for ``graph_edge.evidence_phrase``, one per signal kind.
#:
#: The ``[Member]`` placeholder remains stored literally for compatibility with historical
#: flat projection rows.  It is not the render contract: S6 will read ``NamedConnection``
#: rows, which retain the member and source-backed evidence needed for staff output.
TIE_EVIDENCE_PHRASE: dict[GraphSignalKind, str] = {
    GraphSignalKind.neighbor_proximity: "lives near [Member]",
    GraphSignalKind.shared_employer: "shares an employer with [Member]",
    GraphSignalKind.household_party: "has appeared on a booking with [Member]",
    GraphSignalKind.rfid_copresence: "appears to ski regularly with [Member]",
}

#: Every phrase is a *possible introducer* observation, never a claim about a
#: relationship. A rail test asserts this vocabulary contains none of these words.
FORBIDDEN_RELATIONSHIP_WORDS: frozenset[str] = frozenset(
    {
        "friend",
        "friends",
        "friendship",
        "family",
        "relative",
        "relatives",
        "colleague",
        "colleagues",
        "partner",
        "spouse",
        "sibling",
        "cousin",
        "acquaintance",
    }
)


class GraphEndpointKind(StrEnum):
    household = "household"
    person = "person"


class NeighborBand(StrEnum):
    """Technical §5 proximity bands. Band boundaries are configuration; the band names
    are not — a render phrase is written against these and nothing finer."""

    same_street = "same_street"
    within_half_mile = "within_half_mile"
    within_two_miles = "within_two_miles"


class GraphExpiryReason(StrEnum):
    """Why a previously current edge stopped being current. Retained for audit."""

    superseded_by_rebuild = "superseded_by_rebuild"
    evidence_withdrawn = "evidence_withdrawn"
    ttl_elapsed = "ttl_elapsed"
    anchor_moved = "anchor_moved"
    employment_superseded = "employment_superseded"
    source_record_revoked = "source_record_revoked"


class GraphSkipReason(StrEnum):
    """A counted, named skip: an edge the rebuild *wanted* to build and could not.

    Two households being far apart is not on this list, and deliberately so. A skip is a
    fact an operator can act on — a missing anchor, an unresolvable endpoint — not the
    ordinary outcome of considering every pair. Counting the ordinary outcome made the
    reason vocabulary grow with the square of the household count and told nobody
    anything.
    """

    anchor_missing = "anchor_missing"
    employment_not_confirmed = "employment_not_confirmed"
    employer_unnormalizable = "employer_unnormalizable"
    party_link_incomplete = "party_link_incomplete"
    endpoint_unresolvable = "endpoint_unresolvable"
    no_member_endpoint = "no_member_endpoint"
    media_unresolved = "media_unresolved"
    media_transferable = "media_transferable"
    copresence_below_persistence = "copresence_below_persistence"
    copresence_below_lift = "copresence_below_lift"
    self_pair = "self_pair"
    #: The edge's own contracts refused it — an anchor reference that carries a precise
    #: coordinate, say. Counted rather than raised: the rail firing is the rail working, and
    #: it costs one edge, not the nightly job (spec §9).
    evidence_refused = "evidence_refused"


# ---------------------------------------------------------------------------------------
# Precise-coordinate content
# ---------------------------------------------------------------------------------------

#: A decimal number with three or more fractional digits — the shape of a geocoded point.
#: This is the one thing an anchor reference may not carry: an exact point beside a
#: 100-metre distance lets a reader trilaterate the other household, which is what the
#: band abstraction exists to prevent. Until ADR-0029 (issue #589) the same validator
#: also refused street-address and ZIP shapes; those are ordinary content now.
_PRECISE_COORDINATE = re.compile(r"-?\d{1,3}\.\d{3,}\b")


def precise_coordinate_like(value: str) -> bool:
    """Whether ``value`` carries a precise decimal coordinate."""

    return bool(_PRECISE_COORDINATE.search(value))


def reject_precise_coordinate(value: str) -> str:
    """Refuse a precise coordinate. Paired with an identical DDL CHECK (spec §3)."""

    if precise_coordinate_like(value):
        raise ValueError(
            "a graph edge never carries a precise coordinate; only a band and a coarse "
            "distance (F5.3, spec 8.6 §3)"
        )
    return value


AnchorRefText = Annotated[str, Field(min_length=1), AfterValidator(reject_precise_coordinate)]


# ---------------------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------------------


class GraphEndpoint(BaseModel):
    """One end of an undirected edge, with the provenance of its own identity.

    Every endpoint names a household — that is the unit the queue, the scorer and the
    dossier are keyed by — and a *person* endpoint additionally names the person. The
    identity provenance is a reference to whatever established the endpoint (an ingest
    source record, a first-party subject node, an operator decision); it is never a
    guess, and 8.6 never merges identities (that is 8.15's authority).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    endpoint_kind: GraphEndpointKind
    household_id: HouseholdId
    person_id: PersonId | None = None
    #: True only for an endpoint whose person/household is a club member.
    is_member: bool = False
    identity_provenance: NonBlank

    @model_validator(mode="after")
    def _person_endpoints_name_a_person(self) -> GraphEndpoint:
        if self.endpoint_kind is GraphEndpointKind.person and self.person_id is None:
            raise ValueError("a person endpoint must name its person")
        if self.endpoint_kind is GraphEndpointKind.household and self.person_id is not None:
            raise ValueError("a household endpoint must not name a person")
        return self

    @property
    def sort_key(self) -> tuple[str, str, str]:
        return (self.endpoint_kind.value, str(self.household_id), str(self.person_id or ""))


# ---------------------------------------------------------------------------------------
# Per-kind evidence. Closed models, never a free dictionary.
# ---------------------------------------------------------------------------------------


#: Coarse enough that the value cannot be trilaterated back to a parcel, fine enough that
#: an operator reading the audit trail can tell a same-street edge from a two-mile one.
NEIGHBOR_DISTANCE_ROUNDING_METERS = 100


class NeighborEvidence(BaseModel):
    """A band, a coarse distance, and the anchor references behind them.

    ``distance_meters`` is rounded to :data:`NEIGHBOR_DISTANCE_ROUNDING_METERS` by the
    builder and re-checked here, so an exact distance — which is a de-anonymising value
    when two anchors are known — cannot be stored even by a caller that means well.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    signal_kind: Literal[GraphSignalKind.neighbor_proximity] = GraphSignalKind.neighbor_proximity
    band: NeighborBand
    distance_meters: int = Field(ge=0)
    anchor_refs: tuple[AnchorRefText, ...] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def _distance_is_coarse(self) -> NeighborEvidence:
        if self.distance_meters % NEIGHBOR_DISTANCE_ROUNDING_METERS:
            raise ValueError(
                "neighbour distance is stored at "
                f"{NEIGHBOR_DISTANCE_ROUNDING_METERS}m precision, never exactly"
            )
        return self


class SharedEmployerEvidence(BaseModel):
    """Both employment fact references and the normalisation that made them equal.

    The employer *name* is not stored here. What is stored is the hash of the normalised
    form plus the normalisation rule id, which is enough to reproduce the match and audit
    it, and not enough to render an employer the underlying facts do not license.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    signal_kind: Literal[GraphSignalKind.shared_employer] = GraphSignalKind.shared_employer
    normalized_employer_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    normalization_rule: NonBlank
    fact_refs: tuple[NonBlank, ...] = Field(min_length=2)


class HouseholdPartyEvidence(BaseModel):
    """Source-declared shared-party membership, and nothing beyond it.

    ``party_links`` counts the canonical ``booking_party`` observations that put the two
    endpoints on the same booking. It asserts co-membership of a party *as the source
    declared it*: not household membership, not a relationship, and never an identity
    merge.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    signal_kind: Literal[GraphSignalKind.household_party] = GraphSignalKind.household_party
    booking_keys: tuple[NonBlank, ...] = Field(min_length=1)
    canonical_event_refs: tuple[NonBlank, ...] = Field(min_length=2)
    party_links: int = Field(ge=1)

    @model_validator(mode="after")
    def _links_match_events(self) -> HouseholdPartyEvidence:
        if self.party_links != len(set(self.booking_keys)):
            raise ValueError("party_links counts distinct bookings, not observations")
        return self


class CoPresenceEvidence(BaseModel):
    """Counts and seasons. Never a raw scan row, a timestamp or a location key.

    ``lift`` is the congestion-normalised PMI-style ratio against each party's
    gate x time-bucket base rate. A value at or below 1.0 means the pair co-scanned no
    more than crowding alone predicts, which is why the builder refuses to construct an
    edge there rather than storing a weak one.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    signal_kind: Literal[GraphSignalKind.rfid_copresence] = GraphSignalKind.rfid_copresence
    co_scans: int = Field(ge=1)
    distinct_days: int = Field(ge=1)
    seasons: tuple[NonBlank, ...] = Field(min_length=1)
    lift: float = Field(gt=1.0)
    scan_refs: tuple[NonBlank, ...] = Field(min_length=1)


GraphEvidence: TypeAlias = Annotated[
    NeighborEvidence | SharedEmployerEvidence | HouseholdPartyEvidence | CoPresenceEvidence,
    Field(discriminator="signal_kind"),
]


# ---------------------------------------------------------------------------------------
# The edge
# ---------------------------------------------------------------------------------------


def graph_edge_id(
    *,
    signal_kind: GraphSignalKind,
    endpoint_a: GraphEndpoint,
    endpoint_b: GraphEndpoint,
    evidence_key: str,
) -> str:
    """Deterministic, undirected, duplicate-proof edge identity.

    Endpoints are sorted before hashing, so ``(a, b)`` and ``(b, a)`` are the same edge
    and a rebuild that walks households in a different order still writes one row.
    """

    first, second = sorted((endpoint_a, endpoint_b), key=lambda end: end.sort_key)
    document = to_jsonable_python(
        [
            signal_kind.value,
            list(first.sort_key),
            list(second.sort_key),
            evidence_key,
        ]
    )
    digest = hashlib.sha256(canonical_json(document).encode()).hexdigest()
    return f"graph-edge-{digest}"


class GraphCoreEdge(BaseModel):
    """One durable, source-backed, expiring graph edge.

    There is no relationship-type field, and adding one would have to survive
    ``extra="forbid"``, the store DDL, the conformance suite and a named rail test.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    edge_id: NonBlank
    signal_kind: GraphSignalKind
    endpoint_a: GraphEndpoint
    endpoint_b: GraphEndpoint
    evidence: GraphEvidence
    strength: float = Field(ge=0.0, le=1.0)
    as_of: AwareDatetime
    expires_at: AwareDatetime
    #: Fact ids, canonical event/revision refs or source-record refs. Never empty.
    source_records: tuple[NonBlank, ...] = Field(min_length=1)
    rebuild_version: NonBlank
    #: ``fixture`` scope is where synthetic proof lives; a production co-presence edge
    #: additionally has to survive the store's activation-gate guard.
    scope: EvidenceScope = EvidenceScope.production

    @model_validator(mode="after")
    def _structural_rules(self) -> GraphCoreEdge:
        if self.evidence.signal_kind is not self.signal_kind:
            raise ValueError("edge signal_kind and evidence signal_kind must agree")
        if self.endpoint_a.sort_key == self.endpoint_b.sort_key:
            raise ValueError("an edge never joins an endpoint to itself")
        if self.endpoint_a.sort_key > self.endpoint_b.sort_key:
            raise ValueError(
                "endpoint_a must be the lower endpoint in sort order; call "
                "canonical_endpoints() rather than storing the pair as it was discovered"
            )
        if self.expires_at <= self.as_of:
            raise ValueError("every edge expires strictly after it was built (spec 8.6 §6)")
        if self.signal_kind is GraphSignalKind.rfid_copresence and (
            self.endpoint_a.endpoint_kind is not GraphEndpointKind.person
            or self.endpoint_b.endpoint_kind is not GraphEndpointKind.person
        ):
            raise ValueError("a co-presence edge joins two resolved people or does not exist")
        return self


def tie_evidence(edge: GraphCoreEdge) -> "TieEvidence":
    """Project closed 8.6 evidence onto the MVP count-only ``TieEvidence``.

    Counts and the band survive; anchor references, fact ids, booking keys and scan
    references do not. That asymmetry is §1's boundary — edge evidence never leaves the
    store — and it lives here rather than in ``mip_graph`` so the store's own snapshot
    projection and the engine's tie query cannot drift on what a reader is allowed to see.
    """

    from .domain import TieEvidence

    evidence = edge.evidence
    if isinstance(evidence, NeighborEvidence):
        return TieEvidence(distance_band=evidence.band.value)
    if isinstance(evidence, SharedEmployerEvidence):
        return TieEvidence(shared_employer_hash=evidence.normalized_employer_hash)
    if isinstance(evidence, HouseholdPartyEvidence):
        return TieEvidence(party_links=evidence.party_links)
    if isinstance(evidence, CoPresenceEvidence):
        return TieEvidence(
            co_scans=evidence.co_scans,
            days=evidence.distinct_days,
            seasons=len(evidence.seasons),
        )
    raise AssertionError(f"unhandled graph evidence {type(evidence).__name__}")


def snapshot_projection(
    edges: Iterable[GraphCoreEdge],
    *,
    allow_copresence: bool,
) -> list["GraphEdge"]:
    """Derive the flat ``graph_edge`` rows the household snapshot reads.

    This is where the durable 8.6 edge set becomes the MVP-shaped projection that
    ``social_boost`` and legacy ranking surfaces already consume.  S6 will make new staff
    output read ``NamedConnection`` rather than this legacy phrase filler. It lives in contracts rather than in
    ``mip_graph`` because *both* stores call it: a projection computed twice,
    differently, is a projection that eventually disagrees with itself.

    Two exclusions are applied here, and independently re-applied by the engine's own tie
    query, because this is the path that reaches a render: fixture-scoped edges and
    co-presence while the capability is inactive. Where a pair holds more than one edge of
    the same tie kind — two shared employers, say — the strongest wins, with ``edge_id``
    order breaking a draw so the choice is deterministic.
    """

    from .domain import GraphEdge

    best: dict[tuple[str, str, str], GraphEdge] = {}
    for edge in sorted(edges, key=lambda item: item.edge_id):
        if edge.scope is not EvidenceScope.production:
            continue
        if edge.signal_kind is GraphSignalKind.rfid_copresence and not allow_copresence:
            continue
        for near, far in (
            (edge.endpoint_a, edge.endpoint_b),
            (edge.endpoint_b, edge.endpoint_a),
        ):
            if not far.is_member or far.person_id is None:
                continue
            kind = SIGNAL_TO_TIE_KIND[edge.signal_kind]
            key = (str(near.household_id), str(far.person_id), kind.value)
            candidate = GraphEdge(
                household_id=near.household_id,
                member_id=far.person_id,
                kind=kind,
                normalized_weight=edge.strength,
                evidence=tie_evidence(edge),
                built_at=edge.as_of,
                evidence_phrase=TIE_EVIDENCE_PHRASE[edge.signal_kind],
                edge_id=edge.edge_id,
            )
            held = best.get(key)
            if held is None or candidate.normalized_weight > held.normalized_weight:
                best[key] = candidate
    return [best[key] for key in sorted(best)]


def canonical_endpoints(
    first: GraphEndpoint, second: GraphEndpoint
) -> tuple[GraphEndpoint, GraphEndpoint]:
    """Endpoints in the one order an edge is allowed to store them."""

    ordered = sorted((first, second), key=lambda end: end.sort_key)
    return ordered[0], ordered[1]


def far_endpoint(edge: GraphCoreEdge, household: HouseholdId) -> GraphEndpoint | None:
    """The endpoint that is *not* ``household``, or ``None`` if the edge is not incident."""

    if edge.endpoint_a.household_id == household:
        return edge.endpoint_b
    if edge.endpoint_b.household_id == household:
        return edge.endpoint_a
    return None


class ExpiredGraphEdge(BaseModel):
    """An append-only history row: the edge as it stood, plus why it stopped being current."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    edge: GraphCoreEdge
    expired_at: AwareDatetime
    expiry_reason: GraphExpiryReason
    #: The rebuild that retired it; ``None`` only for a TTL sweep outside a rebuild.
    expired_by_rebuild: NonBlank | None = None


class GraphRebuildSkip(BaseModel):
    """A counted, named refusal to build one edge."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: GraphSkipReason
    count: int = Field(ge=1)


class GraphRebuildReceipt(BaseModel):
    """What one rebuild did. ``content_checksum`` is the determinism proof.

    The checksum covers the edge set only — not the wall-clock timings — so "the same
    store state rebuilds to the same graph" is a comparison anyone can make, in memory
    or in PostgreSQL.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    rebuild_version: NonBlank
    engine_version: NonBlank = GRAPH_ENGINE_VERSION
    as_of: AwareDatetime
    edge_count: int = Field(ge=0)
    expired_count: int = Field(ge=0)
    by_signal: tuple[tuple[GraphSignalKind, int], ...] = ()
    skips: tuple[GraphRebuildSkip, ...] = ()
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    #: Whether this edge set contains any co-presence edges at all.
    copresence_included: bool = False
    #: True whenever the ``access_rfid`` capability was **not** active with every gate
    #: affirmative — the ordinary case. A gated rebuild may still carry co-presence
    #: edges, but only fixture-scoped ones, and those never reach a production read.
    #: Recorded rather than inferred, so a receipt states which regime produced it.
    copresence_gated: bool = True

    @model_validator(mode="after")
    def _counts_agree(self) -> GraphRebuildReceipt:
        if sum(count for _, count in self.by_signal) != self.edge_count:
            raise ValueError("by_signal must partition edge_count")
        counted = any(
            kind is GraphSignalKind.rfid_copresence and count for kind, count in self.by_signal
        )
        if counted != self.copresence_included:
            raise ValueError(
                "copresence_included must agree with the co-presence rows in by_signal"
            )
        return self


def graph_edge_set_checksum(edges: tuple[GraphCoreEdge, ...] | list[GraphCoreEdge]) -> str:
    """Order-independent identity of an edge set (edge ids are already deterministic)."""

    document = to_jsonable_python(
        sorted((edge.model_dump(mode="json") for edge in edges), key=lambda row: row["edge_id"])
    )
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


__all__ = [
    "GRAPH_ENGINE_VERSION",
    "NEIGHBOR_DISTANCE_ROUNDING_METERS",
    "FORBIDDEN_RELATIONSHIP_WORDS",
    "SIGNAL_TO_TIE_KIND",
    "TIE_EVIDENCE_PHRASE",
    "AnchorRefText",
    "CoPresenceEvidence",
    "ExpiredGraphEdge",
    "GraphCoreEdge",
    "GraphEndpoint",
    "GraphEndpointKind",
    "GraphEvidence",
    "GraphExpiryReason",
    "GraphRebuildReceipt",
    "GraphRebuildSkip",
    "GraphSignalKind",
    "GraphSkipReason",
    "HouseholdPartyEvidence",
    "NeighborBand",
    "NeighborEvidence",
    "SharedEmployerEvidence",
    "canonical_endpoints",
    "far_endpoint",
    "graph_edge_id",
    "graph_edge_set_checksum",
    "precise_coordinate_like",
    "reject_precise_coordinate",
    "snapshot_projection",
    "tie_evidence",
]
