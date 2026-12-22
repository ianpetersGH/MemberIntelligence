"""Phase 4.3 acceptance tests for deterministic entity resolution."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from mip_contracts import mvp_config
from mip_contracts.config import EntityResolutionConfig
from mip_contracts.domain import Person
from mip_contracts.entity_resolution import DeedInstrument, PersistedRouteEvidence
from mip_contracts.enums import EntityTier, PersonKind, SlotState
from mip_contracts.ids import DeedId, HouseholdId, PersonId
from mip_contracts.ingest import DateRange, RawBatch, TerritorialDeedRecord
from mip_contracts.research import EntityHypothesis
from mip_contracts.testing import InMemoryStore
from mip_enrichment.connectors.dos import DosRegistryConnector
from mip_enrichment.connectors.dos import address_hash as dos_address_hash
from mip_enrichment.connectors.parcel import address_hash as enrichment_parcel_address_hash
from mip_enrichment.registry import RegisteredConnector
from mip_enrichment.service import EnrichmentPass
from mip_entity_resolution import (
    ROUTE_CHAIN,
    EntityResolver,
    InMemoryEntityRecordSource,
    RouteLead,
    StoreEntityRecordSource,
    address_hash,
    build_resolver,
    render_resolution_report,
    resolution_report,
    stored_resolution_report,
    tidy_name,
)
from mip_entity_resolution.report import ResolutionObservation
from mip_entity_resolution.resolver import _fact_matches_entity
from mip_ingest.feeds.parcel import ParcelFeedAdapter
from mip_ingest.feeds.parcel import address_hash as ingest_parcel_address_hash
from mip_ingest.vault import Vault

HH = HouseholdId("hh-ridge")
ADDRESS = "144 Hollow Tree Road, Alderbrook, NY 00041"
ENTITY = "Hemlock Ridge Holdings LLC"
INSTRUMENT = DeedInstrument(
    deed_id=DeedId("deed-ridge"),
    instrument_id="2024-000123",
    grantee_name=ENTITY,
    consideration=1_450_000,
    recorded_on=date(2024, 6, 3),
)


class FakeResearch:
    def __init__(self, hypotheses: list[EntityHypothesis] | None = None) -> None:
        self.hypotheses = list(hypotheses or [])
        self.calls: list[str] = []

    def hypothesize_entities(self, entity_name: str, deed_id: DeedId) -> list[EntityHypothesis]:
        self.calls.append(entity_name)
        return list(self.hypotheses)


def store() -> InMemoryStore:
    result = InMemoryStore()
    result.create_household(HH, "Ridge Household")
    return result


def source(*routes: RouteLead, r3: tuple[RouteLead, ...] = ()) -> InMemoryEntityRecordSource:
    grouped: dict[str, list[RouteLead]] = {}
    for lead in routes:
        grouped.setdefault(lead.route, []).append(lead)
    return InMemoryEntityRecordSource(
        route_rows=grouped,
        r3_rows=r3,
        address_households={
            address_hash(lead.address): [HH] for lead in (*routes, *r3) if lead.address is not None
        },
    )


def test_two_independent_routes_agreeing_yields_confirmed_with_the_household_bound() -> None:
    db = store()
    resolver = EntityResolver(
        source=source(
            RouteLead(route=ROUTE_CHAIN[0], address=ADDRESS),
            RouteLead(route=ROUTE_CHAIN[1], address=ADDRESS),
        ),
        store=db,
        research=FakeResearch(),
    )

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.confirmed
    assert resolution.household == HH
    assert [item.route for item in resolution.corroborations] == list(ROUTE_CHAIN[:2])


def test_one_route_yields_probable_with_a_non_scoring_note_and_no_household_binding() -> None:
    db = store()
    resolver = EntityResolver(
        source=source(RouteLead(route=ROUTE_CHAIN[0], address=ADDRESS)),
        store=db,
        research=FakeResearch(),
    )
    before_slots = dict(db.slots)
    before_queue = list(db.queue)

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.probable
    assert resolution.household is None
    (note,) = db.facts_for(HH)
    assert note.body["note_kind"] == "entity_resolution_probable"
    assert note.body["scoring"] is False
    assert db.slots == before_slots
    assert all(slot.state is SlotState.UNKNOWN for slot in db.slots.values())
    assert db.queue == before_queue


@pytest.mark.parametrize(
    ("address", "label"),
    [
        ("28 Liberty Street, New York, NY 10005", "CT Corporation"),
        ("28 Liberty Street, New York, NY 10005", "c/o Jane Example"),
        ("28 Liberty Street, New York, NY 10005", "Registered Agent"),
        ("28 Liberty Street, New York, NY 10005", "Example Law Firm LLP"),
    ],
)
def test_a_registered_agent_address_is_a_dead_end_not_a_corroboration(
    address: str, label: str
) -> None:
    db = store()
    resolver = EntityResolver(
        source=source(
            RouteLead(route=ROUTE_CHAIN[0], address=ADDRESS),
            RouteLead(
                route=ROUTE_CHAIN[1],
                address=address,
                label=label,
            ),
        ),
        store=db,
        research=FakeResearch(),
    )

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.probable
    assert [item.route for item in resolution.corroborations] == [ROUTE_CHAIN[0]]


def test_an_ordinary_residential_address_remains_a_live_corroboration() -> None:
    resolution = EntityResolver(
        source=source(
            RouteLead(route=ROUTE_CHAIN[0], address=ADDRESS),
            RouteLead(route=ROUTE_CHAIN[1], address=ADDRESS, label="mailing address"),
        ),
        store=store(),
        research=FakeResearch(),
    ).resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.confirmed


def test_an_uncorroborated_r3_hypothesis_writes_nothing_anywhere() -> None:
    db = store()
    surname = "Osgood"
    research = FakeResearch(
        [
            EntityHypothesis(
                entity_name=ENTITY,
                hypothesized_link=surname,
                rationale="Entity token resembles a family-associated business name.",
            )
        ]
    )
    resolver = EntityResolver(
        source=source(),
        store=db,
        research=research,
    )

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.unresolved
    assert db.facts == {}
    assert db.research_runs == {}
    assert all(slot.state is SlotState.UNKNOWN for slot in db.slots.values())
    assert db.queue == []
    assert surname.casefold() not in str(db.__dict__).casefold()


def test_a_corroborated_r3_hypothesis_still_only_counts_deterministic_routes_toward_confirmed() -> (
    None
):
    db = store()
    research = FakeResearch(
        [
            EntityHypothesis(
                entity_name=ENTITY,
                hypothesized_link="Ridge family",
                rationale="A deterministic index should test the family-name link.",
            )
        ]
    )
    parcel = RouteLead(route=ROUTE_CHAIN[0], address=ADDRESS)
    resolver = EntityResolver(
        # The R3-directed lookup rediscovers the same deterministic parcel route. It is
        # deduplicated by route; the hypothesis itself cannot become corroboration two.
        source=source(parcel, r3=(parcel,)),
        store=db,
        research=research,
    )

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.probable
    assert len(resolution.corroborations) == 1


def test_confirmed_resolution_retains_address_join_keys() -> None:
    db = store()
    resolver = EntityResolver(
        source=source(
            RouteLead(route=ROUTE_CHAIN[0], address=ADDRESS),
            RouteLead(route=ROUTE_CHAIN[1], address=ADDRESS),
        ),
        store=db,
        research=FakeResearch(),
    )
    resolution = resolver.resolve(ENTITY, INSTRUMENT)
    assert resolution.tier is EntityTier.confirmed
    assert resolution.household == HH
    assert {item.address_hash for item in resolution.corroborations} == {address_hash(ADDRESS)}


def test_section_206_is_registered_but_inert_without_canonical_rows() -> None:
    db = store()
    assert "section_206_publication" in ROUTE_CHAIN
    resolver = build_resolver(store=db, config=mvp_config(), research=FakeResearch())
    assert isinstance(resolver.source, StoreEntityRecordSource)
    assert resolver.resolve(ENTITY, INSTRUMENT).tier is EntityTier.unresolved
    assert db.facts == {}


def _staged_deed(
    *,
    deed_id: str,
    grantee_name: str,
    grantee_kind: str,
    vault_path: Path,
    household_id: HouseholdId | None = None,
    property_hash: str | None = None,
    mailing_hash: str | None = None,
) -> TerritorialDeedRecord:
    return TerritorialDeedRecord(
        deed_id=DeedId(deed_id),
        source_id="county_deeds_area",
        instrument_ref="2024-000123" if grantee_kind == "entity" else f"person-{deed_id}",
        grantee_name=grantee_name,
        grantee_kind=grantee_kind,
        household_id=household_id,
        person_id=("person-ridge" if household_id else None),
        fact_ref=("fact-ridge" if household_id else None),
        consideration_band="1m_2m",
        municipality="Alderbrook",
        recorded_on=date(2024, 6, 3),
        property_address_hash=property_hash,
        tax_mailing_address_hash=mailing_hash,
        vault_path=str(vault_path),
        ingested_at=datetime(2024, 6, 4, tzinfo=UTC),
    )


def test_store_source_joins_canonical_hashes_and_reads_raw_routes_only_ephemerally(
    tmp_path: Path,
) -> None:
    vault = Vault(tmp_path / "vault")
    vault_path = Path(
        vault.store(
            json.dumps(
                {
                    "results": [
                        {
                            "instrument_id": INSTRUMENT.instrument_id,
                            "rp5217": {
                                "buyer": ENTITY,
                                "buyer_address": ADDRESS,
                            },
                        }
                    ]
                }
            ).encode(),
            source_id="county_deeds_area",
            filename="deeds.json",
        )
    )
    db = store()
    digest = address_hash(ADDRESS)
    db.write_territorial_deed(
        _staged_deed(
            deed_id=str(INSTRUMENT.deed_id),
            grantee_name=ENTITY,
            grantee_kind="entity",
            vault_path=vault_path,
            mailing_hash=digest,
        )
    )
    db.write_territorial_deed(
        _staged_deed(
            deed_id="deed-person-ridge",
            grantee_name="Robin Ridge",
            grantee_kind="person",
            household_id=HH,
            vault_path=vault_path,
            property_hash=digest,
        )
    )

    resolver = build_resolver(
        store=db, config=mvp_config(), research=FakeResearch(), vault_reader=vault.read
    )
    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.probable
    assert [e.route for e in resolution.corroborations] == ["parcel_tax_mailing_address"]
    assert ADDRESS not in resolution.model_dump_json()


def test_a_hash_only_r3_discovery_counts_only_its_named_deterministic_route() -> None:
    db = store()
    digest = address_hash(ADDRESS)
    source_ = InMemoryEntityRecordSource(
        r3_rows=(RouteLead(route=ROUTE_CHAIN[0], address_digest=digest),),
        address_households={digest: [HH]},
    )
    resolver = EntityResolver(
        source=source_,
        store=db,
        research=FakeResearch(
            [
                EntityHypothesis(
                    entity_name=ENTITY,
                    hypothesized_link="Ridge family",
                    rationale="test the parcel index",
                )
            ]
        ),
    )

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.probable
    assert [e.route for e in resolution.corroborations] == [ROUTE_CHAIN[0]]


def test_resolution_report_has_price_band_rows_and_no_blended_total() -> None:
    confirmed = EntityResolver(
        source=source(
            RouteLead(route=ROUTE_CHAIN[0], address=ADDRESS),
            RouteLead(route=ROUTE_CHAIN[1], address=ADDRESS),
        ),
        store=store(),
        research=FakeResearch(),
    ).resolve(ENTITY, INSTRUMENT)
    unresolved = build_resolver(
        store=store(), config=mvp_config(), research=FakeResearch()
    ).resolve(
        ENTITY,
        INSTRUMENT.model_copy(update={"instrument_id": "other", "consideration": 300_000}),
    )
    rows = resolution_report(
        [
            ResolutionObservation(INSTRUMENT, confirmed),
            ResolutionObservation(
                INSTRUMENT.model_copy(update={"instrument_id": "other", "consideration": 300_000}),
                unresolved,
            ),
        ]
    )

    report = render_resolution_report(rows)
    assert {row.price_band for row in rows} == {"250k_500k", "1m_2m"}
    assert "overall" not in report.casefold()
    assert "total" not in report.casefold()


def test_the_dos_route_corroborates_from_already_ingested_registry_facts(tmp_path: Path) -> None:
    db = store()
    digest = address_hash(ADDRESS)
    db.write_territorial_deed(
        _staged_deed(
            deed_id=str(INSTRUMENT.deed_id),
            grantee_name=ENTITY,
            grantee_kind="entity",
            vault_path=tmp_path / "entity.json",
            mailing_hash=digest,
        )
    )
    db.write_territorial_deed(
        _staged_deed(
            deed_id="deed-person-dos",
            grantee_name="Robin Ridge",
            grantee_kind="person",
            household_id=HH,
            vault_path=tmp_path / "person.json",
            property_hash=digest,
        )
    )
    db.record_route_evidence(
        [
            PersistedRouteEvidence(
                entity_name=ENTITY,
                route="dos_service_of_process",
                address_join_key=digest,
                disposition="live",
                observed_at=date(2024, 6, 3),
                origin_kind="nys_dos",
                origin_ref="dos-fixture-2024",
            )
        ]
    )

    resolver = build_resolver(
        store=db, config=mvp_config(), research=FakeResearch(), vault_reader=lambda _path: b"{}"
    )
    confirmed = resolver.resolve(ENTITY, INSTRUMENT)
    db.route_evidence.clear()
    probable = resolver.resolve(ENTITY, INSTRUMENT)

    assert confirmed.tier is EntityTier.confirmed
    assert [e.route for e in confirmed.corroborations] == [
        "parcel_tax_mailing_address",
        "dos_service_of_process",
    ]
    assert probable.tier is EntityTier.probable


def test_production_dos_join_keys_are_persisted_and_resolve_against_production_parcel_rows(
    tmp_path: Path,
) -> None:
    """F1: real adapters → durable store evidence → a fresh deterministic resolver."""
    entity = "HEMLOCK RIDGE CAPITAL INC"
    person = Person(
        person_id=PersonId("person-thornbury"),
        household_id=HH,
        full_name="Philip Thornbury",
        kind=PersonKind.candidate,
    )
    db = InMemoryStore()
    db.create_household(HH, "Ridge Household", people=[person])
    recorded = json.loads(
        (
            Path(__file__).parents[2] / "enrichment/tests/cassettes/nys_dos/ceo_match.json"
        ).read_text()
    )
    connector = DosRegistryConnector(lambda _url, _params: recorded)
    EnrichmentPass(
        store=db,
        config=mvp_config(),
        registered=[RegisteredConnector(name="dos", connector=connector)],
    ).run(db.snapshot(HH))
    # ``route_evidence_for`` proves the address material was committed before this
    # connector instance is discarded; the resolver receives no connector/fact payload.
    [dos_row] = [
        row
        for row in db.route_evidence_for(entity, "dos_service_of_process")
        if row.disposition == "live"
    ]
    del connector

    parcel = ParcelFeedAdapter(vault=Vault(tmp_path / "vault"), parcel_refs=()).parse(
        RawBatch(
            source_id="nys_parcel_area",
            window=DateRange(start=date(2024, 6, 1), end=date(2024, 6, 30)),
            vault_path="vault/recorded.json",
            payload=[
                {
                    "attributes": {
                        "PRINT_KEY": "P-1",
                        "MUNI_NAME": "Alderbrook",
                        "PRIMARY_OWNER": "Philip Thornbury",
                        "ROLL_YR": 2024,
                        "LOC_STREET": "144 Hollow Tree Road",
                        "LOC_CITY": "Alderbrook",
                        "LOC_ZIP": "00041",
                        "MAIL_ADDR": "144 HOLLOW TREE RD.",
                        "MAIL_CITY": "ALDERBROOK",
                        "MAIL_STATE": "NY",
                        "MAIL_ZIP": "00041",
                    },
                    "geometry": {"x": -100.2, "y": 40.3},
                }
            ],
        )
    )[0]
    assert parcel.body["property_address_hash"] == dos_row.address_join_key
    instrument = INSTRUMENT.model_copy(
        update={"deed_id": DeedId("deed-live-dos"), "grantee_name": entity}
    )
    for deed_id, grantee, kind, household, person_id, fact_ref, key in (
        (
            instrument.deed_id,
            entity,
            "entity",
            None,
            None,
            None,
            parcel.body["tax_mailing_address_hash"],
        ),
        (
            DeedId("deed-person-live-dos"),
            "Philip Thornbury",
            "person",
            HH,
            person.person_id,
            "fact-territorial",
            parcel.body["property_address_hash"],
        ),
    ):
        db.write_territorial_deed(
            TerritorialDeedRecord(
                deed_id=deed_id,
                source_id="county_deeds_area",
                instrument_ref=str(deed_id),
                grantee_name=grantee,
                grantee_kind=kind,  # type: ignore[arg-type]  # tuple controls both valid literals.
                household_id=household,
                person_id=person_id,
                fact_ref=fact_ref,
                consideration_band="1m_2m",
                municipality="Alderbrook",
                recorded_on=date(2024, 6, 3),
                parcel_ref="P-1",
                property_address_hash=key if kind == "person" else None,
                tax_mailing_address_hash=key if kind == "entity" else None,
                vault_path="vault/recorded.json",
                ingested_at=datetime(2024, 6, 4, tzinfo=UTC),
            )
        )
    resolution = build_resolver(
        store=db, config=mvp_config(), research=FakeResearch(), vault_reader=lambda _path: b"{}"
    ).resolve(entity, instrument)
    assert resolution.tier is EntityTier.confirmed
    assert [item.route for item in resolution.corroborations] == [
        "parcel_tax_mailing_address",
        "dos_service_of_process",
    ]


def test_every_address_join_key_producer_uses_the_same_versioned_canonical_hash() -> None:
    """F1: adapters and route readers agree across harmless presentation variants."""
    dos = dos_address_hash(["144 HOLLOW TREE RD.", "Alderbrook", "NY", "00041"])
    enrichment_parcel = enrichment_parcel_address_hash(
        "144 Hollow Tree Road", "ALDERBROOK", "00041"
    )
    ingest_parcel = ingest_parcel_address_hash("144 hollow tree rd", "Alderbrook", "00041")
    rp_5217_reader = address_hash("144 Hollow Tree Road, Alderbrook, NY 00041")
    mortgage_reader = address_hash("144 Hollow Tree Rd Apt. 2, Alderbrook NY 00041")

    # Unit designators are substantive. The RP-5217/mortgage readers share the normalizer,
    # but must not collapse an explicitly different unit into the whole-property address.
    assert {dos, enrichment_parcel, ingest_parcel, rp_5217_reader} == {dos}
    assert mortgage_reader == address_hash("144 hollow tree road apartment 2 alderbrook 00041")
    assert mortgage_reader != dos


def test_entity_route_registration_is_loaded_from_config_and_206_remains_inert() -> None:
    config = EntityResolutionConfig()
    assert [row.route for row in config.route_table] == list(config.route_chain)
    assert config.route_table[4].inert is True
    duplicate = list(config.route_table)
    duplicate[1] = duplicate[1].model_copy(update={"route": duplicate[0].route})
    with pytest.raises(ValueError, match="route registrations"):
        EntityResolutionConfig(route_table=tuple(duplicate))
    reordered = list(config.route_table)
    reordered[0], reordered[1] = reordered[1], reordered[0]
    with pytest.raises(ValueError, match="route registrations"):
        EntityResolutionConfig(route_table=tuple(reordered))
    unknown = list(config.route_table)
    unknown[0] = unknown[0].model_copy(update={"reader": "_unknown_reader"})
    with pytest.raises(ValueError, match="route registrations are frozen"):
        EntityResolutionConfig(route_table=tuple(unknown))


def test_two_routes_reading_the_same_underlying_instrument_count_as_one_corroboration() -> None:
    db = store()
    resolver = EntityResolver(
        source=source(
            RouteLead(
                route="parcel_tax_mailing_address",
                address=ADDRESS,
                source_kind="county_clerk_instrument",
                source_ref=INSTRUMENT.instrument_id,
            ),
            RouteLead(
                route="rp_5217",
                address=ADDRESS,
                source_kind="county_clerk_instrument",
                source_ref=INSTRUMENT.instrument_id,
            ),
        ),
        store=db,
        research=FakeResearch(),
    )

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.probable
    assert [item.route for item in resolution.corroborations] == ["parcel_tax_mailing_address"]


def test_a_hypothesis_directed_reverse_lookup_still_needs_two_deterministic_routes_for_confirmed() -> (
    None
):
    db = store()
    hypothesis = EntityHypothesis(
        entity_name=ENTITY,
        hypothesized_link="Ridge",
        rationale="use the stored parcel index for a surname-priority lookup",
    )
    parcel = RouteLead(route="parcel_tax_mailing_address", address=ADDRESS)
    resolver = EntityResolver(
        source=source(r3=(parcel,)),
        store=db,
        research=FakeResearch([hypothesis]),
    )

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert resolution.tier is EntityTier.probable
    assert [item.route for item in resolution.corroborations] == ["parcel_tax_mailing_address"]


def test_the_206_route_remains_registered_and_inert() -> None:
    db = store()
    source_ = source(
        RouteLead(route="parcel_tax_mailing_address", address=ADDRESS),
        RouteLead(route="section_206_publication", address=ADDRESS),
    )
    resolver = EntityResolver(source=source_, store=db, research=FakeResearch())

    resolution = resolver.resolve(ENTITY, INSTRUMENT)

    assert ROUTE_CHAIN == (
        "parcel_tax_mailing_address",
        "dos_service_of_process",
        "rp_5217",
        "mortgage_instruments",
        "section_206_publication",
        "r3_name_semantics_hypothesis",
    )
    assert ROUTE_CHAIN == mvp_config().entity_resolution.route_chain
    assert source_.leads("section_206_publication", ENTITY, INSTRUMENT) == ()
    assert resolution.tier is EntityTier.probable
    assert [item.route for item in resolution.corroborations] == ["parcel_tax_mailing_address"]


def test_the_entity_report_breaks_out_hits_per_route_and_never_blends_bands() -> None:
    confirmed = EntityResolver(
        source=source(
            RouteLead(route="parcel_tax_mailing_address", address=ADDRESS),
            RouteLead(route="dos_service_of_process", address=ADDRESS),
        ),
        store=store(),
        research=FakeResearch(),
    ).resolve(ENTITY, INSTRUMENT)
    probable = EntityResolver(
        source=source(RouteLead(route="parcel_tax_mailing_address", address=ADDRESS)),
        store=store(),
        research=FakeResearch(),
    ).resolve(ENTITY, INSTRUMENT.model_copy(update={"consideration": 300_000}))

    rows = resolution_report(
        [
            ResolutionObservation(INSTRUMENT, confirmed),
            ResolutionObservation(
                INSTRUMENT.model_copy(update={"consideration": 300_000}), probable
            ),
        ]
    )
    by_band = {row.price_band: dict(row.route_hits) for row in rows}
    report = render_resolution_report(rows)

    assert by_band["1m_2m"]["parcel_tax_mailing_address"] == 1
    assert by_band["1m_2m"]["dos_service_of_process"] == 1
    assert by_band["250k_500k"]["parcel_tax_mailing_address"] == 1
    assert by_band["250k_500k"]["dos_service_of_process"] == 0
    assert "overall" not in report.casefold() and "total" not in report.casefold()


def test_the_stored_entity_report_is_read_only_and_never_calls_r3(tmp_path: Path) -> None:
    db = store()
    digest = address_hash(ADDRESS)
    db.write_territorial_deed(
        _staged_deed(
            deed_id=str(INSTRUMENT.deed_id),
            grantee_name=ENTITY,
            grantee_kind="entity",
            vault_path=tmp_path / "entity.json",
            mailing_hash=digest,
        )
    )
    db.write_territorial_deed(
        _staged_deed(
            deed_id="deed-person-report",
            grantee_name="Robin Ridge",
            grantee_kind="person",
            household_id=HH,
            vault_path=tmp_path / "person.json",
            property_hash=digest,
        )
    )
    db.record_route_evidence(
        [
            PersistedRouteEvidence(
                entity_name=ENTITY,
                route="dos_service_of_process",
                address_join_key=digest,
                disposition="live",
                observed_at=date(2024, 6, 3),
                origin_kind="nys_dos",
                origin_ref="dos-report-fixture",
            )
        ]
    )
    facts_before = dict(db.facts)

    [row] = stored_resolution_report(
        store=db, config=mvp_config(), vault_reader=lambda _path: b"{}"
    )

    assert row.price_band == "1m_2m"
    assert dict(row.route_hits)["parcel_tax_mailing_address"] == 1
    assert dict(row.route_hits)["dos_service_of_process"] == 1
    assert db.facts == facts_before, "operator reporting must not write a probable-note fact"


def test_issue_815_entity_matcher_does_not_equate_de_la_salle_with_salle() -> None:
    assert tidy_name("De La Salle Holdings LLC") == "de la salle holdings"
    assert tidy_name("Salle Holdings LLC") == "salle holdings"
    assert tidy_name("De La Salle Holdings, Inc.") == "de la salle holdings"
    assert tidy_name("De La Salle Holdings, L.L.C.") == "de la salle holdings"
    assert tidy_name("Salle Co., Ltd.") == "salle"
    assert tidy_name("Salle Holdings, LP") == "salle holdings"
    assert tidy_name("Salle Holdings, LLP") == "salle holdings"
    assert tidy_name("Mary West") == "mary west"
    assert tidy_name("De La Salle Holdings LLC") != tidy_name("Salle Holdings LLC")

    assert not _fact_matches_entity(
        {"entity_name": "Salle Holdings LLC"},
        "De La Salle Holdings LLC",
    )
    assert not _fact_matches_entity(
        {"entity_name": "De La Salle Holdings LLC"},
        "Salle Holdings LLC",
    )
