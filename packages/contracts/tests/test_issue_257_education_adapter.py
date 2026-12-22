"""Issue #257 S3: education evidence becomes sourced affiliation edges."""

from datetime import date

from mip_contracts.affiliation import (
    AFFILIATION_PATH_RULE_VERSION,
    AffiliationDateBasis,
    AffiliationEdgeStatus,
    AffiliationOrganizationKind,
)
from mip_contracts.affiliation_projection import education_affiliation_edges
from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordDetail,
    EducationRecordSubtype,
)
from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import EvidenceSubjectAttribution, new_evidence_record
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.roles import DatePrecision

_DEFAULT_PERSON = object()


def _record(
    detail: EducationRecordDetail | None, *, person: PersonId | None | object = _DEFAULT_PERSON
):
    if person is _DEFAULT_PERSON:
        person = PersonId("person-1")
    person_id = person if person is None or isinstance(person, str) else None
    return new_evidence_record(
        household_id=HouseholdId("household-1"),
        run_id=RunId("run-1"),
        claim_id=ClaimId(f"claim-{detail.subtype.value if detail else 'untyped'}-{person_id}"),
        category=ClaimCategory.education,
        claim="a sourced education record",
        source_url="https://example.test/education",
        source_date=date(2025, 1, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason="education_identity_not_anchored_to_profile",
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        person_id=person_id,
        detail=detail,
    )


def _detail(**changes: object) -> EducationRecordDetail:
    values: dict[str, object] = {
        "subtype": EducationRecordSubtype.undergraduate_study,
        "institution_name": "University of Wyoming",
        "institution_key": "university-of-wyoming",
        "attendance_start_year": 2004,
        "attendance_end_year": 2008,
        "date_precision": DatePrecision.year,
        "identity_anchor": EducationIdentityAnchor(kind=EducationAnchorKind.employer, value="Acme"),
    }
    values.update(changes)
    return EducationRecordDetail(**values)


def test_household_attached_education_is_retained_but_produces_no_edge() -> None:
    assert (
        education_affiliation_edges(
            [_record(None, person=None)], aliases={}, rule_version=AFFILIATION_PATH_RULE_VERSION
        )
        == ()
    )


def test_honorary_education_edge_is_not_path_eligible() -> None:
    edge = education_affiliation_edges(
        [
            _record(
                _detail(
                    subtype=EducationRecordSubtype.honorary_degree,
                    degree_level=DegreeLevel.honorary,
                    attendance_start_year=None,
                    attendance_end_year=None,
                    graduation_year=2016,
                )
            )
        ],
        aliases={},
        rule_version=AFFILIATION_PATH_RULE_VERSION,
    )[0]
    assert edge.organization_kind is AffiliationOrganizationKind.school
    assert edge.path_eligible is False
    assert edge.interval.basis is AffiliationDateBasis.single_year


def test_estimated_and_graduation_only_years_keep_their_temporal_basis() -> None:
    estimated = education_affiliation_edges(
        [
            _record(
                _detail(
                    attendance_start_year=2004,
                    attendance_end_year=2008,
                    graduation_year=2008,
                    date_basis=EducationDateBasis.estimated,
                )
            )
        ],
        aliases={},
        rule_version=AFFILIATION_PATH_RULE_VERSION,
    )[0]
    single = education_affiliation_edges(
        [
            _record(
                _detail(attendance_start_year=None, attendance_end_year=None, graduation_year=2008)
            )
        ],
        aliases={},
        rule_version=AFFILIATION_PATH_RULE_VERSION,
    )[0]
    assert estimated.interval.basis is AffiliationDateBasis.estimated
    assert estimated.interval.origin_year == 2008
    assert single.interval.basis is AffiliationDateBasis.single_year
    assert single.interval.start is None


def test_school_division_does_not_change_institution_key_and_aliases_are_sourced() -> None:
    edge = education_affiliation_edges(
        [_record(_detail(school_or_division="Hollis School of Forestry"))],
        aliases={"university-of-wyoming": "ut"},
        rule_version=AFFILIATION_PATH_RULE_VERSION,
    )[0]
    assert edge.organization_key == "university-of-wyoming"
    assert edge.canonical_organization_key == "ut"
    assert edge.organization_name == "University of Wyoming"


def test_correction_and_supersession_preserve_edge_lineage() -> None:
    original = _record(_detail())
    correction = type(original).model_validate(
        {
            **original.model_dump(mode="json"),
            **{
                "record_id": "evidence-" + "b" * 64,
                "claim_id": ClaimId("claim-correction"),
                "record_kind": "correction",
                "supersedes_record_id": original.record_id,
                "detail": _detail(attendance_start_year=2005),
            },
        }
    )
    edges = education_affiliation_edges(
        [original, correction], aliases={}, rule_version=AFFILIATION_PATH_RULE_VERSION
    )
    old = next(edge for edge in edges if edge.source_record_id == original.record_id)
    new = next(edge for edge in edges if edge.source_record_id == correction.record_id)
    assert old.status is AffiliationEdgeStatus.superseded
    assert new.status is AffiliationEdgeStatus.corrected
    assert new.corrected_from_edge_id == old.edge_id
