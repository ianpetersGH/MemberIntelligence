"""In-memory research-derived relationship edges (ADR-0020 Open Point 7)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from mip_contracts.errors import ResearchRelationshipImmutable
from mip_contracts.ids import HouseholdId
from mip_contracts.relationships import ResearchRelationshipFact, content_equal

from .. import memory_store as _facade

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class ResearchRelationshipRepo(_InMemoryBase):
    """Append-only, and deliberately in its own dict rather than beside the first-party
    facts.

    The Postgres rows share one table, discriminated by ``relationship_origin``. The fake
    keeps them in two dicts for the same reason the contracts keep them in two types: the
    first-party read walks ``_family_relationships`` and physically cannot reach a research
    edge, so the fake and Postgres agree about origin separation by construction rather
    than by a filter someone has to remember to write.

    No lock, for the reason the whole store has none: ``transaction()`` rolls back by
    deep-copying ``__dict__`` and every lock has to be enumerated as an exception to that
    copy. Adding one here would buy nothing and cost a live trap.
    """

    _research_relationships: dict[str, ResearchRelationshipFact]

    def _research_relationship_state(self) -> None:
        if not hasattr(self, "_research_relationships"):
            self._research_relationships = {}

    def append_research_relationship(
        self, fact: ResearchRelationshipFact
    ) -> ResearchRelationshipFact:
        self._research_relationship_state()
        existing = self._research_relationships.get(fact.relationship_fact_id)
        if existing is not None:
            if not content_equal(existing, fact):
                raise ResearchRelationshipImmutable(
                    f"relationship edge {fact.relationship_fact_id!r} already exists with "
                    "different content; append a superseding edge instead of rewriting one"
                )
            return existing
        if fact.supersedes_fact_id is not None and (
            fact.supersedes_fact_id not in self._research_relationships
        ):
            raise ResearchRelationshipImmutable(
                f"relationship edge {fact.relationship_fact_id!r} supersedes "
                f"{fact.supersedes_fact_id!r}, which is not on file; a supersession whose "
                "target does not exist retires nothing and leaves no audit trail"
            )
        stored = (
            fact
            if fact.recorded_at is not None
            else fact.model_copy(update={"recorded_at": _now()})
        )
        self._research_relationships[fact.relationship_fact_id] = stored
        return stored

    def _superseded_relationship_ids(self) -> frozenset[str]:
        return frozenset(
            row.supersedes_fact_id
            for row in self._research_relationships.values()
            if row.supersedes_fact_id is not None
        )

    def research_relationships_for(
        self, household: HouseholdId, *, include_superseded: bool = False
    ) -> tuple[ResearchRelationshipFact, ...]:
        self._research_relationship_state()
        retired = self._superseded_relationship_ids()
        return tuple(
            sorted(
                (
                    row
                    for row in self._research_relationships.values()
                    if row.household_id == household
                    and (include_superseded or row.relationship_fact_id not in retired)
                ),
                # ``valid_from`` rather than the append stamp, because that is the column
                # Postgres orders on and the two stores must not disagree about order.
                key=lambda row: (row.valid_from, row.relationship_fact_id),
            )
        )


__all__ = ["ResearchRelationshipRepo"]
