from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from mip_contracts.first_party import (
    AgeEligibility,
    CanonicalEventRevision,
    CanonicalFamilyRelationshipObservation,
    FamilyDeclaredBasis,
    FamilyRelationshipClass,
    FamilyRelationshipHoldReason,
    FamilyShape,
    FirstPartyFactProjection,
    FirstPartyProvenance,
    FirstPartySubjectNode,
    OriginClass,
    project_family_composition,
    project_family_relationships,
)
from mip_contracts.source_chassis import EvidenceScope, canonical_json

NOW = datetime(2026, 8, 9, 12, tzinfo=UTC)
CHECKSUM = "a" * 64


def _subject(key: str, source: str = "crm") -> FirstPartySubjectNode:
    return FirstPartySubjectNode(
        subject_node_id=key,
        source_id=source,
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        source_subject_key=key,
        provisional_person_id=f"person-{key}",
        provisional_household_id=f"household-{key}",
        created_at=NOW,
    )


def _relationship(age: AgeEligibility = AgeEligibility.adult) -> CanonicalEventRevision:
    body = CanonicalFamilyRelationshipObservation(
        logical_source_event_key="family-1",
        effective_at=NOW,
        relationship_key="parent-child",
        subject_node_id="parent",
        related_subject_node_id="child",
        relationship_class=FamilyRelationshipClass.parent_of,
        related_age_eligibility=age,
        declared_basis=FamilyDeclaredBasis.source_explicit_link,
    )
    return CanonicalEventRevision(
        revision_id="family-revision",
        event_id="family-event",
        body=body,
        provenance=FirstPartyProvenance(
            source_id="crm",
            evidence_scope=EvidenceScope.fixture,
            origin_class=OriginClass.synthetic,
            replay_id="replay",
            observation_id="observation",
            artifact_checksum=CHECKSUM,
            row_ordinal=0,
            source_record_id="source-record",
            mapping_id="mapping",
            mapping_version="v1",
            approved_mapping_checksum=CHECKSUM,
            binding_id="family-binding",
            binding_version="v1",
            binding_checksum=CHECKSUM,
            canonical_schema_version="v1",
            history_complete=True,
            mapping_approved_at=NOW,
            binding_approved_at=NOW,
            effective_at=NOW,
            applied_at=NOW,
            content_checksum=CHECKSUM,
        ),
        effective_at=NOW,
        applied_at=NOW,
        content_checksum=hashlib.sha256(
            canonical_json(body.model_dump(mode="json")).encode()
        ).hexdigest(),
    )


def test_adult_child_linkage_requires_source_backed_relationship_or_creates_a_hold() -> None:
    subjects = {"parent": _subject("parent"), "child": _subject("child")}
    facts, holds = project_family_relationships((_relationship(),), subjects)
    _, unknown_holds = project_family_relationships(
        (_relationship(AgeEligibility.unknown),), subjects
    )

    assert facts[0].declared_basis is FamilyDeclaredBasis.source_explicit_link
    assert holds == ()
    assert unknown_holds[0].reason is FamilyRelationshipHoldReason.unknown_age


def test_cross_source_family_links_flow_through_hold_machinery_not_assumption() -> None:
    subjects = {"parent": _subject("parent", "crm"), "child": _subject("child", "pos")}

    _, holds = project_family_relationships((_relationship(),), subjects)

    assert holds[0].reason is FamilyRelationshipHoldReason.cross_source_link_required
    assert "identity-link:household_composition" in holds[0].evidence_refs


def test_household_without_family_data_reads_unknown_never_no_children() -> None:
    subjects = {"parent": _subject("parent")}

    facts, slots = project_family_composition((), subjects, computed_at=NOW)

    assert facts == ()
    assert {row.slot_name for row in slots} == {row.value for row in FamilyShape}
    assert {row.state for row in slots} == {"UNKNOWN"}
    assert all(row.slot_value is None for row in slots)


def test_source_stated_birth_dates_and_age_eligibility_are_representable() -> None:
    projection = FirstPartyFactProjection(
        scoped_fact_id="fact",
        revision_id="revision",
        source_id="crm",
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        subject_node_id="child",
        fact_name="family_composition",
        fact_value={"date_of_birth": "2016-01-01"},
        valid_from=NOW,
    )
    assert projection.fact_value == {"date_of_birth": "2016-01-01"}

    relationship = _relationship(AgeEligibility.minor)
    assert relationship.body.related_age_eligibility is AgeEligibility.minor
