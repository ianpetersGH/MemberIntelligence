"""Production-path proofs for issue #257 S6's affiliation rebuild."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from mip_contracts.affiliation import AffiliationSkipReason, OverlapClass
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
from mip_contracts.graph_core import (
    GraphCoreEdge,
    GraphEndpoint,
    GraphEndpointKind,
    GraphSignalKind,
    SharedEmployerEvidence,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileRepairKind,
    ProfileResearchPosture,
    ProfileSupersession,
)
from mip_contracts.roles import DatePrecision, RoleRecordSubtype, role_detail
from mip_contracts.testing import InMemoryStore
from mip_graph import build_affiliation_engine, normalize_employer
from mip_graph.signals import EMPLOYER_NORMALIZATION_RULE, employer_hash

AS_OF = datetime(2026, 9, 9, 12, tzinfo=UTC)


def _person(household: str, person: str, *, member: bool) -> Person:
    return Person(
        person_id=PersonId(person),
        household_id=HouseholdId(household),
        full_name=person.replace("-", " ").title(),
        kind=PersonKind.member if member else PersonKind.candidate,
    )


def _instantiate_profile(store, household: str, person: str) -> PersonProfile:
    return store.instantiate_profile(
        PersonProfile(
            profile_id=ProfileId(f"profile-{person}"),
            household_id=HouseholdId(household),
            person_id=PersonId(person),
            display_name=person.replace("-", " ").title(),
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref=f"member-roster:{person}",
            instantiated_at=AS_OF - timedelta(days=30),
        )
    )


def _role_record(
    household: str,
    person: str,
    *,
    claim: str,
    organization: str = "Apex Peak Capital Partners",
    start: date = date(2001, 1, 1),
    end: date = date(2005, 12, 31),
):
    return new_evidence_record(
        household_id=HouseholdId(household),
        person_id=PersonId(person),
        run_id=RunId(f"run-{claim}"),
        claim_id=ClaimId(f"claim-{claim}"),
        category=ClaimCategory.career,
        claim=f"Worked at {organization}",
        source_url=f"https://example.test/{claim}",
        source_date=date(2026, 1, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason="no_open_slot_for_category",
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        temporal_status=EvidenceTemporalStatus.historical,
        detail=role_detail(
            subtype=RoleRecordSubtype.employment,
            organization_name=organization,
            start_date=start,
            end_date=end,
            start_precision=DatePrecision.day,
            end_precision=DatePrecision.day,
        ),
        effective_from=start,
        effective_to=end,
    )


def _seed_pair() -> InMemoryStore:
    store = InMemoryStore()
    for household, person, member in (
        ("hh-alden", "person-alden", False),
        ("hh-montgomery", "person-montgomery", True),
    ):
        store.create_household(
            HouseholdId(household),
            household,
            people=[_person(household, person, member=member)],
        )
        _instantiate_profile(store, household, person)
        store.append_evidence_record(_role_record(household, person, claim=person))
    return store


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


def test_same_store_state_has_identical_checksum_and_noop_rebuild_expires_nothing() -> None:
    first_store, second_store = _seed_pair(), _seed_pair()
    first = build_affiliation_engine(store=first_store, config=AppConfig()).rebuild(as_of=AS_OF)
    twin = build_affiliation_engine(store=second_store, config=AppConfig()).rebuild(as_of=AS_OF)

    assert first.content_checksum == twin.content_checksum
    assert first.path_count == twin.path_count == 1
    assert first_store.current_affiliation_paths() == second_store.current_affiliation_paths()

    second = build_affiliation_engine(store=first_store, config=AppConfig()).rebuild(
        as_of=AS_OF + timedelta(seconds=1)
    )
    assert second.path_count == 1
    assert first_store.expired_affiliation_paths() == ()
    assert first_store.current_affiliation_paths()[0].path_id == (
        second_store.current_affiliation_paths()[0].path_id
    )


def test_superseded_education_record_retires_its_prior_path_to_history() -> None:
    store = InMemoryStore()
    for household, person, member in (
        ("hh-alden", "person-alden", False),
        ("hh-montgomery", "person-montgomery", True),
    ):
        store.create_household(
            HouseholdId(household),
            household,
            people=[_person(household, person, member=member)],
        )
        _instantiate_profile(store, household, person)
    original = _education_record(
        "hh-alden", "person-alden", claim="alden-original", start=2001, end=2005
    )
    member = _education_record(
        "hh-montgomery", "person-montgomery", claim="montgomery", start=2003, end=2007
    )
    store.append_evidence_record(original)
    store.append_evidence_record(member)
    first = build_affiliation_engine(store=store, config=AppConfig()).rebuild(as_of=AS_OF)
    assert first.path_count == 1
    prior_path = store.current_affiliation_paths()[0]

    replacement = _education_record(
        "hh-alden", "person-alden", claim="alden-correction", start=2010, end=2014
    )
    replacement = EvidenceRecord.model_validate(
        {
            **replacement.model_dump(mode="json"),
            "record_kind": EvidenceRecordKind.correction,
            "supersedes_record_id": original.record_id,
        }
    )
    store.append_evidence_record(replacement)
    second = build_affiliation_engine(store=store, config=AppConfig()).rebuild(
        as_of=AS_OF + timedelta(seconds=1)
    )

    assert second.path_count == 1
    (replacement_path,) = store.current_affiliation_paths()
    assert replacement_path.path_id != prior_path.path_id
    assert replacement_path.overlap is OverlapClass.no_overlap
    assert replacement_path.overlap_interval is None
    assert store.expired_affiliation_paths() == (prior_path,)
    assert {skip.reason for skip in second.skips} >= {AffiliationSkipReason.superseded_source}


def test_six_people_at_one_employer_marks_every_subject_member_path_common() -> None:
    store = InMemoryStore()
    people = [("hh-subject", "person-subject", False)] + [
        (f"hh-member-{index}", f"person-member-{index}", True) for index in range(5)
    ]
    for household, person, member in people:
        store.create_household(
            HouseholdId(household),
            household,
            people=[_person(household, person, member=member)],
        )
        _instantiate_profile(store, household, person)
        store.append_evidence_record(_role_record(household, person, claim=person))

    receipt = build_affiliation_engine(store=store, config=AppConfig()).rebuild(as_of=AS_OF)
    paths = store.current_affiliation_paths()

    assert receipt.path_count == len(paths) == 5
    assert {path.organization_population for path in paths} == {6}
    assert all(path.common_organization for path in paths)
    assert {path.counterpart_posture for path in paths} == {"not_yet_researched"}


def test_rebuild_records_the_member_profiles_current_research_posture() -> None:
    store = _seed_pair()
    profile = store.profile_for_person(HouseholdId("hh-montgomery"), PersonId("person-montgomery"))
    assert profile is not None
    store.record_profile_research_posture(
        str(profile.profile_id),
        ProfileResearchPosture.confirmed,
        attempted_at=AS_OF - timedelta(days=1),
        next_refresh_due_at=AS_OF + timedelta(days=30),
    )

    build_affiliation_engine(store=store, config=AppConfig()).rebuild(as_of=AS_OF)

    assert store.current_affiliation_paths()[0].counterpart_posture == "confirmed"


def test_rebuild_forms_paths_only_between_live_profiled_people() -> None:
    store = _seed_pair()
    for household, person, member in (
        ("hh-unprofiled-subject", "person-unprofiled-subject", False),
        ("hh-unprofiled-member", "person-unprofiled-member", True),
    ):
        store.create_household(
            HouseholdId(household),
            household,
            people=[_person(household, person, member=member)],
        )
        store.append_evidence_record(_role_record(household, person, claim=person))

    receipt = build_affiliation_engine(store=store, config=AppConfig()).rebuild(as_of=AS_OF)

    assert receipt.path_count == 1
    (path,) = store.current_affiliation_paths()
    assert path.subject_person_id == PersonId("person-alden")
    assert path.counterpart_person_id == PersonId("person-montgomery")


def test_rebuild_excludes_a_profile_retired_by_identity_repair() -> None:
    store = _seed_pair()
    successor_person = _person("hh-montgomery", "person-successor", member=True)
    store.add_person(successor_person)
    successor = _instantiate_profile(store, "hh-montgomery", "person-successor")
    retired = store.profile_for_person(HouseholdId("hh-montgomery"), PersonId("person-montgomery"))
    assert retired is not None
    store.supersede_profile(
        ProfileSupersession(
            superseded_profile_id=retired.profile_id,
            successor_profile_id=successor.profile_id,
            repair_kind=ProfileRepairKind.MERGE,
            operator="test-reviewer",
            reason="fixture identity repair",
            disposition_ref="disposition:test-retired-affiliation-profile",
            repaired_at=AS_OF - timedelta(days=1),
        )
    )

    receipt = build_affiliation_engine(store=store, config=AppConfig()).rebuild(as_of=AS_OF)

    assert receipt.path_count == 0
    assert store.current_affiliation_paths() == ()


def test_rebuild_marks_the_exact_shared_employer_graph_row_as_coincident(monkeypatch) -> None:
    store = _seed_pair()
    graph_edge = GraphCoreEdge(
        edge_id="graph-edge-affiliation-coincidence",
        signal_kind=GraphSignalKind.shared_employer,
        endpoint_a=GraphEndpoint(
            endpoint_kind=GraphEndpointKind.household,
            household_id=HouseholdId("hh-alden"),
            identity_provenance="household:hh-alden",
        ),
        endpoint_b=GraphEndpoint(
            endpoint_kind=GraphEndpointKind.person,
            household_id=HouseholdId("hh-montgomery"),
            person_id=PersonId("person-montgomery"),
            is_member=True,
            identity_provenance="household-roster:hh-montgomery",
        ),
        evidence=SharedEmployerEvidence(
            normalized_employer_hash=employer_hash(
                normalize_employer("Apex Peak Capital Partners")
            ),
            normalization_rule=EMPLOYER_NORMALIZATION_RULE,
            fact_refs=("fact-alden-employer", "fact-montgomery-employer"),
        ),
        strength=0.4,
        as_of=AS_OF,
        expires_at=AS_OF + timedelta(days=30),
        source_records=("fact-alden-employer", "fact-montgomery-employer"),
        rebuild_version="graph-rebuild-coincident",
    )
    monkeypatch.setattr(store, "current_graph_edges", lambda: [graph_edge])

    build_affiliation_engine(store=store, config=AppConfig()).rebuild(as_of=AS_OF)

    (path,) = store.current_affiliation_paths()
    assert path.coincident_graph_edge_ids == (graph_edge.edge_id,)
