from datetime import UTC, date, datetime
from types import SimpleNamespace

from mip_assembler.connections import _employer_text, household_connections
from mip_contracts.domain import Fact, HouseholdSnapshot, Person
from mip_contracts.enums import PersonKind, SourceKind
from mip_contracts.first_party import (
    AgeEligibility,
    FamilyRelationshipClass,
    FamilyRelationshipFact,
    OriginClass,
)
from mip_contracts.ids import FactId, HouseholdId, PersonId
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipType,
    ResearchRelationshipFact,
    research_relationship_id,
)


class EmptyStore:
    def snapshot(self, household, as_of=None):
        return HouseholdSnapshot(household_id=household, label="Candidate", as_of=as_of)

    def graph_edges_for(self, household, *, scope=None):
        return []

    def copresence_capability_active(self):
        return False

    def affiliation_paths_for(self, household):
        return ()

    def affiliation_rebuild_receipts(self):
        return ()

    def person_by_id(self, person_id):
        return None


def test_empty_store_returns_total_named_availability_table():
    as_of = datetime(2026, 1, 1, tzinfo=UTC)
    result = household_connections(EmptyStore(), HouseholdId("candidate"), as_of=as_of)

    assert len(result.by_kind) == 7
    assert result.connections == ()
    assert result.summary_for(result.by_kind[3].kind).availability.value == "source_inactive"


def test_employer_text_uses_all_graph_admitted_sources_but_excludes_watch_hits():
    """S3 must not hide names from the research/enrichment edges graph can produce."""

    def fact(fact_id: str, source_kind: SourceKind, body: dict[str, str]) -> Fact:
        return Fact(
            fact_id=FactId(fact_id),
            household_id=HouseholdId("candidate"),
            category="career",
            body=body,
            source_kind=source_kind,
            source_date=date(2026, 1, 1),
            confidence=0.8,
            created_by="test",
            valid_from=datetime(2026, 1, 1, tzinfo=UTC),
            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    facts = [
        fact("enrichment", SourceKind.enrichment, {"employer": "Northstar Capital"}),
        fact("research", SourceKind.person_research, {"claim": "Summit Partners"}),
        fact("watch", SourceKind.watch, {"employer": "Must stay private"}),
    ]

    assert _employer_text(facts, "enrichment") == "Northstar Capital"
    assert _employer_text(facts, "research") == "Summit Partners"
    assert _employer_text(facts, "watch") is None


def test_assembler_reaches_probable_research_relationship_as_possible_connection():
    """S4 reachability: a stored research claim cannot disappear before S6 renders it."""

    as_of = datetime(2026, 1, 1, tzinfo=UTC)
    candidate = Person(
        person_id=PersonId("candidate-person"),
        household_id=HouseholdId("candidate"),
        full_name="Candidate Person",
        kind=PersonKind.candidate,
    )
    member = Person(
        person_id=PersonId("member-person"),
        household_id=HouseholdId("member"),
        full_name="Member Person",
        kind=PersonKind.member,
    )
    fact = ResearchRelationshipFact(
        relationship_fact_id=research_relationship_id(
            HouseholdId("candidate"),
            str(candidate.person_id),
            str(member.person_id),
            RelationshipType.SPOUSE,
            "https://example.test/relationship",
        ),
        household_id=HouseholdId("candidate"),
        subject_key=str(candidate.person_id),
        related_subject_key=str(member.person_id),
        relationship_type=RelationshipType.SPOUSE,
        related_age_eligibility="adult",
        confidence=RelationshipConfidence.probable,
        source_url="https://example.test/relationship",
        source_date=date(2025, 12, 1),
        valid_from=as_of,
    )

    class ResearchStore(EmptyStore):
        def snapshot(self, household, as_of=None):
            return HouseholdSnapshot(
                household_id=household,
                label="Candidate",
                as_of=as_of,
                people=[candidate],
            )

        def person_by_id(self, person_id):
            return {candidate.person_id: candidate, member.person_id: member}.get(person_id)

        def subject_nodes_for_person(self, person_id):
            return ()

        def research_relationships_for(self, household):
            return (fact,)

        def first_party_assignment(self, subject_node_id):
            return None

        def family_relationships(self, subject_node_id):
            return ()

    result = household_connections(ResearchStore(), HouseholdId("candidate"), as_of=as_of)

    assert len(result.connections) == 1
    assert result.connections[0].status.value == "possible"
    assert result.connections[0].relation_label is None
    assert result.connections[0].evidence[0].source_ref == fact.source_url
    assert result.connections[0].evidence[0].source_date == fact.source_date


def test_assembler_carries_relationship_skip_to_the_household_audit_surface():
    """An unassigned node cannot bind by colliding with a real PersonId."""

    as_of = datetime(2026, 1, 1, tzinfo=UTC)
    candidate = Person(
        person_id=PersonId("candidate-person"),
        household_id=HouseholdId("candidate"),
        full_name="Candidate Person",
        kind=PersonKind.candidate,
    )
    colliding_member = Person(
        person_id=PersonId("unassigned-node"),
        household_id=HouseholdId("member"),
        full_name="Wrong Member",
        kind=PersonKind.member,
    )
    relationship = FamilyRelationshipFact(
        relationship_fact_id="family-relationship-parent",
        revision_id="revision-parent",
        source_id="source-club",
        evidence_scope="production",
        origin_class=OriginClass.live,
        subject_node_id="candidate-node",
        related_subject_node_id="unassigned-node",
        relationship_class=FamilyRelationshipClass.parent_of,
        related_age_eligibility=AgeEligibility.adult,
        declared_basis="source_household",
        effective_at=as_of,
    )

    class SkipStore(EmptyStore):
        def snapshot(self, household, as_of=None):
            return HouseholdSnapshot(
                household_id=household,
                label="Candidate",
                as_of=as_of,
                people=[candidate],
            )

        def subject_nodes_for_person(self, person_id):
            return ("candidate-node",) if person_id == candidate.person_id else ()

        def family_relationships(self, subject_node_id):
            return (relationship,) if subject_node_id == "candidate-node" else ()

        def first_party_assignment(self, subject_node_id):
            if subject_node_id == "candidate-node":
                return SimpleNamespace(product_person_id=str(candidate.person_id))
            return None

        def person_by_id(self, person_id):
            return {
                candidate.person_id: candidate,
                colliding_member.person_id: colliding_member,
            }.get(person_id)

    result = household_connections(SkipStore(), HouseholdId("candidate"), as_of=as_of)

    assert result.connections == ()
    assert "Wrong Member" not in str(result.model_dump())
    assert [(skip.reason.value, skip.evidence_id) for skip in result.skips] == [
        ("endpoint_unresolvable", "family-relationship-parent")
    ]


def test_first_party_precedence_uses_resolved_people_not_source_local_node_ids():
    as_of = datetime(2026, 1, 1, tzinfo=UTC)
    candidate = Person(
        person_id=PersonId("candidate-person"),
        household_id=HouseholdId("candidate"),
        full_name="Candidate Person",
        kind=PersonKind.candidate,
    )
    member = Person(
        person_id=PersonId("member-person"),
        household_id=HouseholdId("member"),
        full_name="Member Person",
        kind=PersonKind.member,
    )
    club = FamilyRelationshipFact(
        relationship_fact_id="family-relationship-club-parent",
        revision_id="revision-club-parent",
        source_id="source-club",
        evidence_scope="production",
        origin_class=OriginClass.live,
        subject_node_id="source-node-candidate",
        related_subject_node_id="source-node-member",
        relationship_class=FamilyRelationshipClass.parent_of,
        related_age_eligibility=AgeEligibility.adult,
        declared_basis="source_household",
        effective_at=as_of,
    )
    source_url = "https://example.test/reported-child"
    research = ResearchRelationshipFact(
        relationship_fact_id=research_relationship_id(
            HouseholdId("candidate"),
            str(member.person_id),
            str(candidate.person_id),
            RelationshipType.CHILD,
            source_url,
        ),
        household_id=HouseholdId("candidate"),
        subject_key=str(member.person_id),
        related_subject_key=str(candidate.person_id),
        relationship_type=RelationshipType.CHILD,
        related_age_eligibility="adult",
        confidence=RelationshipConfidence.probable,
        source_url=source_url,
        source_date=date(2025, 12, 1),
        valid_from=as_of,
    )

    class PrecedenceStore(EmptyStore):
        def snapshot(self, household, as_of=None):
            return HouseholdSnapshot(
                household_id=household,
                label="Candidate",
                as_of=as_of,
                people=[candidate],
            )

        def subject_nodes_for_person(self, person_id):
            return ("source-node-candidate",) if person_id == candidate.person_id else ()

        def family_relationships(self, subject_node_id):
            return (club,) if subject_node_id == "source-node-candidate" else ()

        def research_relationships_for(self, household):
            return (research,)

        def first_party_assignment(self, subject_node_id):
            assignments = {
                "source-node-candidate": str(candidate.person_id),
                "source-node-member": str(member.person_id),
            }
            person_id = assignments.get(subject_node_id)
            return SimpleNamespace(product_person_id=person_id) if person_id else None

        def person_by_id(self, person_id):
            return {candidate.person_id: candidate, member.person_id: member}.get(person_id)

    result = household_connections(PrecedenceStore(), HouseholdId("candidate"), as_of=as_of)

    assert len(result.connections) == 1
    assert result.connections[0].status.value == "declared"
    assert result.connections[0].relation_label == "Parent"
