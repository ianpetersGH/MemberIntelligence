"""The waterfall executed: cache/TTL, degradation, the ABSENT rail, and the write path.

Three of the four named acceptance criteria live here (AC 2, 3, 4).
"""

from __future__ import annotations

from datetime import timedelta

from waterfall_doubles import HOUSEHOLD, NOW, config_with, free_connector, person, registered

from mip_contracts.config import AppConfig
from mip_contracts.connectors import Found, Miss
from mip_contracts.domain import NewFact
from mip_contracts.enums import (
    Completeness,
    DateStatus,
    FieldOutcome,
    PersonStatus,
    ResolvedBy,
    SlotState,
    SourceKind,
    TTLClass,
)
from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.ids import Money
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment import enrich
from mip_enrichment.cache import decode, encode
from mip_enrichment.record import build_record
from mip_enrichment.service import (
    ABSENT_CONFIDENCE,
    EnrichmentPass,
    declared_completeness,
)


def run(
    store: InMemoryStore,
    *,
    config: AppConfig | None = None,
    now=NOW,
    **connectors,
):
    pass_ = EnrichmentPass(
        store=store,
        config=config or AppConfig(),
        registered=registered(**connectors),
        now=now,
    )
    return pass_.run(store.snapshot(HOUSEHOLD))


# --------------------------------------------------------------------------------------
# The happy path and the write discipline (Architecture C.2)
# --------------------------------------------------------------------------------------


def test_a_confident_hit_resolves_the_slot_through_the_store_apis(
    store: InMemoryStore,
) -> None:
    report = run(
        store,
        parcel=free_connector(
            "parcel", ("second_home_owner",), answers={"second_home_owner": True}
        ),
    )

    assert report.fields_resolved == {"second_home_owner": "CONFIRMED"}
    slot = store.snapshot(HOUSEHOLD).slot("second_home_owner")
    assert slot is not None
    assert slot.state is SlotState.CONFIRMED
    assert slot.resolved_by is ResolvedBy.deterministic
    assert slot.research_contributed is False


def test_every_fact_carries_the_provenance_quartet_and_source_kind_enrichment(
    store: InMemoryStore,
) -> None:
    run(
        store,
        parcel=free_connector(
            "parcel", ("second_home_owner",), answers={"second_home_owner": True}
        ),
    )

    (fact,) = store.facts_for(HOUSEHOLD)
    assert fact.source_kind is SourceKind.enrichment
    assert fact.source_ref == "parcel"
    assert fact.created_by == "enrichment:parcel"
    assert set(fact.body) >= {"value", "source", "as_of", "confidence"}
    assert fact.source_date == NOW.date()
    assert fact.date_status is DateStatus.dated


def test_a_weak_hit_records_evidence_but_leaves_the_slot_open(store: InMemoryStore) -> None:
    """Stop-at-first-*confident*-hit: a weak read does not stop the waterfall (F3.1)."""
    weak = free_connector(
        "weak", ("second_home_owner",), answers={"second_home_owner": True}, confidence=0.3
    )
    report = run(store, weak=weak)

    assert report.fields_resolved == {}
    assert store.snapshot(HOUSEHOLD).slot("second_home_owner").state is SlotState.UNKNOWN
    assert store.facts_for(HOUSEHOLD), "the fact still lands; evidence accrues"


def test_the_first_confident_hit_stops_the_field(store: InMemoryStore) -> None:
    first = free_connector("first", ("second_home_owner",), answers={"second_home_owner": True})
    second = free_connector(
        "second", ("second_home_owner",), answers={"second_home_owner": False}, cost_per_call=1.0
    )
    report = run(store, first=first, second=second)

    assert first.calls, "the cheapest provider is asked"
    assert second.calls == [], "and nobody after it is, for that field"
    skipped = [e for e in report.field_log if e.outcome is FieldOutcome.skipped]
    assert any(e.connector == "second" for e in skipped)


def test_a_miss_from_the_cheapest_source_falls_through_to_the_next(
    store: InMemoryStore,
) -> None:
    empty = free_connector("empty", ("second_home_owner",))
    backup = free_connector(
        "backup", ("second_home_owner",), answers={"second_home_owner": True}, cost_per_call=0.5
    )
    report = run(store, empty=empty, backup=backup)

    assert empty.calls and backup.calls
    assert report.fields_resolved == {"second_home_owner": "CONFIRMED"}
    assert report.cost == Money("0.5")


def test_per_field_provider_logging_names_the_source_of_every_answer(
    store: InMemoryStore,
) -> None:
    """F3.1. The log is the only place the waterfall's behaviour is visible afterwards."""
    report = run(
        store,
        parcel=free_connector(
            "parcel",
            ("second_home_owner", "regional_property_tie"),
            answers={"second_home_owner": True},
        ),
    )

    by_field = {entry.field_name: entry for entry in report.field_log}
    assert by_field["second_home_owner"].outcome is FieldOutcome.resolved
    assert by_field["second_home_owner"].source_id == "parcel"
    assert by_field["second_home_owner"].confidence == 0.8
    assert by_field["regional_property_tie"].outcome is FieldOutcome.unknown


# --------------------------------------------------------------------------------------
# AC 2 — a cached field is not re-fetched inside its TTL (F3.2)
# --------------------------------------------------------------------------------------


def test_a_cached_field_is_not_refetched_inside_its_ttl(store: InMemoryStore) -> None:
    """AC 2."""
    connector = free_connector(
        "parcel",
        ("second_home_owner",),
        answers={"second_home_owner": True},
        ttl_class=TTLClass.property,
    )
    first = run(store, parcel=connector)
    assert first.fields_resolved == {"second_home_owner": "CONFIRMED"}
    assert len(connector.calls) == 1

    # Re-open the slot so the field is a *need* again, then run a fortnight later — inside
    # the 30-day property TTL. The waterfall must answer from cache, not from the provider.
    store.slots[(HOUSEHOLD, "second_home_owner")] = store.slots[
        (HOUSEHOLD, "second_home_owner")
    ].model_copy(update={"state": SlotState.UNKNOWN})

    second = run(store, now=NOW + timedelta(days=14), parcel=connector)
    assert len(connector.calls) == 1, "inside its TTL, the field is never re-fetched (F3.2)"
    assert second.cache_hits == ["second_home_owner"]
    assert second.cost == Money(0), "a cache hit costs nothing"
    assert second.fields_resolved == {"second_home_owner": "CONFIRMED"}


def test_past_its_ttl_the_field_is_fetched_again(store: InMemoryStore) -> None:
    connector = free_connector(
        "parcel",
        ("second_home_owner",),
        answers={"second_home_owner": True},
        ttl_class=TTLClass.property,
    )
    run(store, parcel=connector)
    store.slots[(HOUSEHOLD, "second_home_owner")] = store.slots[
        (HOUSEHOLD, "second_home_owner")
    ].model_copy(update={"state": SlotState.UNKNOWN})

    run(store, now=NOW + timedelta(days=45), parcel=connector)
    assert len(connector.calls) == 2


def test_a_miss_caches_too(store: InMemoryStore) -> None:
    """Core logic 2: re-asking is the expensive way to learn a source still has nothing."""
    connector = free_connector("empty", ("second_home_owner",), ttl_class=TTLClass.property)
    run(store, empty=connector)
    run(store, now=NOW + timedelta(days=3), empty=connector)
    assert len(connector.calls) == 1


def test_a_cached_miss_still_resolves_absent_a_year_later(store: InMemoryStore) -> None:
    """A cached absence and a fresh one mean the same thing.

    The MISS's provenance rides in the cache row with it. Without that, the ``checked_url``
    would be dropped on the way through, the ABSENT rail would find an uncitable MISS and
    demote it, and the same household would resolve ABSENT or UNKNOWN depending only on
    whether a cache row happened to exist — for up to a year.
    """
    connector = free_connector(
        "fec",
        ("philanthropic_capacity",),
        completeness="complete",
        ttl_class=TTLClass.identity,
        checked_url="https://api.open.fec.gov/v1/schedules/schedule_a/?contributor_name=X",
    )
    config = config_with(fec="complete")
    run(store, config=config, fec=connector)
    first = store.snapshot(HOUSEHOLD).slot("philanthropic_capacity")
    assert first.state is SlotState.ABSENT

    # Re-open the slot so the waterfall asks again; the cache answers, the connector does not.
    store.slots[(HOUSEHOLD, "philanthropic_capacity")] = store.slots[
        (HOUSEHOLD, "philanthropic_capacity")
    ].model_copy(update={"state": SlotState.UNKNOWN})
    run(store, config=config, now=NOW + timedelta(days=90), fec=connector)

    assert len(connector.calls) == 1, "90 days is inside the identity TTL"
    again = store.snapshot(HOUSEHOLD).slot("philanthropic_capacity")
    assert again.state is SlotState.ABSENT
    fact = next(f for f in store.facts_for(HOUSEHOLD) if f.fact_id == again.fact_ref)
    assert fact.source_url == (
        "https://api.open.fec.gov/v1/schedules/schedule_a/?contributor_name=X"
    )
    # The check date is this pass's, not the cached one's: the citation is the query, and
    # the date is when we last stood behind the answer.
    assert fact.source_date == (NOW + timedelta(days=90)).date()


def test_a_cache_row_written_before_provenance_existed_degrades_to_unknown(
    store: InMemoryStore,
) -> None:
    """Forward compatibility, failing closed. An old row has no ``checked_url``, so it
    cannot resolve ABSENT — it lowers completeness until the TTL lapses and the query runs
    again, which is strictly better than writing a negative nobody can cite."""
    assert decode({"kind": "miss", "reason": "not_found"}) == Miss(reason="not_found")
    assert decode({"kind": "miss", "reason": "not_found"}).checked_url is None

    encoded = encode(
        Miss(reason="x", checked_url="https://example.org/q?a=1", presence_likely=True)
    )
    assert decode(encoded) == Miss(
        reason="x", checked_url="https://example.org/q?a=1", presence_likely=True
    )


def test_a_cached_found_preserves_its_source_url(store: InMemoryStore) -> None:
    found = Found(
        value={"answer": True},
        source="public roll",
        as_of=NOW,
        confidence=0.8,
        source_url="https://example.org/roll?f=json",
    )

    assert decode(encode(found)) == found


def test_identity_and_property_ttls_differ_as_configured(store: InMemoryStore) -> None:
    """F3.2: property ~monthly, identity ~12mo — and both are config, not code."""
    config = AppConfig()
    assert config.ttls.days[TTLClass.property] == 30
    assert config.ttls.days[TTLClass.identity] == 365

    identity = free_connector(
        "identity",
        ("exec_or_founder_role",),
        answers={"exec_or_founder_role": "CEO"},
        ttl_class=TTLClass.identity,
    )
    run(store, identity=identity)
    store.slots[(HOUSEHOLD, "exec_or_founder_role")] = store.slots[
        (HOUSEHOLD, "exec_or_founder_role")
    ].model_copy(update={"state": SlotState.UNKNOWN})
    run(store, now=NOW + timedelta(days=90), identity=identity)
    assert len(identity.calls) == 1, "90 days is well inside a 12-month identity TTL"


# --------------------------------------------------------------------------------------
# AC 3 — a connector outage leaves other fields resolving and writes UNKNOWN (F3.7)
# --------------------------------------------------------------------------------------


def test_a_connector_outage_on_one_field_leaves_other_fields_resolving_and_writes_unknown(
    store: InMemoryStore,
) -> None:
    """AC 3. Never a halt, never a silent zero."""
    down = free_connector(
        "edgar", ("exec_or_founder_role",), raises=ConnectorUnavailable("sec.gov timed out")
    )
    up = free_connector("parcel", ("second_home_owner",), answers={"second_home_owner": True})

    report = run(store, down=down, up=up)

    snapshot = store.snapshot(HOUSEHOLD)
    assert snapshot.slot("second_home_owner").state is SlotState.CONFIRMED
    assert snapshot.slot("exec_or_founder_role").state is SlotState.UNKNOWN
    assert report.degraded == ["exec_or_founder_role"]
    assert report.fields_resolved == {"second_home_owner": "CONFIRMED"}

    degraded = [e for e in report.field_log if e.outcome is FieldOutcome.degraded]
    assert [e.field_name for e in degraded] == ["exec_or_founder_role"]
    assert "transport failure" in degraded[0].note


def test_an_outage_lowers_completeness_rather_than_scoring_a_zero(
    store: InMemoryStore,
) -> None:
    down = free_connector("edgar", ("exec_or_founder_role",), raises=ConnectorUnavailable("boom"))
    report = run(store, down=down)
    assert report.completeness_gain == 0.0
    assert store.facts_for(HOUSEHOLD) == [], "an outage writes no fact of any kind"
    assert store.snapshot(HOUSEHOLD).slot("exec_or_founder_role").state is SlotState.UNKNOWN


def test_an_outage_never_halts_the_pass(store: InMemoryStore) -> None:
    """An expected connector outage is not a finding and does not halt the pass."""
    down = free_connector("wild", ("exec_or_founder_role",), raises=ConnectorUnavailable("socket"))
    up = free_connector("parcel", ("second_home_owner",), answers={"second_home_owner": True})
    report = run(store, down=down, up=up)
    assert report.fields_resolved == {"second_home_owner": "CONFIRMED"}


def test_a_degraded_field_falls_through_to_a_second_provider(store: InMemoryStore) -> None:
    down = free_connector("primary", ("second_home_owner",), raises=ConnectorUnavailable("x"))
    up = free_connector(
        "secondary",
        ("second_home_owner",),
        answers={"second_home_owner": True},
        cost_per_call=0.25,
    )
    report = run(store, down=down, up=up)
    assert report.fields_resolved == {"second_home_owner": "CONFIRMED"}


def test_an_outage_caches_nothing(store: InMemoryStore) -> None:
    """Caching an outage would turn a bad afternoon into a month of UNKNOWN."""
    down = free_connector("edgar", ("exec_or_founder_role",), raises=ConnectorUnavailable("x"))
    run(store, down=down)
    assert store.enrich_cache == {}


# --------------------------------------------------------------------------------------
# AC 4 — ABSENT is only reachable through a complete source (H6's rail)
# --------------------------------------------------------------------------------------


def test_absent_is_only_reachable_through_a_connector_declared_complete(
    store: InMemoryStore,
) -> None:
    """AC 4. The same MISS, from two sources, means two different things."""
    complete = free_connector("fec", ("philanthropic_capacity",), completeness="complete")
    unestablished = free_connector("blog", ("public_profile_prominence",))

    report = run(
        store,
        config=config_with(fec="complete", blog="unestablished"),
        complete=complete,
        unestablished=unestablished,
    )

    snapshot = store.snapshot(HOUSEHOLD)
    assert snapshot.slot("philanthropic_capacity").state is SlotState.ABSENT
    assert snapshot.slot("public_profile_prominence").state is SlotState.UNKNOWN
    assert report.fields_resolved == {"philanthropic_capacity": "ABSENT"}


def test_no_connector_of_unestablished_completeness_can_reach_absent(
    store: InMemoryStore,
) -> None:
    """The rail, stated as an exhaustive sweep: every slot, one unestablished source."""
    every_slot = tuple(slot.slot_name for slot in store.snapshot(HOUSEHOLD).slots)
    connector = free_connector("everything", every_slot, completeness="unestablished")
    run(store, everything=connector)
    assert all(slot.state is SlotState.UNKNOWN for slot in store.snapshot(HOUSEHOLD).slots), (
        "an unestablished source's silence is UNKNOWN, in every slot, always (FR8)"
    )


def test_config_may_downgrade_a_complete_source_but_never_upgrade_one(
    store: InMemoryStore,
) -> None:
    """H6's mechanism is a config declaration, and it only ever removes authority."""
    connector = free_connector("fec", ("philanthropic_capacity",), completeness="complete")
    run(store, config=config_with(fec="unestablished"), fec=connector)
    assert store.snapshot(HOUSEHOLD).slot("philanthropic_capacity").state is SlotState.UNKNOWN

    optimistic = free_connector("blog", ("public_profile_prominence",))
    assert (
        declared_completeness(config_with(blog="complete"), "blog", optimistic)
        is Completeness.unestablished
    ), "config cannot promote a source its own author declared unestablished"


def test_an_absent_resolution_carries_the_source_that_established_it(
    store: InMemoryStore,
) -> None:
    connector = free_connector("fec", ("philanthropic_capacity",), completeness="complete")
    run(store, config=config_with(fec="complete"), fec=connector)

    (fact,) = store.facts_for(HOUSEHOLD)
    assert fact.body["state"] == "ABSENT"
    assert fact.body["checked_source"] == "fec"
    assert fact.source_kind is SourceKind.enrichment
    slot = store.snapshot(HOUSEHOLD).slot("philanthropic_capacity")
    assert slot.fact_ref == fact.fact_id
    assert slot.resolved_by is ResolvedBy.deterministic


def test_an_absent_resolution_carries_the_query_url_and_the_check_date(
    store: InMemoryStore,
) -> None:
    """An absence has no document, so its source is the query and its date is the check.

    Before this rail the ABSENT fact carried ``source_url=NULL`` and ``date_status=undated``
    — which the render gate correctly refused (a date and no source), so the system's first
    production ABSENT could not be delivered.
    """
    connector = free_connector(
        "fec",
        ("philanthropic_capacity",),
        completeness="complete",
        checked_url="https://api.open.fec.gov/v1/schedules/schedule_a/?contributor_name=X",
    )
    run(store, config=config_with(fec="complete"), fec=connector)

    (fact,) = store.facts_for(HOUSEHOLD)
    assert fact.source_url == (
        "https://api.open.fec.gov/v1/schedules/schedule_a/?contributor_name=X"
    )
    assert fact.body["checked_url"] == fact.source_url
    assert fact.source_date == NOW.date()
    assert fact.body["checked_on"] == NOW.date().isoformat()
    assert fact.date_status is DateStatus.dated
    # Both, not one: the render gate's deterministic rule is both-or-neither.
    assert bool(fact.source_url) and bool(fact.source_date)


def test_an_absent_resolution_stays_capped_at_half_confidence(
    store: InMemoryStore,
) -> None:
    """F3.18's cap, which used to arrive via the ``undated`` rule and now must be explicit."""
    connector = free_connector("fec", ("philanthropic_capacity",), completeness="complete")
    run(store, config=config_with(fec="complete"), fec=connector)

    (fact,) = store.facts_for(HOUSEHOLD)
    assert fact.confidence == ABSENT_CONFIDENCE == 0.5


def test_a_miss_that_cannot_cite_a_query_never_resolves_absent(
    store: InMemoryStore,
) -> None:
    """An absence nobody can cite is not evidence of absence — it is UNKNOWN.

    The completeness declaration is right and the config agrees; what is missing is the
    query. Resolving ABSENT here would write exactly the uncitable negative the render gate
    exists to refuse, so the rail closes in the data rather than being relaxed at the gate.
    """
    connector = free_connector(
        "fec", ("philanthropic_capacity",), completeness="complete", checked_url=None
    )
    report = run(store, config=config_with(fec="complete"), fec=connector)

    assert store.snapshot(HOUSEHOLD).slot("philanthropic_capacity").state is SlotState.UNKNOWN
    assert store.facts_for(HOUSEHOLD) == []
    entry = next(e for e in report.field_log if e.field_name == "philanthropic_capacity")
    assert entry.outcome is FieldOutcome.unknown
    assert "no citable query URL" in entry.note


def test_a_stored_absence_url_never_carries_a_credential(store: InMemoryStore) -> None:
    """SECURITY: the service sanitizes whatever the connector hands it (FEC's live URL
    carries ``api_key=``). A connector cannot opt out of this by building the URL wrong."""
    connector = free_connector(
        "fec",
        ("philanthropic_capacity",),
        completeness="complete",
        checked_url=(
            "https://api.open.fec.gov/v1/schedules/schedule_a/"
            "?contributor_name=X&api_key=SUPERSECRETKEY123"
        ),
    )
    run(store, config=config_with(fec="complete"), fec=connector)

    (fact,) = store.facts_for(HOUSEHOLD)
    assert "SUPERSECRETKEY123" not in (fact.source_url or "")
    assert "SUPERSECRETKEY123" not in str(fact.body)
    assert "contributor_name=X" in (fact.source_url or "")


def test_an_absence_records_whether_presence_was_likely(store: InMemoryStore) -> None:
    """Functional §4: neutral-to-slightly-negative *only where presence was likely* — so
    which it was has to be persisted, not re-derived by whoever renders it."""
    unlikely = free_connector("fec", ("philanthropic_capacity",), completeness="complete")
    run(store, config=config_with(fec="complete"), fec=unlikely)
    (fact,) = store.facts_for(HOUSEHOLD)
    assert fact.body["presence_likely"] is False

    likely = free_connector(
        "edgar",
        ("exec_or_founder_role",),
        completeness="complete",
        presence_likely=True,
    )
    run(store, config=config_with(edgar="complete"), edgar=likely)
    expected = next(f for f in store.facts_for(HOUSEHOLD) if f.category == "exec_or_founder_role")
    assert expected.body["presence_likely"] is True


def test_an_absent_resolution_is_never_attributed_to_research(store: InMemoryStore) -> None:
    """Belt and braces on FR8: the store would refuse, and enrichment never asks."""
    connector = free_connector("fec", ("philanthropic_capacity",), completeness="complete")
    run(store, config=config_with(fec="complete"), fec=connector)
    slot = store.snapshot(HOUSEHOLD).slot("philanthropic_capacity")
    assert slot.resolved_by is not ResolvedBy.research
    assert slot.research_contributed is False


# --------------------------------------------------------------------------------------
# Person status does not gate enrichment
# --------------------------------------------------------------------------------------


def test_a_lapsed_status_person_reaches_a_connector(store: InMemoryStore) -> None:
    lapsed = person(suffix="1").model_copy(update={"status": PersonStatus.lapsed})
    store.people[lapsed.person_id] = lapsed

    connector = free_connector(
        "parcel", ("second_home_owner",), answers={"second_home_owner": True}
    )
    report = run(store, parcel=connector)

    assert connector.calls
    assert report.fields_resolved == {"second_home_owner": "CONFIRMED"}
    assert store.facts_for(HOUSEHOLD)


def test_a_lapsed_status_household_member_does_not_block_the_record(
    store: InMemoryStore,
) -> None:
    lapsed = person(suffix="1").model_copy(update={"status": PersonStatus.lapsed})
    store.people[lapsed.person_id] = lapsed
    store.people[person(suffix="2").person_id] = person(suffix="2")

    connector = free_connector(
        "parcel", ("second_home_owner",), answers={"second_home_owner": True}
    )
    run(store, parcel=connector)

    assert connector.calls


# --------------------------------------------------------------------------------------
# The geography anchor (`12` §2 rule 3) — found live, 2026-07-31
# --------------------------------------------------------------------------------------


def _municipality_fact(store: InMemoryStore, value: str, **overrides) -> None:
    store.append(
        NewFact(
            person_id=overrides.pop("person_id", None),
            household_id=HOUSEHOLD,
            category="identity.municipality",
            body={"value": value},
            source_kind=SourceKind.operator_seed,
            source_date=NOW.date(),
            created_by="test",
            **overrides,
        )
    )


def test_the_municipality_reaches_a_connector_from_the_household_facts(
    store: InMemoryStore,
) -> None:
    """The second identity anchor, plumbed.

    ``HouseholdSnapshot.attributes`` is where an applicability attribute is *declared* to
    live (Architecture E.10), and no store populates it — both the Postgres store and
    ``InMemoryStore`` hard-code ``{}``. An operator's seeded municipality lands as a fact
    instead. Before this fallback existed, every source that requires two anchors
    (`12` §2 rule 3) degraded on every household in the system: the first live exit run
    had FEC reporting "no two-anchor FEC query could be built" for both live households,
    so ``philanthropic_capacity`` could not reach ABSENT and H6 was unobservable in
    production for a reason that had nothing to do with the data.

    Asserted against ``build_record`` rather than through a connector because that
    function is the single place this component constructs a ``CanonicalRecord``.
    """
    _municipality_fact(store, "Alderbrook, NY")
    record, _excluded = build_record(store.snapshot(HOUSEHOLD))

    assert record is not None
    assert record.municipality == "Alderbrook, NY"


def test_a_declared_attribute_still_wins_over_the_fact(store: InMemoryStore) -> None:
    """The fallback is a fallback. A store that populates ``attributes`` is the source of
    truth, because that is the surface an applicability predicate is written against."""
    _municipality_fact(store, "Alderbrook, NY")
    snapshot = store.snapshot(HOUSEHOLD).model_copy(
        update={"attributes": {"municipality": "Ithaca, NY"}}
    )
    record, _excluded = build_record(snapshot)

    assert record is not None
    assert record.municipality == "Ithaca, NY"


def test_a_superseded_municipality_is_not_an_anchor(store: InMemoryStore) -> None:
    """The address they moved *from* is worse than no second anchor at all: a wrong anchor
    still lets the query through, and every row it returns is about somebody else."""
    _municipality_fact(store, "Alderbrook, NY")
    _municipality_fact(store, "Ithaca, NY")  # supersedes the first
    record, _excluded = build_record(store.snapshot(HOUSEHOLD))

    assert record is not None
    assert record.municipality == "Ithaca, NY"


def test_a_lapsed_status_person_carries_household_municipality(
    store: InMemoryStore,
) -> None:
    lapsed = person(suffix="1").model_copy(update={"status": PersonStatus.lapsed})
    store.people[lapsed.person_id] = lapsed
    store.people[person(suffix="2").person_id] = person(suffix="2")
    _municipality_fact(store, "Alderbrook, NY", person_id=lapsed.person_id)

    record, excluded_ids = build_record(store.snapshot(HOUSEHOLD))

    assert record is not None and excluded_ids == []
    assert record.municipality == "Alderbrook, NY"


def test_a_household_with_no_municipality_anywhere_is_simply_unanchored(
    store: InMemoryStore,
) -> None:
    """No invention: the absence of a second anchor is reported as ``None`` and the
    connectors that need one degrade (F3.7), rather than a query going out on a name."""
    record, _excluded = build_record(store.snapshot(HOUSEHOLD))
    assert record is not None
    assert record.municipality is None


# --------------------------------------------------------------------------------------
# The module-level entry points (Architecture C.4)
# --------------------------------------------------------------------------------------


def test_an_empty_registry_is_a_real_pass_that_finds_nothing(store: InMemoryStore) -> None:
    report = enrich(store.snapshot(HOUSEHOLD), "enrich_free", store=store, registry={})
    assert report.cost == Money(0)
    assert report.fields_resolved == {}
    assert report.household_id == HOUSEHOLD
