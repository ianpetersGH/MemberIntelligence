"""RP-5217 transfer reports via NYS ORPTS SalesWeb (Phase 2 step 2.2, issue #84).

Everything here replays a **recorded cassette** (``tests/cassettes/county_deeds/``) through
the connector's transport seam. Nothing in this file can reach the network: the live
transport is only ever constructed from an endpoint that CI does not set, and a request the
cassette has not recorded raises rather than answering "nothing found".

The two named acceptance criteria for this step are
:func:`test_consideration_is_recorded_in_bands_never_raw_dollar_figures` and
:func:`test_entity_grantee_rows_land_raw_and_no_resolution_is_attempted`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from waterfall_doubles import HOUSEHOLD, registered

from mip_contracts.config import AppConfig
from mip_contracts.connectors import Found, Miss
from mip_contracts.domain import CanonicalRecord, Person
from mip_contracts.enums import (
    Completeness,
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
from mip_contracts.ids import PersonId
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.conformance import connector_conformance
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment.connectors.deeds import (
    CONSIDERATION_BANDS,
    ENDPOINT_ENV,
    SEARCH_PATH,
    UNDISCLOSED,
    DeedsConnector,
    consideration_band,
    is_entity_name,
    matches_person,
    street_address,
    surname,
)
from mip_enrichment.connectors.transport import Cassette, CassetteMiss, UrllibTransport
from mip_enrichment.planner import CONFIDENT_HIT
from mip_enrichment.service import EnrichmentPass

CASSETTES = Path(__file__).parent / "cassettes" / "county_deeds"
SLOTS = {"regional_property_tie", "capacity_band"}


@pytest.fixture
def cassette() -> Cassette:
    return Cassette.from_dir(CASSETTES)


@pytest.fixture
def connector(cassette: Cassette) -> DeedsConnector:
    return DeedsConnector(transport=cassette)


def person(name: str, suffix: str = "1", **kwargs: Any) -> Person:
    return Person(
        person_id=PersonId(f"person-{suffix}"),
        household_id=HOUSEHOLD,
        full_name=name,
        kind=PersonKind.candidate,
        **kwargs,
    )


def record(*people: Person, **attributes: Any) -> CanonicalRecord:
    return CanonicalRecord(
        household_id=HOUSEHOLD,
        label="Deeds Household",
        people=list(people),
        attributes=attributes,
    )


def numbers_in(payload: Any) -> list[float]:
    """Every numeric leaf in a payload, however deeply nested."""
    if isinstance(payload, bool):
        return []
    if isinstance(payload, (int, float)):
        return [float(payload)]
    if isinstance(payload, dict):
        return [n for value in payload.values() for n in numbers_in(value)]
    if isinstance(payload, (list, tuple)):
        return [n for item in payload for n in numbers_in(item)]
    return []


# --------------------------------------------------------------------------------------
# The shared AC: the conformance suite
# --------------------------------------------------------------------------------------


def test_the_deeds_connector_passes_connector_conformance(connector: DeedsConnector) -> None:
    connector_conformance(connector)


def test_the_declarations_the_planner_routes_on(connector: DeedsConnector) -> None:
    assert connector.source_id == "county_deeds"
    assert connector.tier == "public"
    assert connector.cost_per_call == 0.0
    assert connector.license_confirmed is True
    assert connector.ttl_class is TTLClass.property, "a deed index is property-class (F3.2)"
    assert set(connector.provides) == SLOTS
    inventory = {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}
    assert set(connector.provides) <= inventory, "Phase 2 adds no slots (Phase 2 §4)"


def test_the_transfer_feed_can_never_establish_absence(connector: DeedsConnector) -> None:
    """A deed under a trust, an LLC or another county is invisible to a name search, so a
    silence here is UNKNOWN and ABSENT is unreachable through this source (FR8, H6)."""
    assert connector.completeness == Completeness.unestablished.value
    assert connector.completeness == connector.completeness  # a constant, not a judgement


def test_a_default_connector_answers_every_requested_field(connector: DeedsConnector) -> None:
    answers = connector.fetch(record(person("Nobody Here")), set(SLOTS))
    assert set(answers) == SLOTS
    assert all(isinstance(result, Miss) for result in answers.values())


def test_it_invents_no_field_it_does_not_provide(connector: DeedsConnector) -> None:
    answers = connector.fetch(
        record(person("Frederick Osgood")), {"regional_property_tie", "second_home_owner"}
    )
    assert set(answers) == {"regional_property_tie"}


# --------------------------------------------------------------------------------------
# AC 2.2 (a) — consideration is recorded in bands, never raw dollar figures
# --------------------------------------------------------------------------------------


def test_consideration_is_recorded_in_bands_never_raw_dollar_figures(
    connector: DeedsConnector,
) -> None:
    """The named AC. RP-5217 item 20 is a dollar figure on a public form; what leaves this
    connector is a band, and the test proves it by walking the payload for the number."""
    answers = connector.fetch(record(person("Frederick Osgood")), set(SLOTS))

    capacity = answers["capacity_band"]
    assert isinstance(capacity, Found)
    assert capacity.value["band"] == "1m_2m"
    assert capacity.value["basis"] == "deed_consideration"
    assert capacity.value["bands_observed"] == ["250k_500k", "1m_2m"]

    for name, result in answers.items():
        assert isinstance(result, Found), name
        blob = json.dumps(result.value)
        assert "1450000" not in blob and "320000" not in blob, (
            f"{name}: a raw sale price reached the payload"
        )
        assert "$" not in blob
        for number in numbers_in(result.value):
            assert abs(number) < 1000, (
                f"{name}: {number} looks like a dollar figure; consideration travels as a "
                "band and nothing else (AC 2.2)"
            )
        for transaction in result.value.get("transactions", []):
            assert transaction["consideration_band"] in CONSIDERATION_BANDS


def test_the_band_boundaries(connector: DeedsConnector) -> None:
    assert consideration_band(0) == "nominal"
    assert consideration_band(1) == "nominal", "the RP-5217 $1 family transfer"
    assert consideration_band(249_000) == "under_250k"
    assert consideration_band(250_000) == "250k_500k", "bands are half-open: floor included"
    assert consideration_band(999_999) == "500k_1m"
    assert consideration_band(1_000_000) == "1m_2m"
    assert consideration_band(1_450_000) == "1m_2m"
    assert consideration_band(9_900_000) == "5m_plus"
    assert consideration_band(None) == UNDISCLOSED
    assert consideration_band("") == UNDISCLOSED
    assert consideration_band("not a number") == UNDISCLOSED


def test_an_undisclosed_consideration_is_not_a_low_band(connector: DeedsConnector) -> None:
    """A deed with no RP-5217 sale price says nothing about capacity — and a missing number
    must never band as a small one (F2.6: never implicitly zero)."""
    answers = connector.fetch(record(person("Iris Thorne")), set(SLOTS))

    assert isinstance(answers["regional_property_tie"], Found), "the tie still resolves"
    assert isinstance(answers["capacity_band"], Miss)


# --------------------------------------------------------------------------------------
# AC 2.2 (b) — entity grantees land raw; no resolution is attempted (that is I6)
# --------------------------------------------------------------------------------------


def test_entity_grantee_rows_land_raw_and_no_resolution_is_attempted(
    connector: DeedsConnector,
) -> None:
    """The named AC. The row is carried verbatim for the future territorial detector; the
    LLC is *not* declared to be the household, and the slot stays open (I6, F3.8)."""
    answers = connector.fetch(record(person("Dana Quill")), set(SLOTS))

    tie = answers["regional_property_tie"]
    assert isinstance(tie, Found)
    assert tie.value["tie"] == "unresolved_entity_grantee"
    assert tie.value["attribution"] == "not_attempted"
    assert tie.value["transactions"] == [], "an entity row is not a household transaction"

    (row,) = tie.value["entity_grantees"]
    assert row["grantee_name_raw"] == "QUILL FAMILY TRUST", "verbatim, unnormalised"
    assert row["resolution"] == "not_attempted"
    assert row["instrument_id"] == "2099000103"
    assert row["consideration_band"] == "nominal"
    assert "household_id" not in row and "person_id" not in row and "matched" not in row

    assert tie.confidence < CONFIDENT_HIT, (
        "an entity row records evidence and resolves nothing — below the confident-hit "
        "threshold the waterfall leaves the slot open (F3.1)"
    )
    assert isinstance(answers["capacity_band"], Miss), (
        "an LLC's purchase price is not the household's capacity until something resolves "
        "the entity, and nothing in this phase does"
    )


def test_an_entity_row_found_by_parcel_lands_the_same_way(connector: DeedsConnector) -> None:
    answers = connector.fetch(record(person("Nobody Here"), parcel_ids=["204.-2-19"]), set(SLOTS))
    tie = answers["regional_property_tie"]
    assert isinstance(tie, Found)
    (row,) = tie.value["entity_grantees"]
    assert row["grantee_name_raw"] == "HEMLOCK RIDGE HOLDINGS LLC"
    assert row["resolution"] == "not_attempted"
    assert tie.confidence < CONFIDENT_HIT


def test_the_entity_lexicon_classifies_on_whole_tokens() -> None:
    assert is_entity_name("HEMLOCK RIDGE HOLDINGS LLC")
    assert is_entity_name("QUILL FAMILY TRUST")
    assert is_entity_name("Willowmere Holdings Inc")
    assert is_entity_name("TOWN OF ALDERBROOK")
    assert not is_entity_name("OSGOOD, FREDERICK R")
    assert not is_entity_name("Trustman, Alice"), "a person whose surname contains 'trust'"


# --------------------------------------------------------------------------------------
# What resolves, and what does not
# --------------------------------------------------------------------------------------


def test_a_matched_person_grantee_resolves_the_regional_tie(connector: DeedsConnector) -> None:
    answers = connector.fetch(record(person("Frederick Osgood")), set(SLOTS))

    tie = answers["regional_property_tie"]
    assert isinstance(tie, Found)
    assert tie.value["tie"] == "deed_recorded"
    assert tie.value["counties"] == ["Larkspur"]
    assert tie.value["municipalities"] == ["Alderbrook", "Fallowdale"]
    assert tie.value["transaction_count"] == 2
    assert tie.confidence >= CONFIDENT_HIT
    assert {t["instrument_id"] for t in tie.value["transactions"]} == {
        "2099000105",
        "2099000104",
    }
    assert all(t["matched_person_id"] == "person-1" for t in tie.value["transactions"])


def test_the_as_of_is_the_sale_date_not_the_fetch_date(connector: DeedsConnector) -> None:
    """``as_of`` is the source's own publication date (F3.18) — the enrich_cache stamp is a
    separate thing and is not the connector's to set.

    SalesWeb publishes the RP-5217 *sale* date; the clerk's recording date is a different
    field this feed does not carry, and nothing downstream may read this as one.
    """
    tie = connector.fetch(record(person("Frederick Osgood")), {"regional_property_tie"})[
        "regional_property_tie"
    ]
    assert isinstance(tie, Found)
    assert tie.as_of is not None
    assert tie.as_of.date().isoformat() == "2024-05-20", "the most recent transfer"


def test_a_transfer_outside_the_covered_counties_is_not_a_regional_tie(
    connector: DeedsConnector,
) -> None:
    answers = connector.fetch(record(person("Morgan Vale")), set(SLOTS))
    assert all(isinstance(result, Miss) for result in answers.values())


def test_a_surname_alone_never_matches_a_person() -> None:
    people = [person("Frederick Osgood")]
    assert matches_person("OSGOOD, FREDERICK R", people) == "person-1"
    assert matches_person("OSGOOD, DEREK", people) is None
    assert matches_person("OSGOOD", people) is None
    assert matches_person("OSGOODSON, FREDERICK", people) is None


def test_name_variants_collapse_to_one_surname_query(cassette: Cassette) -> None:
    """SalesWeb filters on the last-name column, so variants that share a surname are one
    request, not one per spelling — and the tie still resolves through the alias."""
    connector = DeedsConnector(transport=cassette)
    alias = person("Freddie Osgood")
    alias = alias.model_copy(update={"name_variants": ["Frederick Osgood", "OSGOOD, FRITZ"]})
    tie = connector.fetch(record(alias), {"regional_property_tie"})["regional_property_tie"]
    assert isinstance(tie, Found)
    assert len(cassette.requests) == 1
    assert '"value":"Osgood"' in cassette.requests[0]


def test_a_surname_is_what_goes_over_the_wire() -> None:
    """A full name would match nothing: the filter is a substring of the last-name column."""
    assert surname("Freddie Osgood") == "Osgood"
    assert surname("OSGOOD, FREDERICK R") == "OSGOOD"
    assert surname("Frederick Osgood Jr") == "Osgood", "a generational suffix is not a name"
    assert surname("  Cher  ") == "Cher"
    assert surname("") == ""


# --------------------------------------------------------------------------------------
# The transport seam: cassettes only, and an outage degrades (F3.7)
# --------------------------------------------------------------------------------------


def test_a_recorded_http_failure_raises_connector_unavailable(connector: DeedsConnector) -> None:
    with pytest.raises(ConnectorUnavailable):
        connector.fetch(record(person("Outage Person")), set(SLOTS))


def test_an_unrecorded_request_degrades_it_never_answers_nothing_found(
    connector: DeedsConnector,
) -> None:
    """A cassette that answered an unrecorded request with an empty result would be
    manufacturing negative evidence out of a missing fixture."""
    with pytest.raises(CassetteMiss) as caught:
        connector.fetch(record(person("Unrecorded Stranger")), set(SLOTS))
    assert issubclass(CassetteMiss, ConnectorUnavailable)
    assert "no recorded interaction" in str(caught.value)


def test_with_no_endpoint_configured_no_socket_is_ever_opened(monkeypatch) -> None:
    """The reason CI cannot hit the network: the live transport is not constructed unless
    an operator named an endpoint."""
    monkeypatch.delenv(ENDPOINT_ENV, raising=False)
    bare = DeedsConnector()
    with pytest.raises(ConnectorUnavailable) as caught:
        bare.fetch(record(person("Frederick Osgood")), set(SLOTS))
    assert ENDPOINT_ENV in str(caught.value)
    assert bare.transport is None


def test_a_configured_endpoint_builds_the_live_transport_but_calls_nothing(
    monkeypatch,
) -> None:
    monkeypatch.setenv(ENDPOINT_ENV, "https://clerk.example.invalid/api")
    bare = DeedsConnector()
    transport = bare._transport()
    assert isinstance(transport, UrllibTransport)
    assert transport.base_url == "https://clerk.example.invalid/api"


def test_the_cassettes_replay_a_realistic_salesweb_payload() -> None:
    """The fixtures are recorded-shaped: a POST body in SalesWeb's own criteria vocabulary,
    and rows carrying the street number and name the parser joins into ``street_address``."""
    for file in sorted(CASSETTES.glob("*.json")):
        for interaction in json.loads(file.read_text(encoding="utf-8")):
            assert set(interaction) == {"request", "response"}
            request = interaction["request"]
            assert request["method"] == "POST"
            assert request["path"] == SEARCH_PATH
            data = request["body"]["data"]
            assert data["counties"] == ["990000"], "the county filter is server-side"
            assert [c["fieldName"] for c in data["criterias"]] != []
            assert "status" in interaction["response"]
            for row in _rows_of(interaction["response"]):
                assert "stName" in row, "the street the parser carries as street_address"
                assert "swisCd" in row and "swisCo" in row


def _rows_of(response: dict[str, Any]) -> list[dict[str, Any]]:
    payload = response.get("json") or {}
    service = payload.get("app", {}).get("data", {}).get("oServiceResponse", {})
    return service.get("salesWebList") or []


# --------------------------------------------------------------------------------------
# ADR-0029 — the street address travels with every transaction and entity-grantee row
# --------------------------------------------------------------------------------------


def test_the_street_address_travels_on_every_transaction_and_entity_grantee_payload(
    connector: DeedsConnector,
) -> None:
    """The clerk row carries one and the parser keeps it, as the source states it: number
    and name joined with one space, beside the municipality, county and parcel id."""
    tie = connector.fetch(record(person("Frederick Osgood")), {"regional_property_tie"})[
        "regional_property_tie"
    ]
    assert isinstance(tie, Found)
    streets = {row["street_address"] for row in tie.value["transactions"]}
    assert "118 JUNIPER MEADOW RD" in streets
    assert "COUNTY ROUTE 900C" in streets, "a name with no number is kept as the name alone"

    entity = connector.fetch(record(person("Dana Quill")), {"regional_property_tie"})[
        "regional_property_tie"
    ]
    assert isinstance(entity, Found)
    assert [row["street_address"] for row in entity.value["entity_grantees"]] == ["9 BROSS RD"]


@pytest.mark.parametrize(
    ("number", "name", "expected"),
    [("6", "WASHINGTON ST", "6 WASHINGTON ST"), ("", "COUNTY ROUTE 900C", "COUNTY ROUTE 900C")],
)
def test_the_street_line_is_joined_as_the_source_states_it(
    number: str, name: str, expected: str
) -> None:
    assert street_address({"stNmbr": number, "stName": name}) == expected


def test_a_row_with_no_street_at_all_carries_none() -> None:
    assert street_address({"stNmbr": "", "stName": None}) is None


# --------------------------------------------------------------------------------------
# The shared AC, through the real waterfall: provenance and the write path
# --------------------------------------------------------------------------------------


def build_store(*people: Person) -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HOUSEHOLD, "Deeds Household", people=list(people))
    return store


def run_pass(store: InMemoryStore, connector: DeedsConnector):
    return EnrichmentPass(
        store=store,
        config=AppConfig(),
        registered=registered(county_deeds=connector),
    ).run(store.snapshot(HOUSEHOLD))


def test_the_waterfall_writes_every_fact_through_the_store_apis(
    connector: DeedsConnector,
) -> None:
    store = build_store(person("Frederick Osgood"))
    report = run_pass(store, connector)

    assert report.fields_resolved == {
        "capacity_band": "CONFIRMED",
        "regional_property_tie": "CONFIRMED",
    }
    assert report.cost == 0, "free means zero marginal cost (Phase 2 H4)"

    snapshot = store.snapshot(HOUSEHOLD)
    for name in SLOTS:
        slot = snapshot.slot(name)
        assert slot is not None and slot.state is SlotState.CONFIRMED
        assert slot.resolved_by is ResolvedBy.deterministic
        assert slot.research_contributed is False

    assert len(store.facts_for(HOUSEHOLD)) == 2
    for fact in store.facts_for(HOUSEHOLD):
        assert fact.source_kind is SourceKind.enrichment
        assert fact.source_ref == "county_deeds"
        assert fact.created_by == "enrichment:county_deeds"
        assert set(fact.body) >= {"value", "source", "as_of", "confidence"}
        assert fact.date_status is DateStatus.dated
        assert fact.source_date is not None and fact.source_date.year in {2019, 2024}


def test_an_entity_only_household_records_the_row_and_resolves_no_slot(
    connector: DeedsConnector,
) -> None:
    store = build_store(person("Dana Quill"))
    report = run_pass(store, connector)

    assert report.fields_resolved == {}, "no slot resolves off an unresolved entity (I6)"
    snapshot = store.snapshot(HOUSEHOLD)
    assert snapshot.slot("regional_property_tie").state is SlotState.UNKNOWN

    (fact,) = store.facts_for(HOUSEHOLD)
    assert fact.body["value"]["entity_grantees"][0]["grantee_name_raw"] == "QUILL FAMILY TRUST"
    assert fact.body["value"]["entity_grantees"][0]["resolution"] == "not_attempted"


def test_a_lapsed_status_person_reaches_the_transfer_feed(connector: DeedsConnector) -> None:
    store = build_store(
        person("Frederick Osgood", status=PersonStatus.lapsed),
    )
    report = run_pass(store, connector)

    assert connector.transport.requests
    assert report.fields_resolved
    assert all(entry.outcome is FieldOutcome.resolved for entry in report.field_log)


def test_a_miss_from_this_source_leaves_the_slot_unknown_never_absent(
    connector: DeedsConnector,
) -> None:
    """H6's rail from the other side: an ``unestablished`` source's silence cannot resolve
    ABSENT even if config declared the feed complete (declaration is downgrade-only)."""
    store = build_store(person("Nobody Here"))
    report = run_pass(store, connector)

    assert report.fields_resolved == {}
    snapshot = store.snapshot(HOUSEHOLD)
    for name in SLOTS:
        assert snapshot.slot(name).state is SlotState.UNKNOWN
    assert store.facts_for(HOUSEHOLD) == []


def test_an_outage_degrades_the_fields_and_never_halts_the_pass(
    connector: DeedsConnector,
) -> None:
    store = build_store(person("Outage Person"))
    report = run_pass(store, connector)

    assert sorted(report.degraded) == sorted(SLOTS)
    assert report.fields_resolved == {}
    assert all(entry.outcome is FieldOutcome.degraded for entry in report.field_log)
    snapshot = store.snapshot(HOUSEHOLD)
    for name in SLOTS:
        assert snapshot.slot(name).state is SlotState.UNKNOWN


# --------------------------------------------------------------------------------------
# The SalesWeb wire itself (issue #84)
# --------------------------------------------------------------------------------------


def _salesweb(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "app": {
            "data": {
                "oServiceResponse": {
                    "status": "SUCCESS",
                    "fullLength": len(rows),
                    "salesWebList": rows,
                }
            }
        }
    }


class OneShotTransport:
    """Answers every POST with one canned payload, remembering the bodies it was sent."""

    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.bodies: list[dict[str, Any]] = []

    def post_json(self, path: str, body: dict[str, Any]) -> Any:
        self.bodies.append(body)
        return self.payload


def _row(**kwargs: Any) -> dict[str, Any]:
    base = {
        "saleTranNmbr": 2050599001,
        "saleDt": "2025-03-14T04:00:00Z[UTC]",
        "salePriceAmt": 1_200_000,
        "buyerFirstName": "Iris",
        "buyerLastName": "Thorne",
        "swisCd": "992800",
        "swisCo": "99",
        "printKey": "12.-1-1",
        "stNmbr": "5",
        "stName": "HIDDEN LANE",
    }
    base.update(kwargs)
    return base


def _tie(rows: list[dict[str, Any]], *, who: str = "Iris Thorne", **attrs: Any) -> Any:
    connector = DeedsConnector(transport=OneShotTransport(_salesweb(rows)))
    return connector.fetch(record(person(who), **attrs), {"regional_property_tie"})[
        "regional_property_tie"
    ]


def test_a_swis_code_becomes_a_municipality_name(connector: DeedsConnector) -> None:
    tie = _tie([_row(swisCd="992205")])
    assert isinstance(tie, Found)
    assert tie.value["municipalities"] == ["Coopersfield"]


def test_an_unmapped_swis_code_contributes_no_place_name_rather_than_a_guess() -> None:
    tie = _tie([_row(swisCd="999999")])
    assert isinstance(tie, Found)
    assert tie.value["municipalities"] == [], "no name is better than an invented one"
    assert tie.value["counties"] == ["Larkspur"], "the county still comes from swisCo"


def test_an_empty_buyer_first_name_is_the_feed_calling_the_buyer_an_organisation() -> None:
    """ "Bee Meadows Farm" trips no legal-form token; the empty first name is the signal."""
    tie = _tie([_row(buyerFirstName="", buyerLastName="BEE MEADOWS FARM")])
    assert isinstance(tie, Found)
    assert tie.value["tie"] == "unresolved_entity_grantee"
    assert tie.confidence < CONFIDENT_HIT


def test_an_oddly_split_entity_name_is_still_caught_by_the_lexicon() -> None:
    """SalesWeb can split names like this — the first name is not always empty."""
    tie = _tie([_row(buyerFirstName="REVOCABLE TRUST", buyerLastName="THE EXAMPLEWOOD FAMILY")])
    assert isinstance(tie, Found)
    assert tie.value["tie"] == "unresolved_entity_grantee"


def test_a_parcel_anchor_is_asked_for_by_tax_map_id() -> None:
    transport = OneShotTransport(_salesweb([]))
    DeedsConnector(transport=transport).fetch(
        record(person("Iris Thorne"), parcel_ids=["204.-2-19"]), {"regional_property_tie"}
    )
    criteria = [body["data"]["criterias"][0] for body in transport.bodies]
    assert criteria == [
        {"fieldName": "buyer", "value": "Thorne"},
        {"fieldName": "taxMapId", "operator": "BEGIN_WITH", "value": "204.-2-19"},
    ]


def test_no_date_range_is_sent_because_the_question_has_no_window() -> None:
    transport = OneShotTransport(_salesweb([]))
    DeedsConnector(transport=transport).fetch(record(person("Iris Thorne")), {"capacity_band"})
    [body] = transport.bodies
    assert [c["fieldName"] for c in body["data"]["criterias"]] == ["buyer"]


@pytest.mark.parametrize(
    "payload",
    ["not-an-object", {}, {"app": {"data": {}}}, {"app": {"data": {"oServiceResponse": []}}}],
)
def test_a_response_that_lost_its_envelope_is_an_outage_not_an_empty_result(
    payload: Any,
) -> None:
    """Defaulting a missing level to {} would turn a feed that did not answer into a clean
    "owns nothing here" — the manufactured silence F3.7 forbids."""
    connector = DeedsConnector(transport=OneShotTransport(payload))
    with pytest.raises(ConnectorUnavailable):
        connector.fetch(record(person("Iris Thorne")), {"regional_property_tie"})


def test_a_declared_failure_status_is_an_outage() -> None:
    payload = {"app": {"data": {"oServiceResponse": {"status": "FAILURE"}}}}
    connector = DeedsConnector(transport=OneShotTransport(payload))
    with pytest.raises(ConnectorUnavailable, match="status FAILURE"):
        connector.fetch(record(person("Iris Thorne")), {"regional_property_tie"})


def test_the_sale_date_survives_salesweb_s_joda_style_zone_suffix() -> None:
    tie = _tie([_row()])
    assert isinstance(tie, Found)
    assert tie.as_of is not None and tie.as_of.date().isoformat() == "2025-03-14"


def test_a_numeric_transaction_number_becomes_a_string_id() -> None:
    """The live feed returns saleTranNmbr as a number; an id is a string everywhere else."""
    tie = _tie([_row(saleTranNmbr=2050599001)])
    assert isinstance(tie, Found)
    assert tie.value["transactions"][0]["instrument_id"] == "2050599001"
