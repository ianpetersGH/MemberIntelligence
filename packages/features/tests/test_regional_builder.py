"""Regional builder behaviour, attribution rails, and registry reachability."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from math import exp, isclose

from mip_features.builder import BuilderInputs, FeatureBuilder
from mip_features.regional import (
    REGIONAL_EMBEDDEDNESS,
    REGIONAL_EMBEDDEDNESS_SATURATION,
    REGIONAL_PRESENCE_CURRENT,
    REGIONAL_PROPERTY_HOLDING,
    RegionalBuilder,
)
from packages.features.tests.fixtures.households import AS_OF, _record, h_fam_thornbury_like

from mip_contracts.calibration import feature
from mip_contracts.enums import ClaimCategory
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.regional import RegionalTieBasis, RegionalTieSubtype, regional_tie_detail

H = "H-REGIONAL-BUILDER"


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


def _tie(number: int, *, event: str, holders: tuple[str, ...]):
    return _record(
        H,
        number,
        "A public instrument names an in-target parcel holder.",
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


def _inputs(records, profiles):
    return BuilderInputs(HouseholdId(H), profiles, tuple(records), (), as_of=AS_OF)


def test_registry_producers_resolve_to_exact_s1_objects_and_reach_the_routes() -> None:
    expected = {
        "regional-property-tie-from-joint-instrument": REGIONAL_PROPERTY_HOLDING,
        "regional-embeddedness-breadth": REGIONAL_EMBEDDEDNESS,
    }
    for key, producer in expected.items():
        path = feature(key).builder_id
        assert path is not None
        module_name, symbol = path.rsplit(".", 1)
        assert getattr(importlib.import_module(module_name), symbol) is producer
        assert producer.builder_id == path
        assert isinstance(producer, FeatureBuilder)


def test_two_parcels_produce_two_distinct_events_and_one_credit_per_joint_holder() -> None:
    alex = _profile("h-regional-builder-subject", "Alex Subject")
    robin = _profile("h-regional-builder-partner", "Robin Subject")
    rows = (
        _tie(1, event="parcel-a", holders=("Alex Subject", "Robin Subject")),
        _tie(2, event="parcel-b", holders=("Alex Subject",)),
    )
    inputs = _inputs(rows, (alex, robin))

    properties = REGIONAL_PROPERTY_HOLDING.build(inputs)
    by_person = {row.person_id: row for row in properties}
    assert by_person[str(alex.person_id)].value == 2.0
    assert by_person[str(robin.person_id)].value == 1.0
    assert by_person[str(alex.person_id)].contributing_event_ids == ("parcel-a", "parcel-b")

    embeddedness = REGIONAL_EMBEDDEDNESS.build(inputs)[0]
    assert embeddedness.value == 1.0 - exp(-2.0 / REGIONAL_EMBEDDEDNESS_SATURATION.k)
    assert embeddedness.feature_version == REGIONAL_EMBEDDEDNESS_SATURATION.version
    assert embeddedness.contributing_event_ids == ("parcel-a", "parcel-b")
    presence = REGIONAL_PRESENCE_CURRENT.build(inputs)[0]
    assert presence.value == 1.0


def test_embeddedness_is_versioned_and_saturated_at_the_s9_boundary() -> None:
    """The #596 roll-up receives an already-bounded C22 value, never a raw count.

    This is deliberately a boundary test: mutating the producer back to ``len(entries)``
    makes the exact curve and cap assertions fail before a downstream maximum selection can
    persist an unbounded value.
    """

    profile = _profile("h-regional-builder-subject", "Alex Subject")
    counts = (1, 2, 12)
    values: list[float] = []
    for count in counts:
        entries = tuple(
            _tie(number, event=f"parcel-{count}-{number}", holders=("Alex Subject",))
            for number in range(1, count + 1)
        )
        row = REGIONAL_EMBEDDEDNESS.build(_inputs(entries, (profile,)))[0]
        assert row.feature_version == REGIONAL_EMBEDDEDNESS_SATURATION.version
        assert row.value is not None
        assert isclose(
            row.value,
            1.0 - exp(-count / REGIONAL_EMBEDDEDNESS_SATURATION.k),
            rel_tol=0.0,
            abs_tol=1e-12,
        )
        assert 0.0 < row.value <= 1.0
        values.append(row.value)

    assert values[0] < values[1] < values[2] < 1.0
    assert values[2] - values[1] < values[1] - values[0]


def test_family_and_spouse_regional_rows_never_enter_subject_or_joint_regional_features() -> None:
    profile = _profile("h-regional-builder-subject", "Alex Subject")
    family = h_fam_thornbury_like().records
    spouse = _record(
        H,
        9,
        "A spouse is reported in Alderbrook.",
        person=None,
        attribution=EvidenceSubjectAttribution.spouse,
        category=ClaimCategory.regional,
        event="spouse-alderbrook",
        detail=regional_tie_detail(
            subtype=RegionalTieSubtype.current_or_reported_residence,
            region_label="Alderbrook, NY",
            in_target_region=True,
            tie_basis=RegionalTieBasis.published_profile,
        ),
    )
    rows = RegionalBuilder().build(_inputs((*family, spouse), (profile,)))
    by_key = {row.feature_key: row for row in rows}
    assert by_key["regional_property_holding"].availability == "unavailable_no_source"
    assert by_key["regional_embeddedness"].availability == "unavailable_no_source"
    assert by_key["regional_presence_current"].availability == "unavailable_no_source"


def test_ambiguous_profile_is_not_credited_by_a_named_title_instrument() -> None:
    profile = _profile("h-regional-builder-subject", "Alex Subject", ambiguous=True)
    rows = RegionalBuilder().build(
        _inputs((_tie(1, event="parcel-a", holders=("Alex Subject",)),), (profile,))
    )
    property_row = next(row for row in rows if row.feature_key == "regional_property_holding")
    assert property_row.availability == "unavailable_identity_unconfirmed"
    assert next(row for row in rows if row.feature_key == "regional_embeddedness").value is None
