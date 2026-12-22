"""A deliberately designed #618 fixture corpus.

These rows are synthetic test inputs, not observations about real members.  The corpus
keeps the hard cases alongside the positive paths so a builder cannot pass by only
handling happy-path, subject-attributed evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordDetail,
    EducationRecordSubtype,
    EducationSourceKind,
    normalize_institution_key,
)
from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordDetail,
    EvidenceRecordKind,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.financial import (
    AmountKind,
    AmountPrecision,
    FinancialRecordSubtype,
    financial_detail,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.regional import RegionalTieBasis, RegionalTieSubtype, regional_tie_detail
from mip_contracts.relationships import (
    AgeEligibility,
    RelationshipConfidence,
    RelationshipType,
    ResearchRelationshipFact,
    research_relationship_id,
)
from mip_contracts.roles import DatePrecision

AS_OF = date(2026, 9, 9)
RUN = RunId("run-fixture-618")
URL = "https://fixture.invalid/issue-618"


@dataclass(frozen=True)
class HouseholdFixture:
    """All typed inputs for one synthetic household."""

    household_id: HouseholdId
    records: tuple[EvidenceRecord, ...] = ()
    relationships: tuple[ResearchRelationshipFact, ...] = ()
    profiles: tuple[PersonId, ...] = ()
    scenarios: tuple[str, ...] = ()


def _record(
    household: str,
    number: int,
    claim: str,
    *,
    category: ClaimCategory = ClaimCategory.capacity,
    person: str | None = "subject",
    attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.primary_person,
    detail: EvidenceRecordDetail | None = None,
    source_date: date | None = AS_OF,
    date_status: DateStatus = DateStatus.dated,
    temporal: EvidenceTemporalStatus | None = EvidenceTemporalStatus.current,
    event: str | None = None,
    kind: EvidenceRecordKind = EvidenceRecordKind.assertion,
    state: ResearchClaimState = ResearchClaimState.CONFIRMED,
) -> EvidenceRecord:
    row = new_evidence_record(
        household_id=HouseholdId(household),
        run_id=RUN,
        claim_id=ClaimId(f"claim-618-{household.lower()}-{number}"),
        category=category,
        claim=claim,
        source_url=f"{URL}/{household.lower()}/{number}",
        source_date=source_date,
        date_status=date_status,
        state=state,
        confidence=ClaimConfidence.high,
        anchors=("Synthetic Fixture",),
        attachment_reason="retrieval_supporting_evidence",
        subject_attribution=attribution,
        temporal_status=temporal,
        person_id=PersonId(f"{household.lower()}-{person}") if person else None,
        detail=detail,
    )
    return row.model_copy(update={"underlying_event_key": event}) if event else row


def _financial(**kwargs: object):
    return financial_detail(**kwargs)  # type: ignore[arg-type]


def _education(
    name: str, *, anchor: str, start: int | None = None, end: int | None = None
) -> EducationRecordDetail:
    return EducationRecordDetail(
        subtype=EducationRecordSubtype.undergraduate_study,
        institution_name=name,
        institution_key=normalize_institution_key(name),
        degree_level=DegreeLevel.bachelor,
        attendance_start_year=start,
        attendance_end_year=end,
        date_precision=(
            DatePrecision.year if start is not None or end is not None else DatePrecision.unknown
        ),
        date_basis=EducationDateBasis.stated,
        source_kind=EducationSourceKind.other_public_page,
        identity_anchor=EducationIdentityAnchor(
            kind=EducationAnchorKind.other_confirmed_anchor, value=anchor
        ),
    )


def _relationship(
    household: str,
    person: str,
    related: str,
    *,
    source: str,
    confidence: RelationshipConfidence = RelationshipConfidence.probable,
    supersedes: str | None = None,
) -> ResearchRelationshipFact:
    url = f"{URL}/{household}/relationship/{source}"
    fact_id = research_relationship_id(
        HouseholdId(household), person, related, RelationshipType.PARENT, url
    )
    return ResearchRelationshipFact(
        relationship_fact_id=fact_id,
        household_id=HouseholdId(household),
        subject_key=person,
        related_subject_key=related,
        relationship_type=RelationshipType.PARENT,
        related_age_eligibility=AgeEligibility.unknown,
        confidence=confidence,
        source_url=url,
        source_date=AS_OF,
        valid_from=datetime(2024, 1, 1, tzinfo=UTC),
        supersedes_fact_id=supersedes,
        supersession_reason=(None if supersedes is None else "superseded_by_first_party"),  # type: ignore[arg-type]
    )


def h_fin_okafor() -> HouseholdFixture:
    h = "H-FIN-OKAFOR"
    exit_detail = _financial(
        subtype=FinancialRecordSubtype.attributed_exit_proceeds,
        entity_name="Okafor Labs",
        amount_kind=AmountKind.personal,
        amount_precision=AmountPrecision.band,
        band_low=1_200_000_00,
        band_high=1_800_000_00,
        currency="USD",
        personal_bridge_supported=True,
        personal_bridge_basis="Source attributes sale proceeds to the subject.",
    )
    firm = _financial(
        subtype=FinancialRecordSubtype.assets_under_management,
        entity_name="Okafor Ventures",
        amount_kind=AmountKind.firm,
        amount_precision=AmountPrecision.exact,
        amount_minor_units=9_000_000_000,
        currency="USD",
    )
    other_owned = _financial(
        subtype=FinancialRecordSubtype.personal_ownership_interest,
        entity_name="Okafor Custodian Account",
        amount_kind=AmountKind.personal,
        amount_precision=AmountPrecision.exact,
        amount_minor_units=750_000_00,
        currency="USD",
        personal_bridge_supported=False,
    )
    rows = (
        _record(
            h,
            1,
            "Subject received proceeds from the Okafor Labs exit.",
            detail=exit_detail,
            event="okafor-exit",
        ),
        _record(
            h, 2, "A second article reports the same exit.", detail=exit_detail, event="okafor-exit"
        ),
        _record(
            h,
            3,
            "Okafor Ventures manages $90m.",
            person=None,
            attribution=EvidenceSubjectAttribution.firm,
            detail=firm,
        ),
        _record(
            h,
            4,
            "An unnamed third party holds the Okafor Custodian Account.",
            person=None,
            attribution=EvidenceSubjectAttribution.other,
            detail=other_owned,
            event="other-owned-account",
        ),
    )
    return HouseholdFixture(
        HouseholdId(h),
        rows,
        profiles=(PersonId("h-fin-okafor-subject"),),
        scenarios=(
            "bridged_exit",
            "firm_scale_negative",
            "other_attribution_negative",
            "duplicate_reports",
        ),
    )


def h_fin_lindqvist() -> HouseholdFixture:
    h = "H-FIN-LINDQVIST"
    fund = _financial(
        subtype=FinancialRecordSubtype.assets_under_management,
        entity_name="Lindqvist Fund",
        amount_kind=AmountKind.fund,
        amount_precision=AmountPrecision.exact,
        amount_minor_units=40_000_000_00,
        currency="USD",
    )
    deed = _financial(
        subtype=FinancialRecordSubtype.property_assessed_value,
        entity_name="Lindqvist Joint Deed",
        amount_kind=AmountKind.property,
        amount_precision=AmountPrecision.exact,
        amount_minor_units=2_500_000_00,
        currency="USD",
        personal_bridge_supported=True,
        personal_bridge_basis="The deed names both adults.",
        joint_instrument=True,
    )
    spouse = _record(
        h,
        1,
        "Spouse closed the Lindqvist Fund.",
        person=None,
        attribution=EvidenceSubjectAttribution.spouse,
        detail=fund,
    )
    deed_row = _record(
        h,
        2,
        "A joint deed has an assessed value.",
        person=None,
        attribution=EvidenceSubjectAttribution.household,
        detail=deed,
        event="lindqvist-deed",
    )
    qualifier = _record(
        h,
        3,
        "Beneficial ownership is not disclosed.",
        person=None,
        attribution=EvidenceSubjectAttribution.household,
    )
    qualifier = qualifier.model_copy(
        update={
            "record_kind": EvidenceRecordKind.qualifier,
            "qualifies_record_id": deed_row.record_id,
        }
    )
    rows = (spouse, deed_row, qualifier)
    return HouseholdFixture(
        HouseholdId(h),
        rows,
        scenarios=("spouse_fund_negative", "joint_instrument", "qualifier_suppression"),
    )


def h_fam_thornbury_like() -> HouseholdFixture:
    h = "H-FAM-THORNBURY-LIKE"
    parcel = _financial(
        subtype=FinancialRecordSubtype.property_assessed_value,
        entity_name="Thornbury Family Parcel",
        amount_kind=AmountKind.property,
        amount_precision=AmountPrecision.exact,
        amount_minor_units=800_000_00,
        currency="USD",
    )
    foundation = _financial(
        subtype=FinancialRecordSubtype.foundation_assets,
        entity_name="Thornbury Foundation",
        amount_kind=AmountKind.foundation,
        amount_precision=AmountPrecision.exact,
        amount_minor_units=30_000_000_00,
        currency="USD",
    )
    parent_region = regional_tie_detail(
        subtype=RegionalTieSubtype.relative_regional_connection,
        region_label="Alderbrook, NY",
        in_target_region=True,
        tie_basis=RegionalTieBasis.public_instrument,
        parcel_identifier="SYNTHETIC-PARCEL-01",
    )
    rows = (
        _record(
            h,
            1,
            "Parent owns a parcel in the target region.",
            person=None,
            attribution=EvidenceSubjectAttribution.parent,
            detail=parcel,
        ),
        _record(
            h,
            4,
            "Parent's parcel is in the target region.",
            person=None,
            attribution=EvidenceSubjectAttribution.parent,
            category=ClaimCategory.regional,
            detail=parent_region,
        ),
        _record(
            h,
            2,
            "Foundation corpus is reported.",
            person=None,
            attribution=EvidenceSubjectAttribution.foundation,
            detail=foundation,
        ),
        _record(
            h,
            3,
            "Subject serves on a foundation board.",
            person=None,
            attribution=EvidenceSubjectAttribution.parent,
        ),
    )
    return HouseholdFixture(
        HouseholdId(h),
        rows,
        scenarios=("relative_attribution_negative", "foundation_negative", "no_subject_region"),
    )


def h_lin_abernathy_like() -> HouseholdFixture:
    h = "H-LIN-ABERNATHY-LIKE"
    old = _relationship(h, "subject", "child-a", source="research-old")
    replacement = _relationship(
        h,
        "subject",
        "child-a",
        source="first-party",
        confidence=RelationshipConfidence.confirmed,
        supersedes=old.relationship_fact_id,
    )
    second = _relationship(h, "subject", "child-b", source="research-second")
    return HouseholdFixture(
        HouseholdId(h),
        relationships=(old, replacement, second),
        scenarios=("two_adult_child_edges", "supersession", "first_party_precedence"),
    )


def h_age_rutledge_like() -> HouseholdFixture:
    h = "H-AGE-RUTLEDGE-LIKE"
    rows = (
        _record(
            h,
            1,
            "Subject was born in 1968.",
            category=ClaimCategory.life_stage,
            source_date=date(2024, 3, 1),
        ),
        _record(
            h,
            2,
            "A dated profile repeats the subject's birth year.",
            category=ClaimCategory.life_stage,
            source_date=date(2025, 3, 1),
        ),
        _record(
            h,
            3,
            "A conflicting profile says 1971.",
            category=ClaimCategory.life_stage,
            source_date=date(2026, 3, 1),
            temporal=EvidenceTemporalStatus.contradicted,
            state=ResearchClaimState.CONTRADICTED,
        ),
        _record(
            h,
            4,
            "Operator seed supplies only an adult life-stage band.",
            category=ClaimCategory.life_stage,
            source_date=None,
            date_status=DateStatus.undated,
            temporal=EvidenceTemporalStatus.undated,
        ),
    )
    return HouseholdFixture(
        HouseholdId(h), rows, scenarios=("dated_age_conflict", "band_only_seed")
    )


def h_edu_two_adults() -> HouseholdFixture:
    h = "H-EDU-TWO-ADULTS"
    rows = (
        _record(
            h,
            1,
            "Adult A attended Northbridge University.",
            category=ClaimCategory.education,
            person="adult-a",
            detail=_education("Northbridge University", anchor="Adult A", start=2000, end=2004),
        ),
        _record(
            h,
            2,
            "Adult B attended Northbridge University.",
            category=ClaimCategory.education,
            person="adult-b",
            detail=_education("Northbridge University", anchor="Adult B", start=2001, end=2005),
        ),
        _record(
            h,
            3,
            "An alumni page mentions Northbridge without naming a person.",
            category=ClaimCategory.education,
            person=None,
            detail=None,
        ),
        _record(
            h,
            4,
            "Unanchored overlap claim.",
            category=ClaimCategory.education,
            person="adult-a",
            detail=_education("Northbridge University", anchor="Unrelated Name"),
        ),
    )
    return HouseholdFixture(
        HouseholdId(h),
        rows,
        profiles=(PersonId("h-edu-two-adults-adult-a"), PersonId("h-edu-two-adults-adult-b")),
        scenarios=(
            "anchored_two_adults",
            "bare_alumni_match",
            "temporal_overlap",
            "unanchored_negative",
        ),
    )


def h_eng_none() -> HouseholdFixture:
    return HouseholdFixture(HouseholdId("H-ENG-NONE"), scenarios=("no_engagement_producer",))


def h_dup_one_event() -> HouseholdFixture:
    h = "H-DUP-ONE-EVENT"
    detail = _financial(
        subtype=FinancialRecordSubtype.attributed_exit_proceeds,
        entity_name="One Event Co",
        amount_kind=AmountKind.personal,
        amount_precision=AmountPrecision.exact,
        amount_minor_units=500_000_00,
        currency="USD",
        personal_bridge_supported=True,
        personal_bridge_basis="Source names the subject's proceeds.",
    )
    return HouseholdFixture(
        HouseholdId(h),
        (
            _record(h, 1, "Liquidity slot fact.", detail=detail, event="one-event"),
            _record(
                h, 2, "Exit record for the same transaction.", detail=detail, event="one-event"
            ),
        ),
        scenarios=("cross_component_dedup",),
    )


def h_ident_ambiguous() -> HouseholdFixture:
    h = "H-IDENT-AMBIGUOUS"
    return HouseholdFixture(
        HouseholdId(h),
        (
            _record(
                h,
                1,
                "A namesake sold a company.",
                person="subject",
                detail=_financial(
                    subtype=FinancialRecordSubtype.attributed_exit_proceeds,
                    entity_name="Namesake Co",
                    amount_kind=AmountKind.personal,
                    amount_precision=AmountPrecision.exact,
                    amount_minor_units=1_000_000_00,
                    currency="USD",
                    personal_bridge_supported=True,
                    personal_bridge_basis="Synthetic source text.",
                ),
                temporal=EvidenceTemporalStatus.unknown,
            ),
        ),
        scenarios=("ambiguous_identity_all_unavailable",),
    )


FIXTURES: tuple[HouseholdFixture, ...] = (
    h_fin_okafor(),
    h_fin_lindqvist(),
    h_fam_thornbury_like(),
    h_lin_abernathy_like(),
    h_age_rutledge_like(),
    h_edu_two_adults(),
    h_eng_none(),
    h_dup_one_event(),
    h_ident_ambiguous(),
)


def fixture_corpus() -> tuple[HouseholdFixture, ...]:
    """Return the immutable nine-household designed corpus."""
    return FIXTURES
