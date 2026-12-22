"""The IRS 990s connector, driven entirely by cassettes (Phase 2 step 2.5).

**Cassette provenance.** ``cassettes/irs990/`` keeps the response *shape* of ProPublica's
Nonprofit Explorer API. Every organization, person, identifier, address and amount in it is
invented. The Thornbury pair covers two cases at once: the search returns near-miss names
beside the exact match, and the foundation's care-of line is an advisory firm, not a person,
so the expected reading is "an eponymous foundation, no filed officer".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from waterfall_doubles import HOUSEHOLD, NOW, config_with, registered

from mip_contracts.config import AppConfig
from mip_contracts.domain import HouseholdSnapshot, Person
from mip_contracts.enums import (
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
from mip_contracts.testing.conformance import connector_conformance
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment.connectors.irs990 import (
    CONFIDENCE_BOARD_SEAT,
    CONFIDENCE_NAME_MATCH,
    TIE_BOARD_SEAT,
    TIE_NAME_MATCH,
    CassetteTransport,
    HttpTransport,
    Irs990Connector,
    asset_band,
    careof_names_person,
    org_name_matches,
    organization_address,
    split_name,
    state_of,
)
from mip_enrichment.service import EnrichmentPass

CASSETTES = Path(__file__).parent / "cassettes" / "irs990"

AFFILIATION = "club_or_membership_affiliation"
CAPACITY = "philanthropic_capacity"


# --------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------


class RaisingTransport:
    """An outage. The one thing a connector is allowed to raise (F3.7)."""

    def get_json(self, path: str, params: Any) -> dict[str, Any]:
        raise ConnectorUnavailable("propublica is down")


def connector(**kwargs: Any) -> Irs990Connector:
    return Irs990Connector(transport=CassetteTransport(CASSETTES), **kwargs)


def household(
    store: InMemoryStore,
    name: str,
    *,
    state: str | None = "NY",
    status: PersonStatus = PersonStatus.active,
) -> HouseholdSnapshot:
    store.create_household(
        HOUSEHOLD,
        "990 Household",
        people=[
            Person(
                person_id=PersonId("person-990"),
                household_id=HOUSEHOLD,
                full_name=name,
                kind=PersonKind.candidate,
                status=status,
            )
        ],
    )
    snapshot = store.snapshot(HOUSEHOLD)
    attributes = {"municipality": "Alderbrook"}
    if state:
        attributes["state"] = state
    return snapshot.model_copy(update={"attributes": attributes})


def run(
    store: InMemoryStore,
    snapshot: HouseholdSnapshot,
    conn: Any,
    *,
    config: AppConfig | None = None,
    now: Any = NOW,
):
    pass_ = EnrichmentPass(
        store=store,
        config=config or AppConfig(),
        registered=registered(irs_990=conn),
        now=now,
    )
    return pass_.run(snapshot)


def _fact_bodies(store: InMemoryStore) -> list[dict[str, Any]]:
    return [fact.body for fact in store.facts_for(HOUSEHOLD)]


def _ties(store: InMemoryStore) -> list[dict[str, Any]]:
    ties: list[dict[str, Any]] = []
    for body in _fact_bodies(store):
        value = body.get("value") or {}
        ties.extend(value.get("affiliations", []))
        ties.extend(value.get("ties", []))
    return ties


# --------------------------------------------------------------------------------------
# The shared AC: the conformance suite
# --------------------------------------------------------------------------------------


def test_the_connector_passes_the_conformance_suite() -> None:
    connector_conformance(connector())


def test_it_passes_conformance_with_the_live_transport_class_too() -> None:
    """The conformance household has no people, so no request is ever built — which is the
    point: a connector must be constructible in its production shape without a network."""
    connector_conformance(Irs990Connector())


def test_an_outage_is_a_legal_conformance_answer() -> None:
    connector_conformance(Irs990Connector(transport=RaisingTransport()))


def test_the_declarations_the_planner_routes_on() -> None:
    conn = connector()
    assert conn.source_id == "irs_990"
    assert conn.provides == (AFFILIATION, CAPACITY)
    assert conn.ttl_class is TTLClass.identity
    assert conn.tier == "public"
    assert conn.cost_per_call == 0.0


def test_completeness_is_permanently_unestablished() -> None:
    """990 coverage of a *person* is not complete, so this source has no door to ABSENT."""
    assert connector().completeness == "unestablished"


# --------------------------------------------------------------------------------------
# The named AC: org + role + source URL + filing year on every board-seat fact
# --------------------------------------------------------------------------------------


def test_every_board_seat_fact_carries_org_role_source_url_and_filing_year() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere")

    run(store, snapshot, connector())

    seats = [tie for tie in _ties(store) if tie["kind"] == TIE_BOARD_SEAT]
    assert seats, "the cassette household holds a filed principal-officer seat"
    for seat in seats:
        assert seat["organization"] == "Vandermere Family Foundation"
        assert seat["role"] == "principal_officer"
        assert seat["source_url"].startswith("https://projects.propublica.org/")
        assert seat["filing_year"] == 2024
        assert seat["role_basis"]
        # The money is dated to the filing the money came from, not to the latest filing.
        assert seat["assets_filing_year"] == 2023


def test_a_board_seat_resolves_both_slots_through_the_store_apis() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere")

    report = run(store, snapshot, connector())

    assert report.fields_resolved == {
        AFFILIATION: SlotState.CONFIRMED.value,
        CAPACITY: SlotState.CONFIRMED.value,
    }
    after = store.snapshot(HOUSEHOLD)
    for name in (AFFILIATION, CAPACITY):
        slot = after.slot(name)
        assert slot is not None and slot.state is SlotState.CONFIRMED
        assert slot.resolved_by is ResolvedBy.deterministic
        assert slot.research_contributed is False


def test_every_fact_carries_the_provenance_quartet_with_source_kind_enrichment() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere")

    run(store, snapshot, connector())

    facts = store.facts_for(HOUSEHOLD)
    assert facts
    for fact in facts:
        assert fact.source_kind is SourceKind.enrichment
        assert fact.source_ref == "irs_990"
        assert set(fact.body) >= {"value", "source", "as_of", "confidence"}
        assert fact.body["source"]
        assert fact.body["as_of"]
        assert fact.confidence == pytest.approx(CONFIDENCE_BOARD_SEAT)
        assert fact.source_date is not None, "a filed 990 is a dated source (F3.18)"


def test_the_filing_period_end_is_the_source_date_not_the_fetch_date() -> None:
    """Two different filings, two different dates, neither of them the fetch date.

    The affiliation is dated to the latest filing on record (2024); the capacity band is
    dated to the latest filing ProPublica holds *figures* for (2023). ``enrich_cache.as_of``
    is the 2026-07-30 cache stamp and appears on neither.
    """
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere")

    run(store, snapshot, connector())

    dates = {fact.category: fact.source_date.isoformat() for fact in store.facts_for(HOUSEHOLD)}
    assert dates == {AFFILIATION: "2024-12-31", CAPACITY: "2023-12-31"}


def test_the_capacity_band_comes_from_the_filed_total_assets() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere")

    run(store, snapshot, connector())

    bands = {
        body["value"]["band"] for body in _fact_bodies(store) if "band" in (body.get("value") or {})
    }
    assert bands == {"1m_10m"}


# --------------------------------------------------------------------------------------
# The fuzzy-search rail: a namesake is not a household
# --------------------------------------------------------------------------------------


def test_a_fuzzy_near_miss_is_never_looked_up_let_alone_recorded() -> None:
    """``q=Thornbury`` returns *Thornton* and *Thornberry*. Neither is this family."""
    store = InMemoryStore()
    snapshot = household(store, "Phil Thornbury")
    conn = connector()

    run(store, snapshot, conn)

    assert conn.transport.calls == [
        "/search.json?q=THORNBURY",
        "/organizations/820000791.json",
    ], "only exact surname-token matches earn an organisation lookup (bounded fan-out)"
    names = {tie["organization"] for tie in _ties(store)}
    assert names == {"Thornbury Family Foundation"}


def test_an_advisory_firm_care_of_is_not_a_board_seat() -> None:
    """The fictional Thornbury Family Foundation files care-of an advisory company, not a person."""
    store = InMemoryStore()
    snapshot = household(store, "Phil Thornbury")

    run(store, snapshot, connector())

    kinds = {tie["kind"] for tie in _ties(store)}
    assert kinds == {TIE_NAME_MATCH}


def test_a_name_match_alone_records_evidence_but_leaves_the_slot_open() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Phil Thornbury")

    report = run(store, snapshot, connector())

    assert report.fields_resolved == {}, "a namesake does not resolve a slot (F3.1)"
    assert store.facts_for(HOUSEHOLD), "the evidence is still recorded"
    for fact in store.facts_for(HOUSEHOLD):
        assert fact.confidence == pytest.approx(CONFIDENCE_NAME_MATCH)
    after = store.snapshot(HOUSEHOLD)
    assert after.slot(AFFILIATION).state is SlotState.UNKNOWN


def test_an_out_of_state_namesake_is_not_tied_to_the_household() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Phil Thornbury", state="VT")

    report = run(store, snapshot, connector())

    assert report.fields_resolved == {}
    assert store.facts_for(HOUSEHOLD) == []


def test_without_a_declared_state_a_name_match_alone_binds_to_nobody() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Phil Thornbury", state=None)

    run(store, snapshot, connector())

    assert store.facts_for(HOUSEHOLD) == []


def test_a_board_seat_needs_no_state_agreement() -> None:
    """A filed care-of naming the person *is* the identification; geography adds nothing."""
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere", state=None)

    report = run(store, snapshot, connector())

    assert report.fields_resolved[AFFILIATION] == SlotState.CONFIRMED.value


# --------------------------------------------------------------------------------------
# Silence, outage, and the ABSENT rail
# --------------------------------------------------------------------------------------


def test_no_match_is_a_miss_and_a_miss_is_never_absent() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Nell Nobodyhere")

    report = run(store, snapshot, connector())

    assert report.fields_resolved == {}
    assert store.facts_for(HOUSEHOLD) == []
    assert store.snapshot(HOUSEHOLD).slot(AFFILIATION).state is SlotState.UNKNOWN


def test_config_cannot_promote_this_source_into_establishing_absence() -> None:
    """H6's rail from the other side: the operator may declare ``irs_990`` complete in
    config all day; the connector's own constant is what the ABSENT door needs (Functional
    §4), and it is ``unestablished`` forever."""
    store = InMemoryStore()
    snapshot = household(store, "Nell Nobodyhere")

    report = run(store, snapshot, connector(), config=config_with(irs_990="complete"))

    assert report.fields_resolved == {}
    assert store.snapshot(HOUSEHOLD).slot(AFFILIATION).state is SlotState.UNKNOWN


def test_an_undated_organisation_yields_no_tie_at_all() -> None:
    """No filing means no year and no filed URL. Undated evidence is not recorded (F3.18)."""
    store = InMemoryStore()
    snapshot = household(store, "Albert R Quimblesworth")

    run(store, snapshot, connector())

    assert store.facts_for(HOUSEHOLD) == []


def test_a_transport_outage_degrades_the_fields_and_writes_nothing() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere")

    report = run(store, snapshot, Irs990Connector(transport=RaisingTransport()))

    assert sorted(report.degraded) == [AFFILIATION, CAPACITY]
    assert report.fields_resolved == {}
    assert store.facts_for(HOUSEHOLD) == []
    assert store.snapshot(HOUSEHOLD).slot(CAPACITY).state is SlotState.UNKNOWN
    assert all(entry.outcome is FieldOutcome.degraded for entry in report.field_log), (
        "an outage is degraded, never a miss and never a zero (F3.7)"
    )


def test_an_unrecorded_request_is_an_outage_not_an_answer() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Someone Unrecorded")

    report = run(store, snapshot, connector())

    assert sorted(report.degraded) == [AFFILIATION, CAPACITY]


# --------------------------------------------------------------------------------------
# Person status, caching, and what never travels
# --------------------------------------------------------------------------------------


def test_a_lapsed_status_person_reaches_the_api() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere", status=PersonStatus.lapsed)
    conn = connector()

    run(store, snapshot, conn)

    assert conn.transport.calls
    assert store.facts_for(HOUSEHOLD)


def test_inside_its_ttl_the_answer_is_not_refetched() -> None:
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere")
    first = connector()
    run(store, snapshot, first)
    assert first.transport.calls

    second = connector()
    report = run(store, snapshot, second)

    assert second.transport.calls == [], "identity TTL is ~12 months (F3.2)"
    assert sorted(report.cache_hits) == [AFFILIATION, CAPACITY]


def test_the_organization_address_reaches_the_fact_and_no_mission_category_does() -> None:
    """ADR-0029 plus `12` §2 rule 2: the BMF row carries an address, a zipcode and an NTEE
    category. The address lands on the tie as one line; the mission category has nowhere
    to land here."""
    store = InMemoryStore()
    snapshot = household(store, "Margaret T Vandermere")

    run(store, snapshot, connector())

    addresses = {tie.get("organization_address") for tie in _ties(store)}
    assert "2117 PINE STREET, Alderbrook, NY 00041-0000" in addresses

    import json as _json

    blob = _json.dumps(_fact_bodies(store)).upper()
    for banned in ("NTEE", "ACTIVITY_CODES"):
        assert banned not in blob


@pytest.mark.parametrize(
    ("organization", "expected"),
    [
        (
            {"address": "PO BOX 100", "city": "Albany", "state": "NY", "zipcode": "12201-0100"},
            "PO BOX 100, Albany, NY 12201-0100",
        ),
        ({"city": "Albany", "state": "NY"}, "Albany, NY"),
        ({"address": "", "city": None, "state": "", "zipcode": None}, None),
    ],
)
def test_the_organization_address_is_one_line_with_blank_parts_omitted(
    organization: dict[str, str | None], expected: str | None
) -> None:
    assert organization_address(organization) == expected


def test_the_connector_holds_no_store_and_writes_nothing_itself() -> None:
    """Architecture C.2: a connector returns values; ``enrichment`` decides what they mean."""
    conn = connector()
    assert not hasattr(conn, "store")
    for method in ("append", "resolve", "write_enrich_cache"):
        assert not hasattr(conn, method)


# --------------------------------------------------------------------------------------
# The name and banding helpers, directly
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("full_name", "expected"),
    [
        ("Margaret T Vandermere", ("MARGARET", "VANDERMERE")),
        ("Phil Thornbury Jr", ("PHIL", "THORNBURY")),
        ("Cher", ("", "CHER")),
        ("", ("", "")),
    ],
)
def test_split_name(full_name: str, expected: tuple[str, str]) -> None:
    assert split_name(full_name) == expected


@pytest.mark.parametrize(
    ("org", "matches"),
    [
        ("Thornbury Family Foundation", True),
        ("Thornton Association Of America", False),
        ("Thornberry Family Fund Inc", False),
        ("The Thornbury Trust", True),
        ("Thornburyer Fund", False),
    ],
)
def test_org_name_matches_on_whole_tokens_only(org: str, matches: bool) -> None:
    assert org_name_matches(org, "THORNBURY") is matches


@pytest.mark.parametrize(
    ("careof", "expected"),
    [
        ("% MARGARET T VANDERMERE", True),
        ("% M VANDERMERE", True),
        ("% VANDERMERE", False),
        ("% ARTHUR VANDERMERE", False),
        ("% C/O VANDERMERE FAMILY OFFICE LLC", False),
        ("% C/O THE EXAMPLE ADVISORY COMPANY", False),
        (None, False),
    ],
)
def test_careof_names_person(careof: str | None, expected: bool) -> None:
    assert careof_names_person(careof, "MARGARET", "VANDERMERE") is expected


@pytest.mark.parametrize(
    ("amount", "band"),
    [
        (0, "under_100k"),
        (99_999, "under_100k"),
        (250_000, "100k_1m"),
        (4_200_000, "1m_10m"),
        (80_000_000, "10m_100m"),
        (400_000_000, "100m_plus"),
        (None, None),
    ],
)
def test_asset_band(amount: int | None, band: str | None) -> None:
    assert asset_band(amount) == band


def test_state_reads_declared_attributes_only() -> None:
    from mip_contracts.domain import CanonicalRecord

    record = CanonicalRecord(
        household_id=HOUSEHOLD,
        label="x",
        municipality="Alderbrook",
        attributes={"municipality": "Alderbrook"},
    )
    assert state_of(record) is None
    assert state_of(record.model_copy(update={"attributes": {"state": "ny"}})) == "NY"


def test_the_live_transport_reaches_one_host_and_no_other() -> None:
    with pytest.raises(ConnectorUnavailable):
        HttpTransport(base="https://example.com/api").get_json("/search.json", {"q": "x"})
