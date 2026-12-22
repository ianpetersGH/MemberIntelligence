from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from mip_contracts.config import TerritorialConfig
from mip_contracts.enums import SlotState, SourceKind
from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.ingest import DateRange, TerritorialDeedRecord
from mip_contracts.testing import InMemoryStore
from mip_ingest.feeds import (
    CassetteTransport,
    DeedFeedAdapter,
    ParcelFeedAdapter,
    TerritorialIngest,
)
from mip_ingest.feeds.deeds import PAGE_SIZE, SEARCH_PATH
from mip_ingest.feeds.parcel import NYS_PARCEL_QUERY_URL
from mip_ingest.vault import Vault

WINDOW = DateRange(start=date(2026, 1, 1), end=date(2026, 1, 31))
NOW = datetime(2026, 2, 1, tzinfo=UTC)
BASE_URL = "https://county.test"
STREET = "77 Summit Ridge Road"


class FeedTransport:
    """A deterministic two-feed transport; any other request is an outage.

    Deeds arrive over POST (SalesWeb) and parcels over GET (the NYS ArcGIS service), so
    this double implements both halves of the seam.
    """

    def __init__(self, deeds: list[dict[str, Any]], parcels: list[dict[str, Any]]) -> None:
        self.deeds = deeds
        self.parcels = parcels
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post_json(self, url: str, body: dict[str, Any]) -> Any:
        self.calls.append((url, dict(body)))
        if url == f"{BASE_URL}{SEARCH_PATH}":
            return salesweb_page(self.deeds)
        raise ConnectorUnavailable(f"unrecorded test request: {url}")

    def get_json(self, url: str, params: dict[str, str]) -> Any:
        self.calls.append((url, dict(params)))
        if url == NYS_PARCEL_QUERY_URL:
            return {"features": self.parcels}
        raise ConnectorUnavailable(f"unrecorded test request: {url}")


def salesweb_page(rows: list[dict[str, Any]], *, full_length: int | None = None) -> dict[str, Any]:
    """SalesWeb's real response envelope, as read off the live application."""
    return {
        "status": "success",
        "app": {
            "data": {
                "oServiceResponse": {
                    "status": "SUCCESS",
                    "fullLength": len(rows) if full_length is None else full_length,
                    "salesWebList": rows,
                }
            }
        },
    }


def _deed(
    *,
    first: str = "Jane",
    last: str = "Example",
    amount: int = 1_500_000,
    swis: str = "992800",
    parcel: str = "P-1",
    transaction: str = "2050516040",
) -> dict[str, Any]:
    """One SalesWeb row, in the wire shape and with the wire's own field names.

    ``stNmbr``/``stName`` are on every real row and are what ``parse`` joins into
    ``property_address`` (ADR-0029) — they are here so the address assertions have a real
    street to find on every written surface.
    """
    number, street = STREET.split(" ", 1)
    return {
        "saleTranNmbr": transaction,
        "saleDt": "2026-01-12T05:00:00Z[UTC]",
        "salePriceAmt": amount,
        "buyerFirstName": first,
        "buyerLastName": last,
        "sellerFirstName": "Prior",
        "sellerLastName": "Owner",
        "swisCd": swis,
        "swisCo": "99",
        "printKey": parcel,
        "stNmbr": number,
        "stName": street,
        "bookNmbr": 2026,
        "pageNmbr": 118,
    }


def _parcel(*, mailing: str = STREET, street: str = STREET) -> dict[str, Any]:
    return {
        "attributes": {
            "PRINT_KEY": "P-1",
            "MUNI_NAME": "Alderbrook",
            "PRIMARY_OWNER": "Jane Example",
            "ROLL_YR": 2026,
            "LOC_STREET": street,
            "LOC_ZIP": "00041",
            "MAIL_ADDR": mailing,
            "MAIL_CITY": "Alderbrook" if mailing == street else "New York",
            "MAIL_STATE": "NY",
            "MAIL_ZIP": "00041" if mailing == street else "10021",
        },
        "geometry": {"x": -100.25, "y": 40.31},
    }


def _run(
    tmp_path: Path,
    *,
    deeds: list[dict[str, Any]],
    parcels: list[dict[str, Any]],
    store: InMemoryStore | None = None,
    transport: Any | None = None,
) -> tuple[InMemoryStore, Any, Any]:
    store = store or InMemoryStore()
    transport = transport or FeedTransport(deeds, parcels)
    vault = Vault(tmp_path / "vault")
    config = TerritorialConfig()
    pipeline = TerritorialIngest(
        deeds=DeedFeedAdapter(
            vault=vault,
            config=config,
            transport=transport,
            base_url=BASE_URL,
            now=lambda: NOW,
        ),
        parcel_factory=lambda refs: ParcelFeedAdapter(
            vault=vault,
            parcel_refs=refs,
            transport=transport,
            now=lambda: NOW,
        ),
        config=config,
        now=lambda: NOW,
    )
    return store, pipeline.run(store, WINDOW), transport


def test_a_qualifying_person_named_deed_creates_a_household_with_unknown_slots_and_a_geo_anchor(
    tmp_path: Path,
) -> None:
    store, report, _ = _run(tmp_path, deeds=[_deed()], parcels=[_parcel()])

    assert report.rows == 1
    assert len(store.households) == len(store.people) == 1
    household = next(iter(store.households.values()))
    snapshot = store.snapshot(household.household_id)
    assert all(slot.state is SlotState.UNKNOWN for slot in snapshot.slots if slot.applicable)
    anchor = household.geo_anchors["territorial_property"]
    assert anchor["municipality"] == "Alderbrook"
    assert anchor["address_hash"] and anchor["latitude"] == 40.31
    assert anchor["property_address"] == STREET


def test_the_street_address_travels_on_the_staging_row_the_deed_fact_and_the_anchor(
    tmp_path: Path,
) -> None:
    """ADR-0029: the address is admissible everywhere, beside the join-key hash.

    The deed feed supplies the situs street; the assessment roll supplies the tax-mailing
    line. Both land on the staging row (what the detector and the digest render from), the
    street lands on the deed fact (what the dossier's territorial line renders from), and
    the hashes stay where entity resolution joins on them.
    """
    store, _, _ = _run(tmp_path, deeds=[_deed()], parcels=[_parcel(mailing="10 East 71st Street")])

    [staged] = store.territorial_deeds.values()
    assert staged.property_address == STREET
    assert staged.tax_mailing_address == "10 East 71st Street, New York, NY 10021"
    assert staged.property_address_hash and staged.tax_mailing_address_hash

    deed_fact = next(
        fact for fact in store.facts.values() if fact.category.startswith("territorial_deed:")
    )
    assert deed_fact.body["property_address"] == STREET
    assert deed_fact.body["property_address_hash"] == staged.property_address_hash

    second_home = next(
        fact for fact in store.facts.values() if fact.category == "second_home_owner"
    )
    assert second_home.body["property_address"] == STREET
    assert second_home.body["tax_mailing_address"] == "10 East 71st Street, New York, NY 10021"

    household = next(iter(store.households.values()))
    assert household.geo_anchors["territorial_property"]["property_address"] == STREET


def test_the_parcel_body_carries_both_address_lines_beside_their_hashes(tmp_path: Path) -> None:
    transport = FeedTransport([], [_parcel(mailing="10 East 71st Street")])
    adapter = ParcelFeedAdapter(
        vault=Vault(tmp_path / "vault"), parcel_refs=["P-1"], transport=transport, now=lambda: NOW
    )
    [row] = adapter.parse(adapter.pull(WINDOW))
    assert row.body["property_address"] == STREET
    assert row.body["tax_mailing_address"] == "10 East 71st Street, New York, NY 10021"
    assert row.body["property_address_hash"] and row.body["tax_mailing_address_hash"]
    assert row.body["second_home"] is True


def test_a_parcel_with_no_address_lines_carries_none_rather_than_an_empty_string(
    tmp_path: Path,
) -> None:
    parcel = _parcel()
    for key in ("LOC_STREET", "MAIL_ADDR", "MAIL_CITY", "MAIL_STATE", "MAIL_ZIP"):
        parcel["attributes"][key] = ""
    transport = FeedTransport([], [parcel])
    adapter = ParcelFeedAdapter(
        vault=Vault(tmp_path / "vault"), parcel_refs=["P-1"], transport=transport, now=lambda: NOW
    )
    [row] = adapter.parse(adapter.pull(WINDOW))
    assert row.body["property_address"] is None
    assert row.body["tax_mailing_address"] is None


def _staged_deed(**updates: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "deed_id": "deed-binding-complement",
        "source_id": "county_deeds_area",
        "instrument_ref": "INST-BIND",
        "grantee_name": "Jane Example",
        "grantee_kind": "person",
        "household_id": "hh-binding-complement",
        "person_id": "person-binding-complement",
        "fact_ref": "fact-binding-complement",
        "consideration_band": "1m_2m",
        "municipality": "Alderbrook",
        "recorded_on": date(2026, 1, 12),
        "parcel_ref": "P-BIND",
        "property_address": STREET,
        "tax_mailing_address": "10 East 71st Street, New York, NY 10021",
        "property_address_hash": "property-hash",
        "tax_mailing_address_hash": "mailing-hash",
        "vault_path": "vault/county_deeds_area/example.json",
        "ingested_at": NOW,
    }
    row.update(updates)
    return row


@pytest.mark.parametrize("missing", ["household_id", "person_id", "fact_ref"])
def test_a_person_deed_rejects_every_incomplete_binding_shape(missing: str) -> None:
    payload = _staged_deed(**{missing: None})
    with pytest.raises(ValidationError, match="person-named deed requires"):
        TerritorialDeedRecord.model_validate(payload)


@pytest.mark.parametrize("present", ["household_id", "person_id", "fact_ref"])
def test_an_entity_deed_rejects_every_bound_identity_shape(present: str) -> None:
    payload = _staged_deed(
        grantee_name="Hemlock Holdings LLC",
        grantee_kind="entity",
        household_id=None,
        person_id=None,
        fact_ref=None,
    )
    payload[present] = _staged_deed()[present]
    with pytest.raises(ValidationError, match="entity-named deed must not create or bind"):
        TerritorialDeedRecord.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        _staged_deed(),
        _staged_deed(
            grantee_name="Hemlock Holdings LLC",
            grantee_kind="entity",
            household_id=None,
            person_id=None,
            fact_ref=None,
        ),
    ],
)
def test_person_and_entity_deed_binding_complements_accept_only_their_legal_shape(
    payload: dict[str, Any],
) -> None:
    TerritorialDeedRecord.model_validate(payload)


def test_an_entity_grantee_lands_as_a_raw_deed_fact_and_creates_no_person(
    tmp_path: Path,
) -> None:
    # SalesWeb leaves the buyer's first name empty for an organisation: the entity
    # classification comes from the feed itself, not only from the lexicon.
    store, report, _ = _run(
        tmp_path,
        deeds=[_deed(first="", last="Hemlock Holdings LLC")],
        parcels=[_parcel()],
    )

    assert report.entity_grantees == 1
    assert not store.people and not store.households and not store.facts
    [raw_deed] = store.territorial_deeds.values()
    assert raw_deed.grantee_kind == "entity"
    assert raw_deed.grantee_name == "Hemlock Holdings LLC"
    assert raw_deed.instrument_ref == "2050516040"
    assert raw_deed.consideration_band == "1m_2m"
    assert raw_deed.parcel_ref == "P-1"
    assert raw_deed.property_address == STREET


@pytest.mark.parametrize(
    ("amount", "swis"),
    [
        (999_999, "992800"),  # Alderbrook, under the inlet threshold
        (2_000_000, "993000"),  # Pinehurst — a Larkspur County town, outside the catchment
    ],
)
def test_a_below_threshold_or_out_of_catchment_deed_is_ignored(
    tmp_path: Path, amount: int, swis: str
) -> None:
    store, report, _ = _run(
        tmp_path,
        deeds=[_deed(amount=amount, swis=swis)],
        parcels=[],
    )
    assert report.rows == 0 and report.ignored == 1
    assert not store.households and not store.people and not store.facts
    assert not store.territorial_deeds


def test_deed_ingest_needs_no_separate_permission_state(tmp_path: Path) -> None:
    store = InMemoryStore()
    store, report, transport = _run(
        tmp_path,
        deeds=[_deed()],
        parcels=[_parcel()],
        store=store,
    )

    assert store.households and store.people and store.facts
    assert store.territorial_deeds
    [_, (_, parcel_params)] = transport.calls
    assert parcel_params["where"] != "1=0"


def test_tax_mailing_mismatch_derives_second_home_confirmed_with_the_parcel_as_source(
    tmp_path: Path,
) -> None:
    store, _, _ = _run(
        tmp_path,
        deeds=[_deed()],
        parcels=[_parcel(mailing="10 East 71st Street")],
    )
    household = next(iter(store.households))
    slot = store.snapshot(household).slot("second_home_owner")
    assert slot.state is SlotState.CONFIRMED
    fact = store.facts[slot.fact_ref]
    assert fact.source_kind is SourceKind.enrichment
    assert fact.source_ref == "nys_parcel_area:P-1"


def test_reingesting_the_same_window_supersedes_and_never_duplicates(tmp_path: Path) -> None:
    store, _, _ = _run(
        tmp_path,
        deeds=[_deed()],
        parcels=[_parcel(mailing="10 East 71st Street")],
    )
    counts = (len(store.territorial_deeds), len(store.people), len(store.facts))
    _run(
        tmp_path,
        deeds=[_deed()],
        parcels=[_parcel(mailing="10 East 71st Street")],
        store=store,
    )
    assert (len(store.territorial_deeds), len(store.people), len(store.facts)) == counts

    # Same deed/window, changed assessor value: the live derivation is superseded, not
    # overwritten, while the staging identity and person remain stable.
    _run(
        tmp_path,
        deeds=[_deed()],
        parcels=[_parcel(mailing="200 Park Avenue")],
        store=store,
    )
    household = next(iter(store.households))
    history = [
        fact for fact in store.fact_history(household) if fact.category == "second_home_owner"
    ]
    assert len(history) == 2
    assert sum(fact.valid_to is None for fact in history) == 1
    assert len(store.territorial_deeds) == len(store.people) == 1


def test_an_unrecorded_transport_request_raises(tmp_path: Path) -> None:
    (tmp_path / "empty-cassette").mkdir()
    transport = CassetteTransport(tmp_path / "empty-cassette")
    with pytest.raises(ConnectorUnavailable, match="no cassette recorded"):
        transport.post_json(f"{BASE_URL}{SEARCH_PATH}", {"data": {}})


def test_area_pull_request_lines_are_pinned(tmp_path: Path) -> None:
    """What we ask SalesWeb for, in its own wire vocabulary.

    This is the test PR #28's lesson bought: the wire names are the vendor's, not the
    portal labels, so they are asserted literally rather than derived.
    """
    transport = CassetteTransport(Path(__file__).parent / "cassettes" / "territorial")
    _run(tmp_path, deeds=[], parcels=[], transport=transport)
    assert len(transport.calls) == 2
    deeds_call = transport.calls[0]
    assert deeds_call.startswith(f"POST {BASE_URL}{SEARCH_PATH} ")
    body = json.loads(deeds_call.split(" ", 2)[2])["data"]
    # SWIS codes, not names — including the three the Town of Brackett resolves into.
    assert body["munis"] == [
        "991200",
        "992200",
        "992202",
        "992205",
        "992280",
        "992800",
        "993400",
        "994800",
    ]
    assert body["criterias"] == [
        {"fieldName": "saleDateRange", "saleFromDt": "2026-01-01", "saleToDt": "2026-01-31"},
        {"fieldName": "salePriceRange", "rangeFrom": "1000000", "rangeTo": "999999999"},
    ]
    assert (body["offset"], body["limit"]) == (0, PAGE_SIZE)
    assert transport.calls[1].startswith(f"{NYS_PARCEL_QUERY_URL}?")
    assert "PRINT_KEY+IN+%28%27P-1%27%29" in transport.calls[1]
    # LOC_CITY is not a field on the layer, and ArcGIS rejects the whole query for one
    # unknown name — so its absence from the request line is the assertion that matters.
    assert "LOC_CITY" not in transport.calls[1]


# -- the SalesWeb wire itself -------------------------------------------------------------
#
# The tests above drive the whole territorial pipeline. These drive the adapter alone, and
# cover what changed when the feed stopped being a hypothetical clerk endpoint (issue #84).


class PagingTransport:
    """Serves a fixed row list in PAGE_SIZE slices, recording every request body."""

    def __init__(self, rows: list[dict[str, Any]], *, claimed_total: int | None = None) -> None:
        self.rows = rows
        self.claimed_total = len(rows) if claimed_total is None else claimed_total
        self.bodies: list[dict[str, Any]] = []

    def post_json(self, url: str, body: dict[str, Any]) -> Any:
        self.bodies.append(dict(body))
        offset = body["data"]["offset"]
        window = self.rows[offset : offset + body["data"]["limit"]]
        return salesweb_page(window, full_length=self.claimed_total)


def _adapter(tmp_path: Path, transport: Any) -> DeedFeedAdapter:
    return DeedFeedAdapter(
        vault=Vault(tmp_path / "vault"),
        config=TerritorialConfig(),
        transport=transport,
        base_url=BASE_URL,
        now=lambda: NOW,
    )


def test_a_result_set_larger_than_one_page_is_pulled_to_completion(tmp_path: Path) -> None:
    rows = [_deed(transaction=str(2050516000 + index)) for index in range(PAGE_SIZE + 7)]
    transport = PagingTransport(rows)
    batch = _adapter(tmp_path, transport).pull(WINDOW)

    assert batch.row_count == PAGE_SIZE + 7
    assert [body["data"]["offset"] for body in transport.bodies] == [0, PAGE_SIZE]


def test_paging_stops_on_an_empty_page_even_if_the_feed_overstates_its_total(
    tmp_path: Path,
) -> None:
    """A fullLength the rows never reach must not spin the pull forever."""
    transport = PagingTransport([_deed()], claimed_total=10_000)
    batch = _adapter(tmp_path, transport).pull(WINDOW)

    assert batch.row_count == 1
    assert len(transport.bodies) == 2  # the first page, then the empty one that stops it


def test_a_declared_failure_is_an_outage_and_never_an_empty_result_set(tmp_path: Path) -> None:
    class FailingTransport:
        def post_json(self, url: str, body: dict[str, Any]) -> Any:
            return {"app": {"data": {"oServiceResponse": {"status": "FAILURE"}}}}

    with pytest.raises(ConnectorUnavailable, match="status FAILURE"):
        _adapter(tmp_path, FailingTransport()).pull(WINDOW)


@pytest.mark.parametrize(
    "envelope",
    ["not-an-object", {"app": {"data": {}}}, {"app": []}],
)
def test_an_unrecognisable_envelope_is_an_outage(tmp_path: Path, envelope: Any) -> None:
    class OddTransport:
        def post_json(self, url: str, body: dict[str, Any]) -> Any:
            return envelope

    with pytest.raises(ConnectorUnavailable):
        _adapter(tmp_path, OddTransport()).pull(WINDOW)


def test_no_endpoint_configured_raises_before_any_socket_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MIP_COUNTY_DEEDS_BASE_URL", raising=False)
    adapter = DeedFeedAdapter(vault=Vault(tmp_path / "vault"), config=TerritorialConfig())
    with pytest.raises(ConnectorUnavailable, match="MIP_COUNTY_DEEDS_BASE_URL"):
        adapter.pull(WINDOW)


def _parsed(tmp_path: Path, rows: list[dict[str, Any]]) -> list[Any]:
    adapter = _adapter(tmp_path, PagingTransport(rows))
    return adapter.parse(adapter.pull(WINDOW))


def test_a_coopersfield_transfer_is_named_from_its_own_swis_code(tmp_path: Path) -> None:
    """The whole reason the village codes are in the catchment.

    A Town of Brackett request returns rows stamped 992205; without that entry this
    transfer would have no municipality the catchment could vouch for.
    """
    [row] = _parsed(tmp_path, [_deed(swis="992205")])
    assert row.body["municipality"] == "Coopersfield"


def test_a_code_outside_the_catchment_is_dropped_even_when_the_feed_returns_it(
    tmp_path: Path,
) -> None:
    # Harrowgate (993000) was never asked for. If a widened query ever returns it, the
    # parse-time guard is what stops a neighbouring town being imported silently.
    assert _parsed(tmp_path, [_deed(swis="993000")]) == []


def test_the_recorded_date_survives_salesweb_s_joda_style_zone_suffix(tmp_path: Path) -> None:
    [row] = _parsed(tmp_path, [_deed()])
    assert row.body["recorded_on"] == "2026-01-12"
    assert row.observed_at == datetime(2026, 1, 12, tzinfo=UTC)


def test_an_unparseable_sale_date_leaves_the_row_undated_rather_than_dropping_it(
    tmp_path: Path,
) -> None:
    row_in = _deed()
    row_in["saleDt"] = "not-a-date"
    [row] = _parsed(tmp_path, [row_in])
    assert row.body["recorded_on"] is None and row.observed_at is None


def test_a_buyer_with_no_first_name_is_an_entity_on_the_feed_s_own_say_so(
    tmp_path: Path,
) -> None:
    # "Bee Meadows Farm" trips no legal-form token, so the lexicon alone would call it a
    # person. SalesWeb's empty first name is the stronger, typed signal.
    [row] = _parsed(tmp_path, [_deed(first="", last="Bee Meadows Farm")])
    assert row.body["grantee_kind"] == "entity"


def test_a_named_person_buyer_stays_a_person(tmp_path: Path) -> None:
    [row] = _parsed(tmp_path, [_deed(first="Antoine A.", last="Santoval")])
    assert row.body["grantee_kind"] == "person"
    assert row.body["grantee_name"] == "Antoine A. Santoval"


def test_the_street_survives_parse_and_the_dollar_figure_does_not(tmp_path: Path) -> None:
    """ADR-0029 and AC 2.2, asserted against the whole parsed row rather than a chosen field."""
    rows = _parsed(tmp_path, [_deed(amount=1_450_000)])
    written = json.dumps([row.model_dump(mode="json") for row in rows]).casefold()
    assert rows[0].body["property_address"] == STREET
    assert "1450000" not in written and "1_450_000" not in written
    assert rows[0].body["consideration_band"] == "1m_2m"


@pytest.mark.parametrize(
    ("number", "name", "expected"),
    [
        ("77", "Summit Ridge Road", "77 Summit Ridge Road"),
        ("", "County Route 900C", "County Route 900C"),
        (" 12 ", " Tanner St ", "12 Tanner St"),
        ("", "", None),
        (None, None, None),
    ],
)
def test_the_street_line_is_joined_as_the_source_states_it(
    tmp_path: Path, number: Any, name: Any, expected: str | None
) -> None:
    row_in = _deed()
    row_in["stNmbr"], row_in["stName"] = number, name
    [row] = _parsed(tmp_path, [row_in])
    assert row.body["property_address"] == expected
    assert row.body["municipality"] == "Alderbrook", "the municipality is never folded in"


def test_the_raw_pages_are_vaulted_before_anything_is_narrowed(tmp_path: Path) -> None:
    """Reprocessing is always possible from vault — including from what parse discards."""
    adapter = _adapter(tmp_path, PagingTransport([_deed()]))
    batch = adapter.pull(WINDOW)
    stored = (tmp_path / "vault").rglob("*")
    assert batch.vault_path
    assert any(path.is_file() for path in stored)


def test_the_situs_city_falls_back_to_the_municipality_the_layer_does_define(
    tmp_path: Path,
) -> None:
    """LOC_CITY was requested until it started failing the whole parcel query. The layer
    never defined it; MUNI_NAME is what carries the situs city, and parse already knew."""
    parcel = _parcel()
    parcel["attributes"].pop("LOC_CITY", None)
    store, report, _ = _run(tmp_path, deeds=[_deed()], parcels=[parcel])

    assert report.rows == 1
    household = next(iter(store.households.values()))
    assert household.geo_anchors["territorial_property"]["municipality"] == "Alderbrook"


@pytest.mark.parametrize("backfill", [False, True], ids=["normal-ingest", "address-backfill"])
def test_parcel_requests_are_bounded_and_cover_each_key_once(
    tmp_path: Path, backfill: bool
) -> None:
    import re
    from collections import Counter
    from urllib.parse import urlencode

    from mip_ingest.feeds import backfill_addresses

    refs = [f"193.00-1-{index:03d}.000" for index in range(101)]
    # A repeated parcel across different deeds must only be requested once.
    deeds = [
        _deed(parcel=ref, transaction=str(index)) for index, ref in enumerate([*refs, refs[0]])
    ]

    class RecordingTransport(FeedTransport):
        def get_json(self, url: str, params: dict[str, str]) -> Any:
            self.calls.append((url, dict(params)))
            requested = re.findall(r"'([^']*)'", params["where"])
            return {
                "features": [
                    {
                        **_parcel(mailing="10 East 71st Street"),
                        "attributes": {
                            **_parcel(mailing="10 East 71st Street")["attributes"],
                            "PRINT_KEY": ref,
                        },
                    }
                    for ref in requested
                ]
            }

    transport = RecordingTransport(deeds, [])
    store, report, _ = _run(tmp_path, deeds=deeds, parcels=[], transport=transport)
    assert report.rows == len(deeds)
    if backfill:
        for deed_id, row in list(store.territorial_deeds.items()):
            store.territorial_deeds[deed_id] = row.model_copy(
                update={"property_address": None, "tax_mailing_address": None}
            )
        transport.calls.clear()
        vault = Vault(tmp_path / "vault")
        result = backfill_addresses(
            store,
            vault,
            parcel_factory=lambda keys: ParcelFeedAdapter(
                vault=vault, parcel_refs=keys, transport=transport, now=lambda: NOW
            ),
        )
        assert result.parcels_pulled == len(refs)
        assert result.filled == len(deeds)

    requests = [(url, params) for url, params in transport.calls if url == NYS_PARCEL_QUERY_URL]
    assert requests
    assert all(len(url + "?" + urlencode(params)) < 2000 for url, params in requests)
    requested = [ref for _, params in requests for ref in re.findall(r"'([^']*)'", params["where"])]
    assert Counter(requested) == Counter(refs)
    assert all(row.tax_mailing_address for row in store.territorial_deeds.values())
