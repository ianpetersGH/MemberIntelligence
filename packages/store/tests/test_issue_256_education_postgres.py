"""Issue #256 — the education claim category and its rails, in Postgres.

Migration 0069 added one enum value, one query column and three CHECKs. The checks below
are the ones the contract cannot make on its own: they hold against raw SQL that goes past
the API, which is where a manufactured interval, a household-attached degree or a slot-naming
education record would each eventually arrive.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mip_contracts.domain import Person
from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    EducationSourceKind,
    education_detail,
)
from mip_contracts.education_projection import attendance_phrase, education_records, institutions
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    PersonKind,
    ResearchClaimState,
)
from mip_contracts.evidence import EvidenceRecord, EvidenceSubjectAttribution, new_evidence_record
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.roles import RoleRecordSubtype, role_detail

HH = HouseholdId("hh-issue-256")
RUN = RunId("run-issue-256")
DANA = PersonId("person-256-dana")
MARCUS = PersonId("person-256-marcus")

CLAIM = (
    "Northbrook Capital's partner page states that Dana Whitmore studied geology at "
    "Harvard College from 2000 to 2004."
)
BIO = "https://example.org/fixtures/northbrook-team-whitmore"

ANCHOR = EducationIdentityAnchor(kind=EducationAnchorKind.employer, value="Northbrook Capital")


def _seed(store) -> None:
    store.create_household(
        HH,
        "Education household",
        people=[
            Person(
                person_id=DANA,
                household_id=HH,
                full_name="Dana Whitmore",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=MARCUS,
                household_id=HH,
                full_name="Marcus Whitmore",
                kind=PersonKind.household_member,
            ),
        ],
    )


def _degree_detail(**overrides):
    fields = {
        "subtype": EducationRecordSubtype.undergraduate_study,
        "institution_name": "Harvard College",
        "degree_or_program": "BA, Geology",
        "degree_level": DegreeLevel.bachelor,
        "attendance_start_year": 2000,
        "attendance_end_year": 2004,
        "graduation_year": 2004,
        "source_kind": EducationSourceKind.firm_or_company_bio,
        "identity_anchor": ANCHOR,
    }
    fields.update(overrides)
    return education_detail(**fields)


def _record(
    claim_id: str,
    *,
    detail=None,
    person_id: PersonId | None = DANA,
    claim: str = CLAIM,
    category: ClaimCategory = ClaimCategory.education,
    candidate_slot: str | None = None,
    attachment_reason: str = "category_has_no_canonical_slot",
) -> EvidenceRecord:
    return new_evidence_record(
        household_id=HH,
        run_id=RUN,
        claim_id=ClaimId(claim_id),
        category=category,
        claim=claim,
        source_url=BIO,
        source_date=date(2024, 3, 11),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        candidate_slot=candidate_slot,
        attachment_reason=attachment_reason,
        subject_attribution=(
            EvidenceSubjectAttribution.primary_person
            if person_id is not None
            else EvidenceSubjectAttribution.household
        ),
        person_id=person_id,
        detail=_degree_detail() if detail is None else detail,
    )


_UNSET = object()


def _insert(
    raw_conn,
    record: EvidenceRecord,
    *,
    document,
    person_id: object = _UNSET,
    institution_key: object = _UNSET,
    subject_attribution: object = _UNSET,
) -> None:
    """Write a row past the contract, so the table's own rails are the only thing left.

    Every column defaults to what the document says, so a test that overrides one is
    overriding exactly one thing and the constraint that fires is the one under test.
    """
    detail = document.get("detail") or {}
    raw_conn.execute(
        """
        INSERT INTO research_evidence_record (
            record_id, household_id, person_id, category, run_id, claim_id, record_kind,
            record_subtype, institution_key, temporal_status, subject_attribution,
            scoring_eligibility, resolution_state, recorded_at, document
        ) VALUES (
            %s, %s, %s, 'education'::claim_category, %s, %s, 'assertion', %s, %s, %s,
            %s, 'non_scoring', 'unresolved', %s, %s
        )
        """,
        (
            record.record_id,
            HH,
            document.get("person_id") if person_id is _UNSET else person_id,
            RUN,
            record.claim_id,
            detail.get("subtype"),
            detail.get("institution_key") if institution_key is _UNSET else institution_key,
            record.temporal_status.value,
            document.get("subject_attribution")
            if subject_attribution is _UNSET
            else subject_attribution,
            datetime.now(UTC),
            Jsonb(document),
        ),
    )


def test_an_education_record_persists_its_institution_and_reads_back_whole(pg_store) -> None:
    _seed(pg_store)
    record = _record("claim-degree")
    pg_store.append_evidence_record(record)

    [stored] = pg_store.evidence_records_for(HH)
    assert stored.detail == record.detail, "the education payload did not round-trip"
    assert stored.person_id == DANA, "education names the adult whose schooling it is"
    assert stored.subject_attribution is EvidenceSubjectAttribution.primary_person
    assert stored.category is ClaimCategory.education

    row = pg_store._conn.execute(
        """SELECT category::TEXT AS category, record_subtype, institution_key
           FROM research_evidence_record WHERE record_id = %s""",
        (record.record_id,),
    ).fetchone()
    assert row["category"] == "education", "the baseline's education enum value is storable"
    assert row["record_subtype"] == "undergraduate_study"
    assert row["institution_key"] == "harvard-college", "the query column mirrors the document"

    # The read-side projection works over what came out of the database, not only over what
    # went in.
    stored_records = pg_store.evidence_records_for(HH)
    assert education_records(stored_records) == (stored,)
    assert institutions(stored_records) == ("harvard-college",)
    assert attendance_phrase(stored.detail) == "attended 2000–2004"  # type: ignore[arg-type]


def test_the_stated_and_estimated_bases_stay_apart_across_the_database(pg_store) -> None:
    """Ground Rule 4 at the persistence boundary.

    The same alumni page read two ways must come back as two different statements. A store
    that normalized ``date_basis`` — or that filled the attendance years from the graduation
    year on the way in — would make the distinction a matter of what the reader remembers.
    """
    _seed(pg_store)
    graduation_only = _record(
        "claim-grad",
        claim="The alumni magazine reports that she graduated in marketing in 2008.",
        detail=_degree_detail(
            institution_name="University of Wyoming",
            school_or_division="Hollis School of Forestry",
            degree_or_program="BS, Marketing",
            attendance_start_year=None,
            attendance_end_year=None,
            graduation_year=2008,
            source_kind=EducationSourceKind.university_or_alumni_publication,
        ),
    )
    projected = _record(
        "claim-grad-projected",
        claim="The alumni magazine reports that she graduated in marketing in 2008.",
        detail=_degree_detail(
            institution_name="University of Wyoming",
            school_or_division="Hollis School of Forestry",
            degree_or_program="BS, Marketing",
            attendance_start_year=2004,
            attendance_end_year=2008,
            graduation_year=2008,
            date_basis=EducationDateBasis.estimated,
            source_kind=EducationSourceKind.university_or_alumni_publication,
        ),
    )
    pg_store.append_evidence_record(graduation_only)
    pg_store.append_evidence_record(projected)

    stored = {record.claim_id: record for record in pg_store.evidence_records_for(HH)}
    stated_detail = stored[ClaimId("claim-grad")].detail
    projected_detail = stored[ClaimId("claim-grad-projected")].detail
    assert stated_detail is not None and projected_detail is not None
    assert stated_detail.date_basis is EducationDateBasis.stated
    assert projected_detail.date_basis is EducationDateBasis.estimated
    assert stated_detail.attendance_start_year is None
    assert attendance_phrase(stated_detail) == "graduated 2008"
    assert attendance_phrase(projected_detail).startswith("estimated ")
    # Two readings of one school are still one school.
    assert institutions(pg_store.evidence_records_for(HH)) == ("university-of-wyoming",)


def test_a_role_record_leaves_the_institution_column_null(pg_store) -> None:
    """Four domains share one union and one row, and none claims another's column."""
    _seed(pg_store)
    role = new_evidence_record(
        household_id=HH,
        run_id=RUN,
        claim_id=ClaimId("claim-role"),
        category=ClaimCategory.career,
        claim="Northbrook Capital's site lists her as a founding partner.",
        source_url=BIO,
        source_date=date(2024, 3, 11),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        candidate_slot="exec_or_founder_role",
        attachment_reason="no_open_slot_for_category",
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        person_id=DANA,
        detail=role_detail(
            subtype=RoleRecordSubtype.founder_role,
            organization_name="Northbrook Capital",
            role_title="Founding Partner",
        ),
    )
    pg_store.append_evidence_record(role)
    row = pg_store._conn.execute(
        """SELECT record_subtype, institution_key, region_key, amount_kind
           FROM research_evidence_record WHERE record_id = %s""",
        (role.record_id,),
    ).fetchone()
    assert row["record_subtype"] == "founder_role"
    assert row["institution_key"] is None
    assert row["region_key"] is None
    assert row["amount_kind"] is None


def test_raw_sql_cannot_drift_the_institution_column_from_the_document(pg_store, raw_conn) -> None:
    _seed(pg_store)
    record = _record("claim-drift")
    document = record.model_dump(mode="json")
    with pytest.raises(psycopg.errors.CheckViolation, match="institution_agrees"):
        _insert(raw_conn, record, document=document, institution_key="yale-university")


def test_raw_sql_cannot_publish_an_education_records_years_as_an_interval(
    pg_store, raw_conn
) -> None:
    """The manufactured-interval rail, past the API.

    The payload carries years and the record carries dates. Writing 2000-01-01 into
    ``effective_from`` states a day the source never gave, and it is the shape a later
    consumer would read as "the source said so" (#256 Ground Rule 4).
    """
    _seed(pg_store)
    record = _record("claim-interval")
    document = record.model_dump(mode="json")
    document["effective_from"] = "2000-01-01"
    document["effective_to"] = "2004-01-01"
    with pytest.raises(psycopg.errors.CheckViolation, match="education_states_no_interval"):
        _insert(raw_conn, record, document=document)


def test_raw_sql_cannot_attach_an_education_record_to_the_household(pg_store, raw_conn) -> None:
    """Education is an individual fact (#256 §2.3). A degree with no owner is not one."""
    _seed(pg_store)
    record = _record("claim-orphan")
    document = record.model_dump(mode="json")
    document["person_id"] = None
    document["subject_attribution"] = "household"
    with pytest.raises(psycopg.errors.CheckViolation, match="education_names_a_person"):
        _insert(raw_conn, record, document=document)


def test_raw_sql_cannot_give_an_education_record_a_candidate_slot(pg_store, raw_conn) -> None:
    """The category competed for no slot, so no record of it names one (#256 §2.1)."""
    _seed(pg_store)
    record = _record("claim-slot")
    document = record.model_dump(mode="json")
    document["candidate_slot"] = "philanthropic_capacity"
    with pytest.raises(psycopg.errors.CheckViolation, match="education_names_no_slot"):
        _insert(raw_conn, record, document=document)


def test_an_education_record_still_cannot_be_written_scoring(pg_store, raw_conn) -> None:
    """`scoring_eligibility` keeps its 0058 CHECK; #259 is still the only gate."""
    _seed(pg_store)
    record = _record("claim-scoring")
    document = record.model_dump(mode="json")
    document["scoring_eligibility"] = "scoring_candidate"
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """
            INSERT INTO research_evidence_record (
                record_id, household_id, person_id, category, run_id, claim_id, record_kind,
                record_subtype, institution_key, temporal_status, subject_attribution,
                scoring_eligibility, resolution_state, recorded_at, document
            ) VALUES (
                %s, %s, %s, 'education'::claim_category, %s, %s, 'assertion',
                'undergraduate_study', 'harvard-college', 'unknown', 'primary_person',
                'scoring_candidate', 'unresolved', %s, %s
            )
            """,
            (
                record.record_id,
                HH,
                DANA,
                RUN,
                record.claim_id,
                datetime.now(UTC),
                Jsonb(document),
            ),
        )


def test_an_unanchored_education_claim_is_retained_without_a_payload(pg_store) -> None:
    """§3.2's mapper rail, persisted.

    A claim whose source ties the schooling to nobody on this household is real, sourced
    evidence about somebody — it is simply not attachable to a profile. It is retained under
    the education category with no payload, naming no person, so the row keeps the claim and
    the profile keeps its distance.
    """
    _seed(pg_store)
    unanchored = new_evidence_record(
        household_id=HH,
        run_id=RUN,
        claim_id=ClaimId("claim-unanchored"),
        category=ClaimCategory.education,
        claim="A class-notes page lists a Dana Whitmore among the class of 1998.",
        source_url="https://example.org/fixtures/class-notes-1998",
        source_date=date(2019, 11, 4),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.low,
        attachment_reason="education_identity_not_anchored_to_profile",
    )
    pg_store.append_evidence_record(unanchored)

    [stored] = pg_store.evidence_records_for(HH, category=ClaimCategory.education)
    assert stored.detail is None
    assert stored.person_id is None
    assert stored.subject_attribution is EvidenceSubjectAttribution.household
    assert stored.attachment_reason == "education_identity_not_anchored_to_profile"
    # And it is not an *education record*: the projection reads the payload, not the
    # category, so an unanchored match never reaches a profile's education section.
    assert education_records(pg_store.evidence_records_for(HH)) == ()

    row = pg_store._conn.execute(
        "SELECT institution_key FROM research_evidence_record WHERE record_id = %s",
        (stored.record_id,),
    ).fetchone()
    assert row["institution_key"] is None
