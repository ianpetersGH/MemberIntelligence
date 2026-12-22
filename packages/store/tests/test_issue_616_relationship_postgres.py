"""PostgreSQL rails for explicit undated research relationships (#616 S5)."""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from mip_contracts.first_party import AgeEligibility
from mip_contracts.ids import HouseholdId
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipOrigin,
    RelationshipType,
    ResearchRelationshipFact,
    research_relationship_id,
)


def _edge(household: HouseholdId, suffix: str) -> ResearchRelationshipFact:
    source = f"https://example.org/undated/{suffix}"
    return ResearchRelationshipFact(
        relationship_fact_id=research_relationship_id(
            household, "person-primary", "name:parent", RelationshipType.CHILD, source
        ),
        household_id=household,
        subject_key="person-primary",
        related_subject_key="name:parent",
        relationship_type=RelationshipType.CHILD,
        related_age_eligibility=AgeEligibility.unknown,
        confidence=RelationshipConfidence.probable,
        source_url=source,
        source_date=None,
        valid_from=datetime(2026, 9, 8, 16, tzinfo=UTC),
    )


def _raw_insert(conn: psycopg.Connection, edge: ResearchRelationshipFact, document: dict) -> None:
    conn.execute(
        """
        INSERT INTO public.family_relationship_fact (
            relationship_fact_id, relationship_origin, research_household_id,
            research_subject_key, research_related_subject_key, relationship_type,
            related_age_eligibility, confidence_tier, source_url, source_date,
            valid_from, effective_at, fact_json, research_json
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            edge.relationship_fact_id,
            RelationshipOrigin.research.value,
            edge.household_id,
            edge.subject_key,
            edge.related_subject_key,
            edge.relationship_type.value,
            edge.related_age_eligibility.value,
            edge.confidence.value,
            edge.source_url,
            edge.source_date,
            edge.valid_from,
            edge.valid_from,
            Jsonb(document),
            Jsonb(document),
        ),
    )


def test_raw_sql_requires_explicit_unknown_source_date_and_accepts_it(
    relationship_pg_factory,
) -> None:
    store = relationship_pg_factory()
    household = HouseholdId("hh-616-undated-raw")
    store.create_household(household, "Undated relationship raw SQL")
    conn = store._conn

    missing = _edge(household, "missing")
    missing_document = missing.document()
    missing_document.pop("source_date")
    try:
        with conn.transaction():
            _raw_insert(conn, missing, missing_document)
    except psycopg.errors.CheckViolation as error:
        assert error.diag.constraint_name == "family_relationship_research_row_is_complete"
    else:
        raise AssertionError("an omitted source_date key bypassed the research row contract")

    mismatched = _edge(household, "mismatched")
    mismatched_document = mismatched.document()
    mismatched_document["source_date"] = "2026-08-01"
    try:
        with conn.transaction():
            _raw_insert(conn, mismatched, mismatched_document)
    except psycopg.errors.CheckViolation as error:
        assert error.diag.constraint_name == "family_relationship_research_source_date_agrees"
    else:
        raise AssertionError("the source_date column drifted from the research document")

    explicit = _edge(household, "explicit")
    _raw_insert(conn, explicit, explicit.document())
    row = conn.execute(
        """SELECT source_date, valid_from, research_json
             FROM public.family_relationship_fact WHERE relationship_fact_id=%s""",
        (explicit.relationship_fact_id,),
    ).fetchone()
    assert row["source_date"] is None
    assert row["research_json"]["source_date"] is None
    assert row["valid_from"] == explicit.valid_from
