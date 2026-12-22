from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mip_features.builder import BuilderInputs
from mip_features.family import FamilyBuilder

from mip_contracts.assessment import Attribution
from mip_contracts.evidence import EvidenceTemporalStatus
from mip_contracts.features import MeasurementAvailability
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipEdge,
    RelationshipOrigin,
    RelationshipType,
)

AS_OF = datetime(2026, 9, 9, tzinfo=UTC)


def _profile(
    household: HouseholdId,
    person: str = "subject",
    *,
    posture: ProfileResearchPosture = ProfileResearchPosture.confirmed,
) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person}"),
        household_id=household,
        person_id=PersonId(person),
        display_name="Synthetic Subject",
        instantiation_basis=ProfileInstantiationBasis.operator,
        instantiation_source_ref="operator:fixture",
        instantiated_by_human="fixture",
        instantiated_at=AS_OF,
        research_posture=posture,
    )


def _edge(
    edge_id: str,
    target: str,
    *,
    confidence: RelationshipConfidence = RelationshipConfidence.probable,
    origin: RelationshipOrigin = RelationshipOrigin.research,
    superseded: bool = False,
    relationship_type: RelationshipType = RelationshipType.CHILD,
) -> RelationshipEdge:
    return RelationshipEdge(
        edge_id=edge_id,
        source_person_id="subject",
        target_person_id=target,
        relationship_type=relationship_type,
        origin=origin,
        confidence=confidence,
        superseded=superseded,
    )


def _inputs(
    household: HouseholdId,
    *,
    records: tuple = (),
    edges: tuple = (),
    posture: ProfileResearchPosture = ProfileResearchPosture.confirmed,
) -> BuilderInputs:
    return BuilderInputs(
        household_id=household,
        profiles=(_profile(household, posture=posture),),
        records=records,
        relationship_edges=edges,
        as_of=AS_OF.date(),
    )


def test_relatives_assets_remain_in_the_family_lane_and_do_not_sum() -> None:
    from packages.features.tests.fixtures.households import h_fam_thornbury_like

    fixture = h_fam_thornbury_like()
    rows = FamilyBuilder().build(_inputs(fixture.household_id, records=fixture.records))
    resource = next(row for row in rows if row.feature_key == "family_resource_context")

    assert resource.attribution is Attribution.family_proxy
    assert resource.band_low == resource.band_high == 800_000_00
    assert resource.value is None
    assert resource.availability is MeasurementAvailability.available
    assert resource.source_interval_start == resource.source_interval_end == AS_OF.date()
    assert "subject's wealth" in resource.explanation


def test_family_regional_context_counts_distinct_relative_events_only() -> None:
    from packages.features.tests.fixtures.households import h_fam_thornbury_like

    fixture = h_fam_thornbury_like()
    parent_regional = next(
        record
        for record in fixture.records
        if record.subject_attribution.value == "parent"
        and record.detail is not None
        and record.category.value == "regional"
    )
    rows = FamilyBuilder().build(
        _inputs(
            fixture.household_id,
            records=(
                parent_regional.model_copy(update={"underlying_event_key": "parent-parcel"}),
                parent_regional.model_copy(update={"underlying_event_key": "foundation-seat"}),
            ),
        )
    )
    regional = next(row for row in rows if row.feature_key == "family_regional_context")

    assert regional.attribution is Attribution.family_proxy
    assert regional.value == 2.0
    assert regional.source_interval_start == regional.source_interval_end == AS_OF.date()
    assert set(regional.contributing_event_ids) == {"parent-parcel", "foundation-seat"}
    assert "never the subject's regional tie" in regional.explanation


def test_foundation_and_other_attribution_never_make_a_family_measurement() -> None:
    from packages.features.tests.fixtures.households import h_fam_thornbury_like

    fixture = h_fam_thornbury_like()
    foundation_only = tuple(
        record for record in fixture.records if record.subject_attribution.value == "foundation"
    )
    rows = FamilyBuilder().build(_inputs(fixture.household_id, records=foundation_only))

    assert all(row.availability is MeasurementAvailability.unavailable_no_source for row in rows)
    assert all(row.value is None for row in rows)


def test_contradicted_relative_fact_never_becomes_positive_context() -> None:
    from packages.features.tests.fixtures.households import h_fam_thornbury_like

    fixture = h_fam_thornbury_like()
    contradicted = tuple(
        record.model_copy(update={"temporal_status": EvidenceTemporalStatus.contradicted})
        for record in fixture.records
        if record.subject_attribution.value == "parent"
    )
    rows = FamilyBuilder().build(_inputs(fixture.household_id, records=contradicted))

    assert all(row.availability is MeasurementAvailability.unavailable_no_source for row in rows)
    assert all(row.value is None and row.band_low is None and row.band_high is None for row in rows)


def test_lineage_deduplicates_pair_prefers_confirmed_and_excludes_superseded() -> None:
    household = HouseholdId("H-LINEAGE")
    rows = FamilyBuilder().build(
        _inputs(
            household,
            edges=(
                _edge("research-child-a", "child-a"),
                _edge(
                    "first-party-child-a",
                    "child-a",
                    confidence=RelationshipConfidence.confirmed,
                    origin=RelationshipOrigin.first_party,
                ),
                _edge("superseded-child-b", "child-b", superseded=True),
                _edge("child-c", "child-c"),
                _edge("child-d", "child-d"),
            ),
        )
    )
    lineage = next(row for row in rows if row.feature_key == "lineage_succession_relevance")

    assert lineage.value == 2.0
    assert lineage.uncertainty.confidence == 1.0
    assert "first-party-child-a" in lineage.contributing_event_ids
    assert "research-child-a" not in lineage.contributing_event_ids
    assert "superseded-child-b" not in lineage.contributing_event_ids


def test_expired_lineage_edge_is_not_live() -> None:
    household = HouseholdId("H-EXPIRED-LINEAGE")
    expired = _edge("expired-child", "child").model_copy(
        update={
            "valid_from": AS_OF - timedelta(days=2),
            "valid_to": AS_OF - timedelta(days=1),
        }
    )

    lineage = next(
        row
        for row in FamilyBuilder().build(_inputs(household, edges=(expired,)))
        if row.feature_key == "lineage_succession_relevance"
    )

    assert lineage.availability is MeasurementAvailability.unavailable_no_source
    assert lineage.value is None

    unresolved = _edge(
        "unresolved-child",
        "other-child",
        confidence=RelationshipConfidence.unresolved,
    )
    unrelated = _edge(
        "sibling",
        "sibling",
        relationship_type=RelationshipType.SIBLING,
    )
    unavailable = next(
        row
        for row in FamilyBuilder().build(_inputs(household, edges=(unresolved, unrelated)))
        if row.feature_key == "lineage_succession_relevance"
    )
    assert unavailable.availability is MeasurementAvailability.unavailable_no_source


def test_no_relatives_is_unavailable_not_zero() -> None:
    household = HouseholdId("H-NO-RELATIVES")
    rows = FamilyBuilder().build(_inputs(household))

    assert [row.availability for row in rows] == [
        MeasurementAvailability.unavailable_no_source,
        MeasurementAvailability.unavailable_no_source,
        MeasurementAvailability.unavailable_no_source,
    ]
    assert all(row.value is None for row in rows)
    resource = next(row for row in rows if row.feature_key == "family_resource_context")
    assert resource.unit.value == "minor_units"


def test_relabeling_a_parent_fact_to_subject_drops_the_family_resource_lane() -> None:
    from packages.features.tests.fixtures.households import h_fam_thornbury_like

    fixture = h_fam_thornbury_like()
    relabelled = tuple(
        record.model_copy(update={"subject_attribution": "primary_person"})
        if record.subject_attribution.value == "parent"
        else record
        for record in fixture.records
    )
    rows = FamilyBuilder().build(_inputs(fixture.household_id, records=relabelled))

    resource = next(row for row in rows if row.feature_key == "family_resource_context")
    assert resource.availability is MeasurementAvailability.unavailable_no_source
    assert resource.value is None


def test_ambiguous_identity_makes_every_family_measurement_unavailable() -> None:
    from packages.features.tests.fixtures.households import h_fam_thornbury_like

    fixture = h_fam_thornbury_like()
    rows = FamilyBuilder().build(
        _inputs(
            fixture.household_id,
            records=fixture.records,
            edges=(_edge("child", "child"),),
            posture=ProfileResearchPosture.ambiguous,
        )
    )

    assert len(rows) == 3
    assert all(
        row.availability is MeasurementAvailability.unavailable_identity_unconfirmed for row in rows
    )
    assert all(row.value is None and row.band_low is None and row.band_high is None for row in rows)
