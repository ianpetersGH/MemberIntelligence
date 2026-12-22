"""Issue #257 S1 — the affiliation edge, path and overlap contracts.

Every test here is about one sentence: *a path is a possible connection, not a
relationship, and dates that do not support an overlap never become one.* The refusals
are the deliverable; #450 renders these models and #618 scores them, and neither can
put back what the validators here make unconstructible.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from pydantic import BaseModel, ValidationError

from mip_contracts.affiliation import (
    AFFILIATION_PATH_RULE_VERSION,
    AFFILIATION_SUBTYPES,
    FORBIDDEN_PATH_WORDS,
    ORGANIZATION_KIND_NORMALIZATION,
    PATH_EXPLANATION_TEMPLATES,
    UNDATED_INTERVAL,
    AffiliationDateBasis,
    AffiliationEdge,
    AffiliationEdgeStatus,
    AffiliationInterval,
    AffiliationNormalizationRule,
    AffiliationOrganizationKind,
    AffiliationPath,
    AffiliationPathExplanation,
    AffiliationRebuildReceipt,
    AffiliationSkip,
    AffiliationSkipReason,
    OverlapClass,
    affiliation_edge_id,
    affiliation_path_explanation,
    affiliation_path_id,
    affiliation_path_set_checksum,
    assert_neutral_template,
    assert_no_relationship_field_names,
    assert_no_scoring_field_names,
    normalization_rule_for,
    path_explanation_template_key,
)
from mip_contracts.config import AffiliationConfig, mvp_config
from mip_contracts.education import EducationRecordSubtype, normalize_institution_key
from mip_contracts.enums import ClaimConfidence
from mip_contracts.ids import EvidenceRecordId, HouseholdId, PersonId
from mip_contracts.roles import DatePrecision, RoleRecordSubtype, normalize_organization_key
from mip_contracts.store import AffiliationPathReader

AS_OF = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)

STATED_2004_2008 = AffiliationInterval(
    start=date(2004, 1, 1),
    end=date(2008, 12, 31),
    start_precision=DatePrecision.year,
    end_precision=DatePrecision.year,
    basis=AffiliationDateBasis.stated,
)
GRADUATED_2006 = AffiliationInterval(
    end=date(2006, 12, 31),
    end_precision=DatePrecision.year,
    basis=AffiliationDateBasis.single_year,
)
OPEN_FROM_2011 = AffiliationInterval(
    start=date(2011, 4, 1),
    start_precision=DatePrecision.month,
    basis=AffiliationDateBasis.stated,
)


def make_edge(**overrides: object) -> AffiliationEdge:
    """A school edge with every field explicit, so a test can move exactly one."""

    fields: dict[str, object] = {
        "person_id": PersonId("person-subject"),
        "household_id": HouseholdId("household-1"),
        "organization_kind": AffiliationOrganizationKind.school,
        "organization_key": normalize_institution_key("Cornell University"),
        "canonical_organization_key": normalize_institution_key("Cornell University"),
        "organization_name": "Cornell University",
        "subtype": EducationRecordSubtype.undergraduate_study.value,
        "interval": STATED_2004_2008,
        "source_record_id": EvidenceRecordId("evidence-aaa"),
        "source_url": "https://example.edu/alumni/one",
        "source_date": date(2024, 5, 1),
        "source_kind": "institution_page",
        "confidence": ClaimConfidence.high,
        "normalization_rule": AffiliationNormalizationRule.institution_key,
        "path_eligible": True,
    }
    fields.update(overrides)
    fields.setdefault(
        "edge_id",
        affiliation_edge_id(
            person_id=fields["person_id"],  # type: ignore[arg-type]
            canonical_organization_key=fields["canonical_organization_key"],  # type: ignore[arg-type]
            organization_kind=fields["organization_kind"],  # type: ignore[arg-type]
            subtype=fields["subtype"],  # type: ignore[arg-type]
            source_record_id=fields["source_record_id"],  # type: ignore[arg-type]
        ),
    )
    return AffiliationEdge(**fields)  # type: ignore[arg-type]


def make_path(**overrides: object) -> AffiliationPath:
    subject = make_edge()
    counterpart = make_edge(
        person_id=PersonId("person-member"),
        household_id=HouseholdId("household-2"),
        source_record_id=EvidenceRecordId("evidence-bbb"),
    )
    kind = overrides.pop("organization_kind", AffiliationOrganizationKind.school)
    overlap = overrides.pop("overlap", OverlapClass.confirmed_overlap)
    name = overrides.pop("organization_name", "Cornell University")
    edge_ids = overrides.pop("edge_ids", (subject.edge_id, counterpart.edge_id))
    rule_version = overrides.pop("rule_version", AFFILIATION_PATH_RULE_VERSION)
    fields: dict[str, object] = {
        "path_id": affiliation_path_id(edge_ids, rule_version=rule_version),  # type: ignore[arg-type]
        "subject_person_id": PersonId("person-subject"),
        "subject_household_id": HouseholdId("household-1"),
        "counterpart_person_id": PersonId("person-member"),
        "counterpart_household_id": HouseholdId("household-2"),
        "counterpart_posture": "confirmed",
        "organization_kind": kind,
        "canonical_organization_key": normalize_institution_key("Cornell University"),
        "organization_name": name,
        "edge_ids": edge_ids,
        "overlap": overlap,
        "overlap_interval": STATED_2004_2008,
        "organization_population": 2,
        "explanation": affiliation_path_explanation(
            organization_kind=kind,  # type: ignore[arg-type]
            overlap=overlap,  # type: ignore[arg-type]
            organization_name=name,  # type: ignore[arg-type]
        ),
        "rule_version": rule_version,
        "rebuild_version": "affiliation-rebuild-1",
        "as_of": AS_OF,
    }
    fields.update(overrides)
    return AffiliationPath(**fields)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- intervals


def test_a_graduation_year_stays_one_boundary_and_never_becomes_a_span() -> None:
    """#256 Ground Rule 4, restated in the interval's own shape."""

    assert GRADUATED_2006.start is None
    assert GRADUATED_2006.end == date(2006, 12, 31)
    assert GRADUATED_2006.basis is AffiliationDateBasis.single_year
    assert GRADUATED_2006.bounded is False
    with pytest.raises(ValidationError, match="exactly one boundary"):
        AffiliationInterval(
            start=date(2002, 1, 1),
            end=date(2006, 12, 31),
            start_precision=DatePrecision.year,
            end_precision=DatePrecision.year,
            basis=AffiliationDateBasis.single_year,
        )


def test_an_interval_may_not_end_before_it_starts() -> None:
    with pytest.raises(ValidationError, match="ends before it starts"):
        AffiliationInterval(
            start=date(2008, 1, 1),
            end=date(2004, 1, 1),
            start_precision=DatePrecision.year,
            end_precision=DatePrecision.year,
            basis=AffiliationDateBasis.stated,
        )


def test_a_precision_never_travels_without_its_boundary() -> None:
    with pytest.raises(ValidationError, match="without a start boundary"):
        AffiliationInterval(start_precision=DatePrecision.year, basis=AffiliationDateBasis.unknown)
    with pytest.raises(ValidationError, match="carries unknown precision"):
        AffiliationInterval(start=date(2004, 1, 1), basis=AffiliationDateBasis.stated)


def test_an_undated_affiliation_can_only_be_basis_unknown() -> None:
    """The crux: no date shape may hide under a basis that could class as an overlap."""

    assert UNDATED_INTERVAL.basis is AffiliationDateBasis.unknown
    assert UNDATED_INTERVAL.has_dates is False
    with pytest.raises(ValidationError, match="no boundary at all"):
        AffiliationInterval(basis=AffiliationDateBasis.stated)
    with pytest.raises(ValidationError, match="basis=unknown with a boundary"):
        AffiliationInterval(
            end=date(2006, 12, 31),
            end_precision=DatePrecision.year,
            basis=AffiliationDateBasis.unknown,
        )


def test_an_estimate_must_name_the_year_it_was_projected_from() -> None:
    with pytest.raises(ValidationError, match="requires origin_year"):
        AffiliationInterval(
            start=date(2002, 1, 1),
            end=date(2006, 12, 31),
            start_precision=DatePrecision.year,
            end_precision=DatePrecision.year,
            basis=AffiliationDateBasis.estimated,
        )
    with pytest.raises(ValidationError, match="only meaningful for basis=estimated"):
        AffiliationInterval(
            start=date(2004, 1, 1),
            start_precision=DatePrecision.year,
            basis=AffiliationDateBasis.stated,
            origin_year=2006,
        )
    with pytest.raises(ValidationError, match="outside"):
        AffiliationInterval(
            end=date(2006, 12, 31),
            end_precision=DatePrecision.year,
            basis=AffiliationDateBasis.estimated,
            origin_year=20006,
        )


def test_an_open_ended_interval_reads_as_open_not_as_present_to_today() -> None:
    assert OPEN_FROM_2011.open_ended is True
    assert OPEN_FROM_2011.bounded is False


# ------------------------------------------------------------------------------- edges


def test_an_edge_belongs_to_a_person_never_to_a_household_alone() -> None:
    with pytest.raises(ValidationError):
        make_edge(person_id=PersonId(""))


def test_an_edge_id_is_derived_and_a_hand_set_one_is_refused() -> None:
    edge = make_edge()
    assert edge.edge_id == affiliation_edge_id(
        person_id=PersonId("person-subject"),
        canonical_organization_key=normalize_institution_key("Cornell University"),
        organization_kind=AffiliationOrganizationKind.school,
        subtype=EducationRecordSubtype.undergraduate_study.value,
        source_record_id=EvidenceRecordId("evidence-aaa"),
    )
    with pytest.raises(ValidationError):
        make_edge(edge_id="affiliation-edge-not-a-digest")


def test_a_subtype_must_be_a_real_education_or_role_member() -> None:
    assert EducationRecordSubtype.graduate_study.value in AFFILIATION_SUBTYPES
    assert RoleRecordSubtype.nonprofit_board_seat.value in AFFILIATION_SUBTYPES
    with pytest.raises(ValidationError, match="neither an EducationRecordSubtype"):
        make_edge(subtype="went_there_probably")


def test_the_normalizer_is_pinned_to_the_organization_kind() -> None:
    """Three normalizers exist and two of them fold the opposite way (#257 §3.2 item 3)."""

    assert normalization_rule_for(AffiliationOrganizationKind.school) is (
        AffiliationNormalizationRule.institution_key
    )
    assert set(ORGANIZATION_KIND_NORMALIZATION) == set(AffiliationOrganizationKind)
    for kind in AffiliationOrganizationKind:
        if kind is not AffiliationOrganizationKind.school:
            assert ORGANIZATION_KIND_NORMALIZATION[kind] is (
                AffiliationNormalizationRule.organization_key
            )
    with pytest.raises(ValidationError, match="silently merges or splits"):
        make_edge(normalization_rule=AffiliationNormalizationRule.organization_key)


def test_an_employer_edge_uses_the_organization_normalizer() -> None:
    key = normalize_organization_key("Pinwheel Garages, Inc.")
    edge = make_edge(
        organization_kind=AffiliationOrganizationKind.employer,
        organization_key=key,
        canonical_organization_key=key,
        organization_name="Pinwheel Garages, Inc.",
        subtype=RoleRecordSubtype.employment.value,
        normalization_rule=AffiliationNormalizationRule.organization_key,
        edge_id=affiliation_edge_id(
            person_id=PersonId("person-subject"),
            canonical_organization_key=key,
            organization_kind=AffiliationOrganizationKind.employer,
            subtype=RoleRecordSubtype.employment.value,
            source_record_id=EvidenceRecordId("evidence-aaa"),
        ),
    )
    assert edge.canonical_organization_key == "pinwheel-garages"


def test_an_honorary_degree_is_an_edge_but_never_path_eligible() -> None:
    honorary = dict(
        subtype=EducationRecordSubtype.honorary_degree.value,
        interval=UNDATED_INTERVAL,
        edge_id=affiliation_edge_id(
            person_id=PersonId("person-subject"),
            canonical_organization_key=normalize_institution_key("Cornell University"),
            organization_kind=AffiliationOrganizationKind.school,
            subtype=EducationRecordSubtype.honorary_degree.value,
            source_record_id=EvidenceRecordId("evidence-aaa"),
        ),
    )
    edge = make_edge(**honorary, path_eligible=False)
    assert edge.path_eligible is False
    with pytest.raises(ValidationError, match="conferred, not attended"):
        make_edge(**honorary, path_eligible=True)


def test_a_correction_and_its_predecessor_imply_each_other() -> None:
    predecessor = make_edge().edge_id
    corrected = make_edge(
        status=AffiliationEdgeStatus.corrected,
        corrected_from_edge_id=predecessor,
        source_record_id=EvidenceRecordId("evidence-ccc"),
        edge_id=affiliation_edge_id(
            person_id=PersonId("person-subject"),
            canonical_organization_key=normalize_institution_key("Cornell University"),
            organization_kind=AffiliationOrganizationKind.school,
            subtype=EducationRecordSubtype.undergraduate_study.value,
            source_record_id=EvidenceRecordId("evidence-ccc"),
        ),
    )
    assert corrected.corrected_from_edge_id == predecessor
    with pytest.raises(ValidationError, match="imply each other"):
        make_edge(status=AffiliationEdgeStatus.corrected)
    with pytest.raises(ValidationError, match="imply each other"):
        make_edge(corrected_from_edge_id=predecessor)


def test_an_edge_cannot_correct_or_supersede_itself() -> None:
    edge_id = make_edge().edge_id
    with pytest.raises(ValidationError, match="cannot supersede or correct itself"):
        make_edge(supersedes_edge_id=edge_id)


def test_two_sources_for_one_affiliation_are_one_edge_with_two_source_refs() -> None:
    """Protected surface: one underlying event, one credit."""

    edge = make_edge(
        additional_source_record_ids=(EvidenceRecordId("evidence-bbb"),),
        underlying_event_key="cornell-undergraduate-2004",
    )
    assert edge.source_record_id == EvidenceRecordId("evidence-aaa")
    assert edge.additional_source_record_ids == (EvidenceRecordId("evidence-bbb"),)
    # The id is a function of the primary record only, so the merge is deterministic.
    assert edge.edge_id == make_edge().edge_id
    with pytest.raises(ValidationError, match="repeats source_record_id"):
        make_edge(additional_source_record_ids=(EvidenceRecordId("evidence-aaa"),))
    with pytest.raises(ValidationError, match="repeats a record"):
        make_edge(
            additional_source_record_ids=(
                EvidenceRecordId("evidence-bbb"),
                EvidenceRecordId("evidence-bbb"),
            )
        )


def test_an_edge_carries_no_weight_rank_or_prestige_field() -> None:
    assert_no_scoring_field_names(AffiliationEdge)
    assert_no_relationship_field_names(AffiliationEdge)
    with pytest.raises(ValidationError):
        make_edge(school_prestige=0.9)


# ------------------------------------------------------------------------------- paths


def test_a_path_id_is_order_independent_in_its_edges() -> None:
    first = make_edge().edge_id
    second = make_edge(
        person_id=PersonId("person-member"),
        source_record_id=EvidenceRecordId("evidence-bbb"),
    ).edge_id
    assert affiliation_path_id((first, second)) == affiliation_path_id((second, first))
    assert affiliation_path_id((first, second), rule_version="affiliation-path-v2") != (
        affiliation_path_id((first, second))
    )


def test_a_hand_set_path_id_is_refused() -> None:
    with pytest.raises(ValidationError, match="is not affiliation_path_id"):
        make_path(path_id=affiliation_path_id(("affiliation-edge-" + "0" * 64,)))


def test_a_path_needs_two_different_people_and_two_different_edges() -> None:
    with pytest.raises(ValidationError, match="two different people"):
        make_path(counterpart_person_id=PersonId("person-subject"))
    edge_id = make_edge().edge_id
    with pytest.raises(ValidationError, match="two different edges"):
        make_path(edge_ids=(edge_id, edge_id))


def test_v1_pairs_a_subject_against_a_member_only() -> None:
    with pytest.raises(ValidationError, match="counterpart_is_member is True in v1"):
        make_path(counterpart_is_member=False)


def test_a_two_hop_path_is_unconstructible() -> None:
    with pytest.raises(ValidationError):
        make_path(depth=2)
    assert make_path().depth == 1


def test_an_unknown_or_absent_overlap_may_not_show_an_interval() -> None:
    for overlap in (OverlapClass.unknown, OverlapClass.no_overlap):
        path = make_path(overlap=overlap, overlap_interval=None)
        assert path.overlap_interval is None
        with pytest.raises(ValidationError, match="may not show one"):
            make_path(overlap=overlap)


def test_an_asserted_overlap_must_state_the_span_it_overlaps_over() -> None:
    with pytest.raises(ValidationError, match="requires the interval"):
        make_path(overlap=OverlapClass.possible_overlap, overlap_interval=None)


def test_a_confirmed_overlap_needs_two_source_bounded_and_bounded_intervals() -> None:
    """The whole point of the slice: unknown or open dates never become a confirmed tie."""

    estimated = AffiliationInterval(
        start=date(2002, 1, 1),
        end=date(2006, 12, 31),
        start_precision=DatePrecision.year,
        end_precision=DatePrecision.year,
        basis=AffiliationDateBasis.estimated,
        origin_year=2006,
    )
    with pytest.raises(ValidationError, match="source-bounded interval"):
        make_path(overlap_interval=estimated)
    with pytest.raises(ValidationError, match="requires both boundaries"):
        make_path(overlap_interval=OPEN_FROM_2011)
    with pytest.raises(ValidationError, match="source-bounded interval"):
        make_path(overlap_interval=GRADUATED_2006)
    # The same undatable pair is representable, but only as a weaker class.
    assert (
        make_path(overlap=OverlapClass.possible_overlap, overlap_interval=estimated).overlap
        is OverlapClass.possible_overlap
    )


def test_a_possible_overlap_still_needs_dates() -> None:
    with pytest.raises(ValidationError, match="possible_overlap requires dates"):
        make_path(overlap=OverlapClass.possible_overlap, overlap_interval=UNDATED_INTERVAL)


def test_the_sentence_is_pinned_to_the_class_and_the_organization() -> None:
    wrong_class = affiliation_path_explanation(
        organization_kind=AffiliationOrganizationKind.school,
        overlap=OverlapClass.confirmed_overlap,
        organization_name="Cornell University",
    )
    with pytest.raises(ValidationError, match="does not match this path"):
        make_path(overlap=OverlapClass.unknown, overlap_interval=None, explanation=wrong_class)
    with pytest.raises(ValidationError, match="names a different organization"):
        make_path(
            explanation=affiliation_path_explanation(
                organization_kind=AffiliationOrganizationKind.school,
                overlap=OverlapClass.confirmed_overlap,
                organization_name="Cornell College",
            )
        )


def test_a_path_has_no_relationship_field_and_forbids_smuggling_one_in() -> None:
    assert_no_relationship_field_names(AffiliationPath)
    assert_no_scoring_field_names(AffiliationPath)
    assert "relationship_type" not in AffiliationPath.model_fields
    with pytest.raises(ValidationError):
        make_path(relationship_type="friend")


def test_coincident_graph_edges_are_recorded_and_never_repeated() -> None:
    path = make_path(coincident_graph_edge_ids=("graph-edge-1",))
    assert path.coincident_graph_edge_ids == ("graph-edge-1",)
    with pytest.raises(ValidationError, match="repeats an edge"):
        make_path(coincident_graph_edge_ids=("graph-edge-1", "graph-edge-1"))


def test_an_organization_needs_two_people_before_it_is_a_path() -> None:
    with pytest.raises(ValidationError):
        make_path(organization_population=1)


# ------------------------------------------------------------------- explanation table


def test_the_template_table_is_total_over_kind_and_overlap() -> None:
    expected = {
        path_explanation_template_key(kind, overlap)
        for kind in AffiliationOrganizationKind
        for overlap in OverlapClass
    }
    assert set(PATH_EXPLANATION_TEMPLATES) == expected
    assert len(expected) == len(AffiliationOrganizationKind) * len(OverlapClass) == 32


def test_no_template_names_a_relationship_or_an_encounter() -> None:
    for key, text in PATH_EXPLANATION_TEMPLATES.items():
        assert "{organization}" in text, key
        assert assert_neutral_template(text) == text


def test_a_template_that_claims_a_tie_is_refused() -> None:
    """The import-time rail, exercised on the function the table is built through."""

    with pytest.raises(ValueError, match="names a relationship or an encounter"):
        assert_neutral_template("Both attended {organization} and were classmates.")
    with pytest.raises(ValueError, match="friend"):
        assert_neutral_template("A friend of {organization}.")


def test_the_organization_name_is_the_one_unchecked_span() -> None:
    """ "Family Partners" is a real organization name; the scan must not reach it."""

    explanation = affiliation_path_explanation(
        organization_kind=AffiliationOrganizationKind.employer,
        overlap=OverlapClass.unknown,
        organization_name="Family Partners LLC",
    )
    assert explanation.organization_name == "Family Partners LLC"
    assert "Family Partners LLC" in explanation.text
    assert FORBIDDEN_PATH_WORDS & {"family", "partner"}


def test_free_prose_cannot_be_attached_to_a_template_key() -> None:
    key = path_explanation_template_key(
        AffiliationOrganizationKind.school, OverlapClass.confirmed_overlap
    )
    with pytest.raises(ValidationError, match="not template"):
        AffiliationPathExplanation(template_key=key, text="They were college friends at Cornell.")
    with pytest.raises(ValidationError, match="not one of the"):
        AffiliationPathExplanation(template_key="school:definitely_overlap", text="x")


def test_an_explanation_needs_an_organization_name() -> None:
    with pytest.raises(ValueError, match="needs the organization name"):
        affiliation_path_explanation(
            organization_kind=AffiliationOrganizationKind.school,
            overlap=OverlapClass.unknown,
            organization_name="  ",
        )


# ---------------------------------------------------------------------------- receipts


def test_a_receipt_partitions_its_paths_and_counts_each_skip_once() -> None:
    receipt = AffiliationRebuildReceipt(
        rebuild_version="affiliation-rebuild-1",
        as_of=AS_OF,
        edge_count=9,
        path_count=3,
        by_kind=(
            (AffiliationOrganizationKind.school, 2),
            (AffiliationOrganizationKind.employer, 1),
        ),
        by_overlap=((OverlapClass.confirmed_overlap, 1), (OverlapClass.unknown, 2)),
        skips=(AffiliationSkip(reason=AffiliationSkipReason.no_member_counterpart, count=4),),
        content_checksum="a" * 64,
    )
    assert receipt.rule_version == AFFILIATION_PATH_RULE_VERSION
    with pytest.raises(ValidationError, match="by_kind must partition path_count"):
        AffiliationRebuildReceipt(
            **{**receipt.model_dump(), "by_kind": ((AffiliationOrganizationKind.school, 2),)}
        )
    with pytest.raises(ValidationError, match="by_overlap must partition path_count"):
        AffiliationRebuildReceipt(
            **{**receipt.model_dump(), "by_overlap": ((OverlapClass.unknown, 2),)}
        )
    with pytest.raises(ValidationError, match="repeats a reason"):
        AffiliationRebuildReceipt(
            **{
                **receipt.model_dump(),
                "skips": (
                    {"reason": AffiliationSkipReason.self_pair, "count": 1},
                    {"reason": AffiliationSkipReason.self_pair, "count": 2},
                ),
            }
        )


def test_every_skip_reason_the_plan_names_exists() -> None:
    assert {reason.value for reason in AffiliationSkipReason} == {
        "no_person",
        "superseded_source",
        "honorary_not_path_eligible",
        "no_member_counterpart",
        "self_pair",
        "alias_conflict",
        "organization_unnormalizable",
    }


def test_the_path_set_checksum_ignores_order() -> None:
    employer_key = normalize_organization_key("Pinwheel Garages, Inc.")
    employer_edges = tuple(
        affiliation_edge_id(
            person_id=person,
            canonical_organization_key=employer_key,
            organization_kind=AffiliationOrganizationKind.employer,
            subtype=RoleRecordSubtype.employment.value,
            source_record_id=EvidenceRecordId("evidence-ddd"),
        )
        for person in (PersonId("person-subject"), PersonId("person-member"))
    )
    other = make_path(
        organization_kind=AffiliationOrganizationKind.employer,
        organization_name="Pinwheel Garages, Inc.",
        canonical_organization_key=employer_key,
        edge_ids=employer_edges,
    )
    first = make_path()
    assert affiliation_path_set_checksum([first, other]) == affiliation_path_set_checksum(
        [other, first]
    )


# ------------------------------------------------------------------- config and store


def test_the_dilution_threshold_is_config_and_needs_at_least_two_people() -> None:
    assert mvp_config().affiliation.common_organization_threshold == 5
    assert AffiliationConfig(common_organization_threshold=12).common_organization_threshold == 12
    with pytest.raises(ValidationError):
        AffiliationConfig(common_organization_threshold=1)
    with pytest.raises(ValidationError):
        AffiliationConfig(commonorganization_threshold=5)


def test_the_reader_protocol_is_satisfiable_and_returns_paths_not_relationships() -> None:
    path = make_path()

    class Fake:
        def affiliation_paths_for(self, household: HouseholdId) -> tuple[AffiliationPath, ...]:
            return (path,) if household == HouseholdId("household-1") else ()

        def affiliation_rebuild_receipts(self) -> tuple[AffiliationRebuildReceipt, ...]:
            return ()

    reader: AffiliationPathReader = Fake()
    assert isinstance(reader, AffiliationPathReader)
    (only,) = reader.affiliation_paths_for(HouseholdId("household-1"))
    assert isinstance(only, AffiliationPath)
    assert only.overlap is OverlapClass.confirmed_overlap
    assert reader.affiliation_paths_for(HouseholdId("household-9")) == ()


def test_the_rails_reject_a_model_that_scores_or_names_a_tie() -> None:
    """The rail functions detect what they claim, on models built to trip them."""

    class Scored(BaseModel):
        edge_weight: float = 0.0

    class Related(BaseModel):
        colleague_of: str = ""

    with pytest.raises(ValueError, match="names a scoring concept"):
        assert_no_scoring_field_names(Scored)
    with pytest.raises(ValueError, match="names a relationship"):
        assert_no_relationship_field_names(Related)
