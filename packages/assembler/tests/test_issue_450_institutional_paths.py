"""#450 S7: stored affiliation paths reach the named-connection projection."""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_assembler.connections import (
    connections_from_affiliation_paths,
    household_connections,
)
from mip_assembler.dossier import DossierInputs, build_dossier
from mip_contracts.affiliation import (
    AffiliationDateBasis,
    AffiliationInterval,
    AffiliationOrganizationKind,
    AffiliationPath,
    OverlapClass,
    affiliation_path_explanation,
    affiliation_path_id,
)
from mip_contracts.connection_projection import (
    ConnectionAvailability,
    ConnectionKind,
    ConnectionStatus,
    InstitutionalPathDetail,
)
from mip_contracts.domain import HouseholdSnapshot, Person
from mip_contracts.enums import PersonKind
from mip_contracts.graph_core import (
    GraphCoreEdge,
    GraphEndpoint,
    GraphEndpointKind,
    GraphSignalKind,
    SharedEmployerEvidence,
    canonical_endpoints,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.roles import DatePrecision

AS_OF = datetime(2026, 1, 1, tzinfo=UTC)


def _path(
    *,
    member: str = "member-a",
    member_household: str | None = None,
    organization: str = "Marlowe College",
    organization_key: str = "marlowe-college",
    overlap: OverlapClass = OverlapClass.confirmed_overlap,
    edge_seed: int = 1,
    common: bool = False,
    coincident_graph_edge_ids: tuple[str, ...] = (),
) -> AffiliationPath:
    edge_ids = (
        f"affiliation-edge-{edge_seed:064x}",
        f"affiliation-edge-{edge_seed + 100:064x}",
    )
    interval = None
    if overlap in {OverlapClass.confirmed_overlap, OverlapClass.possible_overlap}:
        interval = AffiliationInterval(
            start=date(2001, 1, 1),
            end=date(2003, 12, 31),
            start_precision=DatePrecision.year,
            end_precision=DatePrecision.year,
            basis=AffiliationDateBasis.stated,
        )
    return AffiliationPath(
        path_id=affiliation_path_id(edge_ids),
        subject_person_id=PersonId("candidate-person"),
        subject_household_id=HouseholdId("candidate"),
        counterpart_person_id=PersonId(member),
        counterpart_household_id=HouseholdId(member_household or f"household-{member}"),
        counterpart_is_member=True,
        counterpart_posture="confirmed",
        organization_kind=AffiliationOrganizationKind.school,
        canonical_organization_key=organization_key,
        organization_name=organization,
        edge_ids=edge_ids,
        overlap=overlap,
        overlap_interval=interval,
        organization_population=20 if common else 2,
        common_organization=common,
        coincident_graph_edge_ids=coincident_graph_edge_ids,
        explanation=affiliation_path_explanation(
            organization_kind=AffiliationOrganizationKind.school,
            overlap=overlap,
            organization_name=organization,
        ),
        rebuild_version="affiliation-test-v1",
        as_of=AS_OF,
    )


def _names(person_id: PersonId) -> str | None:
    return {
        PersonId("member-a"): "Alice Member",
        PersonId("member-b"): "Bob Member",
    }.get(person_id)


def test_confirmed_overlap_is_possible_and_organization_name_does_not_trip_word_rail():
    """ "Friends" is institution data, not authored relationship language."""

    rows = connections_from_affiliation_paths(
        [_path(organization="Riverbend Seminary", organization_key="riverbend-seminary")],
        display_name=_names,
    )

    assert len(rows) == 1
    row = rows[0]
    assert row.status is ConnectionStatus.possible
    assert row.relation_label is None
    assert isinstance(row.detail, InstitutionalPathDetail)
    assert row.detail.overlap_class is OverlapClass.confirmed_overlap
    assert row.detail.organization_name == "Riverbend Seminary"
    assert row.detail.explanation == (
        "Riverbend Seminary; attendance years overlap 2001\N{EN DASH}2003"
    )
    assert row.evidence[0].source_label.startswith("Both attended Riverbend Seminary")


def test_unknown_and_no_overlap_use_neutral_explanations_and_no_overlap_sorts_last():
    rows = connections_from_affiliation_paths(
        [
            _path(member="member-a", overlap=OverlapClass.no_overlap, edge_seed=10),
            _path(member="member-b", overlap=OverlapClass.unknown, edge_seed=20),
        ],
        display_name=_names,
    )

    assert [row.detail.explanation for row in rows] == [
        "Marlowe College; attendance years not established",
        "Marlowe College; same institution, different years",
    ]


def test_duplicate_paths_from_two_sources_become_one_row_with_both_evidence_refs():
    rows = connections_from_affiliation_paths(
        [_path(edge_seed=30), _path(edge_seed=40)],
        display_name=_names,
    )

    assert len(rows) == 1
    assert len(rows[0].evidence) == 2
    assert {item.evidence_kind for item in rows[0].evidence} == {"affiliation_path"}


def test_common_organization_paths_collapse_to_one_neutral_counted_row():
    rows = connections_from_affiliation_paths(
        [
            _path(
                member="member-a",
                organization="Riverbend Seminary",
                organization_key="riverbend-seminary",
                edge_seed=50,
                common=True,
            ),
            _path(
                member="member-b",
                organization="Riverbend Seminary",
                organization_key="riverbend-seminary",
                edge_seed=60,
                common=True,
            ),
        ],
        display_name=_names,
    )

    assert len(rows) == 1
    assert rows[0].counterpart_person_id == PersonId("member-a")
    assert rows[0].detail.explanation == (
        "2 members share Riverbend Seminary (common organization)"
    )
    assert len(rows[0].evidence) == 2


class _AffiliationStore:
    def __init__(self, *, receipts: tuple[object, ...]) -> None:
        self.receipts = receipts
        self.candidate = Person(
            person_id=PersonId("candidate-person"),
            household_id=HouseholdId("candidate"),
            full_name="Candidate Person",
            kind=PersonKind.candidate,
        )
        self.member = Person(
            person_id=PersonId("member-a"),
            household_id=HouseholdId("household-member-a"),
            full_name="Alice Member",
            kind=PersonKind.member,
        )

    def snapshot(self, household, as_of=None):
        return HouseholdSnapshot(
            household_id=household,
            label="Candidate",
            as_of=as_of,
            people=[self.candidate],
        )

    def graph_edges_for(self, household, *, scope=None):
        return []

    def copresence_capability_active(self):
        return False

    def subject_nodes_for_person(self, person_id):
        return ()

    def research_relationships_for(self, household):
        return ()

    def affiliation_paths_for(self, household):
        return (_path(),)

    def affiliation_rebuild_receipts(self):
        return self.receipts

    def person_by_id(self, person_id):
        return {self.candidate.person_id: self.candidate, self.member.person_id: self.member}.get(
            person_id
        )


def test_household_composition_reaches_store_paths_after_a_rebuild_receipt():
    result = household_connections(
        _AffiliationStore(receipts=(object(),)), HouseholdId("candidate"), as_of=AS_OF
    )

    summary = result.summary_for(ConnectionKind.institutional_path)
    assert summary.availability is ConnectionAvailability.populated
    assert summary.count == 1
    assert summary.connections[0].counterpart_display_name == "Alice Member"


def test_affiliation_path_reaches_the_s6_dossier_connection_block():
    store = _AffiliationStore(receipts=(object(),))
    connections = household_connections(store, HouseholdId("candidate"), as_of=AS_OF)
    doc = build_dossier(
        DossierInputs(
            snapshot=store.snapshot(HouseholdId("candidate"), as_of=AS_OF),
            connections=connections,
            generated_at=AS_OF,
        )
    )

    section = next(section for section in doc.sections if section.name == "connections")
    row = next(row for row in section.rows if row.slot.startswith("connection:affiliation-path"))
    assert row.text.startswith("Possible connection: Alice Member \N{EM DASH} Shared institution")
    assert "Marlowe College; attendance years overlap 2001\N{EN DASH}2003" in row.text


def test_household_composition_reports_not_derived_without_a_rebuild_receipt():
    result = household_connections(
        _AffiliationStore(receipts=()), HouseholdId("candidate"), as_of=AS_OF
    )

    summary = result.summary_for(ConnectionKind.institutional_path)
    assert summary.availability is ConnectionAvailability.not_derived
    assert summary.connections == ()


def test_coincident_live_graph_evidence_merges_the_affiliation_path_into_one_row():
    """#257's recorded graph-edge identity prevents duplicate staff-facing credit."""

    edge_id = "graph-edge-shared-employer"
    candidate_endpoint, member_endpoint = canonical_endpoints(
        GraphEndpoint(
            endpoint_kind=GraphEndpointKind.person,
            household_id=HouseholdId("candidate"),
            person_id=PersonId("candidate-person"),
            identity_provenance="candidate-source",
        ),
        GraphEndpoint(
            endpoint_kind=GraphEndpointKind.person,
            household_id=HouseholdId("household-member-a"),
            person_id=PersonId("member-a"),
            is_member=True,
            identity_provenance="member-source",
        ),
    )
    edge = GraphCoreEdge(
        edge_id=edge_id,
        signal_kind=GraphSignalKind.shared_employer,
        endpoint_a=candidate_endpoint,
        endpoint_b=member_endpoint,
        evidence=SharedEmployerEvidence(
            normalized_employer_hash="a" * 64,
            normalization_rule="test-normalization",
            fact_refs=("candidate-employer", "member-employer"),
        ),
        strength=0.4,
        as_of=AS_OF,
        expires_at=datetime(2027, 1, 1, tzinfo=UTC),
        source_records=("candidate-employer", "member-employer"),
        rebuild_version="graph-test-v1",
    )

    class CoincidentStore(_AffiliationStore):
        def graph_edges_for(self, household, *, scope=None):
            return (edge,)

        def affiliation_paths_for(self, household):
            return (_path(edge_seed=70, coincident_graph_edge_ids=(edge_id,)),)

    result = household_connections(
        CoincidentStore(receipts=(object(),)), HouseholdId("candidate"), as_of=AS_OF
    )

    assert [row.kind for row in result.connections] == [ConnectionKind.shared_employer]
    assert {evidence.evidence_kind for evidence in result.connections[0].evidence} == {
        "graph_edge",
        "affiliation_path",
    }
    assert (
        result.summary_for(ConnectionKind.institutional_path).availability
        is ConnectionAvailability.no_evidence
    )
