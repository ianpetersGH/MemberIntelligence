"""SEC EDGAR connector (Phase 2 step 2.3) — including H6's first production mechanism.

Every test here runs against :class:`CassetteEdgarTransport` over the static fixtures in
``tests/cassettes/edgar``. Those fixtures are **authored** in EDGAR's response shape, not
scraped: the people and issuers in them are invented, because a test suite that shipped
real filings about real named individuals would be a compliance surface, not a fixture.
Nothing in this module can reach the network — the live transport is exercised only for
its refusal to send without a contact ``User-Agent``.

The two named acceptance criteria for this step are
``test_completeness_is_declared_complete_for_its_coverage_class`` and the pair
``test_a_no_hit_resolves_absent_where_presence_was_likely`` /
``test_a_no_hit_without_a_presence_signal_stays_unknown``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from waterfall_doubles import NOW, registered

from mip_contracts.config import AppConfig, FeedCompleteness
from mip_contracts.connectors import Found, Miss
from mip_contracts.domain import CanonicalRecord, HouseholdSnapshot, Person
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
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.testing.conformance import connector_conformance
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment.connectors.edgar import (
    EFTS_SEARCH_URL,
    INSIDER_FORMS,
    SLOT_EXEC,
    SLOT_LIQUIDITY,
    CassetteEdgarTransport,
    EdgarConnector,
    HttpxEdgarTransport,
    cassette_name,
    checkable_names,
    name_tokens,
    parse_hits,
    presence_likely,
)
from mip_enrichment.service import EnrichmentPass, declared_completeness

CASSETTES = Path(__file__).parent / "cassettes" / "edgar"

#: The step 2.3 config row: EDGAR is complete for its coverage class.
EDGAR_COMPLETE = AppConfig(
    feed_completeness=[FeedCompleteness(source_id="sec_edgar", completeness=Completeness.complete)]
)


# --------------------------------------------------------------------------------------
# Scaffolding
# --------------------------------------------------------------------------------------


class CountingTransport:
    """A cassette transport that remembers what it was asked — the cache/TTL probe."""

    def __init__(self) -> None:
        self.inner = CassetteEdgarTransport(CASSETTES)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get_json(self, url: str, params: Any) -> Any:
        self.calls.append((url, dict(params)))
        return self.inner.get_json(url, params)


def connector(transport: Any = None) -> EdgarConnector:
    return EdgarConnector(transport=transport or CassetteEdgarTransport(CASSETTES))


def household_for(
    store: InMemoryStore,
    name: str,
    *,
    suffix: str = "1",
    status: PersonStatus = PersonStatus.active,
    attributes: dict[str, Any] | None = None,
) -> HouseholdSnapshot:
    household = HouseholdId(f"hh-{suffix}")
    store.create_household(
        household,
        name,
        people=[
            Person(
                person_id=PersonId(f"person-{suffix}"),
                household_id=household,
                full_name=name,
                kind=PersonKind.candidate,
                status=status,
            )
        ],
    )
    snapshot = store.snapshot(household)
    # ``InMemoryStore.snapshot`` returns no attributes; the record attributes an assembler
    # would have carried are supplied here, since presence-likelihood reads exactly them.
    return snapshot.model_copy(update={"attributes": dict(attributes or {})})


def run_pass(
    store: InMemoryStore,
    snapshot: HouseholdSnapshot,
    *,
    config: AppConfig = EDGAR_COMPLETE,
    transport: Any = None,
    now: datetime = NOW,
):
    edgar = connector(transport)
    pass_ = EnrichmentPass(
        store=store,
        config=config,
        registered=registered(sec_edgar=edgar),
        now=now,
    )
    return pass_.run(snapshot)


def outcome_for(report: Any, slot: str) -> FieldOutcome:
    entries = [row for row in report.field_log if row.field_name == slot]
    assert entries, f"no field-log row for {slot}"
    return entries[-1].outcome


@pytest.fixture
def store() -> InMemoryStore:
    return InMemoryStore()


# --------------------------------------------------------------------------------------
# The shared Phase 2 §3 acceptance criteria
# --------------------------------------------------------------------------------------


def test_the_connector_passes_the_conformance_suite() -> None:
    connector_conformance(connector())


def test_the_conformance_records_nameless_household_is_an_outage_not_an_absence() -> None:
    """The suite's own record has no people, and that must not read as "not in EDGAR".

    ``connector_conformance`` accepts :class:`ConnectorUnavailable` as a legal answer, so
    this asserts *which* answer is given: a check that could not be performed degrades
    (F3.7). If this ever became a MISS, the conformance household — and every record with
    an unusable name — would be quietly resolved ABSENT.
    """
    with pytest.raises(ConnectorUnavailable):
        connector().fetch(
            CanonicalRecord(household_id=HouseholdId("hh-x"), label="No People"),
            {SLOT_EXEC, SLOT_LIQUIDITY},
        )


def test_every_requested_field_is_answered_when_the_source_can_speak_to_it() -> None:
    """The conformance suite's totality rule, checked on a record it cannot construct."""
    edgar = connector()
    record = CanonicalRecord(
        household_id=HouseholdId("hh-okonjo"),
        label="Okonjo",
        people=[
            Person(
                person_id=PersonId("p1"),
                household_id=HouseholdId("hh-okonjo"),
                full_name="Margaret Okonjo",
                kind=PersonKind.candidate,
            )
        ],
    )
    results = edgar.fetch(record, {SLOT_EXEC, SLOT_LIQUIDITY})
    assert set(results) == {SLOT_EXEC, SLOT_LIQUIDITY}
    for result in results.values():
        assert isinstance(result, Found)
        assert result.source.startswith("https://www.sec.gov/")
        assert result.as_of is not None
        assert 0.0 <= result.confidence <= 1.0


def test_a_found_fact_carries_the_provenance_quartet_and_source_kind_enrichment(
    store: InMemoryStore,
) -> None:
    snapshot = household_for(store, "Margaret Okonjo")
    report = run_pass(store, snapshot)

    assert report.fields_resolved[SLOT_EXEC] == SlotState.CONFIRMED.value
    facts = [fact for fact in store.facts_for(snapshot.household_id) if fact.category == SLOT_EXEC]
    assert len(facts) == 1
    fact = facts[0]
    assert fact.source_kind is SourceKind.enrichment
    assert fact.source_ref == "sec_edgar"
    assert set(fact.body) >= {"value", "source", "as_of", "confidence"}
    assert fact.body["source"].startswith("https://www.sec.gov/")
    assert fact.body["value"]["issuers"] == ["Hudson Ridge Semiconductor Inc. (HRSC)"]
    assert fact.body["value"]["forms"] == ["3", "4"]
    assert fact.source_date is not None and fact.source_date.isoformat() == "2025-03-11"

    slot = store.snapshot(snapshot.household_id).slot(SLOT_EXEC)
    assert slot is not None
    assert slot.state is SlotState.CONFIRMED
    assert slot.resolved_by is ResolvedBy.deterministic


def test_a_form_144_resolves_a_liquidity_event(store: InMemoryStore) -> None:
    snapshot = household_for(store, "Margaret Okonjo")
    report = run_pass(store, snapshot)

    assert report.fields_resolved[SLOT_LIQUIDITY] == SlotState.CONFIRMED.value
    fact = next(
        fact for fact in store.facts_for(snapshot.household_id) if fact.category == SLOT_LIQUIDITY
    )
    assert fact.body["value"]["event"] == "affiliate_sale_notice"
    assert fact.body["value"]["issuer"] == "Hudson Ridge Semiconductor Inc. (HRSC)"
    assert fact.body["as_of"].startswith("2025-05-02")


def test_a_lapsed_status_person_is_handed_to_the_connector(store: InMemoryStore) -> None:
    snapshot = household_for(store, "Margaret Okonjo", status=PersonStatus.lapsed)
    transport = CountingTransport()
    report = run_pass(store, snapshot, transport=transport)

    assert transport.calls
    assert report.fields_resolved
    assert store.snapshot(snapshot.household_id).slot(SLOT_EXEC).state is SlotState.CONFIRMED


def test_a_cached_answer_is_not_refetched_inside_its_ttl(store: InMemoryStore) -> None:
    snapshot = household_for(store, "Margaret Okonjo")
    transport = CountingTransport()
    run_pass(store, snapshot, transport=transport)
    first = len(transport.calls)
    assert first == 2, "one insider search and one Form 144 search"

    # The same snapshot again — its slots are still the open ones the first pass started
    # from, so the waterfall has the same needs and the only thing that can keep it off
    # the wire is ``enrich_cache``.
    run_pass(store, snapshot, transport=transport)
    assert len(transport.calls) == first, "a field answered inside its TTL is not re-bought"


def test_the_connector_declares_the_identity_ttl_class() -> None:
    assert connector().ttl_class is TTLClass.identity


# --------------------------------------------------------------------------------------
# AC (named): completeness is declared complete for its coverage class
# --------------------------------------------------------------------------------------


def test_completeness_is_declared_complete_for_its_coverage_class() -> None:
    edgar = connector()
    assert edgar.completeness == "complete"
    assert edgar.completeness == edgar.completeness  # a constant, never a per-call verdict
    assert declared_completeness(EDGAR_COMPLETE, "sec_edgar", edgar) is Completeness.complete


def test_config_can_retract_absence_authority_but_a_connector_cannot_widen_it(
    store: InMemoryStore,
) -> None:
    """The ABSENT rail is config-first and downgrade-only (Phase 2 §3)."""
    edgar = connector()
    downgraded = AppConfig(
        feed_completeness=[
            FeedCompleteness(source_id="sec_edgar", completeness=Completeness.unestablished)
        ]
    )
    assert declared_completeness(downgraded, "sec_edgar", edgar) is Completeness.unestablished

    snapshot = household_for(
        store, "Priya Ramanathan", attributes={"public_company_affiliation": "Acme Corp"}
    )
    report = run_pass(store, snapshot, config=downgraded)
    assert SLOT_EXEC not in report.fields_resolved
    assert outcome_for(report, SLOT_EXEC) is FieldOutcome.unknown
    assert store.snapshot(snapshot.household_id).slot(SLOT_EXEC).state is SlotState.UNKNOWN


# --------------------------------------------------------------------------------------
# AC (named): ABSENT where presence was likely, UNKNOWN everywhere else (H6)
# --------------------------------------------------------------------------------------


def test_a_no_hit_resolves_absent_where_presence_was_likely(store: InMemoryStore) -> None:
    """H6's first production mechanism: negative evidence with a source behind it."""
    snapshot = household_for(
        store, "Priya Ramanathan", attributes={"public_company_affiliation": "Acme Corp"}
    )
    report = run_pass(store, snapshot)

    assert report.fields_resolved[SLOT_EXEC] == SlotState.ABSENT.value
    assert outcome_for(report, SLOT_EXEC) is FieldOutcome.absent
    slot = store.snapshot(snapshot.household_id).slot(SLOT_EXEC)
    assert slot.state is SlotState.ABSENT
    assert slot.resolved_by is ResolvedBy.deterministic

    fact = next(
        fact for fact in store.facts_for(snapshot.household_id) if fact.category == SLOT_EXEC
    )
    assert fact.source_kind is SourceKind.enrichment
    assert fact.body["checked_source"] == "sec_edgar"
    assert fact.body["completeness"] == Completeness.complete.value


def test_an_edgar_absence_cites_the_search_it_ran_and_the_day_it_ran_it(
    store: InMemoryStore,
) -> None:
    """The same provenance rail FEC gets, for free, because it lives in the service.

    An absence has no filing to link and no publication date, so the query is the source
    and the check is the date — both present, which is what a deterministic dossier line
    needs to clear the render gate.
    """
    snapshot = household_for(
        store, "Priya Ramanathan", attributes={"public_company_affiliation": "Acme Corp"}
    )
    run_pass(store, snapshot)

    fact = next(
        fact for fact in store.facts_for(snapshot.household_id) if fact.category == SLOT_EXEC
    )
    assert fact.source_url is not None
    assert fact.source_url.startswith("https://efts.sec.gov/LATEST/search-index?")
    assert "forms=3%2C4%2C5" in fact.source_url
    assert fact.body["checked_url"] == fact.source_url
    assert fact.source_date is not None
    assert fact.date_status is DateStatus.dated
    # EDGAR returns a MISS only where presence was likely, so the renderer is told so and
    # may read this absence as slightly negative (Functional §4).
    assert fact.body["presence_likely"] is True


def test_an_absent_liquidity_event_cites_the_form_144_search_not_the_insider_search(
    store: InMemoryStore,
) -> None:
    """Two searches, two citations: a line cites the query whose silence it reports."""
    snapshot = household_for(store, "Daniel Fairweather")
    run_pass(store, snapshot)

    fact = next(f for f in store.facts_for(snapshot.household_id) if f.category == SLOT_LIQUIDITY)
    assert fact.source_url is not None
    assert "forms=144" in fact.source_url
    assert fact.body["presence_likely"] is True


def test_a_no_hit_without_a_presence_signal_stays_unknown(store: InMemoryStore) -> None:
    """The other half of the AC, and the common case.

    EDGAR covers Section 16 insiders and affiliate sellers. Not being in it is the normal
    condition of the population, so silence about a household with no public-company
    signal establishes nothing — the slot stays UNKNOWN, completeness stays lower, and no
    negative fact is written about a private person.
    """
    snapshot = household_for(store, "Eleanor Vance")
    report = run_pass(store, snapshot)

    assert report.fields_resolved == {}
    assert outcome_for(report, SLOT_EXEC) is FieldOutcome.unknown
    assert outcome_for(report, SLOT_LIQUIDITY) is FieldOutcome.unknown
    snap = store.snapshot(snapshot.household_id)
    assert snap.slot(SLOT_EXEC).state is SlotState.UNKNOWN
    assert snap.slot(SLOT_LIQUIDITY).state is SlotState.UNKNOWN
    assert store.facts_for(snapshot.household_id) == [], "no fact, positive or negative"


def test_an_established_insider_with_no_form_144_resolves_liquidity_absent(
    store: InMemoryStore,
) -> None:
    """Presence-likelihood the connector establishes for itself, in the same pass.

    A Section 16 insider *is* the population Form 144 covers, so an empty 144 search on a
    confirmed insider is a real negative — while the identical empty search on anyone else
    stays UNKNOWN.
    """
    snapshot = household_for(store, "Daniel Fairweather")
    report = run_pass(store, snapshot)

    assert report.fields_resolved[SLOT_EXEC] == SlotState.CONFIRMED.value
    assert report.fields_resolved[SLOT_LIQUIDITY] == SlotState.ABSENT.value
    assert outcome_for(report, SLOT_LIQUIDITY) is FieldOutcome.absent


def test_a_liquidity_no_hit_on_a_non_insider_stays_unknown(store: InMemoryStore) -> None:
    snapshot = household_for(
        store, "Priya Ramanathan", attributes={"public_company_affiliation": "Acme Corp"}
    )
    report = run_pass(store, snapshot)

    assert report.fields_resolved[SLOT_EXEC] == SlotState.ABSENT.value
    assert SLOT_LIQUIDITY not in report.fields_resolved
    assert outcome_for(report, SLOT_LIQUIDITY) is FieldOutcome.unknown


def test_two_reporting_owners_answering_to_one_name_resolve_nothing(
    store: InMemoryStore,
) -> None:
    """Ambiguity writes nothing, in either direction (F3.12's discipline)."""
    snapshot = household_for(store, "John Smith", attributes={"public_company_affiliation": True})
    report = run_pass(store, snapshot)

    assert report.fields_resolved == {}
    assert outcome_for(report, SLOT_EXEC) is FieldOutcome.unknown
    assert store.facts_for(snapshot.household_id) == []


def test_a_record_with_no_checkable_name_degrades_rather_than_declaring_absence(
    store: InMemoryStore,
) -> None:
    household = HouseholdId("hh-nameless")
    store.create_household(
        household,
        "Vanderbilt",
        people=[
            Person(
                person_id=PersonId("person-nameless"),
                household_id=household,
                full_name="Vanderbilt",
                kind=PersonKind.candidate,
            )
        ],
    )
    snapshot = store.snapshot(household).model_copy(
        update={"attributes": {"public_company_affiliation": True}}
    )
    report = run_pass(store, snapshot)

    assert sorted(report.degraded) == sorted([SLOT_EXEC, SLOT_LIQUIDITY])
    assert outcome_for(report, SLOT_EXEC) is FieldOutcome.degraded
    assert store.snapshot(household).slot(SLOT_EXEC).state is SlotState.UNKNOWN


def test_a_missing_cassette_is_an_outage_never_an_absence(
    store: InMemoryStore, tmp_path: Path
) -> None:
    """The rule the whole cassette design turns on.

    An unrecorded query must not be indistinguishable from a query EDGAR answered with
    nothing — for a source whose silence can resolve ABSENT, a fixture gap would otherwise
    manufacture negative evidence.
    """
    snapshot = household_for(
        store, "Priya Ramanathan", attributes={"public_company_affiliation": True}
    )
    report = run_pass(store, snapshot, transport=CassetteEdgarTransport(tmp_path))

    assert report.fields_resolved == {}
    assert outcome_for(report, SLOT_EXEC) is FieldOutcome.degraded
    assert store.facts_for(snapshot.household_id) == []


# --------------------------------------------------------------------------------------
# Fair access, and the seam
# --------------------------------------------------------------------------------------


def test_the_live_transport_refuses_to_send_without_a_contact_user_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC fair access, enforced rather than documented — and CI's belt-and-braces."""
    monkeypatch.delenv("SEC_EDGAR_USER_AGENT", raising=False)
    with pytest.raises(ConnectorUnavailable, match="contact User-Agent"):
        HttpxEdgarTransport().get_json(EFTS_SEARCH_URL, {"q": '"x y"'})


def test_the_default_transport_is_constructed_without_touching_the_network() -> None:
    """The composition root builds every configured connector at start-up."""
    edgar = EdgarConnector()
    assert isinstance(edgar.transport, HttpxEdgarTransport)


def test_cassette_names_are_derived_from_the_request() -> None:
    assert (
        cassette_name(EFTS_SEARCH_URL, {"q": '"MARGARET OKONJO"', "forms": INSIDER_FORMS})
        == "search-index__forms-3-4-5__q-margaret-okonjo.json"
    )


# --------------------------------------------------------------------------------------
# Parsing and judgement, in isolation
# --------------------------------------------------------------------------------------


def test_name_tokens_drop_initials_and_generation_suffixes() -> None:
    assert name_tokens("Okonjo Margaret A") == ("OKONJO", "MARGARET")
    assert name_tokens("Daniel J. Fairweather Jr.") == ("DANIEL", "FAIRWEATHER")


def test_a_single_token_name_is_not_checkable() -> None:
    record = CanonicalRecord(
        household_id=HouseholdId("hh"),
        label="x",
        people=[
            Person(
                person_id=PersonId("p"),
                household_id=HouseholdId("hh"),
                full_name="Vanderbilt",
                kind=PersonKind.candidate,
            )
        ],
    )
    assert checkable_names(record) == ()


def test_name_variants_are_searched_too() -> None:
    record = CanonicalRecord(
        household_id=HouseholdId("hh"),
        label="x",
        people=[
            Person(
                person_id=PersonId("p"),
                household_id=HouseholdId("hh"),
                full_name="Margaret Okonjo",
                name_variants=["Maggie Okonjo", "Margaret Okonjo"],
                kind=PersonKind.candidate,
            )
        ],
    )
    assert [name.query for name in checkable_names(record)] == [
        "MARGARET OKONJO",
        "MAGGIE OKONJO",
    ]


def test_presence_likelihood_reads_declared_attributes_only() -> None:
    def record(**attributes: Any) -> CanonicalRecord:
        return CanonicalRecord(household_id=HouseholdId("hh"), label="x", attributes=attributes)

    assert presence_likely(record(public_company_affiliation="Acme Corp"))
    assert presence_likely(record(employer_is_public=True))
    assert not presence_likely(record(employer_is_public=False))
    assert not presence_likely(record(public_company="unknown"))
    assert not presence_likely(record(municipality="Alderbrook", capacity_band="high"))


def test_an_issuer_name_never_matches_as_a_person() -> None:
    """``display_names[0]`` is the issuer, and a ticker marks one wherever it sits."""
    payload = {
        "hits": {
            "hits": [
                {
                    "_id": "0001845221-25-000308:doc.xml",
                    "_source": {
                        "adsh": "0001845221-25-000308",
                        "display_names": [
                            "Hudson Ridge Semiconductor Inc. (HRSC) (CIK 0001845221)",
                            "Okonjo Margaret A (CIK 0001902344)",
                        ],
                        "file_date": "2025-03-11",
                        "file_type": "4",
                    },
                }
            ]
        }
    }
    hit = parse_hits(payload)[0]
    assert hit.issuer == "Hudson Ridge Semiconductor Inc. (HRSC)"
    assert hit.owners == ("Okonjo Margaret A",)
    assert hit.owner_ciks == ("0001902344",)
    assert hit.url == ("https://www.sec.gov/Archives/edgar/data/1845221/000184522125000308/doc.xml")


def test_an_undated_filing_is_not_a_dated_fact() -> None:
    payload = {"hits": {"hits": [{"_id": "x:y", "_source": {"display_names": ["A (CIK 1)"]}}]}}
    assert parse_hits(payload) == ()


def test_an_unreadable_payload_yields_no_hits_never_a_guess() -> None:
    assert parse_hits(None) == ()
    assert parse_hits({"hits": "nonsense"}) == ()


def test_a_miss_is_a_value_not_an_exception() -> None:
    """Restated here because it is the rule this connector is most able to break."""
    record = CanonicalRecord(
        household_id=HouseholdId("hh"),
        label="x",
        people=[
            Person(
                person_id=PersonId("p"),
                household_id=HouseholdId("hh"),
                full_name="Priya Ramanathan",
                kind=PersonKind.candidate,
            )
        ],
        attributes={"public_company_affiliation": True},
    )
    results = connector().fetch(record, {SLOT_EXEC, SLOT_LIQUIDITY})
    assert isinstance(results[SLOT_EXEC], Miss)
    assert SLOT_LIQUIDITY not in results, "not answerable is not the same as not there"


def test_the_connector_never_answers_a_field_it_does_not_provide() -> None:
    assert (
        connector().fetch(
            CanonicalRecord(household_id=HouseholdId("hh"), label="x"), {"capacity_band"}
        )
        == {}
    )


def test_as_of_is_the_source_publication_date_on_the_fact_not_the_cache_stamp(
    store: InMemoryStore,
) -> None:
    """``enrich_cache.as_of`` is the cache stamp; the filing date rides inside ``value``."""
    snapshot = household_for(store, "Margaret Okonjo")
    run_pass(store, snapshot, now=datetime(2026, 7, 30, tzinfo=UTC))

    row = store.read_enrich_cache(snapshot.household_id, SLOT_EXEC, "sec_edgar")
    assert row is not None
    assert row.as_of == datetime(2026, 7, 30, tzinfo=UTC)
    assert row.value["as_of"].startswith("2025-03-11")
    assert row.ttl_class is TTLClass.identity
