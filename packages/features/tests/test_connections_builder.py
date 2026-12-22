"""#618 S8 connection-builder semantics and #257 production reachability."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import get_type_hints

from mip_features.admission import admitted_measurements
from mip_features.builder import BuilderInputs, MeasurementSet
from mip_features.connections import (
    GENERALIZED_CONNECTION_PATH,
    POSSIBLE_PATH_SCHOOL_OVERLAP,
    ConnectionBuilder,
)
from mip_features.dedup import assign_events

from mip_contracts.affiliation import (
    AffiliationDateBasis,
    AffiliationInterval,
    AffiliationOrganizationKind,
    AffiliationPath,
    OverlapClass,
    affiliation_path_explanation,
    affiliation_path_id,
)
from mip_contracts.assessment import Attribution, MeasurementKind
from mip_contracts.calibration import CANDIDATE_FEATURE_REGISTRY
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
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.roles import DatePrecision
from mip_contracts.testing import InMemoryStore
from mip_graph import build_affiliation_engine

AS_OF = datetime(2026, 9, 10, 12, tzinfo=UTC)
SUBJECT_HOUSEHOLD = HouseholdId("household-connection-subject")
SUBJECT = PersonId("person-connection-subject")


def _profile(
    *, posture: ProfileResearchPosture = ProfileResearchPosture.confirmed
) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId("profile-connection-subject"),
        household_id=SUBJECT_HOUSEHOLD,
        person_id=SUBJECT,
        display_name="Connection Subject",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="fixture:subject",
        instantiated_at=AS_OF - timedelta(days=30),
        research_posture=posture,
    )


def _path(
    seed: int,
    *,
    member: str = "member-a",
    organization: str = "Marlowe College",
    kind: AffiliationOrganizationKind = AffiliationOrganizationKind.school,
    overlap: OverlapClass = OverlapClass.confirmed_overlap,
    member_posture: str = "confirmed",
    common: bool = False,
    population: int = 2,
    subject_household: HouseholdId = SUBJECT_HOUSEHOLD,
    subject: PersonId = SUBJECT,
) -> AffiliationPath:
    edge_ids = (
        f"affiliation-edge-{seed:064x}",
        f"affiliation-edge-{seed + 10_000:064x}",
    )
    interval = None
    if overlap in {OverlapClass.confirmed_overlap, OverlapClass.possible_overlap}:
        interval = AffiliationInterval(
            start=date(2001, 1, 1),
            end=date(2003, 12, 31),
            start_precision=DatePrecision.year,
            end_precision=DatePrecision.year,
            basis=AffiliationDateBasis.stated,
        )
    return AffiliationPath(
        path_id=affiliation_path_id(edge_ids),
        subject_person_id=subject,
        subject_household_id=subject_household,
        counterpart_person_id=PersonId(member),
        counterpart_household_id=HouseholdId(f"household-{member}"),
        counterpart_posture=member_posture,
        organization_kind=kind,
        canonical_organization_key=organization.casefold().replace(" ", "-"),
        organization_name=organization,
        edge_ids=edge_ids,
        overlap=overlap,
        overlap_interval=interval,
        organization_population=population,
        common_organization=common,
        explanation=affiliation_path_explanation(
            organization_kind=kind,
            overlap=overlap,
            organization_name=organization,
        ),
        rebuild_version="affiliation-rebuild-test",
        as_of=AS_OF,
    )


def _inputs(
    *paths: AffiliationPath,
    posture: ProfileResearchPosture = ProfileResearchPosture.confirmed,
) -> BuilderInputs:
    return BuilderInputs(
        household_id=SUBJECT_HOUSEHOLD,
        profiles=(_profile(posture=posture),),
        records=(),
        relationship_edges=(),
        overlap_edges=paths,
        as_of=AS_OF.date(),
    )


def _row(rows, key: str):
    return next(row for row in rows if row.feature_key == key)


def test_three_shared_organizations_with_one_member_pair_receive_one_credit() -> None:
    rows = ConnectionBuilder().build(
        _inputs(
            _path(1, organization="Marlowe College"),
            _path(2, organization="Marlowe Alumni Association"),
            _path(3, organization="Marlowe Graduate School"),
        )
    )
    admitted = admitted_measurements(
        assign_events(MeasurementSet(household_id=SUBJECT_HOUSEHOLD, measurements=rows))
    ).admitted
    school = _row(admitted.measurements, POSSIBLE_PATH_SCHOOL_OVERLAP)

    assert school.value == 1.0
    assert school.contributing_event_ids == ("affiliation-pair:person-connection-subject:member-a",)
    assert len(school.contributing_record_ids) == 9
    assert "Marlowe" in school.explanation
    assert "member-a" in school.explanation


def test_non_overlapping_decades_keep_the_path_at_low_confidence() -> None:
    builder = ConnectionBuilder()
    confirmed = _row(
        builder.build(_inputs(_path(10, overlap=OverlapClass.confirmed_overlap))),
        POSSIBLE_PATH_SCHOOL_OVERLAP,
    )
    non_overlapping = _row(
        builder.build(_inputs(_path(11, overlap=OverlapClass.no_overlap))),
        POSSIBLE_PATH_SCHOOL_OVERLAP,
    )

    assert non_overlapping.availability is MeasurementAvailability.available
    assert non_overlapping.value == 1.0
    assert non_overlapping.uncertainty.confidence < confirmed.uncertainty.confidence


def test_builder_emits_only_a_possible_path_measurement_and_never_a_slot_write() -> None:
    row = _row(
        ConnectionBuilder().build(_inputs(_path(20))),
        POSSIBLE_PATH_SCHOOL_OVERLAP,
    )

    assert row.attribution is Attribution.possible_path
    assert row.status is MeasurementKind.provisional_heuristic
    assert row.unit is MeasurementUnit.item_count
    assert "possible introduction path, not a known relationship" in row.explanation
    assert {"slot", "slot_key", "relationship_type"}.isdisjoint(row.model_dump())


def test_no_paths_are_unavailable_not_zero() -> None:
    rows = ConnectionBuilder().build(_inputs())

    assert [row.feature_key for row in rows] == [
        POSSIBLE_PATH_SCHOOL_OVERLAP,
        GENERALIZED_CONNECTION_PATH,
    ]
    assert all(row.availability is MeasurementAvailability.unavailable_no_source for row in rows)
    assert all(row.value is None for row in rows)


def test_ambiguous_member_and_wrong_subject_paths_are_dropped() -> None:
    rows = ConnectionBuilder().build(
        _inputs(
            _path(30, member_posture=ProfileResearchPosture.ambiguous.value),
            _path(31, subject=PersonId("different-subject")),
            _path(
                32,
                subject_household=HouseholdId("different-household"),
                subject=SUBJECT,
            ),
        )
    )

    assert all(row.availability is MeasurementAvailability.unavailable_no_source for row in rows)
    assert all(row.value is None for row in rows)


def test_ambiguous_subject_makes_every_connection_measurement_unavailable() -> None:
    rows = ConnectionBuilder().build(_inputs(_path(40), posture=ProfileResearchPosture.ambiguous))

    assert all(
        row.availability is MeasurementAvailability.unavailable_identity_unconfirmed for row in rows
    )
    assert all(row.value is None for row in rows)


def test_affiliations_deduplicate_across_kinds_cap_at_three_and_dilute_common_orgs() -> None:
    paths = (
        _path(
            50, member="member-a", organization="Apex", kind=AffiliationOrganizationKind.employer
        ),
        _path(
            51,
            member="member-a",
            organization="Apex Board",
            kind=AffiliationOrganizationKind.commercial_board,
        ),
        _path(
            52,
            member="member-b",
            organization="Civic Club",
            kind=AffiliationOrganizationKind.school,
        ),
        _path(
            53,
            member="member-c",
            organization="Summit Fund",
            kind=AffiliationOrganizationKind.investment,
        ),
        _path(
            54,
            member="member-d",
            organization="Large Employer",
            kind=AffiliationOrganizationKind.employer,
            common=True,
            population=25,
        ),
    )
    row = _row(ConnectionBuilder().build(_inputs(*paths)), GENERALIZED_CONNECTION_PATH)

    # C35 deduplicates across school, employer, board, and every other affiliation kind:
    # the two Apex paths are one member pair and the school path is another.  The strongest
    # three pairs fill the cap, so the large common organization is not a fourth credit.
    assert row.value == 3.0
    assert len(row.contributing_event_ids) == 3
    assert all("member-d" not in event for event in row.contributing_event_ids)

    diluted = _row(
        ConnectionBuilder().build(
            _inputs(
                _path(
                    55,
                    member="member-d",
                    organization="Large Employer",
                    kind=AffiliationOrganizationKind.employer,
                    common=True,
                    population=25,
                )
            )
        ),
        GENERALIZED_CONNECTION_PATH,
    )
    assert diluted.value == 0.25
    assert "1 common-organization path(s) diluted" in diluted.uncertainty.basis

    mid_band = _row(
        ConnectionBuilder().build(
            _inputs(
                _path(
                    56,
                    member="member-e",
                    organization="Regional Club",
                    kind=AffiliationOrganizationKind.club_or_membership,
                    common=True,
                    population=10,
                )
            )
        ),
        GENERALIZED_CONNECTION_PATH,
    )
    assert mid_band.value == 0.5


def test_merged_registry_keys_and_real_affiliation_path_type_are_the_builder_inputs() -> None:
    registry = {
        row.register_id: (row.measurement_key, row.builder_id)
        for row in CANDIDATE_FEATURE_REGISTRY
        if row.register_id in {"C34", "C35"}
    }

    assert registry == {
        "C34": (
            POSSIBLE_PATH_SCHOOL_OVERLAP,
            "mip_features.education.POSSIBLE_PATH_SCHOOL_OVERLAP",
        ),
        "C35": (
            GENERALIZED_CONNECTION_PATH,
            "mip_features.paths.GENERALIZED_CONNECTION_PATH",
        ),
    }
    assert get_type_hints(BuilderInputs)["overlap_edges"] == tuple[AffiliationPath, ...]

    rows = ConnectionBuilder().build(
        _inputs(
            _path(60),
            _path(
                61,
                organization="Apex",
                kind=AffiliationOrganizationKind.employer,
            ),
        )
    )
    assert {row.feature_key: row.builder_id for row in rows} == {
        measurement_key: builder_id for measurement_key, builder_id in registry.values()
    }


def _person(household: str, person: str, *, member: bool) -> Person:
    return Person(
        person_id=PersonId(person),
        household_id=HouseholdId(household),
        full_name=person.replace("-", " ").title(),
        kind=PersonKind.member if member else PersonKind.candidate,
    )


def _education_record(household: str, person: str, claim: str, start: int, end: int):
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


def test_production_rebuild_store_reader_and_connection_builder_are_one_live_path() -> None:
    store = InMemoryStore()
    for household, person, member in (
        (str(SUBJECT_HOUSEHOLD), str(SUBJECT), False),
        ("household-member-a", "member-a", True),
    ):
        store.create_household(
            HouseholdId(household),
            household,
            people=[_person(household, person, member=member)],
        )
        store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=HouseholdId(household),
                person_id=PersonId(person),
                display_name=person.replace("-", " ").title(),
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"fixture:{person}",
                instantiated_at=AS_OF - timedelta(days=30),
                research_posture=ProfileResearchPosture.confirmed,
            )
        )
    store.append_evidence_record(
        _education_record(str(SUBJECT_HOUSEHOLD), str(SUBJECT), "subject-marlowe", 2000, 2004)
    )
    store.append_evidence_record(
        _education_record("household-member-a", "member-a", "member-marlowe", 2002, 2006)
    )

    receipt = build_affiliation_engine(store=store, config=AppConfig()).rebuild(as_of=AS_OF)
    paths = store.affiliation_paths_for(SUBJECT_HOUSEHOLD)
    rows = ConnectionBuilder().build(
        BuilderInputs(
            household_id=SUBJECT_HOUSEHOLD,
            profiles=store.profiles_for_household(SUBJECT_HOUSEHOLD),
            records=(),
            relationship_edges=(),
            overlap_edges=paths,
            as_of=AS_OF.date(),
        )
    )
    admitted = admitted_measurements(
        assign_events(MeasurementSet(household_id=SUBJECT_HOUSEHOLD, measurements=rows))
    ).admitted
    school = _row(admitted.measurements, POSSIBLE_PATH_SCHOOL_OVERLAP)

    assert receipt.path_count == len(paths) == 1
    assert school.availability is MeasurementAvailability.available
    assert school.value == 1.0
    assert set(school.contributing_record_ids) >= set(paths[0].edge_ids)
