"""ADR-0020 Open Point 7 contract rails.

These are the properties the operator's four conditions turn into code. Each test names the
condition it holds, because the point of a rail is that a reviewer can check it without
reading the implementation.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from mip_contracts.first_party import (
    AgeEligibility,
    FamilyRelationshipClass,
    FamilyRelationshipFact,
    OriginClass,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.relationships import (
    FIRST_PARTY_RELATIONSHIP_TYPE,
    RelationshipConfidence,
    RelationshipEdge,
    RelationshipOrigin,
    RelationshipType,
    ResearchRelationshipFact,
    SupersessionReason,
    first_party_edge,
    research_edge,
    research_relationship_id,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.store import ResearchRelationshipStore
from mip_contracts.testing import InMemoryStore

HH = HouseholdId("hh-op7")


def _edge(**overrides: object) -> ResearchRelationshipFact:
    base: dict[str, object] = {
        "relationship_fact_id": research_relationship_id(
            HH, "person-a", "person-b", RelationshipType.SPOUSE, "https://example.org/a"
        ),
        "household_id": HH,
        "subject_key": "person-a",
        "related_subject_key": "person-b",
        "relationship_type": RelationshipType.SPOUSE,
        "related_age_eligibility": AgeEligibility.adult,
        "confidence": RelationshipConfidence.probable,
        "source_url": "https://example.org/a",
        "source_date": date(2026, 2, 1),
        "valid_from": datetime(2026, 2, 1, tzinfo=UTC),
    }
    base.update(overrides)
    return ResearchRelationshipFact(**base)  # type: ignore[arg-type]


def _first_party(
    relationship_class: FamilyRelationshipClass = FamilyRelationshipClass.parent_of,
) -> FamilyRelationshipFact:
    return FamilyRelationshipFact(
        relationship_fact_id="family-relationship-" + "a" * 64,
        revision_id="first-party-revision-" + "b" * 64,
        source_id="src-crm",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        subject_node_id="person-a",
        related_subject_node_id="person-b",
        relationship_class=relationship_class,
        related_age_eligibility=AgeEligibility.adult,
        declared_basis="source_household",
        effective_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


# --- Condition 1: the origins are separate types -----------------------------------------


def test_a_research_edge_has_no_first_party_field() -> None:
    """Condition 1 at the contract layer: the fields are not merely NULL, they are absent.

    A consumer that reads ``subject_node_id`` off a relationship cannot be handed a
    research row by accident, because a research row has no such attribute at all.
    """
    edge = _edge()
    for field in (
        "subject_node_id",
        "related_subject_node_id",
        "source_id",
        "evidence_scope",
        "origin_class",
        "revision_id",
        "relationship_class",
        "declared_basis",
    ):
        assert not hasattr(edge, field), f"a research edge must not carry {field}"


def test_a_research_edge_cannot_be_given_a_first_party_field() -> None:
    with pytest.raises(ValueError):
        _edge(subject_node_id="person-a")


def test_the_document_names_its_origin() -> None:
    """The stored document carries the discriminator, so a row read back from the raw
    table can be classified without joining anything."""
    assert _edge().document()["relationship_origin"] == RelationshipOrigin.research.value


def test_source_date_is_required_but_may_be_explicitly_unknown() -> None:
    undated = _edge(source_date=None)
    assert undated.source_date is None
    assert undated.document()["source_date"] is None

    payload = undated.model_dump()
    payload.pop("source_date")
    with pytest.raises(ValueError, match="source_date"):
        ResearchRelationshipFact.model_validate(payload)


# --- Source-stated identity aids ----------------------------------------------------------


def test_a_related_birth_date_round_trips_without_changing_ownership() -> None:
    edge = _edge(related_birth_date=date(1974, 5, 3))
    assert edge.related_birth_date == date(1974, 5, 3)
    assert edge.document()["related_birth_date"] == "1974-05-03"
    assert edge.related_subject_key == "person-b"


def test_co_resident_is_a_distinct_relationship_type() -> None:
    assert (
        _edge(relationship_type=RelationshipType.CO_RESIDENT).relationship_type
        is RelationshipType.CO_RESIDENT
    )


# --- Lifecycle: supersession is append-only ----------------------------------------------


def test_a_supersession_names_both_the_edge_and_the_reason() -> None:
    with pytest.raises(ValueError, match="names both"):
        _edge(supersedes_fact_id="family-relationship-" + "c" * 64)
    with pytest.raises(ValueError, match="names both"):
        _edge(supersession_reason=SupersessionReason.dissolved)
    retired = _edge(
        supersedes_fact_id="family-relationship-" + "c" * 64,
        supersession_reason=SupersessionReason.dissolved,
    )
    assert retired.is_superseding


def test_an_edge_cannot_supersede_itself() -> None:
    edge = _edge()
    with pytest.raises(ValueError, match="supersede itself"):
        _edge(
            supersedes_fact_id=edge.relationship_fact_id,
            supersession_reason=SupersessionReason.corrected,
        )


def test_validity_is_ordered_and_timezone_aware() -> None:
    with pytest.raises(ValueError, match="valid_to precedes"):
        _edge(valid_to=datetime(2025, 1, 1, tzinfo=UTC))
    with pytest.raises(ValueError):
        _edge(valid_from=datetime(2026, 2, 1))  # noqa: DTZ001 - naive on purpose


def test_identity_is_derived_and_stable() -> None:
    """Re-mapping one source produces one identity, which is what makes the append
    idempotent rather than duplicating."""
    left = research_relationship_id(
        HH, "person-a", "person-b", RelationshipType.SPOUSE, "https://example.org/a"
    )
    right = research_relationship_id(
        HH, "person-a", "person-b", RelationshipType.SPOUSE, "https://example.org/a"
    )
    other = research_relationship_id(
        HH, "person-a", "person-b", RelationshipType.PARTNER, "https://example.org/a"
    )
    assert left == right
    assert left != other


# --- The vocabulary reconciliation --------------------------------------------------------


def test_the_ruled_vocabulary_includes_adr_0023_co_party() -> None:
    """ADR-0023 adds the first-party co-purchasing relationship without implying marriage."""
    assert {member.value for member in RelationshipType} == {
        "SPOUSE",
        "PARTNER",
        "PARENT",
        "CHILD",
        "CHILD_IN_LAW",
        "SIBLING",
        "CO_OWNER",
        "CO_PARTY",
        "CO_RESIDENT",
    }


def test_every_first_party_class_has_a_stated_projection() -> None:
    """Total on purpose: a new first-party class fails this test rather than silently
    projecting into nothing."""
    assert set(FIRST_PARTY_RELATIONSHIP_TYPE) == set(FamilyRelationshipClass)


def test_a_guardian_edge_does_not_become_a_parent_edge() -> None:
    """The one deliberate gap in the reconciliation.

    ``GUARDIAN`` is not in the ruled vocabulary. Collapsing a guardian into ``PARENT``
    would assert a parentage the club's own record did not, so the projection declines
    instead — losing an edge rather than inventing one.
    """
    assert first_party_edge(_first_party(FamilyRelationshipClass.guardian_of)) is None
    parent = first_party_edge(_first_party(FamilyRelationshipClass.parent_of))
    assert parent is not None
    assert parent.relationship_type is RelationshipType.PARENT
    dependent = first_party_edge(_first_party(FamilyRelationshipClass.dependent_of))
    assert dependent is not None
    assert dependent.relationship_type is RelationshipType.CHILD


def test_a_first_party_edge_is_confirmed_and_a_research_edge_keeps_its_tier() -> None:
    parent = first_party_edge(_first_party())
    assert parent is not None
    assert parent.origin is RelationshipOrigin.first_party
    assert parent.confidence is RelationshipConfidence.confirmed
    web = research_edge(_edge(confidence=RelationshipConfidence.unresolved))
    assert web.origin is RelationshipOrigin.research
    assert web.confidence is RelationshipConfidence.unresolved


def test_the_pair_is_unordered() -> None:
    """Precedence is per pair, so the pair key must not depend on write direction."""
    left = RelationshipEdge(
        edge_id="e1",
        source_person_id="person-a",
        target_person_id="person-b",
        relationship_type=RelationshipType.PARENT,
        origin=RelationshipOrigin.first_party,
        confidence=RelationshipConfidence.confirmed,
    )
    right = left.model_copy(
        update={
            "edge_id": "e2",
            "source_person_id": "person-b",
            "target_person_id": "person-a",
            "relationship_type": RelationshipType.CHILD,
        }
    )
    assert left.pair == right.pair


# --- Inertness -----------------------------------------------------------------------------


def test_the_store_protocol_is_append_and_read_only() -> None:
    """No update, no delete, no resolve, no promote. The surface is writable by a future
    producer and reaches nothing else."""
    methods = {name for name in dir(ResearchRelationshipStore) if not name.startswith("_")}
    assert methods == {"append_research_relationship", "research_relationships_for"}


def test_the_in_memory_store_satisfies_the_protocol() -> None:
    assert isinstance(InMemoryStore(), ResearchRelationshipStore)


def test_nothing_in_scoring_or_entry_imports_the_module() -> None:
    """ADR-0020 Open Points 1 and the out-of-scope scoring note, as a grep the suite runs.

    A future slice that wires a producer will add an import in ``research``; adding one in
    ``scoring`` or ``entry`` is the thing this test exists to catch.
    """
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[3]
    for package in ("scoring", "entry", "assembler"):
        source = root / "packages" / package / "src"
        offenders = [
            path
            for path in source.rglob("*.py")
            if "mip_contracts.relationships" in path.read_text(encoding="utf-8")
        ]
        assert not offenders, (
            f"{package} imports the relationship surface; ADR-0020 Open Point 1 rules out "
            f"candidate spin-off and the scoring boundary is #259's: {offenders}"
        )
