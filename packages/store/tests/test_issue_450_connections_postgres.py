"""Full named-connection projection parity for #450 closure."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from mip_assembler.connections import household_connections
from mip_contracts.connection_projection import ConnectionStatus
from mip_contracts.ids import HouseholdId
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipType,
    ResearchRelationshipFact,
    research_relationship_id,
)
from mip_contracts.testing.conformance.graph import (
    commit,
    neighbor_edge,
    seed_conformance_households,
)
from mip_contracts.testing.memory_store import InMemoryStore

pytestmark = pytest.mark.postgres

AS_OF = datetime(2026, 2, 1, tzinfo=UTC)
CANDIDATE = HouseholdId("hh-candidate")


def _confirmed_relationship(source_number: int) -> ResearchRelationshipFact:
    source_url = f"https://records.example.test/450/relationship/{source_number}"
    return ResearchRelationshipFact(
        relationship_fact_id=research_relationship_id(
            CANDIDATE,
            "person-candidate",
            "member-2",
            RelationshipType.SPOUSE,
            source_url,
        ),
        household_id=CANDIDATE,
        subject_key="person-candidate",
        related_subject_key="member-2",
        relationship_type=RelationshipType.SPOUSE,
        related_age_eligibility="adult",
        confidence=RelationshipConfidence.confirmed,
        source_url=source_url,
        source_date=date(2026, 1, 15),
        valid_from=AS_OF,
    )


def test_postgres_and_memory_project_the_same_complete_household_connections(pg_store) -> None:
    """S3 graph and S4 relationship reads agree through the final assembler projection."""
    memory = InMemoryStore()
    edge = neighbor_edge(as_of=AS_OF)
    relationships = (_confirmed_relationship(1), _confirmed_relationship(2))

    for store in (memory, pg_store):
        seed_conformance_households(store)
        commit(store, [edge], version="issue-450-closure-parity")
        for relationship in relationships:
            store.append_research_relationship(relationship)

    memory_projection = household_connections(memory, CANDIDATE, as_of=AS_OF)
    postgres_projection = household_connections(pg_store, CANDIDATE, as_of=AS_OF)

    assert postgres_projection.model_dump(mode="json") == memory_projection.model_dump(mode="json")
    assert {row.status for row in postgres_projection.connections} == {
        ConnectionStatus.sourced,
        ConnectionStatus.possible,
    }
    assert {row.counterpart_display_name for row in postgres_projection.connections} == {
        "Member 1",
        "Member 2",
    }
    sourced = next(
        row for row in postgres_projection.connections if row.status is ConnectionStatus.sourced
    )
    assert {item.source_ref for item in sourced.evidence} == {
        relationship.source_url for relationship in relationships
    }
