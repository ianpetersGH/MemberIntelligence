"""Behavioural and production-reachability tests for the C17--C21 producers."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from decimal import Decimal

from mip_features.builder import BuilderInputs, FeatureBuilder
from mip_features.capacity import (
    AFFILIATED_ENTITY_SCALE,
    OWNED_PROPERTY_ASSESSED_VALUE,
    PERSONAL_CAPACITY_ESTIMATE,
)
from mip_features.financial import FinancialBuilder
from packages.features.tests.fixtures.households import (
    AS_OF,
    _record,
    h_fin_okafor,
)

from mip_contracts.calibration import feature
from mip_contracts.enums import ClaimCategory, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from mip_contracts.financial import (
    AmountKind,
    AmountPrecision,
    FinancialRecordSubtype,
    financial_detail,
)
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.regional import RegionalTieBasis, RegionalTieSubtype, regional_tie_detail

H = "H-FIN-BUILDER"


def _profile(person: str, name: str, *, ambiguous: bool = False) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person}"),
        household_id=HouseholdId(H),
        person_id=PersonId(person),
        display_name=name,
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"first-party:{person}",
        instantiated_at=datetime(2026, 9, 9, tzinfo=UTC),
        research_posture=(
            ProfileResearchPosture.ambiguous if ambiguous else ProfileResearchPosture.confirmed
        ),
    )


def _inputs(
    records: tuple[EvidenceRecord, ...], profiles: tuple[PersonProfile, ...]
) -> BuilderInputs:
    return BuilderInputs(HouseholdId(H), profiles, records, (), as_of=AS_OF)


def _financial_property(
    *,
    number: int,
    person: str | None,
    attribution: EvidenceSubjectAttribution,
    event: str,
    joint: bool = False,
    bridge: bool = False,
) -> EvidenceRecord:
    return _record(
        H,
        number,
        "A public roll states the parcel's assessed value.",
        person=person,
        attribution=attribution,
        event=event,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.property_assessed_value,
            entity_name="Parcel 42",
            amount_kind=AmountKind.property,
            amount_precision=AmountPrecision.exact,
            amount_minor_units=2_500_000_00,
            currency="USD",
            personal_bridge_supported=bridge,
            personal_bridge_basis=(
                "The source directly attributes the property interest." if bridge else None
            ),
            joint_instrument=joint,
        ),
    )


def _title(
    *,
    number: int,
    holders: tuple[str, ...],
    event: str,
) -> EvidenceRecord:
    return _record(
        H,
        number,
        "A public instrument names the title holders.",
        person=None,
        attribution=EvidenceSubjectAttribution.household,
        category=ClaimCategory.regional,
        event=event,
        detail=regional_tie_detail(
            subtype=RegionalTieSubtype.owned_residential_property,
            region_label="Alderbrook, NY",
            in_target_region=True,
            tie_basis=RegionalTieBasis.public_instrument,
            parcel_identifier=f"parcel-{number}",
            ownership_named_holders=holders,
        ),
    )


def test_registry_producer_paths_resolve_to_the_exact_s1_objects() -> None:
    expected = {
        "personal-capacity-indicator": PERSONAL_CAPACITY_ESTIMATE,
        "entity-scale-as-capacity": AFFILIATED_ENTITY_SCALE,
        "property-assessed-value-as-capacity": OWNED_PROPERTY_ASSESSED_VALUE,
    }
    for key, producer in expected.items():
        path = feature(key).builder_id
        assert path is not None
        module_name, symbol = path.rsplit(".", 1)
        resolved = getattr(importlib.import_module(module_name), symbol)
        assert resolved is producer
        assert resolved.builder_id == path
        assert isinstance(resolved, FeatureBuilder)


def test_public_financial_builder_runs_only_the_registered_s1_producers() -> None:
    profile = _profile("h-fin-builder-subject", "Alex Subject")
    rows = FinancialBuilder().build(_inputs((), (profile,)))

    assert {row.builder_id for row in rows} == {
        feature("personal-capacity-indicator").builder_id,
        feature("entity-scale-as-capacity").builder_id,
        feature("property-assessed-value-as-capacity").builder_id,
    }
    assert "philanthropic_giving_band" not in {row.feature_key for row in rows}
    assert "liquidity_event" not in {row.feature_key for row in rows}


def test_personal_exit_band_deduplicates_reports_and_never_sums() -> None:
    fixture = h_fin_okafor()
    profile = _profile("h-fin-okafor-subject", "Ada Okafor")
    rows = {
        row.feature_key: row
        for row in PERSONAL_CAPACITY_ESTIMATE.build(_inputs(fixture.records, (profile,)))
    }

    estimate = rows["personal_capacity_estimate"]
    assert estimate.band_low == 1_200_000_00
    assert estimate.band_high == 1_800_000_00
    assert isinstance(estimate.band_low, int)
    assert isinstance(estimate.band_high, int)
    assert estimate.contributing_event_ids == ("okafor-exit",)
    assert len(estimate.contributing_record_ids) == 2
    assert rows["personal_liquidity_event_count"].value == 1
    assert all(
        row.builder_id == feature("personal-capacity-indicator").builder_id for row in rows.values()
    )


def test_firm_aum_is_company_context_never_personal() -> None:
    fixture = h_fin_okafor()
    profile = _profile("h-fin-okafor-subject", "Ada Okafor")
    firm = next(
        record
        for record in fixture.records
        if record.subject_attribution is EvidenceSubjectAttribution.firm
    ).model_copy(update={"subject_attribution": EvidenceSubjectAttribution.primary_person})
    records = tuple(
        firm if record.subject_attribution is EvidenceSubjectAttribution.firm else record
        for record in fixture.records
    )

    personal = {
        row.feature_key: row
        for row in PERSONAL_CAPACITY_ESTIMATE.build(_inputs(records, (profile,)))
    }
    company = AFFILIATED_ENTITY_SCALE.build(_inputs(records, (profile,)))[0]

    assert personal["personal_capacity_estimate"].band_high == 1_800_000_00
    assert company.attribution == "company_or_fund"
    assert company.band_high == 9_000_000_000
    assert "not personal wealth" in company.explanation


def test_other_attributed_personal_looking_ownership_never_reaches_c17() -> None:
    fixture = h_fin_okafor()
    profile = _profile("h-fin-okafor-subject", "Ada Okafor").model_copy(
        update={"household_id": fixture.household_id}
    )

    rows = PERSONAL_CAPACITY_ESTIMATE.build(
        BuilderInputs(fixture.household_id, (profile,), fixture.records, (), as_of=AS_OF)
    )

    assert all(row.availability == "available" for row in rows)
    assert all(row.contributing_event_ids == ("okafor-exit",) for row in rows)
    assert all("other-owned-account" not in row.contributing_event_ids for row in rows)


def test_unbridged_personal_amount_and_relative_amount_never_enter_c17() -> None:
    profile = _profile("h-fin-builder-subject", "Alex Subject")
    unbridged = _financial_property(
        number=1,
        person="subject",
        attribution=EvidenceSubjectAttribution.primary_person,
        event="parcel-personal",
    )
    relative = _financial_property(
        number=2,
        person=None,
        attribution=EvidenceSubjectAttribution.parent,
        event="parcel-parent",
    )

    rows = PERSONAL_CAPACITY_ESTIMATE.build(_inputs((unbridged, relative), (profile,)))
    assert {row.availability for row in rows} == {"unavailable_no_source"}
    assert all(not row.contributing_event_ids for row in rows)


def test_quantity_only_personal_interest_counts_an_event_without_inventing_money() -> None:
    profile = _profile("h-fin-builder-subject", "Alex Subject")
    interest = _record(
        H,
        5,
        "The source states the subject owns 41,000 shares.",
        person="subject",
        event="share-interest",
        detail=financial_detail(
            subtype=FinancialRecordSubtype.personal_ownership_interest,
            entity_name="Example Holdings",
            amount_kind=AmountKind.personal,
            quantity=Decimal(41_000),
            quantity_unit="shares",
            personal_bridge_supported=True,
            personal_bridge_basis="The source names the subject as the share owner.",
        ),
    )

    rows = {
        row.feature_key: row
        for row in PERSONAL_CAPACITY_ESTIMATE.build(_inputs((interest,), (profile,)))
    }

    assert rows["personal_capacity_estimate"].availability == "unavailable_no_source"
    assert rows["personal_capacity_estimate"].band_low is None
    assert rows["personal_liquidity_event_count"].value == 1
    assert rows["personal_liquidity_event_count"].contributing_event_ids == ("share-interest",)


def test_only_contradicted_personal_bridge_is_explicitly_contradicted() -> None:
    profile = _profile("h-fin-builder-subject", "Alex Subject")
    contradicted = _record(
        H,
        6,
        "The attributed proceeds statement is contradicted.",
        person="subject",
        event="contradicted-exit",
        temporal=EvidenceTemporalStatus.contradicted,
        state=ResearchClaimState.CONTRADICTED,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.attributed_exit_proceeds,
            entity_name="Example Exit",
            amount_kind=AmountKind.personal,
            amount_precision=AmountPrecision.exact,
            amount_minor_units=1_000_000_00,
            currency="USD",
            personal_bridge_supported=True,
            personal_bridge_basis="The source attributes proceeds to the subject.",
        ),
    )

    rows = PERSONAL_CAPACITY_ESTIMATE.build(_inputs((contradicted,), (profile,)))

    assert {row.availability for row in rows} == {"contradicted"}
    assert all(row.value is None and row.band_low is None for row in rows)


def test_c21_personal_property_requires_the_same_event_to_name_that_profile() -> None:
    profile = _profile("h-fin-builder-subject", "Alex Subject")
    amount = _financial_property(
        number=1,
        person="subject",
        attribution=EvidenceSubjectAttribution.primary_person,
        event="parcel-personal",
    )
    wrong_title = _title(number=2, holders=("Morgan Other",), event="parcel-personal")
    right_title = _title(number=3, holders=("Alex Subject",), event="parcel-personal")
    relative_title = right_title.model_copy(
        update={"subject_attribution": EvidenceSubjectAttribution.parent}
    )

    refused = OWNED_PROPERTY_ASSESSED_VALUE.build(_inputs((amount, wrong_title), (profile,)))[0]
    refused_relative = OWNED_PROPERTY_ASSESSED_VALUE.build(
        _inputs((amount, relative_title), (profile,))
    )[0]
    accepted = OWNED_PROPERTY_ASSESSED_VALUE.build(_inputs((amount, right_title), (profile,)))[0]

    assert refused.availability == "unavailable_no_source"
    assert refused_relative.availability == "unavailable_no_source"
    assert accepted.attribution == "personal"
    assert accepted.person_id == profile.person_id
    assert accepted.band_low == accepted.band_high == 2_500_000_00
    assert accepted.contributing_event_ids == ("parcel-personal",)
    assert set(accepted.contributing_record_ids) == {
        str(amount.record_id),
        str(right_title.record_id),
    }
    assert "Alex Subject" in accepted.explanation


def test_c21_joint_property_needs_two_named_holders_and_counts_one_event() -> None:
    alex = _profile("person-alex", "Alex Lindqvist")
    morgan = _profile("person-morgan", "Morgan Lindqvist")
    amount_one = _financial_property(
        number=1,
        person=None,
        attribution=EvidenceSubjectAttribution.household,
        event="joint-parcel",
        joint=True,
    )
    amount_two = _financial_property(
        number=4,
        person=None,
        attribution=EvidenceSubjectAttribution.household,
        event="joint-parcel",
        joint=True,
    )
    one_holder = _title(number=2, holders=("Alex Lindqvist",), event="joint-parcel")
    both_holders = _title(
        number=3,
        holders=("Alex Lindqvist", "Morgan Lindqvist"),
        event="joint-parcel",
    )

    refused = OWNED_PROPERTY_ASSESSED_VALUE.build(_inputs((amount_one, one_holder), (alex, morgan)))
    accepted = OWNED_PROPERTY_ASSESSED_VALUE.build(
        _inputs((amount_one, amount_two, both_holders), (alex, morgan))
    )
    joint = next(row for row in accepted if row.availability == "available")

    assert all(row.availability == "unavailable_no_source" for row in refused)
    assert joint.attribution == "household_joint"
    assert joint.person_id is None
    assert joint.contributing_event_ids == ("joint-parcel",)
    assert len(joint.contributing_record_ids) == 3
    assert "Alex Lindqvist and Morgan Lindqvist" in joint.explanation


def test_c21_qualifier_suppresses_an_otherwise_grounded_joint_deed() -> None:
    alex = _profile("person-alex", "Alex Lindqvist")
    morgan = _profile("person-morgan", "Morgan Lindqvist")
    amount = _financial_property(
        number=7,
        person=None,
        attribution=EvidenceSubjectAttribution.household,
        event="qualified-deed",
        joint=True,
    )
    title = _title(
        number=9,
        holders=("Alex Lindqvist", "Morgan Lindqvist"),
        event="qualified-deed",
    )
    qualifier = _record(
        H,
        8,
        "The source does not disclose beneficial ownership.",
        person=None,
        attribution=EvidenceSubjectAttribution.household,
    ).model_copy(
        update={
            "record_kind": EvidenceRecordKind.qualifier,
            "qualifies_record_id": amount.record_id,
        }
    )

    rows = OWNED_PROPERTY_ASSESSED_VALUE.build(_inputs((amount, title, qualifier), (alex, morgan)))

    assert all(row.availability == "unavailable_no_source" for row in rows)
    assert all(not row.contributing_event_ids for row in rows)


def test_c17_owns_a_shared_capacity_event_before_c21() -> None:
    profile = _profile("h-fin-builder-subject", "Alex Subject")
    amount = _financial_property(
        number=1,
        person="subject",
        attribution=EvidenceSubjectAttribution.primary_person,
        event="shared-capacity-event",
        bridge=True,
    )
    title = _title(number=2, holders=("Alex Subject",), event="shared-capacity-event")

    personal = PERSONAL_CAPACITY_ESTIMATE.build(_inputs((amount, title), (profile,)))
    property_rows = OWNED_PROPERTY_ASSESSED_VALUE.build(_inputs((amount, title), (profile,)))

    assert {event for row in personal for event in row.contributing_event_ids} == {
        "shared-capacity-event"
    }
    assert all(row.availability == "unavailable_no_source" for row in property_rows)
    assert all(not row.contributing_event_ids for row in property_rows)


def test_no_records_are_explicitly_unknown_not_zero() -> None:
    profile = _profile("person-subject", "Alex Subject")
    rows = tuple(
        row
        for builder in (
            PERSONAL_CAPACITY_ESTIMATE,
            AFFILIATED_ENTITY_SCALE,
            OWNED_PROPERTY_ASSESSED_VALUE,
        )
        for row in builder.build(_inputs((), (profile,)))
    )
    assert all(row.value is None and row.band_low is None for row in rows)
    assert {row.availability for row in rows} == {"unavailable_no_source"}


def test_ambiguous_identity_makes_every_financial_output_unavailable() -> None:
    profile = _profile("person-ambiguous", "Ambiguous Person", ambiguous=True)
    rows = tuple(
        row
        for builder in (
            PERSONAL_CAPACITY_ESTIMATE,
            AFFILIATED_ENTITY_SCALE,
            OWNED_PROPERTY_ASSESSED_VALUE,
        )
        for row in builder.build(_inputs((), (profile,)))
    )
    assert {row.availability for row in rows} == {"unavailable_identity_unconfirmed"}
    assert all(row.value is None and row.band_low is None for row in rows)
