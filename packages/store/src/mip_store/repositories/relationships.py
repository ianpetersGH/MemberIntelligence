"""PostgreSQL research-derived relationship edges (ADR-0020 Open Point 7, Option B).

Every statement here names ``relationship_origin`` explicitly — on the way in and on the
way out. That is not defensive style: it is condition 1's discriminator doing the job it
was added for, and it is what makes ``grep relationship_origin`` a complete audit of which
side of the table a query is on.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mip_contracts.errors import ResearchRelationshipImmutable
from mip_contracts.ids import HouseholdId
from mip_contracts.relationships import (
    RelationshipOrigin,
    ResearchRelationshipFact,
    content_equal,
)

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object

#: The research row's document column. The first-party half of the table keeps
#: ``fact_json``; a research row carries a matching ``fact_json`` too, because that column
#: is NOT NULL and it is what the 0052 DOB-rejecting CHECK is asserted against — condition
#: 2 binds both origins and this is where that is paid for.
_RESEARCH_COLUMNS = """
    relationship_fact_id, relationship_origin, research_household_id, research_subject_key,
    research_related_subject_key, relationship_type, related_age_eligibility,
    confidence_tier, source_url, source_date, valid_from, valid_to, supersedes_fact_id,
    supersession_reason, effective_at, fact_json, research_json
"""


def _fact(document: dict[str, Any]) -> ResearchRelationshipFact:
    payload = {key: value for key, value in document.items() if key != "relationship_origin"}
    return ResearchRelationshipFact.model_validate_json(json.dumps(payload, default=str))


class ResearchRelationshipRepo(_PostgresBase):
    """Append and read the research-origin half of ``family_relationship_fact``.

    There is no update and no delete method, and there is no grant for either: the writer
    role holds SELECT and INSERT, and 0052's immutability triggers refuse the rest for
    every row of both origins. Retiring an edge is appending one that names it.
    """

    def append_research_relationship(
        self, fact: ResearchRelationshipFact
    ) -> ResearchRelationshipFact:
        existing = self._fetchone(
            """SELECT research_json FROM public.family_relationship_fact
                WHERE relationship_fact_id = %s AND relationship_origin = 'research'""",
            (fact.relationship_fact_id,),
        )
        if existing is not None:
            stored = _fact(existing["research_json"])
            if not content_equal(stored, fact):
                raise ResearchRelationshipImmutable(
                    f"relationship edge {fact.relationship_fact_id!r} already exists with "
                    "different content; append a superseding edge instead of rewriting one"
                )
            return stored
        if fact.supersedes_fact_id is not None:
            target = self._fetchone(
                """SELECT relationship_fact_id FROM public.family_relationship_fact
                    WHERE relationship_fact_id = %s AND relationship_origin = 'research'""",
                (fact.supersedes_fact_id,),
            )
            if target is None:
                raise ResearchRelationshipImmutable(
                    f"relationship edge {fact.relationship_fact_id!r} supersedes "
                    f"{fact.supersedes_fact_id!r}, which is not on file; a supersession "
                    "whose target does not exist retires nothing and leaves no audit trail"
                )
        if fact.recorded_at is None:
            fact = fact.model_copy(update={"recorded_at": datetime.now(UTC)})
        document = fact.document()
        with self._write("research"):
            self._conn.execute(
                f"""
                INSERT INTO public.family_relationship_fact ({_RESEARCH_COLUMNS})
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                ON CONFLICT (relationship_fact_id) DO NOTHING
                """,  # nosec B608 - _RESEARCH_COLUMNS is a module constant, not input
                (
                    fact.relationship_fact_id,
                    RelationshipOrigin.research.value,
                    fact.household_id,
                    fact.subject_key,
                    fact.related_subject_key,
                    fact.relationship_type.value,
                    fact.related_age_eligibility.value,
                    fact.confidence.value,
                    fact.source_url,
                    fact.source_date,
                    fact.valid_from,
                    fact.valid_to,
                    fact.supersedes_fact_id,
                    (
                        fact.supersession_reason.value
                        if fact.supersession_reason is not None
                        else None
                    ),
                    # The shared ordering column. A research edge's ``effective_at`` is the
                    # start of its validity, which is what the first-party rows put there
                    # too, so one index serves both origins.
                    fact.valid_from,
                    Jsonb(document),
                    Jsonb(document),
                ),
            )
        return fact

    def research_relationships_for(
        self, household: HouseholdId, *, include_superseded: bool = False
    ) -> tuple[ResearchRelationshipFact, ...]:
        clause = """
            SELECT edge.research_json FROM public.family_relationship_fact edge
             WHERE edge.relationship_origin = 'research'
               AND edge.research_household_id = %s
        """
        if not include_superseded:
            # ADR-0020 §6.3: a superseded edge stops feeding renders, aggregations and
            # scoring. It stays on the table as a tombstone; it leaves the default read.
            clause += """
               AND NOT EXISTS (
                   SELECT 1 FROM public.family_relationship_fact retire
                    WHERE retire.relationship_origin = 'research'
                      AND retire.supersedes_fact_id = edge.relationship_fact_id
               )
            """
        clause += " ORDER BY edge.valid_from, edge.relationship_fact_id"
        rows = self._fetchall(clause, (household,))
        return tuple(_fact(row["research_json"]) for row in rows)


__all__ = ["ResearchRelationshipRepo"]
