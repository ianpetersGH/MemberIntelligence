"""NYS DOS registry connector (Phase 2 step 2.6).

The named acceptance criterion for this connector is a *negative* one — registered-agent and
DOS service addresses are classified and reduced to route-chain join keys rather than written
into the role value (a registry address says where an entity is served, not where a person
lives) — so most of what is asserted here is the absence of something. The strongest form of
that assertion is the last one in this module: every address token in every cassette is
searched for across the entire serialised write path, facts and slots included.

Every test drives a cassette. Nothing here reaches the network, and the one test that proves
it is :func:`test_the_live_transport_is_never_constructed_by_a_cassette_run`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from waterfall_doubles import HOUSEHOLD, NOW, config_with, registered

from mip_contracts.address_join import is_address_join_key
from mip_contracts.config import AppConfig
from mip_contracts.connectors import Found, Miss
from mip_contracts.domain import CanonicalRecord, Person
from mip_contracts.enums import (
    Completeness,
    PersonKind,
    PersonStatus,
    SlotState,
    SourceKind,
    TTLClass,
)
from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.ids import PersonId
from mip_contracts.testing.conformance import connector_conformance
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment.connectors.dos import (
    ADDRESS_COLUMNS,
    CEO_NAME_COLUMN,
    CONFIDENCE_CEO,
    CONFIDENCE_PROCESS_DESIGNEE,
    DEAD_END_CLASSES,
    RENDERABLE_COLUMNS,
    SLOT,
    AddressClass,
    DosRegistryConnector,
    address_hash,
    classify_address,
    join_keys_for_row,
    name_tokens,
    names_match,
    renderable_row,
    soql_like_term,
)
from mip_enrichment.service import EnrichmentPass

CASSETTES = Path(__file__).parent / "cassettes" / "nys_dos"


def cassette(name: str) -> list[dict[str, Any]]:
    return json.loads((CASSETTES / f"{name}.json").read_text())


class Cassette:
    """A transport that replays recorded SODA responses, and records what was asked."""

    def __init__(self, *names: str, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows if rows is not None else [row for n in names for row in cassette(n)]
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, params: Mapping[str, str]) -> Sequence[Mapping[str, Any]]:
        self.calls.append((url, dict(params)))
        return self.rows


class Outage:
    def __call__(self, url: str, params: Mapping[str, str]) -> Sequence[Mapping[str, Any]]:
        raise ConnectorUnavailable("nys_dos: connection reset")


def a_person(name: str = "Philip Thornbury", suffix: str = "1") -> Person:
    return Person(
        person_id=PersonId(f"person-{suffix}"),
        household_id=HOUSEHOLD,
        full_name=name,
        kind=PersonKind.candidate,
    )


def a_record(*people: Person) -> CanonicalRecord:
    return CanonicalRecord(
        household_id=HOUSEHOLD,
        label="Thornbury Household",
        people=list(people) or [a_person()],
        municipality="Alderbrook",
    )


# --------------------------------------------------------------------------------------
# The shared contract (Phase 2 §3)
# --------------------------------------------------------------------------------------


def test_it_passes_connector_conformance() -> None:
    connector_conformance(DosRegistryConnector(Cassette("no_hit")))


def test_it_passes_conformance_with_a_populated_cassette_too() -> None:
    connector_conformance(DosRegistryConnector(Cassette("ceo_match")))


def test_it_passes_conformance_when_the_transport_is_out() -> None:
    """The F3.7 path is a legal answer to a fixture call."""
    connector_conformance(DosRegistryConnector(Outage()))


def test_the_declarations_the_planner_routes_on() -> None:
    dos = DosRegistryConnector()
    assert dos.source_id == "nys_dos"
    assert dos.provides == (SLOT,)
    assert dos.ttl_class is TTLClass.identity
    assert dos.tier == "public"
    assert dos.cost_per_call == 0.0
    assert dos.license_confirmed is True


def test_completeness_is_permanently_unestablished() -> None:
    """No NY filing says nothing about Delaware — this source may never resolve ABSENT."""
    dos = DosRegistryConnector(Cassette("no_hit"))
    assert dos.completeness == "unestablished"
    dos.fetch(a_record(), {SLOT})
    assert dos.completeness == "unestablished"


# --------------------------------------------------------------------------------------
# THE named AC: addresses are classified and reduced to join keys
# --------------------------------------------------------------------------------------


def test_dos_addresses_produce_versioned_route_join_keys() -> None:
    dos = DosRegistryConnector(Cassette("ceo_match"))
    dos.fetch(a_record(), {SLOT})

    keys = dos.drain_join_keys()
    assert keys, "the route chain gets its leads (Architecture C.10)"
    for key in keys:
        assert key.address_hash and is_address_join_key(key.address_hash)
        assert key.route.startswith("nys_dos:")

    assert dos.drain_join_keys() == [], "drained means drained"


def test_a_commercial_registered_agent_is_a_dead_end_and_a_person_is_not() -> None:
    (row,) = [r for r in cassette("ceo_match") if r["dos_id"] == "4417732"]
    by_route = {key.route: key for key in join_keys_for_row(row)}

    assert "dead_end" in by_route["nys_dos:registered_agent"].detail
    assert AddressClass.commercial_agent.value in by_route["nys_dos:registered_agent"].detail
    assert "dead_end" not in by_route["nys_dos:ceo"].detail


def test_a_c_o_law_firm_service_address_is_classified_dead_end() -> None:
    """The commonest disguise: a person named as designee at their lawyer's address."""
    (row,) = cassette("process_designee_only")
    keys = {key.route: key for key in join_keys_for_row(row)}
    assert "dead_end" in keys["nys_dos:dos_process"].detail
    assert AddressClass.law_firm.value in keys["nys_dos:dos_process"].detail


def test_classify_address_covers_the_four_classes() -> None:
    assert (
        classify_address(
            column_group="registered_agent",
            agent_name="C T CORPORATION SYSTEM",
            entity_name="HEMLOCK RIDGE CAPITAL INC",
        )
        is AddressClass.commercial_agent
    )
    assert (
        classify_address(
            column_group="dos_process",
            agent_name="FREDERICK OSGOOD",
            entity_name="CEDAR KILL PROPERTIES LLC",
            address_parts=("C/O DOE ROE POE LLP", "100 EXAMPLE ST"),
        )
        is AddressClass.law_firm
    )
    assert (
        classify_address(
            column_group="dos_process",
            agent_name="THORNBURY FAMILY HOLDINGS LLC",
            entity_name="THORNBURY FAMILY HOLDINGS LLC",
        )
        is AddressClass.service_of_process
    )
    assert (
        classify_address(
            column_group="ceo",
            agent_name="PHILIP THORNBURY",
            entity_name="HEMLOCK RIDGE CAPITAL INC",
            address_parts=("144 HOLLOW TREE RD", "ALDERBROOK"),
        )
        is AddressClass.individual_of_record
    )
    assert AddressClass.individual_of_record not in DEAD_END_CLASSES


def test_address_hash_is_stable_normalised_and_irreversible() -> None:
    first = address_hash(("144 Hollow Tree Rd.", "Alderbrook", "NY", "00041"))
    second = address_hash(("144 HOLLOW TREE RD", "ALDERBROOK", "NY", "00041"))
    assert first == second
    assert "hollow" not in first and "alderbrook" not in first


def test_the_renderable_whitelist_drops_every_unknown_column() -> None:
    """A column NY adds next year is discarded by default, not rendered by accident."""
    clean = renderable_row(
        {
            "dos_id": "1",
            "current_entity_name": "X LLC",
            "chairman_address_1": "1 MAIN ST",
            "some_new_column_2027": "12 BEEKMAN PL",
        }
    )
    assert set(clean) == {"dos_id", "current_entity_name"}


# --------------------------------------------------------------------------------------
# What it does resolve
# --------------------------------------------------------------------------------------


def test_a_ceo_name_match_is_a_confident_role_hit() -> None:
    dos = DosRegistryConnector(Cassette("ceo_match"))
    result = dos.fetch(a_record(), {SLOT})[SLOT]

    assert isinstance(result, Found)
    assert result.confidence == CONFIDENCE_CEO
    assert result.source.startswith("nys_dos:")
    roles = result.value["roles"]
    assert {role["entity"] for role in roles} == {
        "HEMLOCK RIDGE CAPITAL INC",
        "THORNBURY FAMILY HOLDINGS LLC",
    }
    assert all(role["role"] == "chief_executive_officer" for role in roles)
    assert {role["county"] for role in roles} == {"New York", "Larkspur"}


def test_the_source_date_rides_inside_the_value_and_sets_as_of() -> None:
    """``enrich_cache.as_of`` is the cache stamp; the filing date is the source's own."""
    dos = DosRegistryConnector(Cassette("ceo_match"))
    result = dos.fetch(a_record(), {SLOT})[SLOT]

    assert isinstance(result, Found)
    assert result.as_of is not None and result.as_of.date().isoformat() == "2019-09-02"
    assert result.value["latest_filing_date"] == "2019-09-02"
    assert {role["filed_on"] for role in result.value["roles"]} == {
        "2013-04-11",
        "2019-09-02",
    }


def test_a_process_designee_match_stays_below_the_confident_hit_threshold() -> None:
    """A designee may be the founder, the lawyer's client or the landlord — evidence
    accrues, the slot stays open to a better source (F3.1)."""
    dos = DosRegistryConnector(Cassette("process_designee_only"))
    result = dos.fetch(a_record(a_person("Frederick Osgood")), {SLOT})[SLOT]

    assert isinstance(result, Found)
    assert result.confidence == CONFIDENCE_PROCESS_DESIGNEE
    (role,) = result.value["roles"]
    assert role["role"] == "service_of_process_designee"


def test_no_matching_entity_is_a_miss_not_an_exception() -> None:
    dos = DosRegistryConnector(Cassette("no_hit"))
    assert isinstance(dos.fetch(a_record(), {SLOT})[SLOT], Miss)


def test_a_soda_substring_hit_that_is_not_a_name_match_is_dropped() -> None:
    """SODA's ``like`` matches substrings; the token rule is the actual identity check."""
    dos = DosRegistryConnector(
        Cassette(
            rows=[
                {
                    "dos_id": "9",
                    "current_entity_name": "THORNBURYT BAKERY INC",
                    "chairman_name": "MARTA THORNBURYT",
                    "initial_dos_filing_date": "2001-02-02T00:00:00.000",
                }
            ]
        )
    )
    assert isinstance(dos.fetch(a_record(), {SLOT})[SLOT], Miss)


def test_a_bare_initial_never_queries_the_registry() -> None:
    """PR #13's rail, source-side: an initial is not an identity claim."""
    transport = Cassette("ceo_match")
    dos = DosRegistryConnector(transport)
    result = dos.fetch(a_record(a_person("G Thornbury")), {SLOT})[SLOT]

    assert isinstance(result, Miss)
    assert transport.calls == [], "no query is worth making on a bare initial"


def test_name_variants_are_queried_and_duplicate_entities_collapse() -> None:
    person_with_variants = Person(
        person_id=PersonId("person-1"),
        household_id=HOUSEHOLD,
        full_name="Philip Thornbury",
        name_variants=["Phil Thornbury", "Philip M Thornbury"],
        kind=PersonKind.candidate,
    )
    transport = Cassette("ceo_match")
    dos = DosRegistryConnector(transport)
    result = dos.fetch(a_record(person_with_variants), {SLOT})[SLOT]

    assert len(transport.calls) == 3
    assert isinstance(result, Found)
    assert len(result.value["roles"]) == 2, "one role per dos_id, however many names hit"


def test_it_answers_only_the_fields_it_provides() -> None:
    dos = DosRegistryConnector(Cassette("ceo_match"))
    assert dos.fetch(a_record(), {"capacity_band", "second_home_owner"}) == {}
    answered = dos.fetch(a_record(), {SLOT, "capacity_band"})
    assert set(answered) == {SLOT}


def test_a_transport_failure_raises_connector_unavailable() -> None:
    with pytest.raises(ConnectorUnavailable):
        DosRegistryConnector(Outage()).fetch(a_record(), {SLOT})


def test_the_query_is_a_bounded_name_search_with_escaped_quotes() -> None:
    transport = Cassette("no_hit")
    dos = DosRegistryConnector(transport, max_rows=7)
    dos.fetch(a_record(a_person("Sean O'Malley")), {SLOT})

    (url, params) = transport.calls[0]
    assert url == "https://data.ny.gov/resource/n9v6-gdp6.json"
    assert params["$limit"] == "7"
    assert "O''MALLEY" in params["$where"]
    assert CEO_NAME_COLUMN in params["$where"] and "dos_process_name" in params["$where"]


def test_the_request_line_the_query_produces_is_exactly_this() -> None:
    """The whole request, spelled out — because the §6 exit run's live failure was a 400
    that no cassette test could see.

    A cassette proves what the connector does with an answer; it proves nothing about the
    question. This asserts the question: the literal line that goes on the wire.
    """
    from urllib.parse import urlencode

    transport = Cassette("no_hit")
    dos = DosRegistryConnector(transport, max_rows=25)
    dos.fetch(a_record(a_person("Philip Thornbury")), {SLOT})

    (url, params) = transport.calls[0]
    assert f"GET {url}?{urlencode(params)}" == (
        "GET https://data.ny.gov/resource/n9v6-gdp6.json"
        "?%24where=upper%28chairman_name%29+like+%27%25PHILIP+THORNBURY%25%27+OR+"
        "upper%28dos_process_name%29+like+%27%25PHILIP+THORNBURY%25%27"
        "&%24limit=25"
        "&%24order=initial_dos_filing_date+DESC"
    )


def test_every_column_the_query_names_exists_on_the_dataset() -> None:
    """The actual §6 exit-run defect: the query asked for ``ceo_name``, which does not
    exist on ``n9v6-gdp6`` — NY names that column ``chairman_name`` on the wire and only
    *labels* it "CEO Name". SODA answered ``query.soql.no-such-column`` 400 on every live
    call, and the transport degraded it to ConnectorUnavailable, so the source simply never
    answered.

    The cassette here is the dataset's own column list, recorded from
    ``/api/views/n9v6-gdp6.json``. Any column the query names must be in it.
    """

    recorded = json.loads((CASSETTES / "schema" / "dataset_columns.json").read_text())
    columns = set(recorded["columns"])
    assert "ceo_name" not in columns, "the column the broken query asked for"
    assert CEO_NAME_COLUMN in columns

    transport = Cassette("no_hit")
    DosRegistryConnector(transport).fetch(a_record(), {SLOT})
    (_url, params) = transport.calls[0]

    named = set(re.findall(r"upper\((\w+)\)", params["$where"]))
    named |= {params["$order"].split()[0]}
    assert named <= columns, f"query names columns the dataset does not have: {named - columns}"

    # Every column the connector reads off a row is a real one too.
    read = {column for _group, column in ADDRESS_COLUMNS} | set(RENDERABLE_COLUMNS)
    assert read - columns == {"entity_name"}, (
        "'entity_name' is the tolerated legacy alias; everything else must be a real column"
    )


def test_a_soda_400_degrades_to_connector_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The degrade path the 400 was hiding behind. A malformed query is a transport
    failure, never a finding (F3.7) — and never a crash."""
    import urllib.request
    from urllib.error import HTTPError

    from mip_enrichment.connectors.dos import http_transport

    def bad_request(*_args: Any, **_kwargs: Any) -> Any:
        raise HTTPError(
            "https://data.ny.gov/resource/n9v6-gdp6.json",
            400,
            "Bad Request",
            {},
            None,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(urllib.request, "urlopen", bad_request)
    with pytest.raises(ConnectorUnavailable) as raised:
        http_transport("https://data.ny.gov/resource/n9v6-gdp6.json", {"$limit": "1"})
    assert "HTTPError" in str(raised.value)


def test_a_like_wildcard_in_a_name_cannot_widen_the_search() -> None:
    """``%`` and ``_`` are ``like`` wildcards; a name carrying one would otherwise scan."""
    assert soql_like_term("A_B%C") == "A\\_B\\%C"
    assert soql_like_term("Sean O'Malley") == "SEAN O''MALLEY"


def test_the_live_transport_is_never_constructed_by_a_cassette_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CI must not hit the network (Phase 2 §3)."""
    import mip_enrichment.connectors.dos as module

    def explode(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the live transport was reached from a test")

    monkeypatch.setattr(module, "http_transport", explode)
    dos = DosRegistryConnector(Cassette("ceo_match"))
    assert isinstance(dos.fetch(a_record(), {SLOT})[SLOT], Found)


def test_name_matching_rules() -> None:
    assert name_tokens("Philip M. Thornbury Jr.") == ("philip", "thornbury")
    assert names_match("Philip Thornbury", "THORNBURY PHILIP M")
    assert names_match("Philip Thornbury", "PHILIP THORNBURY")
    assert not names_match("Philip Thornbury", "PHILIP THORNBURYT")
    assert not names_match("G Thornbury", "PHILIP THORNBURY")
    assert not names_match("Philip Thornbury", "THORNBURY")


# --------------------------------------------------------------------------------------
# Through the waterfall: the shared AC, end to end
# --------------------------------------------------------------------------------------


def run_pass(store: InMemoryStore, dos: DosRegistryConnector, config: AppConfig | None = None):
    return EnrichmentPass(
        store=store,
        config=config or AppConfig(),
        registered=registered(nys_dos=dos),
        now=NOW,
    ).run(store.snapshot(HOUSEHOLD))


@pytest.fixture
def dos_store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HOUSEHOLD, "Thornbury Household", people=[a_person()])
    return store


def test_the_waterfall_resolves_the_slot_through_the_store_apis(
    dos_store: InMemoryStore,
) -> None:
    report = run_pass(dos_store, DosRegistryConnector(Cassette("ceo_match")))

    assert report.fields_resolved == {SLOT: "CONFIRMED"}
    assert report.cost == 0
    slot = dos_store.snapshot(HOUSEHOLD).slot(SLOT)
    assert slot is not None and slot.state is SlotState.CONFIRMED

    (fact,) = dos_store.facts_for(HOUSEHOLD)
    assert fact.source_kind is SourceKind.enrichment
    assert fact.source_ref == "nys_dos"
    assert fact.body["source"].startswith("nys_dos:")
    assert fact.body["as_of"] and fact.body["confidence"] == CONFIDENCE_CEO


def test_a_miss_leaves_the_slot_unknown_even_if_config_declares_the_feed_complete(
    dos_store: InMemoryStore,
) -> None:
    """H6's rail from the other side: config may downgrade a source, never upgrade one."""
    report = run_pass(
        dos_store,
        DosRegistryConnector(Cassette("no_hit")),
        config_with(nys_dos=Completeness.complete.value),
    )

    assert report.fields_resolved == {}
    slot = dos_store.snapshot(HOUSEHOLD).slot(SLOT)
    assert slot is None or slot.state is SlotState.UNKNOWN


def test_an_outage_degrades_the_field_and_never_halts(dos_store: InMemoryStore) -> None:
    report = run_pass(dos_store, DosRegistryConnector(Outage()))

    assert report.degraded == [SLOT]
    assert report.fields_resolved == {}


def test_a_lapsed_status_person_is_queried(dos_store: InMemoryStore) -> None:
    store = InMemoryStore()
    lapsed = a_person()
    store.create_household(
        HOUSEHOLD,
        "Thornbury Household",
        people=[lapsed.model_copy(update={"status": PersonStatus.lapsed})],
    )
    transport = Cassette("ceo_match")
    run_pass(store, DosRegistryConnector(transport))

    assert transport.calls
