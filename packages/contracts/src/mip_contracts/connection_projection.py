"""The named-connection read model (issue #450, control D25).

Until this module existed, a detected tie reached staff as one fixed registry phrase
("Possible connection to a current member") plus a sort effect. The member's identity, the kind of
evidence, the distance band, the employer, the booking count, the dates and the evidence
links were all present in the store and unrenderable. This module is the shape that carries
them, and the rails that stop it carrying more than the evidence supports; S6 owns wiring it
into digest and dossier render paths.

Four structural facts live here rather than in a renderer:

* **A possible connection is not a relationship.** :class:`ConnectionStatus` separates
  ``declared`` (the club's own record), ``sourced`` (a confirmed public source) and
  ``possible`` (an inferred overlap — neighbour, employer, co-presence, institutional
  path). A ``possible`` row cannot carry a relationship label, cannot carry a
  :class:`RelationshipDetail`, and cannot print any word in
  :data:`~mip_contracts.graph_core.FORBIDDEN_RELATIONSHIP_WORDS` (D26, F5.3). Presenting a
  possible path as a named relationship is a fabrication finding, so it is a validator and
  not a review note.

* **Absence is named, never negative.** Every :class:`ConnectionKind` appears in
  :class:`HouseholdConnections`, with a :class:`ConnectionAvailability` saying *why* it is
  empty — nothing found, capability inactive, never derived, or everything expired. F5.4:
  missing inputs are unknown, not poor opportunity.

* **Identity comes from an id, never from a name.** The counterpart of a connection is a
  :class:`~mip_contracts.ids.PersonId` taken off an edge endpoint; the display name is
  resolved *from* that id by a caller-supplied lookup. This module never matches, keys,
  compares or fuzzes a name, and a test asserts by AST that it imports no name-matching
  helper. A same-surname member with no edge can therefore never appear on a household.

* **One underlying event, one connection.** The projection groups by counterpart, kind and
  the *underlying event set*: two edges describing one booking or one employment fact
  become one connection with merged evidence references, and a count counts distinct
  bookings or days, never observations.

What is deliberately *not* here: any store read, any renderer, any scoring. The functions
are pure — edges, relationship edges and lookup callables in, models out — so the digest,
the dossier and the operator surfaces cannot drift on what a connection means.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, TypeAlias, runtime_checkable

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from .affiliation import OverlapClass
from .first_party import FamilyRelationshipFact
from .graph_core import (
    FORBIDDEN_RELATIONSHIP_WORDS,
    NEIGHBOR_DISTANCE_ROUNDING_METERS,
    CoPresenceEvidence,
    GraphCoreEdge,
    GraphSignalKind,
    HouseholdPartyEvidence,
    NeighborBand,
    NeighborEvidence,
    SharedEmployerEvidence,
)
from .ids import HouseholdId, PersonId
from .relationships import (
    RelationshipConfidence,
    RelationshipEdge,
    RelationshipOrigin,
    RelationshipType,
    ResearchRelationshipFact,
    first_party_edge,
    research_edge,
)
from .source_chassis import EvidenceScope
from .timeutil import require_aware

AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
NonBlank = Annotated[str, Field(min_length=1)]

__all__ = [
    "BookingDetail",
    "CONNECTION_KIND_LABEL",
    "CONNECTION_STATUS_LABEL",
    "CoPresenceDetail",
    "ConnectionAvailability",
    "ConnectionDetail",
    "ConnectionEvidenceRef",
    "ConnectionKind",
    "ConnectionKindSummary",
    "ConnectionSkip",
    "ConnectionSkipReason",
    "ConnectionStatus",
    "EmployerDetail",
    "FORBIDDEN_RELATIONSHIP_WORDS",
    "HouseholdConnections",
    "InstitutionalPathDetail",
    "NamedConnection",
    "NeighborDetail",
    "RELATIONSHIP_LABEL",
    "RelationshipDetail",
    "ReportedRelationshipDetail",
    "ResolvedRelationshipEdges",
    "RelationshipPrecedence",
    "STRENGTH_BAND_THRESHOLDS",
    "StrengthBand",
    "SIGNAL_TO_CONNECTION_KIND",
    "assemble_household_connections",
    "connections_from_graph_edges",
    "connections_from_relationship_edges",
    "resolve_relationship_precedence",
    "resolve_household_relationships",
    "stale_connection_kinds",
    "strength_band_for",
]


class ConnectionKind(StrEnum):
    """What connects the two households. Still *how it was detected*, never *what it is*.

    The two relationship members are the exception that proves the rule: they exist only
    for rows whose relationship type came from the club's own record or a confirmed public
    source, and nothing may write one from an inferred overlap.
    """

    neighbor_proximity = "neighbor_proximity"
    shared_employer = "shared_employer"
    shared_booking = "shared_booking"
    rfid_copresence = "rfid_copresence"
    declared_relationship = "declared_relationship"
    sourced_relationship = "sourced_relationship"
    institutional_path = "institutional_path"


class ConnectionStatus(StrEnum):
    """How much the evidence licenses a reader to believe.

    ``declared`` is the club's own record. ``sourced`` is a confirmed public source.
    ``possible`` is an overlap someone still has to check — and the whole point of the
    three-way split is that a ``possible`` row can never be read as either of the others.
    """

    declared = "declared"
    sourced = "sourced"
    possible = "possible"


class ConnectionAvailability(StrEnum):
    """Why a kind is empty. Four distinct empties, none of them a negative signal."""

    #: At least one connection of this kind.
    populated = "populated"
    #: The kind ran and found nothing.
    no_evidence = "no_evidence"
    #: The capability behind the kind is gated off (co-presence behind its RFID gates).
    source_inactive = "source_inactive"
    #: Nothing has ever derived this kind for this household (institutional paths).
    not_derived = "not_derived"
    #: Every candidate edge of this kind has expired.
    stale_only = "stale_only"


class ConnectionSkipReason(StrEnum):
    """Why an admitted relationship fact did not become a member connection.

    A skip is audit material, not a negative relationship finding. In particular, an
    unassigned first-party subject node must never be recovered by a display-name match.
    """

    relationship_unrepresentable = "relationship_unrepresentable"
    endpoint_unresolvable = "endpoint_unresolvable"
    counterpart_not_member = "counterpart_not_member"
    counterpart_same_household = "counterpart_same_household"
    counterpart_name_unavailable = "counterpart_name_unavailable"


class ConnectionSkip(BaseModel):
    """One relationship fact deliberately omitted from a household projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: NonBlank
    reason: ConnectionSkipReason
    endpoint_ids: tuple[NonBlank, ...] = Field(min_length=1)


#: The Phase 8.6 detection kind projected onto the render vocabulary. Total, one-to-one,
#: so the projection never has to invent a kind for an edge it was handed.
SIGNAL_TO_CONNECTION_KIND: dict[GraphSignalKind, ConnectionKind] = {
    GraphSignalKind.neighbor_proximity: ConnectionKind.neighbor_proximity,
    GraphSignalKind.shared_employer: ConnectionKind.shared_employer,
    GraphSignalKind.household_party: ConnectionKind.shared_booking,
    GraphSignalKind.rfid_copresence: ConnectionKind.rfid_copresence,
}

#: The staff vocabulary (plan §3.2.1). Deliberately plain: a status label is the first and
#: often the only thing a reader takes off the row.
CONNECTION_STATUS_LABEL: dict[ConnectionStatus, str] = {
    ConnectionStatus.declared: "Club record",
    ConnectionStatus.sourced: "Public source",
    ConnectionStatus.possible: "Possible connection",
}

CONNECTION_KIND_LABEL: dict[ConnectionKind, str] = {
    ConnectionKind.neighbor_proximity: "Lives nearby",
    ConnectionKind.shared_employer: "Shares an employer",
    ConnectionKind.shared_booking: "Shared booking",
    ConnectionKind.rfid_copresence: "Skis alongside",
    ConnectionKind.declared_relationship: "Relationship on record",
    ConnectionKind.sourced_relationship: "Relationship on record",
    ConnectionKind.institutional_path: "Shared institution",
}

#: How a relationship type prints. Only ``declared`` and ``sourced`` rows ever reach this
#: table, which is why it may use relationship words at all.
RELATIONSHIP_LABEL: dict[RelationshipType, str] = {
    RelationshipType.SPOUSE: "Spouse",
    RelationshipType.PARTNER: "Partner",
    RelationshipType.PARENT: "Parent",
    RelationshipType.CHILD: "Child",
    RelationshipType.CHILD_IN_LAW: "Child-in-law",
    RelationshipType.SIBLING: "Sibling",
    RelationshipType.CO_OWNER: "Co-owner",
    RelationshipType.CO_PARTY: "On a booking together",
    RelationshipType.CO_RESIDENT: "Lives in the same household",
}

StrengthBand: TypeAlias = Literal["strong", "moderate", "weak"]

#: Plan §3.2.2: staff see a band, an audit sees the float. The cut points are the
#: neighbour band strengths, so ``same_street`` reads strong and ``within_two_miles`` weak.
STRENGTH_BAND_THRESHOLDS: tuple[tuple[float, StrengthBand], ...] = (
    (0.45, "strong"),
    (0.25, "moderate"),
)


def strength_band_for(strength: float | None) -> StrengthBand | None:
    """The band a strength prints as, or ``None`` when there is no strength."""

    if strength is None:
        return None
    for cut, band in STRENGTH_BAND_THRESHOLDS:
        if strength >= cut:
            return band
    return "weak"


def _contains_relationship_word(text: str) -> str | None:
    """The first forbidden relationship word in ``text``, or ``None``.

    Word-boundary matching on a lowercased token split, so "Partnership Drive" in an
    address-shaped explanation does not trip the rail while "is a partner of" does.
    """

    tokens = {token.strip(".,;:!?()[]\"'").lower() for token in text.split()}
    for word in sorted(FORBIDDEN_RELATIONSHIP_WORDS):
        if word in tokens:
            return word
    return None


# ---------------------------------------------------------------------------------------
# Evidence references
# ---------------------------------------------------------------------------------------


class ConnectionEvidenceRef(BaseModel):
    """One resolvable pointer at the thing that licensed the connection.

    ``evidence_id`` is a graph edge id, a relationship fact id, an affiliation path id or
    an evidence record id — whichever the ``evidence_kind`` says. ``source_label`` and
    ``source_date`` are the provenance a reader is entitled to see; the raw underlying row
    is not, which is why ``underlying_event_keys`` exists for deduplication and is never a
    render field.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: NonBlank
    evidence_kind: Literal[
        "graph_edge",
        "relationship_fact",
        "affiliation_path",
        "evidence_record",
    ]
    source_label: NonBlank
    source_ref: str | None = None
    source_date: date | None = None
    as_of: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None
    #: Booking keys, fact refs, scan refs or anchor refs. Internal: the dedup identity of
    #: the underlying event, never rendered.
    underlying_event_keys: tuple[NonBlank, ...] = ()


# ---------------------------------------------------------------------------------------
# Per-kind detail. Closed models; there is no free dictionary.
# ---------------------------------------------------------------------------------------


class NeighborDetail(BaseModel):
    """A band and a coarse distance, re-validated at 100 m on the way out.

    The rounding is re-checked here rather than trusted from the edge because this is the
    model a renderer reads: an exact distance beside a known anchor is the de-anonymising
    pair the band exists to prevent, and it must not become renderable by a code path that
    skipped :class:`~mip_contracts.graph_core.NeighborEvidence`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ConnectionKind.neighbor_proximity] = ConnectionKind.neighbor_proximity
    band: NeighborBand
    distance_meters: int = Field(ge=0)

    @model_validator(mode="after")
    def _distance_is_coarse(self) -> NeighborDetail:
        if self.distance_meters % NEIGHBOR_DISTANCE_ROUNDING_METERS:
            raise ValueError(
                "neighbour distance renders at "
                f"{NEIGHBOR_DISTANCE_ROUNDING_METERS}m precision, never exactly"
            )
        return self


class EmployerDetail(BaseModel):
    """The employer name when the underlying facts license it, and the facts either way.

    ``employer_name`` is ``None`` when the referenced facts are not render-eligible (plan
    §3.2.4). The edge stores a hash and the hash never renders; a caller that cannot
    resolve a render-eligible name passes ``None`` and the row prints without one.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ConnectionKind.shared_employer] = ConnectionKind.shared_employer
    employer_name: str | None = None
    fact_refs: tuple[NonBlank, ...] = Field(min_length=2)


class BookingDetail(BaseModel):
    """Distinct bookings and the span they cover. Bookings, never observations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ConnectionKind.shared_booking] = ConnectionKind.shared_booking
    distinct_bookings: int = Field(ge=1)
    first_seen: date | None = None
    last_seen: date | None = None

    @model_validator(mode="after")
    def _span_is_ordered(self) -> BookingDetail:
        if self.first_seen and self.last_seen and self.last_seen < self.first_seen:
            raise ValueError("a booking span ends on or after it starts")
        return self


class CoPresenceDetail(BaseModel):
    """Counts and season names. Never a scan timestamp, a gate or a location key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ConnectionKind.rfid_copresence] = ConnectionKind.rfid_copresence
    co_scans: int = Field(ge=1)
    distinct_days: int = Field(ge=1)
    seasons: tuple[NonBlank, ...] = Field(min_length=1)


class RelationshipDetail(BaseModel):
    """A relationship type, reachable only from a declared or sourced row.

    :class:`NamedConnection` refuses this detail on a ``possible`` row. That refusal is
    D26/F5.3 expressed as a type error rather than a convention: an inferred overlap has
    no field it could write a relationship type into.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ConnectionKind.declared_relationship, ConnectionKind.sourced_relationship]
    relationship_type: RelationshipType
    confidence: RelationshipConfidence
    origin: RelationshipOrigin


class ReportedRelationshipDetail(BaseModel):
    """An unverified research claim, retained only for the Markdown audit.

    This deliberately is not :class:`RelationshipDetail`: probable and unresolved research
    claims are possible connections, not a relationship assertion rendered to staff. The
    claimed type is available to the audit renderer as ``reported as SPOUSE (unverified)``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ConnectionKind.sourced_relationship] = ConnectionKind.sourced_relationship
    reported_relationship_type: RelationshipType
    confidence: Literal[RelationshipConfidence.probable, RelationshipConfidence.unresolved]
    origin: Literal[RelationshipOrigin.research] = RelationshipOrigin.research


class InstitutionalPathDetail(BaseModel):
    """A shared-institution path from #257, always a possibility and never a relationship.

    ``overlap_class`` consumes #257's closed vocabulary. ``explanation`` is the neutral,
    display-sized projection of the typed path explanation; the organization name is kept
    separate so the validator checks only authored prose and never rejects a legitimate name
    such as ``Riverbend Seminary``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ConnectionKind.institutional_path] = ConnectionKind.institutional_path
    organization_name: NonBlank
    organization_kind: NonBlank
    overlap_class: OverlapClass
    explanation: NonBlank
    path_id: NonBlank


ConnectionDetail: TypeAlias = (
    NeighborDetail
    | EmployerDetail
    | BookingDetail
    | CoPresenceDetail
    | RelationshipDetail
    | ReportedRelationshipDetail
    | InstitutionalPathDetail
)


# ---------------------------------------------------------------------------------------
# The connection
# ---------------------------------------------------------------------------------------

#: Declared before sourced before possible, everywhere a connection is ordered.
_STATUS_RANK: dict[ConnectionStatus, int] = {
    ConnectionStatus.declared: 0,
    ConnectionStatus.sourced: 1,
    ConnectionStatus.possible: 2,
}


class NamedConnection(BaseModel):
    """One named member, one kind of evidence, and the references behind it.

    The counterpart is identified by :attr:`counterpart_person_id`; the display name is
    what a caller resolved *from* that id. Nothing in this module derives a person from a
    name, so a row can only name someone an edge already named.

    :attr:`counterpart_is_member` is required to be ``True``. S1 keeps the model
    member-only because every consumer (digest pick, dossier block, score reason) means
    "connection to a current member"; admitting a non-member counterpart is a deliberate
    contract change with its own review, not something a caller may do by passing a flag.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    counterpart_person_id: PersonId
    counterpart_household_id: HouseholdId
    counterpart_display_name: NonBlank
    counterpart_is_member: bool = True
    kind: ConnectionKind
    status: ConnectionStatus
    #: A relationship word, printable only on a declared or sourced row.
    relation_label: str | None = None
    detail: ConnectionDetail
    evidence: tuple[ConnectionEvidenceRef, ...] = Field(min_length=1)
    strength: float | None = Field(default=None, ge=0.0, le=1.0)
    strength_band: StrengthBand | None = None
    as_of: AwareDatetime

    @model_validator(mode="after")
    def _structural_rules(self) -> NamedConnection:
        if self.detail.kind is not self.kind:
            raise ValueError("connection kind and detail kind must agree")
        if not self.counterpart_is_member:
            raise ValueError(
                "a named connection names a current member; a non-member counterpart is a "
                "contract change, not a flag (issue #450 S1)"
            )
        if self.status is ConnectionStatus.possible:
            if self.relation_label is not None:
                raise ValueError(
                    "a possible connection carries no relationship label (D26/F5.3); "
                    "presenting a possible path as a relationship is a fabrication"
                )
            if isinstance(self.detail, RelationshipDetail):
                raise ValueError(
                    "a possible connection cannot carry a relationship detail (D26/F5.3)"
                )
            explanation = getattr(self.detail, "explanation", "") or ""
            if isinstance(self.detail, InstitutionalPathDetail):
                # The authored explanation template is the guarded span. Organization
                # names are evidence data and can legitimately contain words such as
                # "Friends"; they are substituted only after this logical check.
                explanation = explanation.casefold().replace(
                    self.detail.organization_name.casefold(), ""
                )
            for field, text in (
                ("relation_label", self.relation_label or ""),
                ("detail.explanation", explanation),
            ):
                word = _contains_relationship_word(text)
                if word is not None:
                    raise ValueError(
                        f"a possible connection never uses the relationship word "
                        f"{word!r} ({field}); it states the overlap and stops (F5.3)"
                    )
        if self.strength_band != strength_band_for(self.strength):
            raise ValueError(
                "strength_band is derived from strength; call strength_band_for() rather "
                "than setting a band the float does not support"
            )
        if self.household_id == self.counterpart_household_id:
            raise ValueError("a connection joins two households, never one to itself")
        return self

    @property
    def status_label(self) -> str:
        return CONNECTION_STATUS_LABEL[self.status]

    @property
    def kind_label(self) -> str:
        return CONNECTION_KIND_LABEL[self.kind]

    @property
    def sort_key(self) -> tuple[int, float, int, str, str, str]:
        """Declared first, then strongest, then stable by ids.

        Strength sorts descending; a row with no strength sorts after every scored row of
        the same status rather than ahead of a weak one.
        """

        return (
            _STATUS_RANK[self.status],
            -(self.strength if self.strength is not None else -1.0),
            int(
                isinstance(self.detail, InstitutionalPathDetail)
                and self.detail.overlap_class is OverlapClass.no_overlap
            ),
            str(self.counterpart_person_id),
            self.kind.value,
            self.evidence[0].evidence_id,
        )


class ConnectionKindSummary(BaseModel):
    """One kind's row in the household table: populated, or a named reason it is not."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ConnectionKind
    availability: ConnectionAvailability
    count: int = Field(ge=0)
    connections: tuple[NamedConnection, ...] = ()

    @model_validator(mode="after")
    def _availability_matches_content(self) -> ConnectionKindSummary:
        if self.count != len(self.connections):
            raise ValueError("count is the number of connections carried, not a separate claim")
        populated = self.availability is ConnectionAvailability.populated
        if populated != (self.count > 0):
            raise ValueError(
                "availability is 'populated' exactly when the kind carries rows; an empty "
                "kind states why it is empty (F5.4)"
            )
        for connection in self.connections:
            if connection.kind is not self.kind:
                raise ValueError("a kind summary carries only its own kind")
        return self


class HouseholdConnections(BaseModel):
    """Every kind, for one household, populated or explained.

    The table is total by validator: a renderer iterating it cannot silently omit a kind,
    and a kind with nothing in it renders its availability sentence rather than nothing at
    all. That is F5.4 — absence is unknown, not a negative — made structural.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    as_of: AwareDatetime
    by_kind: tuple[ConnectionKindSummary, ...]
    #: Audit-only omissions from relationship projection; never interpreted as no evidence.
    skips: tuple[ConnectionSkip, ...] = ()

    @model_validator(mode="after")
    def _table_is_total(self) -> HouseholdConnections:
        kinds = tuple(summary.kind for summary in self.by_kind)
        if kinds != tuple(ConnectionKind):
            raise ValueError(
                "by_kind carries exactly one summary per ConnectionKind, in enum order"
            )
        for summary in self.by_kind:
            for connection in summary.connections:
                if connection.household_id != self.household_id:
                    raise ValueError("every connection belongs to this household")
        if self.skips != tuple(
            sorted(
                self.skips,
                key=lambda skip: (skip.evidence_id, skip.reason.value, skip.endpoint_ids),
            )
        ):
            raise ValueError("connection skips have one stable audit order")
        return self

    @property
    def connections(self) -> tuple[NamedConnection, ...]:
        """Every row, in the one order every surface renders."""

        rows = [row for summary in self.by_kind for row in summary.connections]
        return tuple(sorted(rows, key=lambda row: row.sort_key))

    def digest_pick(self) -> NamedConnection | None:
        """The single row the digest line names, or ``None``.

        Declared outranks sourced outranks possible *before* strength, so a club record
        beats a stronger inferred overlap. The assessment's finding, as a method.
        """

        rows = self.connections
        return rows[0] if rows else None

    def strongest_possible(self) -> NamedConnection | None:
        """The leading ``possible`` row, for surfaces that separate the two registers."""

        rows = [row for row in self.connections if row.status is ConnectionStatus.possible]
        return rows[0] if rows else None

    def summary_for(self, kind: ConnectionKind) -> ConnectionKindSummary:
        """The row for one kind. Total by validator, so this never returns ``None``."""

        for summary in self.by_kind:
            if summary.kind is kind:
                return summary
        raise AssertionError(f"unhandled connection kind {kind}")  # pragma: no cover


# ---------------------------------------------------------------------------------------
# Projection from graph edges
# ---------------------------------------------------------------------------------------

DisplayName: TypeAlias = Callable[[PersonId], str | None]
"""Resolve a person id to a name a caller is allowed to print, or ``None``."""

FactText: TypeAlias = Callable[[str], str | None]
"""Resolve a fact reference to render-eligible text, or ``None`` when it is not."""

EventDate: TypeAlias = Callable[[str], date | None]
"""Resolve a canonical revision reference to its effective date, when retained."""

RelationshipEvidence: TypeAlias = Callable[
    [RelationshipEdge, ConnectionStatus], ConnectionEvidenceRef
]
"""Resolve the source-bearing fact behind a normalized relationship edge."""


def _event_keys(edge: GraphCoreEdge) -> tuple[str, ...]:
    """The underlying-event identity of an edge, for deduplication.

    Booking keys for a party edge, fact references for an employer edge, scan references
    for co-presence, anchor references for a neighbour edge. Two edges sharing one of these
    describe one underlying event and become one connection.
    """

    evidence = edge.evidence
    if isinstance(evidence, NeighborEvidence):
        return tuple(sorted(evidence.anchor_refs))
    if isinstance(evidence, SharedEmployerEvidence):
        return tuple(sorted(evidence.fact_refs))
    if isinstance(evidence, HouseholdPartyEvidence):
        return tuple(sorted(set(evidence.booking_keys)))
    if isinstance(evidence, CoPresenceEvidence):
        return tuple(sorted(set(evidence.scan_refs)))
    raise AssertionError(  # pragma: no cover - the union is closed
        f"unhandled graph evidence {type(evidence).__name__}"
    )


def _candidate_edges(
    edges: Iterable[GraphCoreEdge],
    *,
    household: HouseholdId,
    allow_copresence: bool,
) -> list[tuple[GraphCoreEdge, PersonId, HouseholdId]]:
    """Production edges incident on ``household`` whose far endpoint is a named member.

    Expiry is *not* applied here: :func:`stale_connection_kinds` needs to know which kinds
    had candidates that were only excluded because they had expired, which is the
    difference between "nothing found" and "everything is stale".
    """

    found: list[tuple[GraphCoreEdge, PersonId, HouseholdId]] = []
    for edge in sorted(edges, key=lambda item: item.edge_id):
        if edge.scope is not EvidenceScope.production:
            continue
        if edge.signal_kind is GraphSignalKind.rfid_copresence and not allow_copresence:
            continue
        for near, far in (
            (edge.endpoint_a, edge.endpoint_b),
            (edge.endpoint_b, edge.endpoint_a),
        ):
            if near.household_id != household:
                continue
            if not far.is_member or far.person_id is None:
                continue
            if far.household_id == household:
                continue
            found.append((edge, far.person_id, far.household_id))
    return found


def _detail_for(
    edge: GraphCoreEdge,
    *,
    group: Sequence[GraphCoreEdge],
    fact_text: FactText,
    event_date: EventDate | None,
) -> ConnectionDetail:
    """The render detail for a deduplicated group, led by its strongest edge."""

    evidence = edge.evidence
    if isinstance(evidence, NeighborEvidence):
        return NeighborDetail(band=evidence.band, distance_meters=evidence.distance_meters)
    if isinstance(evidence, SharedEmployerEvidence):
        refs: list[str] = []
        for member in group:
            assert isinstance(member.evidence, SharedEmployerEvidence)
            refs.extend(member.evidence.fact_refs)
        ordered_refs = tuple(sorted(set(refs)))
        name: str | None = None
        for ref in ordered_refs:
            resolved = fact_text(ref)
            if resolved:
                name = resolved
                break
        return EmployerDetail(employer_name=name, fact_refs=ordered_refs)
    if isinstance(evidence, HouseholdPartyEvidence):
        keys: set[str] = set()
        dates: set[date] = set()
        for member in group:
            assert isinstance(member.evidence, HouseholdPartyEvidence)
            keys.update(member.evidence.booking_keys)
            if event_date is not None:
                dates.update(
                    resolved_date
                    for ref in member.evidence.canonical_event_refs
                    if (resolved_date := event_date(ref)) is not None
                )
        return BookingDetail(
            distinct_bookings=len(keys),
            first_seen=min(dates) if dates else None,
            last_seen=max(dates) if dates else None,
        )
    if isinstance(evidence, CoPresenceEvidence):
        seasons: set[str] = set()
        for member in group:
            assert isinstance(member.evidence, CoPresenceEvidence)
            seasons.update(member.evidence.seasons)
        return CoPresenceDetail(
            co_scans=evidence.co_scans,
            distinct_days=evidence.distinct_days,
            seasons=tuple(sorted(seasons)),
        )
    raise AssertionError(  # pragma: no cover - the union is closed
        f"unhandled graph evidence {type(evidence).__name__}"
    )


def _merge_on_shared_events(
    rows: Sequence[tuple[GraphCoreEdge, PersonId, HouseholdId]],
) -> list[list[tuple[GraphCoreEdge, PersonId, HouseholdId]]]:
    """Group edges that share at least one underlying event key.

    The plan specifies a dedup key of ``(person, kind, frozenset(event keys))``. Transitive
    grouping on a *shared* key is the same rule where the sets are equal and strictly
    stronger where they overlap — two party edges that each name booking ``B`` plus one of
    their own still describe one booking. Over-merging is not reachable: the caller has
    already partitioned by counterpart and kind, and within one pair and one kind a shared
    booking key, fact ref or scan ref is the same underlying event by construction.
    """

    groups: list[list[tuple[GraphCoreEdge, PersonId, HouseholdId]]] = []
    group_keys: list[set[str]] = []
    for row in rows:
        keys = set(_event_keys(row[0]))
        hits = [index for index, existing in enumerate(group_keys) if existing & keys]
        if not hits:
            groups.append([row])
            group_keys.append(keys)
            continue
        target = hits[0]
        groups[target].append(row)
        group_keys[target] |= keys
        for index in reversed(hits[1:]):
            groups[target].extend(groups.pop(index))
            group_keys[target] |= group_keys.pop(index)
    return groups


def connections_from_graph_edges(
    edges: Iterable[GraphCoreEdge],
    *,
    household: HouseholdId,
    as_of: datetime,
    display_name: DisplayName,
    fact_text: FactText,
    allow_copresence: bool,
    event_date: EventDate | None = None,
) -> list[NamedConnection]:
    """Project Phase 8.6 edges onto named connections for one household.

    Excluded, each for a reason that already exists elsewhere in the stack: fixture-scoped
    edges, co-presence while the capability is gated off, edges that expired on or before
    ``as_of``, and edges whose far endpoint is not a named member. A counterpart whose
    ``display_name`` does not resolve is skipped rather than printed as an id — a row with
    no name is a row a reader cannot act on, and guessing one is the wrong-person failure.
    """

    require_aware(as_of)
    live = [
        row
        for row in _candidate_edges(edges, household=household, allow_copresence=allow_copresence)
        if row[0].expires_at > as_of
    ]

    by_pair: dict[tuple[str, ConnectionKind], list[tuple[GraphCoreEdge, PersonId, HouseholdId]]]
    by_pair = {}
    for row in live:
        kind = SIGNAL_TO_CONNECTION_KIND[row[0].signal_kind]
        by_pair.setdefault((str(row[1]), kind), []).append(row)

    connections: list[NamedConnection] = []
    for (_, kind), rows in by_pair.items():
        for group in _merge_on_shared_events(rows):
            ordered = sorted(group, key=lambda item: (-item[0].strength, item[0].edge_id))
            lead_edge, person_id, counterpart_household = ordered[0]
            name = display_name(person_id)
            if not name:
                continue
            evidence = tuple(
                ConnectionEvidenceRef(
                    evidence_id=member.edge_id,
                    evidence_kind="graph_edge",
                    source_label=CONNECTION_KIND_LABEL[kind],
                    source_ref=member.source_records[0],
                    source_date=member.as_of.date(),
                    as_of=member.as_of,
                    expires_at=member.expires_at,
                    underlying_event_keys=_event_keys(member),
                )
                for member, _, _ in sorted(ordered, key=lambda item: item[0].edge_id)
            )
            strength = lead_edge.strength
            connections.append(
                NamedConnection(
                    household_id=household,
                    counterpart_person_id=person_id,
                    counterpart_household_id=counterpart_household,
                    counterpart_display_name=name,
                    counterpart_is_member=True,
                    kind=kind,
                    status=ConnectionStatus.possible,
                    relation_label=None,
                    detail=_detail_for(
                        lead_edge,
                        group=[member for member, _, _ in ordered],
                        fact_text=fact_text,
                        event_date=event_date,
                    ),
                    evidence=evidence,
                    strength=strength,
                    strength_band=strength_band_for(strength),
                    as_of=max(member.as_of for member, _, _ in ordered),
                )
            )
    return sorted(connections, key=lambda row: row.sort_key)


def stale_connection_kinds(
    edges: Iterable[GraphCoreEdge],
    *,
    household: HouseholdId,
    as_of: datetime,
    allow_copresence: bool,
) -> frozenset[ConnectionKind]:
    """Kinds whose every candidate edge has expired.

    The difference between :attr:`ConnectionAvailability.no_evidence` and
    :attr:`ConnectionAvailability.stale_only`: a kind that once had evidence and now has
    only expired evidence is not the same answer as a kind that never found any.
    """

    require_aware(as_of)
    seen: set[ConnectionKind] = set()
    live: set[ConnectionKind] = set()
    for edge, _, _ in _candidate_edges(
        edges, household=household, allow_copresence=allow_copresence
    ):
        kind = SIGNAL_TO_CONNECTION_KIND[edge.signal_kind]
        seen.add(kind)
        if edge.expires_at > as_of:
            live.add(kind)
    return frozenset(seen - live)


# ---------------------------------------------------------------------------------------
# Projection from relationship edges
# ---------------------------------------------------------------------------------------


@runtime_checkable
class ResolvedRelationshipEdges(Protocol):
    """The precedence-resolved edge set, structurally.

    ``mip_graph.relationships.RelationshipResolution`` satisfies this. It is named
    structurally rather than imported because ``mip_contracts`` is the base of the
    dependency rail and may not import a component package.
    """

    @property
    def resolved(self) -> tuple[RelationshipEdge, ...]: ...


class RelationshipPrecedence(BaseModel):
    """The pure, precedence-resolved relationship set used by every projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    resolved: tuple[RelationshipEdge, ...] = ()
    demoted: tuple[RelationshipEdge, ...] = ()
    superseded: tuple[RelationshipEdge, ...] = ()
    skips: tuple[ConnectionSkip, ...] = ()

    @property
    def pairs(self) -> frozenset[tuple[str, str]]:
        """The live pairs, retained for the graph precedence compatibility surface."""

        return frozenset(edge.pair for edge in self.resolved)


def resolve_relationship_precedence(
    edges: Iterable[RelationshipEdge],
) -> RelationshipPrecedence:
    """Exclude superseded rows, then let a club record win per unordered pair."""

    candidates = list(edges)
    superseded = [edge for edge in candidates if edge.superseded]
    live = [edge for edge in candidates if not edge.superseded]
    first_party_pairs = {
        edge.pair for edge in live if edge.origin is RelationshipOrigin.first_party
    }
    resolved = [
        edge
        for edge in live
        if not (edge.origin is RelationshipOrigin.research and edge.pair in first_party_pairs)
    ]
    demoted = [
        edge
        for edge in live
        if edge.origin is RelationshipOrigin.research and edge.pair in first_party_pairs
    ]

    def ordered(rows: Iterable[RelationshipEdge]) -> tuple[RelationshipEdge, ...]:
        return tuple(
            sorted(
                rows,
                key=lambda edge: (
                    edge.pair,
                    edge.relationship_type.value,
                    edge.origin.value,
                    edge.edge_id,
                ),
            )
        )

    return RelationshipPrecedence(
        resolved=ordered(resolved), demoted=ordered(demoted), superseded=ordered(superseded)
    )


def resolve_household_relationships(
    *,
    first_party: Iterable[FamilyRelationshipFact] = (),
    research: Iterable[ResearchRelationshipFact] = (),
    superseded_first_party_ids: frozenset[str] = frozenset(),
) -> RelationshipPrecedence:
    """Adapt stored relationship facts and apply the common precedence rule.

    The two typed inputs preserve the origin boundary while keeping the composition pure.
    """

    edges: list[RelationshipEdge] = []
    skips: list[ConnectionSkip] = []
    for row in first_party:
        edge = first_party_edge(
            row, superseded=row.relationship_fact_id in superseded_first_party_ids
        )
        if edge is not None:
            edges.append(edge)
        else:
            skips.append(
                ConnectionSkip(
                    evidence_id=row.relationship_fact_id,
                    reason=ConnectionSkipReason.relationship_unrepresentable,
                    endpoint_ids=(
                        row.subject_node_id,
                        row.related_subject_node_id,
                    ),
                )
            )
    research_rows = tuple(research)
    retired_ids = {
        row.supersedes_fact_id for row in research_rows if row.supersedes_fact_id is not None
    }
    edges.extend(
        research_edge(
            row,
            superseded=row.relationship_fact_id in retired_ids,
        )
        for row in research_rows
    )
    resolution = resolve_relationship_precedence(edges)
    return resolution.model_copy(
        update={
            "skips": tuple(
                sorted(
                    skips,
                    key=lambda skip: (skip.evidence_id, skip.reason.value, skip.endpoint_ids),
                )
            )
        }
    )


#: A subject node id or research subject key, resolved to the person it belongs to.
#: ``None`` when no product assignment exists — the Phase 8.17 ``endpoint_unresolvable``
#: case, which is skipped and never guessed (plan §3.2.8).
PersonOfNode: TypeAlias = Callable[[str], tuple[PersonId, HouseholdId, bool] | None]


def connections_from_relationship_edges(
    resolution: ResolvedRelationshipEdges,
    *,
    household: HouseholdId,
    as_of: datetime,
    display_name: DisplayName,
    person_of_node: PersonOfNode,
    evidence_for_edge: RelationshipEvidence | None = None,
    skips: list[ConnectionSkip] | None = None,
) -> list[NamedConnection]:
    """Project resolved relationship edges onto declared and sourced connections.

    Status follows provenance: a first-party edge is ``declared`` (the club's own record),
    a research edge at :attr:`RelationshipConfidence.confirmed` is ``sourced``.

    Probable and unresolved research rows remain visible as ``possible`` connections. Their
    claimed type is held in :class:`ReportedRelationshipDetail` for the Markdown audit, while
    their staff-facing ``relation_label`` stays ``None``. Dropping them would turn a sourced
    uncertainty into an absence claim and violate D25/F5.4.

    ``person_of_node`` resolves both endpoints; an endpoint with no product assignment is
    skipped rather than guessed.
    """

    require_aware(as_of)
    connections: list[NamedConnection] = []
    audit_skips = skips if skips is not None else []
    audit_skips.extend(getattr(resolution, "skips", ()))
    kind: Literal[ConnectionKind.declared_relationship, ConnectionKind.sourced_relationship]
    for edge in resolution.resolved:
        if edge.superseded:
            continue
        detail: RelationshipDetail | ReportedRelationshipDetail
        if edge.origin is RelationshipOrigin.research:
            kind = ConnectionKind.sourced_relationship
            if edge.confidence is RelationshipConfidence.confirmed:
                status = ConnectionStatus.sourced
                relation_label = RELATIONSHIP_LABEL[edge.relationship_type]
                detail = RelationshipDetail(
                    kind=kind,
                    relationship_type=edge.relationship_type,
                    confidence=edge.confidence,
                    origin=edge.origin,
                )
            else:
                status = ConnectionStatus.possible
                relation_label = None
                detail = ReportedRelationshipDetail(
                    kind=kind,
                    reported_relationship_type=edge.relationship_type,
                    confidence=edge.confidence,
                    origin=edge.origin,
                )
        else:
            kind = ConnectionKind.declared_relationship
            status = ConnectionStatus.declared
            relation_label = RELATIONSHIP_LABEL[edge.relationship_type]
            detail = RelationshipDetail(
                kind=kind,
                relationship_type=edge.relationship_type,
                confidence=edge.confidence,
                origin=edge.origin,
            )

        for near_node, far_node in (
            (edge.source_person_id, edge.target_person_id),
            (edge.target_person_id, edge.source_person_id),
        ):
            near = person_of_node(near_node)
            far = person_of_node(far_node)
            if near is None or far is None:
                if near is not None and near[1] == household and far is None:
                    audit_skips.append(
                        ConnectionSkip(
                            evidence_id=edge.edge_id,
                            reason=ConnectionSkipReason.endpoint_unresolvable,
                            endpoint_ids=tuple(sorted((near_node, far_node))),
                        )
                    )
                continue
            if near[1] != household:
                continue
            far_person, far_household, far_is_member = far
            if not far_is_member:
                audit_skips.append(
                    ConnectionSkip(
                        evidence_id=edge.edge_id,
                        reason=ConnectionSkipReason.counterpart_not_member,
                        endpoint_ids=tuple(sorted((near_node, far_node))),
                    )
                )
                continue
            if far_household == household:
                audit_skips.append(
                    ConnectionSkip(
                        evidence_id=edge.edge_id,
                        reason=ConnectionSkipReason.counterpart_same_household,
                        endpoint_ids=tuple(sorted((near_node, far_node))),
                    )
                )
                continue
            name = display_name(far_person)
            if not name:
                audit_skips.append(
                    ConnectionSkip(
                        evidence_id=edge.edge_id,
                        reason=ConnectionSkipReason.counterpart_name_unavailable,
                        endpoint_ids=tuple(sorted((near_node, far_node))),
                    )
                )
                continue
            source_date = edge.valid_from.date() if edge.valid_from else None
            evidence = (
                evidence_for_edge(edge, status)
                if evidence_for_edge is not None
                else ConnectionEvidenceRef(
                    evidence_id=edge.edge_id,
                    evidence_kind="relationship_fact",
                    source_label=CONNECTION_STATUS_LABEL[status],
                    source_ref=edge.edge_id,
                    source_date=source_date,
                    underlying_event_keys=(edge.edge_id,),
                )
            )
            connections.append(
                NamedConnection(
                    household_id=household,
                    counterpart_person_id=far_person,
                    counterpart_household_id=far_household,
                    counterpart_display_name=name,
                    counterpart_is_member=True,
                    kind=kind,
                    status=status,
                    relation_label=relation_label,
                    detail=detail,
                    evidence=(evidence,),
                    strength=None,
                    strength_band=None,
                    as_of=as_of,
                )
            )
    grouped: dict[tuple[str, str, str, str], list[NamedConnection]] = {}
    for connection in connections:
        relationship_detail = connection.detail
        if isinstance(relationship_detail, RelationshipDetail):
            relationship_type = relationship_detail.relationship_type
        elif isinstance(relationship_detail, ReportedRelationshipDetail):
            relationship_type = relationship_detail.reported_relationship_type
        else:  # pragma: no cover - this function constructs relationship details only
            raise AssertionError("relationship projection produced a non-relationship detail")
        grouped.setdefault(
            (
                str(connection.counterpart_person_id),
                str(connection.counterpart_household_id),
                connection.kind.value,
                relationship_type.value,
            ),
            [],
        ).append(connection)

    deduplicated: list[NamedConnection] = []
    for group in grouped.values():
        ordered = sorted(group, key=lambda row: row.sort_key)
        lead = ordered[0]
        combined_evidence: list[ConnectionEvidenceRef] = []
        seen_evidence: set[str] = set()
        for row in ordered:
            for item in row.evidence:
                if item.evidence_id not in seen_evidence:
                    combined_evidence.append(item)
                    seen_evidence.add(item.evidence_id)
        deduplicated.append(
            lead.model_copy(
                update={
                    "evidence": tuple(combined_evidence),
                    "as_of": max(row.as_of for row in ordered),
                }
            )
        )
    return sorted(deduplicated, key=lambda row: row.sort_key)


# ---------------------------------------------------------------------------------------
# The household table
# ---------------------------------------------------------------------------------------


def assemble_household_connections(
    connections: Iterable[NamedConnection],
    *,
    household: HouseholdId,
    as_of: datetime,
    copresence_active: bool,
    institutional_paths_derived: bool = False,
    stale_kinds: frozenset[ConnectionKind] = frozenset(),
) -> HouseholdConnections:
    """Build the total per-kind table, with a named reason for every empty kind.

    ``institutional_paths_derived`` defaults to ``False`` because #257's affiliation paths
    are not on ``main`` for every household yet: the honest answer for a household no
    rebuild has covered is :attr:`ConnectionAvailability.not_derived`, not "none found".
    """

    require_aware(as_of)
    grouped: dict[ConnectionKind, list[NamedConnection]] = {kind: [] for kind in ConnectionKind}
    for connection in connections:
        if connection.household_id != household:
            raise ValueError("every connection assembled belongs to the named household")
        grouped[connection.kind].append(connection)

    summaries: list[ConnectionKindSummary] = []
    for kind in ConnectionKind:
        rows = tuple(sorted(grouped[kind], key=lambda row: row.sort_key))
        if rows:
            availability = ConnectionAvailability.populated
        elif kind is ConnectionKind.rfid_copresence and not copresence_active:
            availability = ConnectionAvailability.source_inactive
        elif kind is ConnectionKind.institutional_path and not institutional_paths_derived:
            availability = ConnectionAvailability.not_derived
        elif kind in stale_kinds:
            availability = ConnectionAvailability.stale_only
        else:
            availability = ConnectionAvailability.no_evidence
        summaries.append(
            ConnectionKindSummary(
                kind=kind,
                availability=availability,
                count=len(rows),
                connections=rows,
            )
        )
    return HouseholdConnections(
        household_id=household,
        as_of=as_of,
        by_kind=tuple(summaries),
    )
