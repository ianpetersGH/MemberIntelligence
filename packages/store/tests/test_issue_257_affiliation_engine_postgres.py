"""PostgreSQL twin for #257 S6's end-to-end affiliation rebuild."""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.affiliation import OverlapClass
from mip_contracts.config import AppConfig
from mip_contracts.domain import Person
from mip_contracts.education import (
    EducationAnchorKind,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    education_detail,
)
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    PersonKind,
    ResearchClaimState,
)
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.roles import DatePrecision, RoleRecordSubtype, role_detail
from mip_contracts.testing import InMemoryStore
from mip_graph import build_affiliation_engine

AS_OF = datetime(2026, 9, 9, 12, tzinfo=UTC)


def _seed(store) -> None:
    for household, person, kind, start, end in (
        (
            "hh-affiliation-subject",
            "person-affiliation-subject",
            PersonKind.candidate,
            date(2001, 1, 1),
            date(2005, 12, 31),
        ),
        (
            "hh-affiliation-member",
            "person-affiliation-member",
            PersonKind.member,
            date(2003, 1, 1),
            date(2007, 12, 31),
        ),
    ):
        household_id = HouseholdId(household)
        person_id = PersonId(person)
        store.create_household(
            household_id,
            household,
            people=[
                Person(
                    person_id=person_id,
                    household_id=household_id,
                    full_name=person.replace("-", " ").title(),
                    kind=kind,
                )
            ],
        )
        store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household_id,
                person_id=person_id,
                display_name=person.replace("-", " ").title(),
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"member-roster:{person}",
                instantiated_at=AS_OF,
            )
        )
        store.append_evidence_record(
            new_evidence_record(
                household_id=household_id,
                person_id=person_id,
                run_id=RunId(f"run-{person}"),
                claim_id=ClaimId(f"claim-{person}"),
                category=ClaimCategory.career,
                claim="Worked at Apex Peak Capital",
                source_url=f"https://example.test/{person}",
                source_date=date(2026, 1, 1),
                date_status=DateStatus.dated,
                state=ResearchClaimState.CONFIRMED,
                confidence=ClaimConfidence.high,
                attachment_reason="no_open_slot_for_category",
                subject_attribution=EvidenceSubjectAttribution.primary_person,
                temporal_status=EvidenceTemporalStatus.historical,
                detail=role_detail(
                    subtype=RoleRecordSubtype.employment,
                    organization_name="Apex Peak Capital",
                    start_date=start,
                    end_date=end,
                    start_precision=DatePrecision.day,
                    end_precision=DatePrecision.day,
                ),
                effective_from=start,
                effective_to=end,
            )
        )


def test_postgres_and_memory_rebuilds_have_identical_paths_and_checksum(pg_store) -> None:
    memory = InMemoryStore()
    _seed(memory)
    _seed(pg_store)

    memory_receipt = build_affiliation_engine(store=memory, config=AppConfig()).rebuild(as_of=AS_OF)
    postgres_receipt = build_affiliation_engine(store=pg_store, config=AppConfig()).rebuild(
        as_of=AS_OF
    )

    assert postgres_receipt.content_checksum == memory_receipt.content_checksum
    assert pg_store.current_affiliation_paths() == memory.current_affiliation_paths()


def _education_record(
    household: str,
    person: str,
    *,
    claim: str,
    start: int,
    end: int,
) -> EvidenceRecord:
    return new_evidence_record(
        household_id=HouseholdId(household),
        person_id=PersonId(person),
        run_id=RunId(f"run-{claim}"),
        claim_id=ClaimId(f"claim-{claim}"),
        category=ClaimCategory.education,
        claim="Attended Marlowe College",
        source_url=f"https://example.test/{claim}",
        source_date=date(2026, 1, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason="no_open_slot_for_category",
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        temporal_status=EvidenceTemporalStatus.historical,
        detail=education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="Marlowe College",
            attendance_start_year=start,
            attendance_end_year=end,
            identity_anchor=EducationIdentityAnchor(
                kind=EducationAnchorKind.employer,
                value="source identity anchor",
            ),
        ),
    )


def test_postgres_history_names_the_rebuild_that_expired_a_superseded_path(pg_store) -> None:
    for household, person, kind in (
        ("hh-affiliation-subject", "person-affiliation-subject", PersonKind.candidate),
        ("hh-affiliation-member", "person-affiliation-member", PersonKind.member),
    ):
        household_id = HouseholdId(household)
        pg_store.create_household(
            household_id,
            household,
            people=[
                Person(
                    person_id=PersonId(person),
                    household_id=household_id,
                    full_name=person.replace("-", " ").title(),
                    kind=kind,
                )
            ],
        )
        pg_store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household_id,
                person_id=PersonId(person),
                display_name=person.replace("-", " ").title(),
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"member-roster:{person}",
                instantiated_at=AS_OF,
            )
        )
    original = _education_record(
        "hh-affiliation-subject",
        "person-affiliation-subject",
        claim="subject-original",
        start=2001,
        end=2005,
    )
    member = _education_record(
        "hh-affiliation-member",
        "person-affiliation-member",
        claim="member",
        start=2003,
        end=2007,
    )
    pg_store.append_evidence_record(original)
    pg_store.append_evidence_record(member)
    build_affiliation_engine(store=pg_store, config=AppConfig()).rebuild(as_of=AS_OF)
    (prior_path,) = pg_store.current_affiliation_paths()

    replacement = _education_record(
        "hh-affiliation-subject",
        "person-affiliation-subject",
        claim="subject-correction",
        start=2010,
        end=2014,
    )
    replacement = EvidenceRecord.model_validate(
        {
            **replacement.model_dump(mode="json"),
            "record_kind": EvidenceRecordKind.correction,
            "supersedes_record_id": original.record_id,
        }
    )
    pg_store.append_evidence_record(replacement)
    second = build_affiliation_engine(store=pg_store, config=AppConfig()).rebuild(
        as_of=AS_OF.replace(second=1)
    )

    assert second.path_count == 1
    (replacement_path,) = pg_store.current_affiliation_paths()
    assert replacement_path.path_id != prior_path.path_id
    assert replacement_path.overlap is OverlapClass.no_overlap
    assert replacement_path.overlap_interval is None

    row = pg_store._conn.execute(
        "SELECT path_id, expired_by_rebuild FROM affiliation_path_history"
    ).fetchone()
    assert row == {
        "path_id": prior_path.path_id,
        "expired_by_rebuild": second.rebuild_version,
    }
