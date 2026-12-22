"""S4 reverse-assignment parity reached by S6 dossier composition."""

from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from mip_contracts.activation import CapabilityKey
from mip_contracts.enums import CapabilityKind
from mip_contracts.first_party import (
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    FirstPartySubjectAssignment,
    FirstPartySubjectNode,
    OriginClass,
)
from mip_contracts.ids import PersonId
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing.memory_store import InMemoryStore

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 9, 9, tzinfo=UTC)
TARGET = PersonId("person-450-target")
OTHER = PersonId("person-450-other")


def _subject(subject_node_id: str) -> FirstPartySubjectNode:
    return FirstPartySubjectNode(
        subject_node_id=subject_node_id,
        source_id="fixture-450",
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        source_subject_key=subject_node_id,
        provisional_person_id=f"provisional-{subject_node_id}",
        provisional_household_id=f"household-{subject_node_id}",
        created_at=NOW,
    )


def _assignment(
    assignment_id: str,
    subject_node_id: str,
    person_id: PersonId,
    assigned_at: datetime,
) -> FirstPartySubjectAssignment:
    return FirstPartySubjectAssignment(
        assignment_id=assignment_id,
        subject_node_id=subject_node_id,
        assignment_method="fixture_manifest",
        product_person_id=str(person_id),
        product_household_id=f"household-{person_id}",
        evidence_scope=EvidenceScope.fixture,
        evidence_ref=f"fixture:{assignment_id}",
        assigned_at=assigned_at,
    )


def test_reverse_assignment_reads_only_the_latest_subject_owner_in_both_stores(pg_store) -> None:
    pg_store.register_first_party_source(
        FirstPartySourceRegistration(
            source_id="fixture-450",
            evidence_scope=EvidenceScope.fixture,
            origin_class=OriginClass.synthetic,
            source_class=FirstPartySourceClass.crm,
            capability=CapabilityKey(kind=CapabilityKind.patron_crm),
            registered_at=NOW,
        )
    )
    subjects = (_subject("subject-moved"), _subject("subject-current"))
    assignments = (
        _assignment("assignment-old", "subject-moved", TARGET, NOW),
        _assignment("assignment-new", "subject-moved", OTHER, NOW + timedelta(seconds=1)),
        _assignment("assignment-current", "subject-current", TARGET, NOW),
    )

    memory = InMemoryStore()
    memory._first_party_subjects.update({row.subject_node_id: row for row in subjects})
    memory._first_party_assignments.update({row.assignment_id: row for row in assignments})

    for subject in subjects:
        pg_store._conn.execute(
            """INSERT INTO first_party_subject_node
               (subject_node_id,source_id,evidence_scope,origin_class,source_subject_key,
                provisional_person_id,provisional_household_id,created_at,subject_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                subject.subject_node_id,
                subject.source_id,
                subject.evidence_scope.value,
                subject.origin_class.value,
                subject.source_subject_key,
                subject.provisional_person_id,
                subject.provisional_household_id,
                subject.created_at,
                Jsonb(subject.model_dump(mode="json")),
            ),
        )
    for assignment in assignments:
        pg_store._conn.execute(
            """INSERT INTO first_party_subject_assignment
               (assignment_id,subject_node_id,assignment_method,product_person_id,
                product_household_id,evidence_scope,evidence_ref,assigned_at,assignment_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                assignment.assignment_id,
                assignment.subject_node_id,
                assignment.assignment_method,
                assignment.product_person_id,
                assignment.product_household_id,
                assignment.evidence_scope.value,
                assignment.evidence_ref,
                assignment.assigned_at,
                Jsonb(assignment.model_dump(mode="json")),
            ),
        )

    expected = ("subject-current",)
    assert memory.subject_nodes_for_person(TARGET) == expected
    assert pg_store.subject_nodes_for_person(TARGET) == expected
