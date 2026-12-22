# ruff: noqa: F401, F403, F405, F811
"""Research-relationship conformance checks (ADR-0020 Open Point 7).

One suite, both stores. The properties below are the ones that make Option B safe rather
than merely implemented: the two origins do not leak into each other's reads, an edge is
append-only, supersession removes an edge from the default read without erasing it, and a
date of birth is unrepresentable on either side.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.errors import ResearchRelationshipImmutable
from mip_contracts.first_party import AgeEligibility
from mip_contracts.ids import HouseholdId
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipType,
    ResearchRelationshipFact,
    SupersessionReason,
    research_relationship_id,
)

from ._shared import *  # noqa: F401,F403
from ._shared import _seeded

_SOURCE = "https://example.org/team/leadership"


def _edge(
    household: HouseholdId,
    subject: str = "person-primary",
    related: str = "person-spouse",
    *,
    relationship_type: RelationshipType = RelationshipType.SPOUSE,
    source_url: str = _SOURCE,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    supersedes: str | None = None,
    reason: SupersessionReason | None = None,
    confidence: RelationshipConfidence = RelationshipConfidence.probable,
    source_date: date | None = date(2026, 2, 1),
    recorded_at: datetime | None = None,
) -> ResearchRelationshipFact:
    return ResearchRelationshipFact(
        relationship_fact_id=research_relationship_id(
            household, subject, related, relationship_type, source_url
        ),
        household_id=household,
        subject_key=subject,
        related_subject_key=related,
        relationship_type=relationship_type,
        related_age_eligibility=AgeEligibility.adult,
        confidence=confidence,
        source_url=source_url,
        source_date=source_date,
        valid_from=valid_from or datetime(2026, 2, 1, tzinfo=UTC),
        valid_to=valid_to,
        supersedes_fact_id=supersedes,
        supersession_reason=reason,
        recorded_at=recorded_at or datetime(2026, 2, 2, 12, tzinfo=UTC),
    )


def check_research_relationships_round_trip(factory: StoreFactory) -> None:
    """Every field survives persistence, including the ones no producer writes yet.

    ``valid_to`` and the supersession pair are unexercised by this slice on purpose — which
    is exactly why they need a round-trip check. An unwritten column is where a persistence
    bug hides until the slice that needs it.
    """
    store, household = _seeded(factory)
    edge = _edge(household, valid_to=datetime(2026, 6, 1, tzinfo=UTC))
    stored = store.append_research_relationship(edge)  # type: ignore[attr-defined]
    assert stored == edge, "a research relationship edge did not round-trip unchanged"
    read = store.research_relationships_for(household)  # type: ignore[attr-defined]
    assert read == (edge,)
    assert read[0].relationship_type is RelationshipType.SPOUSE
    assert read[0].valid_to == datetime(2026, 6, 1, tzinfo=UTC)


def check_undated_research_relationships_round_trip(factory: StoreFactory) -> None:
    """Explicit unknown source dates survive both stores without changing validity."""
    store, household = _seeded(factory)
    observed_at = datetime(2026, 8, 1, 14, 30, tzinfo=UTC)
    edge = _edge(household, source_date=None, valid_from=observed_at)

    stored = store.append_research_relationship(edge)  # type: ignore[attr-defined]
    read = store.research_relationships_for(household)  # type: ignore[attr-defined]

    assert stored.source_date is None
    assert read == (stored,)
    assert read[0].document()["source_date"] is None
    assert read[0].valid_from == observed_at


def check_research_relationships_do_not_reach_the_first_party_read(
    factory: StoreFactory,
) -> None:
    """Condition 4, as a property rather than a promise.

    Both origins live in one table now. A first-party registry walk must not see the
    research half — that walk feeds the 8.17 projections and the ``club_export``
    provenance a minor-touching render line is admitted on.
    """
    store, household = _seeded(factory)
    store.append_research_relationship(_edge(household))  # type: ignore[attr-defined]
    for subject in ("person-primary", "person-spouse"):
        assert store.family_relationships(subject) == (), (  # type: ignore[attr-defined]
            "a research-derived edge reached the first-party relationship read; the two "
            "origins share a table and must not share a reader (ADR-0020 OP7 condition 4)"
        )
        assert store.family_relationship_holds(subject) == ()  # type: ignore[attr-defined]


def check_research_relationship_append_is_idempotent_and_append_only(
    factory: StoreFactory,
) -> None:
    """Re-mapping a source must not duplicate, and must not rewrite."""
    store, household = _seeded(factory)
    edge = _edge(household)
    first = store.append_research_relationship(edge)  # type: ignore[attr-defined]
    again = store.append_research_relationship(edge)  # type: ignore[attr-defined]
    assert first == again
    assert len(store.research_relationships_for(household)) == 1  # type: ignore[attr-defined]

    rewritten = edge.model_copy(update={"confidence": RelationshipConfidence.confirmed})
    with raises(ResearchRelationshipImmutable, "relationship edges are append-only"):
        store.append_research_relationship(rewritten)  # type: ignore[attr-defined]
    held = store.research_relationships_for(household)[0]  # type: ignore[attr-defined]
    assert held.confidence is RelationshipConfidence.probable


def check_superseded_relationships_leave_the_default_read(factory: StoreFactory) -> None:
    """ADR-0020 §6.3: a superseded edge stops feeding, and keeps its tombstone.

    Supersession is a *new row* rather than an edit, because the table's baseline immutability
    triggers refuse UPDATE for every row of both origins. The retired edge is still there
    and still readable on request; what it stops being is current.
    """
    store, household = _seeded(factory)
    original = _edge(household)
    store.append_research_relationship(original)  # type: ignore[attr-defined]
    dissolution = _edge(
        household,
        source_url="https://example.org/announcement/separation",
        valid_from=datetime(2026, 5, 1, tzinfo=UTC),
        valid_to=datetime(2026, 5, 1, tzinfo=UTC),
        supersedes=original.relationship_fact_id,
        reason=SupersessionReason.dissolved,
        recorded_at=datetime(2026, 5, 2, 12, tzinfo=UTC),
    )
    store.append_research_relationship(dissolution)  # type: ignore[attr-defined]

    current = store.research_relationships_for(household)  # type: ignore[attr-defined]
    assert [row.relationship_fact_id for row in current] == [dissolution.relationship_fact_id], (
        "a superseded edge stayed in the default read (ADR-0020 §6.3)"
    )

    everything = store.research_relationships_for(household, include_superseded=True)  # type: ignore[attr-defined]
    assert original.relationship_fact_id in {row.relationship_fact_id for row in everything}, (
        "the superseded edge lost its tombstone; ADR-0020 §6.3 and §6.4 both need it to "
        "still be there"
    )


def check_a_supersession_must_name_an_edge_on_file(factory: StoreFactory) -> None:
    """A supersession whose target does not exist retires nothing and audits nothing."""
    store, household = _seeded(factory)
    orphan = _edge(
        household,
        source_url="https://example.org/announcement/separation",
        supersedes="family-relationship-" + "0" * 64,
        reason=SupersessionReason.dissolved,
    )
    with raises(ResearchRelationshipImmutable, "supersession names an edge on file"):
        store.append_research_relationship(orphan)  # type: ignore[attr-defined]
    assert store.research_relationships_for(household) == ()  # type: ignore[attr-defined]


def check_relationship_edges_are_scoped_to_their_household(factory: StoreFactory) -> None:
    """A household reads its own edges and nobody else's — the removal boundary §6.4 needs."""
    store, household = _seeded(factory)
    store.append_research_relationship(_edge(household))  # type: ignore[attr-defined]
    assert store.research_relationships_for(HouseholdId("hh-somebody-else")) == ()  # type: ignore[attr-defined]


def check_relationship_edge_ordering_is_deterministic(factory: StoreFactory) -> None:
    """Two edges valid from the same instant still read back in one stable order."""
    store, household = _seeded(factory)
    for related in ("person-c", "person-a", "person-b"):
        store.append_research_relationship(  # type: ignore[attr-defined]
            _edge(
                household,
                related=related,
                relationship_type=RelationshipType.SIBLING,
                source_url=f"https://example.org/{related}",
            )
        )
    first = [row.relationship_fact_id for row in store.research_relationships_for(household)]  # type: ignore[attr-defined]
    second = [row.relationship_fact_id for row in store.research_relationships_for(household)]  # type: ignore[attr-defined]
    assert first == second == sorted(first)


def check_relationship_edges_never_resolve_a_slot(factory: StoreFactory) -> None:
    """The surface is inert: appending an edge moves no canonical slot and no score.

    ADR-0020 Open Point 1 (no automatic candidate spin-off) and the out-of-scope note on
    scoring are both asserted here rather than described, because "provably inert" is the
    property this slice was asked for.
    """
    store, household = _seeded(factory)
    store.append_research_relationship(_edge(household))  # type: ignore[attr-defined]
    snapshot = store.snapshot(household)  # type: ignore[attr-defined]
    assert all(slot.state is SlotState.UNKNOWN for slot in snapshot.slots), (
        "a research relationship edge moved a canonical slot; this surface resolves nothing"
    )
    assert store.queued_candidates() == [], (  # type: ignore[attr-defined]
        "a research relationship edge queued a candidate; ADR-0020 Open Point 1 rules out "
        "automatic spin-off from these edges"
    )
    assert store.scores_for(household) == []  # type: ignore[attr-defined]


#: Named individually so a divergence between the two stores shows up as a named failure.
RESEARCH_RELATIONSHIP_CHECKS: tuple[Callable[[StoreFactory], None], ...] = (
    check_research_relationships_round_trip,
    check_undated_research_relationships_round_trip,
    check_research_relationships_do_not_reach_the_first_party_read,
    check_research_relationship_append_is_idempotent_and_append_only,
    check_superseded_relationships_leave_the_default_read,
    check_a_supersession_must_name_an_edge_on_file,
    check_relationship_edges_are_scoped_to_their_household,
    check_relationship_edge_ordering_is_deterministic,
    check_relationship_edges_never_resolve_a_slot,
)


__all__ = [
    "RESEARCH_RELATIONSHIP_CHECKS",
    "check_a_supersession_must_name_an_edge_on_file",
    "check_relationship_edge_ordering_is_deterministic",
    "check_relationship_edges_are_scoped_to_their_household",
    "check_relationship_edges_never_resolve_a_slot",
    "check_research_relationship_append_is_idempotent_and_append_only",
    "check_research_relationships_do_not_reach_the_first_party_read",
    "check_research_relationships_round_trip",
    "check_undated_research_relationships_round_trip",
    "check_superseded_relationships_leave_the_default_read",
]
