"""FEC individual contributions (Phase 2 step 2.4).

The suite is organised around the one claim the step exists to make: **amounts and dates
only, because there is nowhere for anything else to go**. Everything else here — the ABSENT
door, the identity anchors, the outage path — is the shared Phase 2 §3 AC block.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from waterfall_doubles import HOUSEHOLD, config_with, registered

from mip_contracts.connectors import Found, Miss
from mip_contracts.domain import CanonicalRecord, HouseholdSnapshot, Person
from mip_contracts.enums import (
    DateStatus,
    FieldOutcome,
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
from mip_enrichment.connectors.fec import (
    CAPACITY_BAND_CONFIDENCE,
    DEMO_API_KEY,
    PHILANTHROPIC_CONFIDENCE,
    Anchors,
    CassetteTransport,
    Contribution,
    FecCapacityBandConnector,
    FecIndividualContributionsConnector,
    GivingBandEvidence,
    GivingHistory,
    HttpTransport,
    band_for,
    cassette_key,
    parse_contributions,
    query_url,
    summarise,
)
from mip_enrichment.planner import CONFIDENT_HIT
from mip_enrichment.service import EnrichmentPass

CASSETTES = Path(__file__).parent / "cassettes" / "fec"

#: Vocabulary that must not be able to reach a slot, a fact or a cache row (`12` §2 rule 2).
POLITICAL_VOCABULARY = (
    "committee",
    "party",
    "recipient",
    "candidate",
    "political",
    "affiliation",
    "pac",
    "campaign",
    "memo",
    "employer",
    "occupation",
)

GEOGRAPHY = {"state": "NY", "municipality": "Alderbrook"}


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def cassette_transport() -> CassetteTransport:
    return CassetteTransport(CASSETTES)


def contributions_connector() -> FecIndividualContributionsConnector:
    return FecIndividualContributionsConnector(cassette_transport())


def band_connector() -> FecCapacityBandConnector:
    return FecCapacityBandConnector(cassette_transport())


def named(full_name: str, *, status: PersonStatus = PersonStatus.active) -> Person:
    return Person(
        person_id=PersonId(f"person-{full_name.lower().replace(' ', '-')}"),
        household_id=HOUSEHOLD,
        full_name=full_name,
        kind=PersonKind.candidate,
        status=status,
    )


def record(
    full_name: str = "Phil Thornbury",
    *,
    attributes: dict | None = None,
    status: PersonStatus = PersonStatus.active,
) -> CanonicalRecord:
    attrs = GEOGRAPHY if attributes is None else attributes
    return CanonicalRecord(
        household_id=HOUSEHOLD,
        label="Thornbury Household",
        people=[named(full_name, status=status)],
        municipality=attrs.get("municipality"),
        attributes=dict(attrs),
    )


def seeded_store(full_name: str = "Phil Thornbury") -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HOUSEHOLD, "Thornbury Household", people=[named(full_name)])
    return store


def seeded_snapshot(store: InMemoryStore) -> HouseholdSnapshot:
    return store.snapshot(HOUSEHOLD).model_copy(update={"attributes": dict(GEOGRAPHY)})


# --------------------------------------------------------------------------------------
# THE named acceptance criterion (Phase 2 §3 row 2.4)
# --------------------------------------------------------------------------------------


def test_no_political_characterization_has_a_field_to_land_in() -> None:
    """`12` §2 rule 2, mirrored **structurally**: not filtered out, but homeless.

    The cassette this runs against is deliberately stuffed with committee names, party
    codes, candidate names, memo text, employer and occupation — everything a filter would
    have to remember to remove. Nothing removes them. They are never read, and the three
    output models could not hold them if they were: every one is ``extra="forbid"`` with a
    field list made of money, counts and dates.
    """
    # 1. The types. A recipient has no home, so it cannot be carried by accident.
    assert set(Contribution.model_fields) == {"amount", "on"}
    assert set(GivingHistory.model_fields) == {
        "contributions",
        "total",
        "count",
        "largest",
        "first_on",
        "last_on",
    }
    assert set(GivingBandEvidence.model_fields) == {
        "band",
        "basis",
        "observed_total",
        "count",
        "first_on",
        "last_on",
    }
    for model in (Contribution, GivingHistory, GivingBandEvidence):
        assert model.model_config["extra"] == "forbid"
        for field_name in model.model_fields:
            assert not any(word in field_name.lower() for word in POLITICAL_VOCABULARY), (
                f"{model.__name__}.{field_name} is a place political characterization "
                "could land; `12` §2 rule 2 says there must not be one"
            )

    # 2. The models refuse it even when a caller insists.
    with pytest.raises(Exception):
        Contribution(amount=Decimal("1"), on=date(2024, 1, 1), committee="EXAMPLE PAC")

    # 3. End to end, over a cassette full of exactly that material.
    raw = (
        (CASSETTES / "v1-schedules-schedule_a__phil-thornbury__ny__alderbrook.json")
        .read_text()
        .lower()
    )
    assert "party" in raw and "committee" in raw, "the fixture must contain what we exclude"

    answers = {
        **contributions_connector().fetch(record(), {"philanthropic_capacity"}),
        **band_connector().fetch(record(), {"capacity_band"}),
    }
    assert all(isinstance(a, Found) for a in answers.values())
    emitted = json.dumps([a.model_dump(mode="json") for a in answers.values()]).lower()
    for word in POLITICAL_VOCABULARY:
        assert word not in emitted, (
            f"{word!r} reached the connector's output; the FEC feed contributes amounts "
            "and dates only (`12` §2 rule 2)"
        )
    for token in ("xyz", "abc", "example federal committee", "doe, jane", "roe, richard"):
        assert token not in emitted


# --------------------------------------------------------------------------------------
# Conformance + declarations
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("factory", [FecIndividualContributionsConnector, FecCapacityBandConnector])
def test_the_fec_connectors_pass_the_conformance_suite(factory: type) -> None:
    """Zero-arg, as the composition root instantiates them from a config string."""
    connector_conformance(factory())


def test_the_declarations_the_planner_routes_on() -> None:
    contributions, band = FecIndividualContributionsConnector(), FecCapacityBandConnector()

    assert contributions.source_id == "fec_individual"
    assert contributions.provides == ("philanthropic_capacity",)
    assert contributions.completeness == "complete", "FEC is complete for what it covers (H6)"

    assert band.source_id == "fec_giving_band"
    assert band.provides == ("capacity_band",)
    assert band.completeness == "unestablished", (
        "nobody's capacity band is established by the absence of a campaign contribution"
    )

    for connector in (contributions, band):
        assert connector.tier == "public"
        assert connector.cost_per_call == 0.0
        assert connector.license_confirmed is True
        assert connector.ttl_class is TTLClass.identity


# --------------------------------------------------------------------------------------
# Amounts and dates
# --------------------------------------------------------------------------------------


def test_amounts_and_dates_are_what_lands() -> None:
    result = contributions_connector().fetch(record(), {"philanthropic_capacity"})[
        "philanthropic_capacity"
    ]
    assert isinstance(result, Found)
    history = GivingHistory.model_validate(result.value)
    # Four New York rows; the $999,999 California row belongs to somebody else.
    assert history.count == 4
    assert history.total == Decimal("9150")
    assert history.largest == Decimal("5000")
    assert history.first_on == date(2021, 10, 19)
    assert history.last_on == date(2024, 3, 11)
    assert [c.amount for c in history.contributions] == [
        Decimal("250"),
        Decimal("1000"),
        Decimal("5000"),
        Decimal("2900"),
    ]


def test_the_band_is_a_range_over_observed_money_never_a_judgement() -> None:
    assert band_for(Decimal("0")) == "under_1k"
    assert band_for(Decimal("999.99")) == "under_1k"
    assert band_for(Decimal("1000")) == "1k_5k"
    assert band_for(Decimal("9150")) == "5k_25k"
    assert band_for(Decimal("25000")) == "25k_100k"
    assert band_for(Decimal("100000")) == "100k_plus"

    result = band_connector().fetch(record(), {"capacity_band"})["capacity_band"]
    assert isinstance(result, Found)
    evidence = GivingBandEvidence.model_validate(result.value)
    assert evidence.band == "5k_25k"
    assert evidence.observed_total == Decimal("9150")
    assert evidence.basis == "fec_itemized_individual_contributions"


def test_as_of_is_the_source_date_not_the_cache_stamp() -> None:
    """``enrich_cache.as_of`` stamps the cache; the source's date rides in the answer."""
    result = contributions_connector().fetch(record(), {"philanthropic_capacity"})[
        "philanthropic_capacity"
    ]
    assert isinstance(result, Found)
    assert result.as_of == datetime(2024, 3, 11, tzinfo=UTC)
    assert result.source and "api.open.fec.gov" in result.source
    assert result.confidence == PHILANTHROPIC_CONFIDENCE


def test_a_summary_of_nothing_is_none_not_a_zero_dollar_history() -> None:
    assert summarise([]) is None
    assert summarise([Contribution(amount=Decimal("5"), on=date(2020, 1, 1))]) is not None


# --------------------------------------------------------------------------------------
# Identity discipline (`12` §2 rule 3)
# --------------------------------------------------------------------------------------


def test_a_same_name_donor_in_another_state_is_not_this_household() -> None:
    payload = json.loads(
        (CASSETTES / "v1-schedules-schedule_a__phil-thornbury__ny__alderbrook.json").read_text()
    )
    anchored = parse_contributions(payload, Anchors(name="Phil Thornbury", state="NY", city=None))
    assert Decimal("999999") not in {c.amount for c in anchored}
    assert len(anchored) == 4

    elsewhere = parse_contributions(payload, Anchors(name="Phil Thornbury", state="CA", city=None))
    assert [c.amount for c in elsewhere] == [Decimal("999999")]


def test_a_row_with_no_geography_of_its_own_cannot_satisfy_the_second_anchor() -> None:
    payload = {
        "results": [{"contribution_receipt_amount": 500, "contribution_receipt_date": "2024-01-01"}]
    }
    assert parse_contributions(payload, Anchors(name="A Name", state="NY", city=None)) == []


def test_no_geography_anchor_means_no_query_and_no_absence_claim() -> None:
    """The asymmetry that keeps "we could not ask" out of the ABSENT door.

    A ``complete`` source must raise here: its MISS resolves slots ABSENT, and an
    unqueryable record is not an empty one. The ``unestablished`` source may answer MISS,
    because for it MISS has always meant UNKNOWN.
    """
    anchorless = record(attributes={})
    with pytest.raises(ConnectorUnavailable):
        contributions_connector().fetch(anchorless, {"philanthropic_capacity"})

    answer = band_connector().fetch(anchorless, {"capacity_band"})["capacity_band"]
    assert isinstance(answer, Miss)
    assert answer.reason == "identity_anchors_insufficient"


def test_a_connector_never_answers_a_field_it_does_not_provide() -> None:
    assert contributions_connector().fetch(record(), {"capacity_band"}) == {}
    assert band_connector().fetch(record(), {"philanthropic_capacity"}) == {}


# --------------------------------------------------------------------------------------
# Person status does not gate enrichment
# --------------------------------------------------------------------------------------


def test_a_lapsed_status_person_is_named_to_the_fec() -> None:
    calls: list[dict] = []

    class RecordingTransport:
        def get(self, path: str, params: dict) -> dict:
            calls.append(dict(params))
            return {"results": []}

    lapsed = record(status=PersonStatus.lapsed)
    connector = FecCapacityBandConnector(RecordingTransport())
    answer = connector.fetch(lapsed, {"capacity_band"})["capacity_band"]
    assert isinstance(answer, Miss)
    assert calls


# --------------------------------------------------------------------------------------
# The waterfall: writes, provenance, ABSENT, degradation
# --------------------------------------------------------------------------------------


def run_pass(store: InMemoryStore, **feeds: str) -> tuple:
    connectors = registered(
        fec_individual=contributions_connector(), fec_giving_band=band_connector()
    )
    report = EnrichmentPass(store=store, config=config_with(**feeds), registered=connectors).run(
        seeded_snapshot(store)
    )
    return report, store.snapshot(HOUSEHOLD)


def test_every_fact_carries_the_quartet_and_source_kind_enrichment() -> None:
    store = seeded_store()
    report, snapshot = run_pass(store, fec_individual="complete")

    assert report.fields_resolved.get("philanthropic_capacity") == SlotState.CONFIRMED.value
    facts = [f for f in snapshot.facts if f.source_ref.startswith("fec_")]
    assert facts, "the pass wrote nothing"
    for fact in facts:
        assert fact.source_kind is SourceKind.enrichment
        assert fact.source_ref in {"fec_individual", "fec_giving_band"}
        assert set(fact.body) >= {"value", "source", "as_of", "confidence"}
        assert fact.body["source"] and fact.body["as_of"]
        assert fact.created_by.startswith("enrichment:")
        assert json.dumps(fact.body).lower().count("party") == 0

    slot = snapshot.slot("philanthropic_capacity")
    assert slot is not None and slot.state is SlotState.CONFIRMED


def test_the_band_contributes_evidence_without_closing_the_slot() -> None:
    """Below ``CONFIDENT_HIT`` on purpose: FEC adds to ``capacity_band``, never settles it."""
    assert CAPACITY_BAND_CONFIDENCE < CONFIDENT_HIT

    store = seeded_store()
    _report, snapshot = run_pass(store, fec_individual="complete")

    slot = snapshot.slot("capacity_band")
    assert slot is not None and slot.state is SlotState.UNKNOWN
    assert any(f.source_ref == "fec_giving_band" for f in snapshot.facts), (
        "the evidence still accrues as a sourced fact; only the resolution is withheld"
    )


def test_a_silent_fec_resolves_philanthropic_capacity_absent() -> None:
    """H6's door: the first legitimate ABSENT, through a source declared complete."""
    store = seeded_store("Quiet Person")
    report, snapshot = run_pass(store, fec_individual="complete")

    assert report.fields_resolved.get("philanthropic_capacity") == SlotState.ABSENT.value
    slot = snapshot.slot("philanthropic_capacity")
    assert slot is not None and slot.state is SlotState.ABSENT

    absence = next(f for f in snapshot.facts if f.source_ref == "fec_individual")
    assert absence.body["checked_source"] == "fec_individual"
    assert absence.body["reason"] == "no_itemized_individual_contributions"


def test_an_fec_absence_cites_the_query_that_was_checked() -> None:
    """The absence's source is the question that was asked (Functional §4, H6).

    Renderable provenance, end to end: a URL *and* the check date, which is what lets the
    dossier line clear the render gate's both-or-neither rule for a deterministic line.
    """
    store = seeded_store("Quiet Person")
    _report, snapshot = run_pass(store, fec_individual="complete")

    absence = next(f for f in snapshot.facts if f.source_ref == "fec_individual")
    assert absence.source_url is not None
    assert absence.source_url.startswith("https://api.open.fec.gov/v1/schedules/schedule_a/?")
    assert "contributor_name=Quiet+Person" in absence.source_url
    assert absence.source_date is not None
    assert absence.date_status is DateStatus.dated
    # FEC gives nothing a reason to expect federal political giving, so the absence is
    # recorded — and will be rendered — neutrally.
    assert absence.body["presence_likely"] is False


def test_an_fec_query_url_never_carries_the_api_key() -> None:
    """SECURITY. The key is added by the transport at send time and is not a parameter of
    the citable URL, so the URL a MISS carries cannot acquire one."""
    anchors = Anchors(name="Quiet Person", state="NY", city="Alderbrook")
    url = query_url(FecIndividualContributionsConnector()._params(anchors))

    assert "api_key" not in url.lower()
    assert DEMO_API_KEY not in url

    store = seeded_store("Quiet Person")
    _report, snapshot = run_pass(store, fec_individual="complete")
    absence = next(f for f in snapshot.facts if f.source_ref == "fec_individual")
    assert "api_key" not in (absence.source_url or "").lower()


def test_the_band_registration_can_never_write_an_absence() -> None:
    """The same silence, on the ``unestablished`` registration: UNKNOWN, forever.

    Config cannot upgrade it either — ``declared_completeness`` is downgrade-only — so the
    rail holds even against an operator who declares ``fec_giving_band`` complete.
    """
    store = seeded_store("Quiet Person")
    report, snapshot = run_pass(store, fec_individual="complete", fec_giving_band="complete")

    assert "capacity_band" not in report.fields_resolved
    slot = snapshot.slot("capacity_band")
    assert slot is not None and slot.state is SlotState.UNKNOWN
    assert not any(f.source_ref == "fec_giving_band" for f in snapshot.facts)


def test_a_config_downgrade_retracts_the_absent_door() -> None:
    store = seeded_store("Quiet Person")
    report, snapshot = run_pass(store, fec_individual="unestablished")

    assert "philanthropic_capacity" not in report.fields_resolved
    slot = snapshot.slot("philanthropic_capacity")
    assert slot is not None and slot.state is SlotState.UNKNOWN


def test_a_missing_cassette_degrades_to_unknown_never_to_absence() -> None:
    """F3.7. An outage on a ``complete`` source is the most dangerous shape in the system:
    it must not become negative evidence."""
    store = seeded_store("Nobody Recorded")
    report, snapshot = run_pass(store, fec_individual="complete")

    assert "philanthropic_capacity" in report.degraded
    assert "philanthropic_capacity" not in report.fields_resolved
    slot = snapshot.slot("philanthropic_capacity")
    assert slot is not None and slot.state is SlotState.UNKNOWN
    assert not any(f.source_ref == "fec_individual" for f in snapshot.facts)
    degraded = [e for e in report.field_log if e.outcome is FieldOutcome.degraded]
    assert "fec_individual" in {e.source_id for e in degraded}


def test_the_answer_is_cached_and_not_re_fetched_inside_its_ttl() -> None:
    """F3.2 — including the MISS. A cache that stored only hits re-buys every nothing."""
    calls: list[str] = []

    class CountingTransport:
        def __init__(self) -> None:
            self.inner = cassette_transport()

        def get(self, path: str, params: dict) -> dict:
            calls.append(str(params.get("contributor_name")))
            return self.inner.get(path, params)

    store = seeded_store()
    connectors = registered(fec_individual=FecIndividualContributionsConnector(CountingTransport()))
    config = config_with(fec_individual="complete")
    for _ in range(2):
        EnrichmentPass(store=store, config=config, registered=connectors).run(
            seeded_snapshot(store)
        )
    assert len(calls) == 1, "a field answered inside its TTL is never re-fetched"


# --------------------------------------------------------------------------------------
# Transport seam — CI must not reach the network
# --------------------------------------------------------------------------------------


def test_the_default_connector_builds_no_client_until_a_query_survives_the_anchors() -> None:
    connector = FecIndividualContributionsConnector()
    assert connector._transport is None
    with pytest.raises(ConnectorUnavailable):
        connector.fetch(record(attributes={}), {"philanthropic_capacity"})
    assert connector._transport is None, "an unqueryable record must not construct a client"


def test_the_public_demo_key_is_fixed_and_is_never_committed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MIP_FEC_API_KEY", "ignored-operator-key")
    monkeypatch.setenv("FEC_API_KEY", "ignored-conventional-key")
    assert HttpTransport.api_key() == DEMO_API_KEY

    config = (Path(__file__).resolve().parents[3] / "config.yaml").read_text()
    assert "api_key" not in config.lower()
    assert "DEMO_KEY" not in config


def test_a_missing_cassette_is_an_outage_not_a_miss() -> None:
    with pytest.raises(ConnectorUnavailable):
        cassette_transport().get("/v1/schedules/schedule_a/", {"contributor_name": "Nobody"})


def test_cassette_keys_are_readable_and_only_built_from_anchors() -> None:
    key = cassette_key(
        "/v1/schedules/schedule_a/",
        {
            "contributor_name": "Phil Thornbury",
            "contributor_state": "NY",
            "contributor_city": "Alderbrook",
            "per_page": 100,
            "sort": "-contribution_receipt_date",
        },
    )
    assert key == "v1-schedules-schedule_a__phil-thornbury__ny__alderbrook"


# --------------------------------------------------------------------------------------
# The config seam, from this side
# --------------------------------------------------------------------------------------

#: The two ``module:Class`` references ``config.yaml`` names. The orchestrator's config test
#: asserts the file carries exactly these strings; this one asserts they resolve and
#: instantiate with no arguments. Together they close the seam without either package
#: importing the other (Architecture E.1).
ENTRY_POINTS = {
    "fec_individual": "mip_enrichment.connectors.fec:FecIndividualContributionsConnector",
    "fec_giving_band": "mip_enrichment.connectors.fec:FecCapacityBandConnector",
}


def test_the_configured_entry_points_resolve_and_instantiate_with_no_arguments() -> None:
    from importlib import import_module

    for name, reference in ENTRY_POINTS.items():
        module_name, _, attribute = reference.partition(":")
        connector = getattr(import_module(module_name), attribute)()
        assert connector.source_id == name
