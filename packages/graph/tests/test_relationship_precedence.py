"""ADR-0020 Open Point 7 condition 3: first-party edges outrank research edges.

The rule is one sentence; the tests are about the ways it could be wrong. Direction,
supersession order, unrelated pairs, and the guardian gap each get their own case, because
each one is a place where "the club's record wins" could quietly stop being true.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.first_party import (
    AgeEligibility,
    FamilyRelationshipClass,
    FamilyRelationshipFact,
    OriginClass,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipOrigin,
    RelationshipType,
    ResearchRelationshipFact,
    research_relationship_id,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_graph import resolve_household_relationships, resolve_relationship_edges
from mip_graph.relationships import RelationshipResolution

HH = HouseholdId("hh-precedence")


def _club(
    subject: str = "person-a",
    related: str = "person-b",
    *,
    relationship_class: FamilyRelationshipClass = FamilyRelationshipClass.parent_of,
    fact_id: str | None = None,
) -> FamilyRelationshipFact:
    return FamilyRelationshipFact(
        relationship_fact_id=fact_id or ("family-relationship-" + "a" * 64),
        revision_id="first-party-revision-" + "b" * 64,
        source_id="src-crm",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        subject_node_id=subject,
        related_subject_node_id=related,
        relationship_class=relationship_class,
        related_age_eligibility=AgeEligibility.adult,
        declared_basis="source_household",
        effective_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _web(
    subject: str = "person-a",
    related: str = "person-b",
    *,
    relationship_type: RelationshipType = RelationshipType.PARENT,
    source_url: str = "https://example.org/profile",
    supersedes: str | None = None,
    reason: object = None,
) -> ResearchRelationshipFact:
    return ResearchRelationshipFact(
        relationship_fact_id=research_relationship_id(
            HH, subject, related, relationship_type, source_url
        ),
        household_id=HH,
        subject_key=subject,
        related_subject_key=related,
        relationship_type=relationship_type,
        related_age_eligibility=AgeEligibility.adult,
        confidence=RelationshipConfidence.probable,
        source_url=source_url,
        source_date=date(2026, 2, 1),
        valid_from=datetime(2026, 2, 1, tzinfo=UTC),
        supersedes_fact_id=supersedes,
        supersession_reason=reason,  # type: ignore[arg-type]
    )


def test_a_first_party_edge_outranks_a_research_edge_on_the_same_pair() -> None:
    """Condition 3, in its plainest form."""
    resolution = resolve_household_relationships(first_party=[_club()], research=[_web()])
    assert [edge.origin for edge in resolution.resolved] == [RelationshipOrigin.first_party]
    assert [edge.origin for edge in resolution.demoted] == [RelationshipOrigin.research]


def test_precedence_ignores_the_direction_each_side_was_written_in() -> None:
    """A club ``PARENT`` and a web ``CHILD`` between the same two people are one tie.

    Keying precedence on (pair, type) instead of pair would let the web's reading survive
    beside the club's and be counted twice by anything that aggregates.
    """
    resolution = resolve_household_relationships(
        first_party=[_club("person-a", "person-b")],
        research=[
            _web("person-b", "person-a", relationship_type=RelationshipType.CHILD),
        ],
    )
    assert len(resolution.resolved) == 1
    assert resolution.resolved[0].origin is RelationshipOrigin.first_party
    assert len(resolution.demoted) == 1


def test_a_research_edge_on_an_unrelated_pair_survives() -> None:
    """Precedence is per pair; it is not a blanket preference for first-party evidence."""
    resolution = resolve_household_relationships(
        first_party=[_club("person-a", "person-b")],
        research=[
            _web("person-a", "person-b"),
            _web("person-a", "person-c", relationship_type=RelationshipType.SPOUSE),
        ],
    )
    origins = {edge.pair: edge.origin for edge in resolution.resolved}
    assert origins[("person-a", "person-b")] is RelationshipOrigin.first_party
    assert origins[("person-a", "person-c")] is RelationshipOrigin.research


def test_a_superseded_first_party_edge_stops_outranking() -> None:
    """Order matters: supersession runs before precedence.

    A club edge the club has stopped asserting must not go on suppressing a live research
    edge merely because it was once the club's record.
    """
    club = _club()
    resolution = resolve_household_relationships(
        first_party=[club],
        research=[_web()],
        superseded_first_party_ids=frozenset({club.relationship_fact_id}),
    )
    assert [edge.origin for edge in resolution.resolved] == [RelationshipOrigin.research]
    assert resolution.demoted == ()
    assert [edge.origin for edge in resolution.superseded] == [RelationshipOrigin.first_party]


def test_a_superseded_research_edge_leaves_the_resolved_set_but_not_the_record() -> None:
    """ADR-0020 §6.3: superseded edges stop feeding and keep their tombstone."""
    original = _web()
    dissolution = _web(
        source_url="https://example.org/separation",
        supersedes=original.relationship_fact_id,
        reason="dissolved",
    )
    resolution = resolve_household_relationships(research=[original, dissolution])
    assert [edge.edge_id for edge in resolution.resolved] == [dissolution.relationship_fact_id]
    assert [edge.edge_id for edge in resolution.superseded] == [original.relationship_fact_id]


def test_a_guardian_edge_does_not_suppress_a_research_edge_it_never_became() -> None:
    """The guardian gap, followed through.

    ``guardian_of`` has no member in the ruled vocabulary, so it projects to nothing. It
    must therefore also outrank nothing: a first-party row that never became an edge cannot
    demote a research edge on the same pair, because there is no club edge to prefer.
    """
    resolution = resolve_household_relationships(
        first_party=[_club(relationship_class=FamilyRelationshipClass.guardian_of)],
        research=[_web()],
    )
    assert [edge.origin for edge in resolution.resolved] == [RelationshipOrigin.research]
    assert resolution.demoted == ()


def test_demoted_edges_are_kept_rather_than_dropped() -> None:
    """An audit must be able to answer "what did research say, and why is it not used?"."""
    resolution = resolve_household_relationships(first_party=[_club()], research=[_web()])
    assert len(resolution.demoted) == 1
    assert resolution.demoted[0].confidence is RelationshipConfidence.probable
    assert resolution.pairs == {("person-a", "person-b")}


def test_resolution_is_deterministic_and_order_independent() -> None:
    """Two runs over the same edges, fed in different orders, agree exactly."""
    club = _club()
    edges = resolve_household_relationships(
        first_party=[club],
        research=[
            _web("person-a", "person-c", relationship_type=RelationshipType.SPOUSE),
            _web("person-a", "person-d", relationship_type=RelationshipType.SIBLING),
        ],
    )
    reversed_input = resolve_household_relationships(
        first_party=[club],
        research=[
            _web("person-a", "person-d", relationship_type=RelationshipType.SIBLING),
            _web("person-a", "person-c", relationship_type=RelationshipType.SPOUSE),
        ],
    )
    assert edges == reversed_input


def test_an_empty_input_resolves_to_an_empty_answer() -> None:
    """UNKNOWN is never a negative (F4.4): no edges means no edges, not an absence claim."""
    assert resolve_relationship_edges([]) == RelationshipResolution()
    assert resolve_household_relationships() == RelationshipResolution()


def test_the_precedence_module_writes_nothing() -> None:
    """It is a pure function over edges, not a producer.

    Phase 8.6's graph carries no relationship type at any layer (F5.3) and this module does
    not give it one — it imports no store and appears nowhere in the rebuild path.
    """
    import pathlib

    source = pathlib.Path(__file__).resolve().parents[1] / "src" / "mip_graph"
    import re

    text = (source / "relationships.py").read_text(encoding="utf-8")
    # Statements only: the module's prose names the tables it stays away from.
    statements = re.sub(r"#[^\n]*", "", re.sub(r'""".*?"""', "", text, flags=re.S))
    assert "mip_store" not in statements
    assert "graph_core_edge" not in statements
    for module in ("engine.py", "signals.py", "copresence.py", "inputs.py"):
        assert "relationships" not in (source / module).read_text(encoding="utf-8"), (
            f"{module} reaches the relationship surface; the nightly rebuild must be "
            "byte-identical with and without ADR-0020 OP7"
        )
