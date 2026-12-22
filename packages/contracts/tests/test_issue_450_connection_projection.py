"""Issue #450 S1 — the named-connection contract and its rails.

The failure this file is written against is the one the plan names: a projection that
*looks* populated because a fixture seeded one happy kind and never seeded the negative
cases. So every negative is seeded explicitly — a same-surname member with no edge, an
expired edge, two party edges describing one booking, a co-presence edge while the
capability is gated, an unconfirmed research relationship, an endpoint with no assignment.
"""

from __future__ import annotations

import ast
import pathlib
from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from mip_contracts import connection_projection
from mip_contracts.connection_projection import (
    BookingDetail,
    ConnectionAvailability,
    ConnectionEvidenceRef,
    ConnectionKind,
    ConnectionKindSummary,
    ConnectionSkipReason,
    ConnectionStatus,
    CoPresenceDetail,
    EmployerDetail,
    HouseholdConnections,
    InstitutionalPathDetail,
    NamedConnection,
    NeighborDetail,
    RelationshipDetail,
    ReportedRelationshipDetail,
    assemble_household_connections,
    connections_from_graph_edges,
    connections_from_relationship_edges,
    resolve_household_relationships,
    stale_connection_kinds,
    strength_band_for,
)
from mip_contracts.first_party import (
    AgeEligibility,
    FamilyRelationshipClass,
    FamilyRelationshipFact,
    OriginClass,
)
from mip_contracts.graph_core import (
    CoPresenceEvidence,
    GraphCoreEdge,
    GraphEndpoint,
    GraphEndpointKind,
    GraphSignalKind,
    HouseholdPartyEvidence,
    NeighborBand,
    NeighborEvidence,
    SharedEmployerEvidence,
    canonical_endpoints,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipEdge,
    RelationshipOrigin,
    RelationshipType,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.store import FirstPartyRelationshipReader, GraphEdgeReader

NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
SOON = NOW + timedelta(days=30)
PAST = NOW - timedelta(days=1)

SUBJECT_HH = HouseholdId("hh-candidate")
MEMBER_HH = HouseholdId("hh-member")
OTHER_HH = HouseholdId("hh-other")

BEN = PersonId("person-clement-whitlow")
#: The trap: a *different* member whose surname matches and who has no edge at all.
REED = PersonId("person-reed-whitlow")
CANDIDATE = PersonId("person-candidate")

NAMES = {
    BEN: "Clement Whitlow",
    REED: "Reed Whitlow",
    CANDIDATE: "Dana Candidate",
}


def display_name(person_id: PersonId) -> str | None:
    return NAMES.get(person_id)


def no_fact_text(ref: str) -> str | None:
    return None


def _endpoint(
    household: HouseholdId, person: PersonId | None = None, *, is_member: bool = False
) -> GraphEndpoint:
    return GraphEndpoint(
        endpoint_kind=(
            GraphEndpointKind.person if person is not None else GraphEndpointKind.household
        ),
        household_id=household,
        person_id=person,
        is_member=is_member,
        identity_provenance="source-record-1",
    )


def _edge(
    edge_id: str,
    *,
    signal_kind: GraphSignalKind,
    evidence: object,
    near: GraphEndpoint | None = None,
    far: GraphEndpoint | None = None,
    strength: float = 0.5,
    expires_at: datetime = SOON,
    as_of: datetime = NOW - timedelta(days=1),
    scope: EvidenceScope = EvidenceScope.production,
) -> GraphCoreEdge:
    near = near or _endpoint(SUBJECT_HH, CANDIDATE)
    far = far or _endpoint(MEMBER_HH, BEN, is_member=True)
    endpoint_a, endpoint_b = canonical_endpoints(near, far)
    return GraphCoreEdge(
        edge_id=edge_id,
        signal_kind=signal_kind,
        endpoint_a=endpoint_a,
        endpoint_b=endpoint_b,
        evidence=evidence,
        strength=strength,
        as_of=as_of,
        expires_at=expires_at,
        source_records=("source-record-1",),
        rebuild_version="graph-engine-8.6.0",
        scope=scope,
    )


def _party_edge(edge_id: str, *, booking_keys: tuple[str, ...], **kwargs: object) -> GraphCoreEdge:
    return _edge(
        edge_id,
        signal_kind=GraphSignalKind.household_party,
        evidence=HouseholdPartyEvidence(
            booking_keys=booking_keys,
            canonical_event_refs=tuple(f"rev-{key}" for key in booking_keys) + ("rev-extra",),
            party_links=len(set(booking_keys)),
        ),
        **kwargs,  # type: ignore[arg-type]
    )


def _neighbor_edge(edge_id: str, **kwargs: object) -> GraphCoreEdge:
    return _edge(
        edge_id,
        signal_kind=GraphSignalKind.neighbor_proximity,
        evidence=NeighborEvidence(
            band=NeighborBand.same_street,
            distance_meters=200,
            anchor_refs=(f"anchor-{edge_id}-a", f"anchor-{edge_id}-b"),
        ),
        **kwargs,  # type: ignore[arg-type]
    )


def _copresence_edge(edge_id: str, **kwargs: object) -> GraphCoreEdge:
    return _edge(
        edge_id,
        signal_kind=GraphSignalKind.rfid_copresence,
        evidence=CoPresenceEvidence(
            co_scans=9,
            distinct_days=4,
            seasons=("2025-26",),
            lift=2.4,
            scan_refs=(f"scan-{edge_id}",),
        ),
        **kwargs,  # type: ignore[arg-type]
    )


def _possible_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "household_id": SUBJECT_HH,
        "counterpart_person_id": BEN,
        "counterpart_household_id": MEMBER_HH,
        "counterpart_display_name": "Clement Whitlow",
        "kind": ConnectionKind.neighbor_proximity,
        "status": ConnectionStatus.possible,
        "detail": NeighborDetail(band=NeighborBand.same_street, distance_meters=200),
        "evidence": (
            ConnectionEvidenceRef(
                evidence_id="graph-edge-1",
                evidence_kind="graph_edge",
                source_label="Lives nearby",
            ),
        ),
        "strength": 0.6,
        "strength_band": "strong",
        "as_of": NOW,
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------------------
# Construction rails
# ---------------------------------------------------------------------------------------


def test_a_possible_connection_cannot_carry_a_relationship_label() -> None:
    with pytest.raises(ValidationError, match="no relationship label"):
        NamedConnection(**_possible_row(relation_label="Sibling"))  # type: ignore[arg-type]


def test_a_possible_connection_cannot_carry_a_relationship_detail() -> None:
    detail = RelationshipDetail(
        kind=ConnectionKind.sourced_relationship,
        relationship_type=RelationshipType.SIBLING,
        confidence=RelationshipConfidence.confirmed,
        origin=RelationshipOrigin.research,
    )
    with pytest.raises(ValidationError):
        NamedConnection(
            **_possible_row(kind=ConnectionKind.sourced_relationship, detail=detail)  # type: ignore[arg-type]
        )


def test_a_possible_institutional_path_cannot_use_a_relationship_word() -> None:
    """#450 S7 renders #257 paths as possible rows; an explanation is free text."""

    detail = InstitutionalPathDetail(
        organization_name="River Valley Trust",
        organization_kind="board",
        overlap_class="confirmed_overlap",
        explanation="Served on the same board; a colleague of the member",
        path_id="path-1",
    )
    with pytest.raises(ValidationError, match="relationship word"):
        NamedConnection(
            **_possible_row(kind=ConnectionKind.institutional_path, detail=detail)  # type: ignore[arg-type]
        )

    allowed = InstitutionalPathDetail(
        organization_name="River Valley Trust",
        organization_kind="board",
        overlap_class="confirmed_overlap",
        explanation="Both served on this board between 2019 and 2022",
        path_id="path-1",
    )
    row = NamedConnection(
        **_possible_row(kind=ConnectionKind.institutional_path, detail=allowed)  # type: ignore[arg-type]
    )
    assert row.status_label == "Possible connection"


def test_institutional_path_detail_uses_the_affiliation_overlap_vocabulary() -> None:
    with pytest.raises(ValidationError, match="confirmed_overlap"):
        InstitutionalPathDetail(
            organization_name="River Valley Trust",
            organization_kind="board",
            overlap_class="overlapping_tenure",
            explanation="Dates overlap",
            path_id="path-1",
        )


def test_kind_and_detail_must_agree() -> None:
    with pytest.raises(ValidationError, match="detail kind must agree"):
        NamedConnection(**_possible_row(kind=ConnectionKind.shared_booking))  # type: ignore[arg-type]


def test_a_named_connection_names_a_member() -> None:
    with pytest.raises(ValidationError, match="names a current member"):
        NamedConnection(**_possible_row(counterpart_is_member=False))  # type: ignore[arg-type]


def test_strength_band_is_derived_not_asserted() -> None:
    with pytest.raises(ValidationError, match="derived from strength"):
        NamedConnection(**_possible_row(strength=0.1, strength_band="strong"))  # type: ignore[arg-type]
    assert strength_band_for(0.45) == "strong"
    assert strength_band_for(0.25) == "moderate"
    assert strength_band_for(0.24) == "weak"
    assert strength_band_for(None) is None


def test_by_kind_must_be_total_and_ordered() -> None:
    partial = (
        ConnectionKindSummary(
            kind=ConnectionKind.neighbor_proximity,
            availability=ConnectionAvailability.no_evidence,
            count=0,
        ),
    )
    with pytest.raises(ValidationError, match="one summary per ConnectionKind"):
        HouseholdConnections(household_id=SUBJECT_HH, as_of=NOW, by_kind=partial)


def test_an_empty_kind_may_not_claim_to_be_populated() -> None:
    with pytest.raises(ValidationError, match="populated"):
        ConnectionKindSummary(
            kind=ConnectionKind.shared_booking,
            availability=ConnectionAvailability.populated,
            count=0,
        )


# ---------------------------------------------------------------------------------------
# Event deduplication (protected surface)
# ---------------------------------------------------------------------------------------


def test_two_party_edges_for_one_booking_are_one_connection() -> None:
    edges = [
        _party_edge("graph-edge-a", booking_keys=("booking-1",), strength=0.4),
        _party_edge("graph-edge-b", booking_keys=("booking-1",), strength=0.7),
    ]
    rows = connections_from_graph_edges(
        edges,
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
        event_date=lambda ref: {
            "rev-booking-1": date(2025, 1, 15),
            "rev-extra": date(2025, 2, 20),
        }.get(ref),
    )
    assert len(rows) == 1
    detail = rows[0].detail
    assert isinstance(detail, BookingDetail)
    assert detail.distinct_bookings == 1, "one booking observed twice is one booking"
    assert (detail.first_seen, detail.last_seen) == (date(2025, 1, 15), date(2025, 2, 20))
    assert {ref.evidence_id for ref in rows[0].evidence} == {"graph-edge-a", "graph-edge-b"}
    assert rows[0].strength == 0.7


def test_overlapping_booking_sets_merge_and_count_distinct_bookings() -> None:
    edges = [
        _party_edge("graph-edge-a", booking_keys=("booking-1", "booking-2")),
        _party_edge("graph-edge-b", booking_keys=("booking-2", "booking-3")),
    ]
    rows = connections_from_graph_edges(
        edges,
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
    )
    assert len(rows) == 1
    detail = rows[0].detail
    assert isinstance(detail, BookingDetail)
    assert detail.distinct_bookings == 3
    assert detail.first_seen is None
    assert detail.last_seen is None


def test_disjoint_bookings_stay_separate_connections() -> None:
    edges = [
        _party_edge("graph-edge-a", booking_keys=("booking-1",)),
        _party_edge("graph-edge-b", booking_keys=("booking-9",)),
    ]
    rows = connections_from_graph_edges(
        edges,
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
    )
    assert len(rows) == 2


# ---------------------------------------------------------------------------------------
# Wrong-person refusal (protected surface)
# ---------------------------------------------------------------------------------------


def test_a_same_surname_member_without_an_edge_never_appears() -> None:
    """Reed Whitlow is a member with a matching surname and no edge. He must not surface."""

    edges = [_neighbor_edge("graph-edge-a")]
    rows = connections_from_graph_edges(
        edges,
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
    )
    assert [row.counterpart_person_id for row in rows] == [BEN]
    assert REED not in {row.counterpart_person_id for row in rows}
    assert all(row.counterpart_display_name == "Clement Whitlow" for row in rows)


def test_a_counterpart_whose_name_does_not_resolve_is_skipped_not_guessed() -> None:
    far = _endpoint(OTHER_HH, PersonId("person-unknown"), is_member=True)
    rows = connections_from_graph_edges(
        [_neighbor_edge("graph-edge-a", far=far)],
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
    )
    assert rows == []


def test_the_projection_imports_no_name_matching_helper() -> None:
    """The module resolves people by id only; a name-only lookup path must not exist."""

    source = pathlib.Path(connection_projection.__file__).read_text()
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.update(alias.name for alias in node.names)
            imported.add(node.module or "")
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    forbidden = {"candidate_name_key", "names_holder", "normalize_name", "parse_name"}
    assert not (imported & forbidden), f"name-matching helper imported: {imported & forbidden}"
    assert "mip_ingest" not in " ".join(imported)


# ---------------------------------------------------------------------------------------
# Exclusions and availability
# ---------------------------------------------------------------------------------------


def test_an_expired_edge_is_excluded_and_its_kind_reads_stale_only() -> None:
    edges = [_neighbor_edge("graph-edge-a", expires_at=PAST, as_of=PAST - timedelta(days=10))]
    rows = connections_from_graph_edges(
        edges,
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
    )
    assert rows == []
    stale = stale_connection_kinds(edges, household=SUBJECT_HH, as_of=NOW, allow_copresence=False)
    assert stale == frozenset({ConnectionKind.neighbor_proximity})

    table = assemble_household_connections(
        rows,
        household=SUBJECT_HH,
        as_of=NOW,
        copresence_active=False,
        stale_kinds=stale,
    )
    assert (
        table.summary_for(ConnectionKind.neighbor_proximity).availability
        is ConnectionAvailability.stale_only
    )
    assert (
        table.summary_for(ConnectionKind.shared_employer).availability
        is ConnectionAvailability.no_evidence
    )


def test_copresence_is_never_a_row_while_the_capability_is_gated() -> None:
    edges = [_copresence_edge("graph-edge-a")]
    rows = connections_from_graph_edges(
        edges,
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
    )
    assert rows == []
    assert (
        stale_connection_kinds(edges, household=SUBJECT_HH, as_of=NOW, allow_copresence=False)
        == frozenset()
    ), "a gated kind is inactive, not stale"

    table = assemble_household_connections(
        rows, household=SUBJECT_HH, as_of=NOW, copresence_active=False
    )
    assert (
        table.summary_for(ConnectionKind.rfid_copresence).availability
        is ConnectionAvailability.source_inactive
    )

    active = connections_from_graph_edges(
        edges,
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=True,
    )
    assert len(active) == 1
    assert isinstance(active[0].detail, CoPresenceDetail)


def test_a_fixture_scoped_edge_never_reaches_a_render() -> None:
    rows = connections_from_graph_edges(
        [_neighbor_edge("graph-edge-a", scope=EvidenceScope.fixture)],
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
    )
    assert rows == []


def test_institutional_paths_read_not_derived_before_257_lands() -> None:
    table = assemble_household_connections(
        [], household=SUBJECT_HH, as_of=NOW, copresence_active=True
    )
    assert (
        table.summary_for(ConnectionKind.institutional_path).availability
        is ConnectionAvailability.not_derived
    )
    assert [summary.kind for summary in table.by_kind] == list(ConnectionKind)


# ---------------------------------------------------------------------------------------
# Employer name policy
# ---------------------------------------------------------------------------------------


def test_the_employer_name_prints_only_from_a_render_eligible_fact() -> None:
    edge = _edge(
        "graph-edge-a",
        signal_kind=GraphSignalKind.shared_employer,
        evidence=SharedEmployerEvidence(
            normalized_employer_hash="a" * 64,
            normalization_rule="rule-1",
            fact_refs=("fact-1", "fact-2"),
        ),
    )
    withheld = connections_from_graph_edges(
        [edge],
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=no_fact_text,
        allow_copresence=False,
    )
    detail = withheld[0].detail
    assert isinstance(detail, EmployerDetail)
    assert detail.employer_name is None
    assert "a" * 64 not in str(withheld[0].model_dump()), "the employer hash never renders"

    eligible = connections_from_graph_edges(
        [edge],
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        fact_text=lambda ref: "Kingfisher Capital" if ref == "fact-2" else None,
        allow_copresence=False,
    )
    resolved = eligible[0].detail
    assert isinstance(resolved, EmployerDetail)
    assert resolved.employer_name == "Kingfisher Capital"


# ---------------------------------------------------------------------------------------
# Relationship projection
# ---------------------------------------------------------------------------------------


class _Resolution:
    """Structural stand-in for ``mip_graph.relationships.RelationshipResolution``."""

    def __init__(self, edges: tuple[RelationshipEdge, ...]) -> None:
        self.resolved = edges


NODES = {
    "node-candidate": (CANDIDATE, SUBJECT_HH, False),
    "node-ben": (BEN, MEMBER_HH, True),
    "node-reed": (REED, MEMBER_HH, True),
}


def person_of_node(node_id: str) -> tuple[PersonId, HouseholdId, bool] | None:
    return NODES.get(node_id)


def _relationship_edge(
    *,
    origin: RelationshipOrigin,
    confidence: RelationshipConfidence,
    target: str = "node-ben",
    edge_id: str = "family-relationship-1",
) -> RelationshipEdge:
    return RelationshipEdge(
        edge_id=edge_id,
        source_person_id="node-candidate",
        target_person_id=target,
        relationship_type=RelationshipType.SIBLING,
        origin=origin,
        confidence=confidence,
        valid_from=datetime(2024, 6, 1, tzinfo=UTC),
    )


def test_a_first_party_relationship_is_declared_and_may_name_the_relationship() -> None:
    rows = connections_from_relationship_edges(
        _Resolution(
            (
                _relationship_edge(
                    origin=RelationshipOrigin.first_party,
                    confidence=RelationshipConfidence.confirmed,
                ),
            )
        ),
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        person_of_node=person_of_node,
    )
    assert len(rows) == 1
    assert rows[0].status is ConnectionStatus.declared
    assert rows[0].kind is ConnectionKind.declared_relationship
    assert rows[0].relation_label == "Sibling"
    assert rows[0].status_label == "Club record"
    assert rows[0].evidence[0].source_date == date(2024, 6, 1)


def test_a_confirmed_research_relationship_is_sourced() -> None:
    def evidence_for_edge(
        edge: RelationshipEdge, status: ConnectionStatus
    ) -> ConnectionEvidenceRef:
        suffix = edge.edge_id.rsplit("-", 1)[-1]
        return ConnectionEvidenceRef(
            evidence_id=edge.edge_id,
            evidence_kind="relationship_fact",
            source_label="Public source",
            source_ref=f"https://example.org/relationship/{suffix}",
            source_date=date(2024, 6, int(suffix)),
            underlying_event_keys=("same-sibling-relationship",),
        )

    rows = connections_from_relationship_edges(
        _Resolution(
            (
                _relationship_edge(
                    origin=RelationshipOrigin.research,
                    confidence=RelationshipConfidence.confirmed,
                    edge_id="family-relationship-1",
                ),
                _relationship_edge(
                    origin=RelationshipOrigin.research,
                    confidence=RelationshipConfidence.confirmed,
                    edge_id="family-relationship-2",
                ),
            )
        ),
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        person_of_node=person_of_node,
        evidence_for_edge=evidence_for_edge,
    )
    assert [row.status for row in rows] == [ConnectionStatus.sourced]
    assert rows[0].status_label == "Public source"
    assert [item.source_ref for item in rows[0].evidence] == [
        "https://example.org/relationship/1",
        "https://example.org/relationship/2",
    ]


@pytest.mark.parametrize(
    "confidence", [RelationshipConfidence.probable, RelationshipConfidence.unresolved]
)
def test_an_unconfirmed_research_relationship_produces_no_connection(
    confidence: RelationshipConfidence,
) -> None:
    """D25: a sourced uncertainty is visible, but never printed as a relationship."""

    rows = connections_from_relationship_edges(
        _Resolution(
            (_relationship_edge(origin=RelationshipOrigin.research, confidence=confidence),)
        ),
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        person_of_node=person_of_node,
    )
    assert len(rows) == 1
    assert rows[0].status is ConnectionStatus.possible
    assert rows[0].relation_label is None
    assert isinstance(rows[0].detail, ReportedRelationshipDetail)
    assert rows[0].detail.reported_relationship_type is RelationshipType.SIBLING


def test_an_unassigned_subject_node_is_skipped_not_guessed() -> None:
    skips = []
    rows = connections_from_relationship_edges(
        _Resolution(
            (
                _relationship_edge(
                    origin=RelationshipOrigin.first_party,
                    confidence=RelationshipConfidence.confirmed,
                    target="node-with-no-assignment",
                ),
            )
        ),
        household=SUBJECT_HH,
        as_of=NOW,
        display_name=display_name,
        person_of_node=person_of_node,
        skips=skips,
    )
    assert rows == []
    assert [skip.reason for skip in skips] == [ConnectionSkipReason.endpoint_unresolvable]


def test_guardian_fact_is_a_visible_unrepresentable_relationship_skip() -> None:
    """S4 retains a ruled-out club fact in the audit rather than silently dropping it."""

    resolution = resolve_household_relationships(
        first_party=(
            FamilyRelationshipFact(
                relationship_fact_id="family-relationship-guardian",
                revision_id="revision-guardian",
                source_id="source-club",
                evidence_scope=EvidenceScope.production,
                origin_class=OriginClass.live,
                subject_node_id="node-candidate",
                related_subject_node_id="node-ben",
                relationship_class=FamilyRelationshipClass.guardian_of,
                related_age_eligibility=AgeEligibility.adult,
                declared_basis="source_household",
                effective_at=NOW,
            ),
        )
    )

    assert resolution.resolved == ()
    assert [(skip.reason, skip.evidence_id) for skip in resolution.skips] == [
        (ConnectionSkipReason.relationship_unrepresentable, "family-relationship-guardian")
    ]


# ---------------------------------------------------------------------------------------
# Ordering
# ---------------------------------------------------------------------------------------


def _declared_row(**overrides: object) -> NamedConnection:
    row: dict[str, object] = {
        "household_id": SUBJECT_HH,
        "counterpart_person_id": REED,
        "counterpart_household_id": OTHER_HH,
        "counterpart_display_name": "Reed Whitlow",
        "kind": ConnectionKind.declared_relationship,
        "status": ConnectionStatus.declared,
        "relation_label": "Spouse",
        "detail": RelationshipDetail(
            kind=ConnectionKind.declared_relationship,
            relationship_type=RelationshipType.SPOUSE,
            confidence=RelationshipConfidence.confirmed,
            origin=RelationshipOrigin.first_party,
        ),
        "evidence": (
            ConnectionEvidenceRef(
                evidence_id="family-relationship-1",
                evidence_kind="relationship_fact",
                source_label="Club record",
            ),
        ),
        "as_of": NOW,
    }
    row.update(overrides)
    return NamedConnection(**row)  # type: ignore[arg-type]


def test_digest_pick_prefers_a_declared_row_over_a_stronger_possible_one() -> None:
    strong_possible = NamedConnection(**_possible_row(strength=0.99, strength_band="strong"))  # type: ignore[arg-type]
    table = assemble_household_connections(
        [strong_possible, _declared_row()],
        household=SUBJECT_HH,
        as_of=NOW,
        copresence_active=True,
        institutional_paths_derived=True,
    )
    pick = table.digest_pick()
    assert pick is not None
    assert pick.status is ConnectionStatus.declared
    assert pick.relation_label == "Spouse"
    strongest_possible = table.strongest_possible()
    assert strongest_possible is not None
    assert strongest_possible.strength == 0.99


def test_ordering_is_deterministic_regardless_of_input_order() -> None:
    rows = [
        NamedConnection(**_possible_row(strength=0.3, strength_band="moderate")),  # type: ignore[arg-type]
        NamedConnection(
            **_possible_row(  # type: ignore[arg-type]
                counterpart_person_id=REED,
                counterpart_household_id=OTHER_HH,
                counterpart_display_name="Reed Whitlow",
                strength=0.8,
                strength_band="strong",
            )
        ),
        _declared_row(),
    ]
    first = assemble_household_connections(
        rows,
        household=SUBJECT_HH,
        as_of=NOW,
        copresence_active=True,
        institutional_paths_derived=True,
    ).connections
    second = assemble_household_connections(
        list(reversed(rows)),
        household=SUBJECT_HH,
        as_of=NOW,
        copresence_active=True,
        institutional_paths_derived=True,
    ).connections
    assert first == second
    assert [row.status for row in first] == [
        ConnectionStatus.declared,
        ConnectionStatus.possible,
        ConnectionStatus.possible,
    ]
    assert first[1].strength == 0.8


def test_a_connection_from_another_household_is_refused_by_the_assembler() -> None:
    stray = NamedConnection(**_possible_row(household_id=OTHER_HH))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="belongs to the named household"):
        assemble_household_connections(
            [stray], household=SUBJECT_HH, as_of=NOW, copresence_active=True
        )


# ---------------------------------------------------------------------------------------
# Store protocols
# ---------------------------------------------------------------------------------------


def test_the_read_protocols_are_satisfied_structurally() -> None:
    class _Reader:
        def graph_edges_for(self, household, *, scope=None):  # type: ignore[no-untyped-def]
            return []

        def copresence_capability_active(self) -> bool:
            return False

    class _FirstParty:
        def family_relationships(self, subject_node_id: str):  # type: ignore[no-untyped-def]
            return ()

        def first_party_assignment(self, subject_node_id: str):  # type: ignore[no-untyped-def]
            return None

        def subject_nodes_for_person(self, person_id):  # type: ignore[no-untyped-def]
            return ()

    assert isinstance(_Reader(), GraphEdgeReader)
    assert isinstance(_FirstParty(), FirstPartyRelationshipReader)


def test_the_in_memory_store_already_satisfies_the_graph_edge_reader() -> None:
    from mip_contracts.testing.memory_store import InMemoryStore

    assert isinstance(InMemoryStore(), GraphEdgeReader)
