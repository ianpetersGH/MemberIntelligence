"""Issue #259 — the closed scoring surface, proved against the database.

`specs/Issue-259-Calibration-Spec.md` §7.1 freezes
``test_the_scoring_eligibility_check_still_refuses_scoring_candidate_until_a_deliberate_migration``
as this issue's hardest acceptance test, and it is the one that cannot be written without a
database: the contract validator and the migration text are checked in
`packages/contracts/tests/test_issue_259_calibration.py`, but "the shipped schema refuses
it" is a statement about a live constraint.

The test asserts three things, because the gate is closed in three ways that can each be
lost separately:

1. the constraint still exists, and its definition still names exactly the two permitted
   values — a constraint widened to three values would still be a constraint;
2. the insert is refused for **every** claim category and every subject attribution, so no
   domain that landed since `0058` (#252, #253, #254, #256) opened a side door;
3. an `UPDATE` to `scoring_candidate` is refused too, since a CHECK that only guarded
   `INSERT` would leave the whole gate reachable by a second statement.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mip_contracts.domain import Person
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    PersonKind,
    ResearchClaimState,
)
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId

HH = HouseholdId("hh-issue-259")
RUN = RunId("run-issue-259")
SUBJECT = PersonId("person-259-subject")

INSERT = """
    INSERT INTO research_evidence_record (
        record_id, household_id, category, run_id, claim_id, record_kind,
        temporal_status, subject_attribution, scoring_eligibility,
        resolution_state, recorded_at, document
    ) VALUES (%s, %s, %s::claim_category, %s, %s, 'assertion', %s, %s, %s,
              'unresolved', %s, %s)
"""


def _seed(store) -> None:
    store.create_household(
        HH,
        "Calibration gate household",
        people=[
            Person(
                person_id=SUBJECT,
                household_id=HH,
                full_name="Calibration Subject",
                kind=PersonKind.candidate,
            )
        ],
    )


def _record(claim_id: str, *, category: ClaimCategory, attribution) -> EvidenceRecord:
    return new_evidence_record(
        household_id=HH,
        run_id=RUN,
        claim_id=ClaimId(claim_id),
        category=category,
        claim="A sourced observation the calibration gate must keep out of the score.",
        source_url="https://example.org/issue-259",
        source_date=date(2026, 8, 15),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason="no_open_slot_for_category",
        subject_attribution=attribution,
    )


def _insert(conn, record: EvidenceRecord, *, eligibility: str) -> None:
    document = record.model_dump(mode="json")
    document["scoring_eligibility"] = eligibility
    conn.execute(
        INSERT,
        (
            record.record_id,
            HH,
            record.category.value,
            RUN,
            record.claim_id,
            record.temporal_status.value,
            record.subject_attribution.value,
            eligibility,
            datetime.now(UTC),
            Jsonb(document),
        ),
    )


def test_the_scoring_eligibility_check_still_refuses_scoring_candidate_until_a_deliberate_migration(
    pg_store, raw_conn
) -> None:
    """ADR-0021 §1, ADR-0022 §7, ADR-0025: the gate is a migration someone writes on purpose.

    Nothing in issue #259 writes that migration. #259 produces the decision, the registry,
    the guardrails and the measurement machinery so that a **later, separate** change can
    open a factor safely — and this test is what that later change would have to edit
    deliberately, in the same commit as the migration and the recorded admission.
    """
    _seed(pg_store)

    # 1. The constraint exists and still names exactly two values.
    rows = raw_conn.execute(
        """
        SELECT conname, pg_get_constraintdef(c.oid) AS definition
          FROM pg_constraint c
          JOIN pg_class t ON t.oid = c.conrelid
         WHERE t.relname = 'research_evidence_record'
           AND c.contype = 'c'
        """
    ).fetchall()
    guards = [row for row in rows if "'non_scoring'" in row["definition"]]
    assert len(guards) == 1, guards
    definition = guards[0]["definition"]
    # Postgres normalizes the `IN` list to `= ANY (ARRAY[...])`; the assertion is on the
    # *members*, which is what a widening migration would change.
    assert "'non_scoring'::text" in definition
    assert "'requires_human_resolution'::text" in definition
    assert definition.count("::text") == 2, definition
    assert "scoring_candidate" not in definition

    # And 0058's document-agreement CHECK is still there, which is what stops a document
    # body saying `scoring_candidate` under a `non_scoring` column.
    agreement = [
        row
        for row in rows
        if "document ->> 'scoring_eligibility'"
        in row["definition"].replace("->>", " ->> ").replace("  ", " ")
    ]
    assert agreement, [row["conname"] for row in rows]

    # The contract vocabulary can still *name* the value — that is deliberate, so the 1-of-101
    # claim is describable — and the schema refuses it. Representable and refused is the
    # whole design (ADR-0021 §1).
    assert EvidenceScoringEligibility.scoring_candidate.value == "scoring_candidate"

    # 2. Refused for every category and every attribution. No domain landed since 0058
    #    opened a side door: #252 (career), #253 (capacity), #254 (regional), #256
    #    (education) all write through this column.
    categories = [
        ClaimCategory.career,
        ClaimCategory.capacity,
        ClaimCategory.regional,
        ClaimCategory.affiliation,
        ClaimCategory.family,
        ClaimCategory.public_profile,
        ClaimCategory.life_stage,
        ClaimCategory.education,
    ]
    for index, category in enumerate(categories):
        record = _record(
            f"claim-259-{index}",
            category=category,
            attribution=EvidenceSubjectAttribution.primary_person,
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            _insert(raw_conn, record, eligibility="scoring_candidate")

    for index, attribution in enumerate(EvidenceSubjectAttribution):
        record = _record(
            f"claim-259-attr-{index}",
            category=ClaimCategory.career,
            attribution=attribution,
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            _insert(raw_conn, record, eligibility="scoring_candidate")

    # 3. And an UPDATE cannot reach it either — a row admitted as non_scoring stays that way.
    admitted = _record(
        "claim-259-update",
        category=ClaimCategory.career,
        attribution=EvidenceSubjectAttribution.primary_person,
    )
    _insert(raw_conn, admitted, eligibility="non_scoring")
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            "UPDATE research_evidence_record SET scoring_eligibility = 'scoring_candidate' "
            "WHERE record_id = %s",
            (admitted.record_id,),
        )
    still = raw_conn.execute(
        "SELECT scoring_eligibility FROM research_evidence_record WHERE record_id = %s",
        (admitted.record_id,),
    ).fetchone()
    assert still["scoring_eligibility"] == "non_scoring"
