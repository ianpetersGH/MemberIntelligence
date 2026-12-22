"""Issue #252 — the role-record attachment and subtype surface, in Postgres.

Migration 0064 widened `research_evidence_record` with two columns. The checks below are
the ones the contract cannot make on its own: a foreign key into `person`, a CHECK that
refuses an attached record attributed to somebody else, and the document-agreement CHECK
that keeps the query columns and the stored document from drifting apart.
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
from mip_contracts.evidence import EvidenceRecord, EvidenceSubjectAttribution, new_evidence_record
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.role_projection import records_for_profile, role_timeline
from mip_contracts.roles import DatePrecision, RoleRecordSubtype, role_detail

HH = HouseholdId("hh-issue-252")
OTHER = HouseholdId("hh-issue-252-neighbour")
RUN = RunId("run-issue-252")


def _seed(store) -> tuple[PersonId, PersonId]:
    store.create_household(
        HH,
        "Role attachment household",
        people=[
            Person(
                person_id=PersonId("person-252-a"),
                household_id=HH,
                full_name="Marina Castellan",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("person-252-b"),
                household_id=HH,
                full_name="Victor Lindahl",
                kind=PersonKind.household_member,
            ),
        ],
    )
    return PersonId("person-252-a"), PersonId("person-252-b")


def _record(
    claim_id: str,
    *,
    person_id: PersonId | None = None,
    attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.primary_person,
    subtype: RoleRecordSubtype = RoleRecordSubtype.executive_role,
    organization: str = "Fernwood",
    start: date | None = None,
    event_key: str | None = None,
    household: HouseholdId = HH,
) -> EvidenceRecord:
    detail = role_detail(
        subtype=subtype,
        organization_name=organization,
        role_title="Co-Head, Ports & Rail",
        start_date=start,
        start_precision=DatePrecision.day if start else DatePrecision.unknown,
    )
    record = new_evidence_record(
        household_id=household,
        run_id=RUN,
        claim_id=ClaimId(claim_id),
        category=ClaimCategory.career,
        claim="Fernwood's team page lists Victor Lindahl as Co-Head, Ports & Rail.",
        source_url="https://example.org/source-5e269bb1",
        source_date=date(2026, 3, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.medium,
        candidate_slot="exec_or_founder_role",
        attachment_reason="no_open_slot_for_category",
        subject_attribution=attribution,
        person_id=person_id,
        detail=detail,
        effective_from=start,
    )
    return record.model_copy(update={"underlying_event_key": event_key})


def test_a_role_record_persists_its_attachment_and_subtype(pg_store) -> None:
    _, lindahl = _seed(pg_store)
    record = _record("claim-role", person_id=lindahl, start=date(2024, 5, 1))
    pg_store.append_evidence_record(record)

    [stored] = pg_store.evidence_records_for(HH)
    assert stored.person_id == lindahl
    assert stored.detail == record.detail
    assert stored.effective_from == date(2024, 5, 1)

    row = pg_store._conn.execute(
        "SELECT person_id, record_subtype FROM research_evidence_record WHERE record_id = %s",
        (record.record_id,),
    ).fetchone()
    assert row["person_id"] == lindahl
    assert row["record_subtype"] == "executive_role", "the query column mirrors the document"


def test_a_role_record_cannot_attach_to_a_person_outside_its_household(pg_store) -> None:
    _seed(pg_store)
    pg_store.create_household(OTHER, "Neighbour household")
    stranger = _record("claim-stranger", person_id=PersonId("unprofiled-origin-" + OTHER))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pg_store.append_evidence_record(stranger)


def test_raw_sql_cannot_attach_a_record_to_a_profile_and_attribute_it_elsewhere(
    pg_store, raw_conn
) -> None:
    """The rail is a CHECK, not only a validator: SQL past the API is refused too."""
    _, lindahl = _seed(pg_store)
    record = _record("claim-spouse", attribution=EvidenceSubjectAttribution.spouse)
    document = record.model_dump(mode="json")
    document["person_id"] = lindahl
    with pytest.raises(psycopg.errors.CheckViolation, match="profile_attachment"):
        raw_conn.execute(
            """
            INSERT INTO research_evidence_record (
                record_id, household_id, person_id, category, run_id, claim_id, record_kind,
                record_subtype, temporal_status, subject_attribution, scoring_eligibility,
                resolution_state, recorded_at, document
            ) VALUES (
                %s, %s, %s, 'career'::claim_category, %s, %s, 'assertion', 'executive_role',
                %s, 'spouse', 'non_scoring', 'unresolved', %s, %s
            )
            """,
            (
                record.record_id,
                HH,
                lindahl,
                RUN,
                record.claim_id,
                record.temporal_status.value,
                datetime.now(UTC),
                Jsonb(document),
            ),
        )


def test_raw_sql_cannot_drift_the_subtype_column_from_the_document(pg_store, raw_conn) -> None:
    _, lindahl = _seed(pg_store)
    record = _record("claim-drift", person_id=lindahl)
    document = record.model_dump(mode="json")
    with pytest.raises(psycopg.errors.CheckViolation, match="attachment_agrees"):
        raw_conn.execute(
            """
            INSERT INTO research_evidence_record (
                record_id, household_id, person_id, category, run_id, claim_id, record_kind,
                record_subtype, temporal_status, subject_attribution, scoring_eligibility,
                resolution_state, recorded_at, document
            ) VALUES (
                %s, %s, %s, 'career'::claim_category, %s, %s, 'assertion', 'founder_role',
                %s, 'primary_person', 'non_scoring', 'unresolved', %s, %s
            )
            """,
            (
                record.record_id,
                HH,
                lindahl,
                RUN,
                record.claim_id,
                record.temporal_status.value,
                datetime.now(UTC),
                Jsonb(document),
            ),
        )


def test_one_profiles_role_records_are_not_another_profiles(pg_store) -> None:
    """ADR-0023 §5, at the store boundary: attachment is what scopes a person's evidence."""
    castellan, lindahl = _seed(pg_store)
    pg_store.append_evidence_record(_record("claim-his", person_id=lindahl))
    pg_store.append_evidence_record(
        _record(
            "claim-hers",
            person_id=castellan,
            subtype=RoleRecordSubtype.founder_role,
            organization="Tamarack Capital",
        )
    )
    pg_store.append_evidence_record(
        _record(
            "claim-joint",
            attribution=EvidenceSubjectAttribution.household,
            subtype=RoleRecordSubtype.civic_appointment,
            organization="Example Community Arts Fund",
        )
    )

    records = pg_store.evidence_records_for(HH)
    assert len(records) == 3
    assert [record.claim_id for record in records_for_profile(records, lindahl)] == ["claim-his"]
    assert [record.claim_id for record in records_for_profile(records, castellan)] == ["claim-hers"]
    assert all(
        entry.organization_key != "tamarack-capital"
        for entry in role_timeline(records_for_profile(records, lindahl))
    )


def test_two_sources_for_one_role_stay_one_event_through_the_store(pg_store) -> None:
    _, lindahl = _seed(pg_store)
    for claim_id in ("claim-bio", "claim-990"):
        pg_store.append_evidence_record(
            _record(
                claim_id,
                person_id=lindahl,
                subtype=RoleRecordSubtype.nonprofit_board_seat,
                organization="Children's Lantern Guild",
                event_key="event-childrens-lantern-guild-board",
            )
        )
    records = pg_store.evidence_records_for(HH)
    assert len(records) == 2
    [entry] = role_timeline(records)
    assert entry.event_key == "event-childrens-lantern-guild-board"
    assert len(entry.records) == 2
