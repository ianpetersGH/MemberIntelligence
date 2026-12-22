"""NYS GIS / Larkspur County parcel + assessor connector (Phase 2 step 2.1).

Cassette-driven throughout: every response in ``tests/cassettes/nys_parcel`` is a recorded
exchange replayed through the connector's transport seam, so this suite never touches the
network and CI cannot start depending on a state GIS service being up.

The two named acceptance criteria of plan §3 row 2.1 are
:func:`test_a_tax_mailing_address_elsewhere_confirms_second_home_with_parcel_as_source` and
:func:`test_the_situs_address_reaches_the_property_tie_fact`; the shared AC block is covered by
the conformance test plus the provenance and write-path tests below.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from waterfall_doubles import NOW, config_with, registered

from mip_contracts.address_join import is_address_join_key
from mip_contracts.config import AppConfig
from mip_contracts.connectors import Found, Miss
from mip_contracts.domain import CanonicalRecord, Person
from mip_contracts.enums import (
    DateStatus,
    FieldOutcome,
    PersonKind,
    PersonStatus,
    ResolvedBy,
    SlotState,
    SourceKind,
    TTLClass,
)
from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.ids import HouseholdId, Money, PersonId
from mip_contracts.testing.conformance import connector_conformance
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment.connectors.parcel import (
    NYS_PARCEL_QUERY_URL,
    CassetteTransport,
    ParcelConnector,
    address_hash,
    normalize_address,
    owner_matches,
    query_url,
    surname_of,
    value_band,
)
from mip_enrichment.service import EnrichmentPass

CASSETTES = Path(__file__).parent / "cassettes" / "nys_parcel"

HH = HouseholdId("hh-parcel")

#: The Marchetti situs and mailing lines, as the cassette roll states them (ADR-0029).
SITUS = "148 Juniper Meadow Rd"
MAILING = "215 Sackett Street Apt 4B, Brooklyn, NY 11231"

ALL_FIELDS = {"second_home_owner", "regional_property_tie", "capacity_band"}


# --------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------


def person(name: str, suffix: str = "1", **overrides) -> Person:
    return Person(
        person_id=PersonId(f"person-{suffix}"),
        household_id=HH,
        full_name=name,
        kind=PersonKind.candidate,
        **overrides,
    )


def record(*people: Person, **attributes) -> CanonicalRecord:
    return CanonicalRecord(
        household_id=HH,
        label="Parcel Household",
        people=list(people),
        municipality="Alderbrook",
        attributes=attributes,
    )


@pytest.fixture
def transport() -> CassetteTransport:
    return CassetteTransport(CASSETTES)


@pytest.fixture
def connector(transport: CassetteTransport) -> ParcelConnector:
    return ParcelConnector(transport=transport)


def household(*people: Person) -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HH, "Parcel Household", people=list(people))
    return store


def run(
    store: InMemoryStore,
    connector: ParcelConnector,
    *,
    config: AppConfig | None = None,
    now=NOW,
):
    return EnrichmentPass(
        store=store,
        config=config or AppConfig(),
        registered=registered(nys_parcel=connector),
        now=now,
    ).run(store.snapshot(HH))


# --------------------------------------------------------------------------------------
# The shared AC: the conformance suite is the whole seam
# --------------------------------------------------------------------------------------


def test_the_connector_passes_the_conformance_suite() -> None:
    """Shared AC. Run twice: once with the production transport (the conformance household
    has no people and no parcel reference, so there is nothing to ask and no call is made)
    and once cassette-backed, so the declarations are checked against a connector that can
    actually answer."""
    connector_conformance(ParcelConnector())
    connector_conformance(ParcelConnector(transport=CassetteTransport(CASSETTES)))


def test_the_declarations_the_planner_routes_on(connector: ParcelConnector) -> None:
    assert connector.source_id == "nys_parcel"
    assert connector.tier == "public"
    assert connector.cost_per_call == 0.0
    assert connector.license_confirmed is True
    assert connector.ttl_class is TTLClass.property, "a parcel roll is property-class (F3.2)"
    assert set(connector.provides) == ALL_FIELDS


def test_completeness_is_unestablished_and_stays_that_way(connector: ParcelConnector) -> None:
    """A household the county roll has never heard of owns nothing *in Larkspur County*. That
    is not a fact about the household, so this source can never reach ABSENT (FR8, H6)."""
    assert connector.completeness == "unestablished"
    connector.fetch(record(person("Delphine Marchetti")), set(ALL_FIELDS))
    assert connector.completeness == "unestablished"


def test_fetch_answers_every_requested_field_and_invents_none(
    connector: ParcelConnector,
) -> None:
    asked = ALL_FIELDS | {"visit_frequency"}
    results = connector.fetch(record(person("Delphine Marchetti")), asked)
    assert set(results) == asked
    assert isinstance(results["visit_frequency"], Miss), "a slot it does not provide is a MISS"


# --------------------------------------------------------------------------------------
# AC 1 — tax-mailing address ≠ property address ⇒ second_home_owner CONFIRMED
# --------------------------------------------------------------------------------------


def test_a_tax_mailing_address_elsewhere_derives_second_home(
    connector: ParcelConnector,
) -> None:
    """F3.4, at the connector seam."""
    results = connector.fetch(record(person("Delphine Marchetti")), set(ALL_FIELDS))

    found = results["second_home_owner"]
    assert isinstance(found, Found)
    assert found.value["second_home"] is True
    assert found.value["basis"] == "tax_mailing_address_differs_from_property_address"
    assert found.value["parcel_ref"] == "104.00-2-14.100"
    assert found.value["mailing_locality"] == "Brooklyn, NY"
    assert found.confidence >= 0.7, "a derivation this direct is a confident hit (F3.1)"


def test_a_tax_mailing_address_elsewhere_confirms_second_home_with_parcel_as_source() -> None:
    """**Named AC** (plan §3 row 2.1): CONFIRMED, with the parcel roll as the source.

    Run through the real waterfall rather than against the connector, because the claim is
    about what lands in the store: the slot, its resolver, and the fact behind it.
    """
    store = household(person("Delphine Marchetti"))
    report = run(store, ParcelConnector(transport=CassetteTransport(CASSETTES)))

    slot = store.snapshot(HH).slot("second_home_owner")
    assert slot is not None
    assert slot.state is SlotState.CONFIRMED
    assert slot.resolved_by is ResolvedBy.deterministic
    assert slot.research_contributed is False

    fact = next(f for f in store.facts_for(HH) if f.category == "second_home_owner")
    assert fact.source_kind is SourceKind.enrichment
    assert fact.source_ref == "nys_parcel", "the parcel roll is named as the source"
    assert fact.created_by == "enrichment:nys_parcel"
    assert fact.source_url == query_url(
        {
            "outFields": "*",
            "returnGeometry": "false",
            "outSR": "4326",
            "f": "json",
        }
    )
    assert fact.body["value"]["second_home"] is True
    assert report.fields_resolved["second_home_owner"] == "CONFIRMED"


def test_a_matching_mailing_address_resolves_second_home_false() -> None:
    """The negative is a resolution too: an owner-occupied parcel answers the question, and
    an answered question raises completeness."""
    store = household(person("Warren Tolliver"))
    run(store, ParcelConnector(transport=CassetteTransport(CASSETTES)))

    slot = store.snapshot(HH).slot("second_home_owner")
    assert slot.state is SlotState.CONFIRMED
    fact = next(f for f in store.facts_for(HH) if f.category == "second_home_owner")
    assert fact.body["value"]["second_home"] is False
    assert fact.body["value"]["basis"] == "tax_mailing_address_matches_property_address"


def test_the_second_home_derivation_picks_the_highest_valued_parcel(
    connector: ParcelConnector,
) -> None:
    """Two parcels, both mailed to Brooklyn; the house speaks, not the adjoining lot."""
    results = connector.fetch(record(person("Delphine Marchetti")), {"second_home_owner"})
    assert results["second_home_owner"].value["parcel_ref"] == "104.00-2-14.100"


# --------------------------------------------------------------------------------------
# AC 2 — the addresses travel as the roll states them, beside their join keys (ADR-0029)
# --------------------------------------------------------------------------------------


def test_the_situs_address_reaches_the_property_tie_fact() -> None:
    """**Named AC** (ADR-0029). The dossier renders from facts and slots, so the situs line
    has to be on the fact the pass writes — not only on the connector's return value."""
    store = household(person("Delphine Marchetti"))
    run(store, ParcelConnector(transport=CassetteTransport(CASSETTES)))

    facts = {fact.category: fact.body for fact in store.facts_for(HH)}
    assert facts, "the assertion is only meaningful over a pass that wrote something"
    tie = facts["regional_property_tie"]["value"]
    assert tie["property_address"] == SITUS
    assert tie["mailing_address"] == MAILING
    assert is_address_join_key(tie["property_address_hash"]), "the join key stays beside it"


def test_the_property_address_travels_beside_its_hash_and_parcel_ref(
    connector: ParcelConnector,
) -> None:
    """The plaintext is what renders; the hash and the parcel refs are what entity
    resolution and the distance work join on. Both travel."""
    tie = connector.fetch(record(person("Delphine Marchetti")), {"regional_property_tie"})[
        "regional_property_tie"
    ]
    assert tie.value["property_address"] == SITUS
    assert tie.value["property_address_hash"] == address_hash(SITUS, "Alderbrook", "00041")
    assert is_address_join_key(tie.value["property_address_hash"])
    assert tie.value["parcel_refs"] == ["104.00-2-14.100", "104.00-2-15.000"]


def test_the_mailing_address_travels_beside_its_locality(connector: ParcelConnector) -> None:
    found = connector.fetch(record(person("Delphine Marchetti")), {"second_home_owner"})[
        "second_home_owner"
    ]
    assert found.value["mailing_locality"] == "Brooklyn, NY"
    assert found.value["mailing_address"] == MAILING
    assert found.value["property_address"] == SITUS


# --------------------------------------------------------------------------------------
# The other two slots
# --------------------------------------------------------------------------------------


def test_the_regional_tie_carries_the_county_and_the_parcel_count(
    connector: ParcelConnector,
) -> None:
    tie = connector.fetch(record(person("Delphine Marchetti")), {"regional_property_tie"})[
        "regional_property_tie"
    ]
    assert tie.value["tie"] == "property_owner"
    assert tie.value["county"] == "Larkspur"
    assert tie.value["municipality"] == "Alderbrook"
    assert tie.value["parcel_count"] == 2
    assert tie.value["roll_year"] == 2026


def test_capacity_band_is_a_band_over_the_summed_full_market_value(
    connector: ParcelConnector,
) -> None:
    """$1.82m + $245k = $2.065m. A band, never the figure: an exact assessed value is a
    number about someone's home and has no slot to land in."""
    band = connector.fetch(record(person("Delphine Marchetti")), {"capacity_band"})["capacity_band"]
    assert band.value["band"] == "1m_2_5m"
    assert band.value["basis"] == "assessed_full_market_value"
    assert "1820000" not in json.dumps(band.value)
    assert "2065000" not in json.dumps(band.value)


def test_value_bands_are_total_and_ordered() -> None:
    assert value_band(0.0) == "under_250k"
    assert value_band(249_999.0) == "under_250k"
    assert value_band(250_000.0) == "250k_500k"
    assert value_band(385_000.0) == "250k_500k"
    assert value_band(2_065_000.0) == "1m_2_5m"
    assert value_band(50_000_000.0) == "over_5m"


def test_all_three_slots_resolve_in_one_pass() -> None:
    """H4, in miniature: three slots off UNKNOWN for $0 marginal."""
    store = household(person("Delphine Marchetti"))
    report = run(store, ParcelConnector(transport=CassetteTransport(CASSETTES)))

    assert set(report.fields_resolved) == ALL_FIELDS
    assert report.cost == Money(0)
    assert report.completeness_gain > 0.0
    snapshot = store.snapshot(HH)
    assert all(snapshot.slot(name).state is SlotState.CONFIRMED for name in ALL_FIELDS)


# --------------------------------------------------------------------------------------
# Provenance (shared AC)
# --------------------------------------------------------------------------------------


def test_every_found_carries_the_provenance_quartet(connector: ParcelConnector) -> None:
    results = connector.fetch(record(person("Delphine Marchetti")), set(ALL_FIELDS))
    for name, result in results.items():
        assert isinstance(result, Found), name
        assert result.source == "NYS GIS tax parcels — Larkspur County assessment roll"
        assert result.source_url == query_url(
            {
                "outFields": "*",
                "returnGeometry": "false",
                "outSR": "4326",
                "f": "json",
            }
        )
        assert result.as_of is not None
        assert 0.0 <= result.confidence <= 1.0
        assert result.value["source_date"] == "2026-07-01"


def test_the_citable_roll_url_drops_the_personal_where_clause() -> None:
    url = query_url(
        {
            "where": "COUNTY_NAME = 'Larkspur' AND UPPER(PRIMARY_OWNER) LIKE '%MARCHETTI%'",
            "outFields": "*",
            "returnGeometry": "false",
            "outSR": "4326",
            "f": "json",
        }
    )

    assert url == (f"{NYS_PARCEL_QUERY_URL}?f=json&outFields=%2A&outSR=4326&returnGeometry=false")
    assert "MARCHETTI" not in url
    assert "where" not in url


def test_the_as_of_is_the_rolls_publication_date_not_the_fetch_date() -> None:
    """F3.18: the source's date, and the source's date only. The cache stamp is a different
    thing and lives on the cache row."""
    store = household(person("Delphine Marchetti"))
    run(store, ParcelConnector(transport=CassetteTransport(CASSETTES)), now=NOW)

    for fact in store.facts_for(HH):
        assert fact.source_date == date(2026, 7, 1)
        assert fact.date_status is DateStatus.dated

    row = next(iter(store.enrich_cache.values()))
    assert row.as_of == NOW, "the cache stamp is when we observed it, not when it was true"
    assert row.source == "nys_parcel"
    assert row.ttl_class is TTLClass.property


# --------------------------------------------------------------------------------------
# Silence, outages, and the ABSENT rail
# --------------------------------------------------------------------------------------


def test_a_household_with_no_parcels_misses_every_field(connector: ParcelConnector) -> None:
    results = connector.fetch(record(person("Priya Rasmussen")), set(ALL_FIELDS))
    assert all(isinstance(result, Miss) for result in results.values())


def test_the_rolls_silence_is_unknown_and_can_never_become_absent() -> None:
    """H6's rail, from this source's side: even with config declaring the feed complete, an
    ``unestablished`` connector's MISS leaves every slot UNKNOWN."""
    store = household(person("Priya Rasmussen"))
    report = run(
        store,
        ParcelConnector(transport=CassetteTransport(CASSETTES)),
        config=config_with(nys_parcel="complete"),
    )

    snapshot = store.snapshot(HH)
    assert all(snapshot.slot(name).state is SlotState.UNKNOWN for name in ALL_FIELDS)
    assert report.fields_resolved == {}
    assert store.facts_for(HH) == [], "a MISS from an unestablished source writes nothing"


def test_an_arcgis_error_envelope_is_an_outage_not_an_empty_roll(
    connector: ParcelConnector,
) -> None:
    """The failure that would otherwise be silent: HTTP 200 with an error body."""
    with pytest.raises(ConnectorUnavailable):
        connector.fetch(record(person("Iris Vandermeer")), set(ALL_FIELDS))


def test_an_unrecorded_request_is_an_outage(connector: ParcelConnector) -> None:
    with pytest.raises(ConnectorUnavailable):
        connector.fetch(record(person("Nobody Unrecorded")), set(ALL_FIELDS))


def test_an_outage_degrades_the_fields_and_writes_nothing() -> None:
    """F3.7 end to end: UNKNOWN, lower completeness, no halt, no silent zero."""
    store = household(person("Iris Vandermeer"))
    report = run(store, ParcelConnector(transport=CassetteTransport(CASSETTES)))

    assert sorted(report.degraded) == sorted(ALL_FIELDS)
    assert report.fields_resolved == {}
    assert store.facts_for(HH) == []
    assert store.enrich_cache == {}, "an outage caches nothing"
    degraded = [e for e in report.field_log if e.outcome is FieldOutcome.degraded]
    assert degraded and all("transport failure" in entry.note for entry in degraded)


# --------------------------------------------------------------------------------------
# Who the roll's rows belong to
# --------------------------------------------------------------------------------------


def test_a_same_surname_stranger_is_not_the_household(connector: ParcelConnector) -> None:
    """The roll answers a LIKE on the surname; the connector decides whose row it is. Anselm
    Marchetti of Stonewick is somebody else, and his parcel is not this household's tie."""
    parcels = connector.lookup(record(person("Delphine Marchetti")))
    assert [parcel.print_key for parcel in parcels] == [
        "104.00-2-14.100",
        "104.00-2-15.000",
    ]


def test_owner_matching_needs_a_surname_and_a_given_name() -> None:
    assert owner_matches("Marchetti Delphine & Marchetti Paul", person("Delphine Marchetti"))
    assert owner_matches("Tolliver Warren J", person("Warren Tolliver"))
    assert owner_matches("Tolliver W J", person("Warren Tolliver")), "rolls abbreviate"
    assert not owner_matches("Marchetti Anselm R", person("Delphine Marchetti"))
    assert not owner_matches("Hollow Ridge Holdings LLC", person("Delphine Marchetti"))
    assert not owner_matches("", person("Delphine Marchetti"))


def test_surnames_survive_punctuation_and_case() -> None:
    assert surname_of(person("marguerite okonkwo-lindahl")) == "LINDAHL"
    assert normalize_address("42 Maplewood Avenue", "Pinehurst", "00035") == normalize_address(
        "42 Maplewood Ave.", "PINEHURST", "00035"
    )


def test_a_parcel_reference_asks_the_roll_by_tax_map_id(
    transport: CassetteTransport,
) -> None:
    """The join-key door: an operator-supplied parcel id identifies the household outright,
    with no name matching involved."""
    connector = ParcelConnector(transport=transport)
    parcels = connector.lookup(record(primary_residence_parcel="104.00-2-14.100"))
    assert [parcel.print_key for parcel in parcels] == ["104.00-2-14.100"]
    assert any("PRINT_KEY+IN" in call for call in transport.calls)


def test_a_record_with_nothing_to_look_up_makes_no_call(
    transport: CassetteTransport,
) -> None:
    """A record with no people has nothing to ask, so no call is made and MISS is returned."""
    connector = ParcelConnector(transport=transport)
    results = connector.fetch(record(), set(ALL_FIELDS))
    assert transport.calls == []
    assert all(isinstance(result, Miss) for result in results.values())


def test_one_query_per_distinct_surname(transport: CassetteTransport) -> None:
    connector = ParcelConnector(transport=transport)
    connector.lookup(
        record(
            person("Delphine Marchetti", "1"),
            person("Paul Marchetti", "2"),
        )
    )
    assert len(transport.calls) == 1, "two people, one surname, one query"


# --------------------------------------------------------------------------------------
# The waterfall's own rules, exercised through this connector
# --------------------------------------------------------------------------------------


def test_a_lapsed_status_person_reaches_the_roll() -> None:
    store = household(
        person("Delphine Marchetti").model_copy(update={"status": PersonStatus.lapsed})
    )
    transport = CassetteTransport(CASSETTES)
    report = run(store, ParcelConnector(transport=transport))

    assert transport.calls
    assert report.fields_resolved
    assert store.facts_for(HH)


def test_inside_its_ttl_the_roll_is_not_asked_again() -> None:
    """F3.2 with a real connector: property class is ~monthly, so a fortnight later the
    answer comes from ``enrich_cache`` and the state GIS service is not troubled."""
    store = household(person("Delphine Marchetti"))
    transport = CassetteTransport(CASSETTES)
    connector = ParcelConnector(transport=transport)

    run(store, connector)
    assert len(transport.calls) == 1

    for name in ALL_FIELDS:
        store.slots[(HH, name)] = store.slots[(HH, name)].model_copy(
            update={"state": SlotState.UNKNOWN}
        )
    report = run(store, connector, now=NOW + timedelta(days=14))

    assert len(transport.calls) == 1, "inside the property TTL, nothing is re-fetched"
    assert sorted(report.cache_hits) == sorted(ALL_FIELDS)
    assert report.cost == Money(0)


def test_zero_writes_bypass_the_store_apis() -> None:
    """Shared AC. The connector returns values; only the pass writes, and only through
    ``FactWriter``/``SlotResolver`` — every slot here is stamped ``deterministic``."""
    store = household(person("Delphine Marchetti"))
    run(store, ParcelConnector(transport=CassetteTransport(CASSETTES)))

    snapshot = store.snapshot(HH)
    for name in ALL_FIELDS:
        slot = snapshot.slot(name)
        assert slot.resolved_by is ResolvedBy.deterministic
        assert slot.fact_ref is not None
        assert slot.research_contributed is False
    assert {fact.source_ref for fact in store.facts_for(HH)} == {"nys_parcel"}
