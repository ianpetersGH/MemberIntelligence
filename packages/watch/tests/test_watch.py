"""Frozen Phase 4.5 watch-loop acceptance tests."""

from __future__ import annotations

import ast
from dataclasses import fields
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from mip_contracts.config import (
    AppConfig,
    RoutingEntry,
    RoutingTable,
    WatchConfig,
    WatchFeedConfig,
)
from mip_contracts.domain import NewFact, Person
from mip_contracts.enums import (
    AnchorKind,
    CallSite,
    EventKind,
    IdentitySourceKind,
    IdentityStatus,
    MatchState,
    PersonKind,
    RenderKind,
    RenderStatus,
    Sensitivity,
    SourceKind,
    TaskKind,
)
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, MatchId, PersonId
from mip_contracts.render import RenderDoc
from mip_contracts.research import ResearchOutput, ResearchOutputClaim, ResearchSeed
from mip_contracts.testing import FakeGates, FakeLLMService, InMemoryStore
from mip_contracts.testing.conformance.store import check_dnt_facts_are_readable
from mip_contracts.watch import AnchorIndexRow, Match, RawHit, WatchEvent
from mip_watch import (
    RecordedFeedTransport,
    RSSAtomPoller,
    StaleAnchorIndex,
    UnrecordedFeedRequest,
    ingest_hit,
    poll_configured_feeds,
    read_anchor_index,
    rebuild_anchor_index,
    route_quiet_prospects,
    run_sweep,
)
from mip_watch.service import classify_and_route, match_hit

NOW = datetime(2026, 7, 31, 12, tzinfo=UTC)
HH = HouseholdId("hh-watch-synthetic")
PERSON = PersonId("person-watch-synthetic")
FEED = "https://example.test/feed.xml"


def _store(*, kind: PersonKind = PersonKind.member) -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(
        HH,
        "Synthetic Household",
        people=[
            Person(
                person_id=PERSON,
                household_id=HH,
                full_name="Jordan Vale",
                name_variants=["J. Vale"],
                kind=kind,
                age_band="45-54",
            )
        ],
        municipality="Alderbrook",
        geo_anchors={
            "residence": {"municipality": "Alderbrook", "latitude": 40.3, "longitude": -100.2}
        },
    )
    return store


def _hit(title: str, snippet: str = "") -> RawHit:
    return RawHit(
        hit_id=f"hit-{abs(hash((title, snippet)))}",
        feed_id="fixture",
        url="https://news.test/item",
        title=title,
        body_snippet=snippet,
        published_at=NOW,
        fetched_at=NOW,
        dedupe_hash=f"dedupe-{abs(hash((title, snippet)))}",
    )


def _index(store: InMemoryStore, *, employer_stale: bool = False) -> None:
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=PERSON,
                anchor_kind=AnchorKind.name_variant,
                value_normalized="jordan vale",
                as_of=NOW.date(),
                confirmed_at=NOW.date(),
            ),
            AnchorIndexRow(
                person_id=PERSON,
                anchor_kind=AnchorKind.employer,
                value_normalized="synthetic labs",
                as_of=date(2020, 1, 1) if employer_stale else NOW.date(),
                confirmed_at=date(2020, 1, 1) if employer_stale else NOW.date(),
                stale=employer_stale,
            ),
        ]
    )


def test_anchor_index_rows_carry_as_of_and_staleness_is_marked_not_dropped() -> None:
    store = _store()
    fact_id = store.append(
        NewFact(
            person_id=PERSON,
            category="exec_or_founder_role",
            body={"employer": "Synthetic Labs"},
            source_kind=SourceKind.enrichment,
            source_url="https://registry.test/role",
            source_date=date(2020, 1, 1),
            created_by="enrichment",
        )
    )
    store.facts[fact_id] = store.facts[fact_id].model_copy(
        update={"retrieved_at": datetime(2020, 1, 2, tzinfo=UTC)}
    )
    stamp = rebuild_anchor_index(
        store=store,
        config=AppConfig(watch=WatchConfig(anchor_reconfirm_days=180)),
        clock=lambda: NOW,
    )
    rows, read_stamp = store.read_anchor_index()
    employer = next(row for row in rows if row.anchor_kind is AnchorKind.employer)
    assert employer.as_of == date(2020, 1, 1)
    assert employer.stale is True
    assert employer in rows
    assert read_stamp == stamp and stamp.anchor_count == len(rows)


def test_anchor_index_includes_each_attested_person_name_variant() -> None:
    store = _store()

    rebuild_anchor_index(store=store, clock=lambda: NOW)

    rows, _stamp = store.read_anchor_index()
    assert any(
        row.person_id == PERSON
        and row.anchor_kind is AnchorKind.name_variant
        and row.value_normalized == "j vale"
        for row in rows
    )


def test_anchor_extraction_keeps_named_office_geo_and_occupation_hints() -> None:
    store = _store()
    store.households[HH] = store.households[HH].model_copy(
        update={
            "geo_anchors": {
                **store.households[HH].geo_anchors,
                "office_location": {"municipality": "Albany"},
            }
        }
    )
    store.append(
        NewFact(
            person_id=PERSON,
            category="occupation",
            body={"value": "Synthetic Counsel"},
            source_kind=SourceKind.enrichment,
            source_url="https://registry.test/occupation",
            source_date=NOW.date(),
            created_by="enrichment",
        )
    )
    rebuild_anchor_index(store=store, clock=lambda: NOW)
    rows, _ = store.read_anchor_index()
    assert any(
        row.anchor_kind is AnchorKind.office_geo and row.value_normalized == "albany"
        for row in rows
    )
    assert any(
        row.anchor_kind is AnchorKind.employer and row.value_normalized == "synthetic counsel"
        for row in rows
    )


def test_a_single_anchor_match_lands_in_the_operator_bucket_and_never_becomes_an_event() -> None:
    store = _store()
    _index(store)
    events = ingest_hit(_hit("Synthetic Labs expands"), store=store)
    assert events == []
    [possible] = store.possible_matches()
    assert possible.anchors_hit == [AnchorKind.employer]
    assert store.events == []


def test_a_two_anchor_milestone_match_becomes_an_event_with_source_and_date() -> None:
    store = _store()
    _index(store)
    [event] = ingest_hit(
        _hit("Jordan Vale appointed chair", "Synthetic Labs announced the appointment"),
        store=store,
    )
    assert event.kind.value == "milestone"
    assert event.evidence == {"source_url": "https://news.test/item", "source_date": "2026-07-31"}
    assert event.occurred_at == NOW


def test_keyword_content_routes_after_a_multi_anchor_match() -> None:
    store = _store()
    _index(store)
    events = ingest_hit(
        _hit(
            "Jordan Vale divorce filing and appointment",
            "Synthetic Labs executive appointed chair after the divorce filing",
        ).model_copy(update={"dnt_class": True}),
        store=store,
    )
    assert len(events) == 1 and events[0].kind is EventKind.milestone
    assert len(store.events) == 1
    assert next(iter(store.raw_hits.values())).dnt_class is True, (
        "legacy retention metadata does not veto a valid watch route"
    )
    check_dnt_facts_are_readable(InMemoryStore)
    event_id = store.record(
        WatchEvent(
            person_id=PERSON,
            kind="awareness",
            sensitivity=Sensitivity.dnt,
            occurred_at=NOW,
            summary="retired classification does not veto direct persistence",
        )
    )
    assert any(event.event_id == event_id for event in store.events)


def test_keyword_content_without_two_anchors_remains_unmatched() -> None:
    store = _store()
    _index(store)
    events = ingest_hit(
        _hit("Jordan Vale divorce filing and appointment", "A filing was reported."),
        store=store,
    )
    assert events == []
    assert [match.state for match in store.matches.values()] == [MatchState.possible]


def test_retired_dnt_vocabulary_has_no_runtime_callers() -> None:
    root = Path(__file__).parents[3]
    source_paths = tuple((root / "packages").glob("*/src"))
    callers = [
        f"{path.relative_to(root)}:{node.lineno}"
        for source_path in source_paths
        for path in source_path.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if isinstance(node, ast.Name) and node.id == "DNT_VOCABULARY"
    ]
    assert callers == []


def _r4_config() -> AppConfig:
    return AppConfig(
        routing=RoutingTable(
            entries=[
                RoutingEntry(task=TaskKind.research_r4, chain=["synthetic/producer"]),
                RoutingEntry(task=TaskKind.research_review, chain=["synthetic/reviewer"]),
            ]
        )
    )


def test_r4_seed_is_the_typed_research_seed_and_carries_no_behavioral_data() -> None:
    store = _store()
    _index(store, employer_stale=True)
    llm = FakeLLMService(
        responses={
            TaskKind.research_r4: ResearchOutput(
                identity_status=IdentityStatus.NOT_FOUND
            ).model_dump(mode="json")
        }
    )
    run_sweep([HH], store=store, llm=llm, gates=FakeGates(), config=_r4_config(), clock=lambda: NOW)
    [(task, payload)] = llm.calls
    assert task is TaskKind.research_r4 and payload.call_site is CallSite.R4
    assert isinstance(payload.seed, ResearchSeed)
    assert tuple(field.name for field in fields(payload.seed)) == ResearchSeed.field_names()
    assert payload.seed.occupation_hint is None, "stale employer anchors are not R4 hints"
    assert payload.seed.street_address is None, "R4 seeds carry no address anchor"
    dumped = repr(payload).casefold()
    assert all(term not in dumped for term in ("spend", "visit", "scan", "folio"))


def test_r4_runs_pass_research_review_before_any_claim_maps() -> None:
    store = _store()
    _index(store)
    # A valid LinkedIn source passes review and maps to slots (#465)
    output = ResearchOutput(
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=["name", "employer"],
        claims=[
            ResearchOutputClaim(
                category="career",
                state="CONFIRMED",
                claim="Jordan Vale was appointed chair.",
                source_url="https://linkedin.com/in/synthetic",
                source_date="2026-07-30",
                confidence="high",
                anchors=["name", "employer"],
                slot="exec_or_founder_role",
            )
        ],
    )
    llm = FakeLLMService(responses={TaskKind.research_r4: output.model_dump(mode="json")})
    from mip_gates import ReviewGates

    [run] = run_sweep(
        [HH],
        store=store,
        llm=llm,
        gates=ReviewGates(None, config=_r4_config()),
        config=_r4_config(),
        clock=lambda: NOW,
    )
    assert run.review_state.value == "passed"
    assert any(slot.state.value == "CONFIRMED" for slot in store.snapshot(HH).slots)
    assert len(store.facts_for(HH)) == 1

    # An invalid run (missing source URL) is rejected and resolves nothing
    bad_output = ResearchOutput(
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=["name", "employer"],
        claims=[
            ResearchOutputClaim(
                category="career",
                state="CONFIRMED",
                claim="Jordan Vale was appointed chair.",
                source_url="",
                source_date="2026-07-30",
                confidence="high",
                anchors=["name", "employer"],
                slot="exec_or_founder_role",
            )
        ],
    )
    bad_store = _store()
    _index(bad_store)
    bad_llm = FakeLLMService(responses={TaskKind.research_r4: bad_output.model_dump(mode="json")})
    [bad_run] = run_sweep(
        [HH],
        store=bad_store,
        llm=bad_llm,
        gates=ReviewGates(None, config=_r4_config()),
        config=_r4_config(),
        clock=lambda: NOW,
    )
    assert bad_run.review_state.value == "rejected"
    assert "claim_missing_source_url" in {reason.code for reason in bad_run.review_reasons}
    assert all(slot.state.value == "UNKNOWN" for slot in bad_store.snapshot(HH).slots)
    assert bad_store.facts_for(HH) == []


def test_r4_cache_uses_its_own_ttl_window() -> None:
    store = _store()
    _index(store)
    llm = FakeLLMService(
        responses={
            TaskKind.research_r4: ResearchOutput(
                identity_status=IdentityStatus.NOT_FOUND
            ).model_dump(mode="json")
        }
    )
    config = _r4_config().model_copy(update={"watch": WatchConfig(r4_ttl_days=45)})
    run_sweep([HH], store=store, llm=llm, gates=FakeGates(), config=config, clock=lambda: NOW)
    run_sweep(
        [HH],
        store=store,
        llm=llm,
        gates=FakeGates(),
        config=config,
        clock=lambda: NOW + timedelta(days=44),
    )
    assert len(llm.calls) == 1
    run_sweep(
        [HH],
        store=store,
        llm=llm,
        gates=FakeGates(),
        config=config,
        clock=lambda: NOW + timedelta(days=46),
    )
    assert len(llm.calls) == 2


def test_a_stale_index_is_rebuilt_only_by_watch_never_by_a_reader() -> None:
    store = _store()
    _index(store)
    assert store.index_stamp is not None
    store.index_stamp = store.index_stamp.model_copy(update={"built_at": NOW - timedelta(hours=49)})
    before_rows, before_stamp = store.read_anchor_index()
    rows, stamp, stale = read_anchor_index(store=store, clock=lambda: NOW)
    assert stale is True and rows == before_rows and stamp == before_stamp
    with pytest.raises(StaleAnchorIndex):
        read_anchor_index(store=store, clock=lambda: NOW, require_fresh=True)
    assert store.read_anchor_index() == (before_rows, before_stamp)


def test_an_unrecorded_feed_request_raises() -> None:
    poller = RSSAtomPoller(
        feed_id="fixture",
        url=FEED,
        transport=RecordedFeedTransport({}),
        clock=lambda: NOW,
    )
    with pytest.raises(UnrecordedFeedRequest, match="unrecorded feed request"):
        poller.poll()


def test_config_named_recorded_feed_poller_writes_each_item_once() -> None:
    xml = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <title>Jordan Vale appointed</title><link href="https://news.test/item" />
    <updated>2026-07-31T12:00:00Z</updated></entry></feed>"""
    config = AppConfig(watch=WatchConfig(feeds=[WatchFeedConfig(feed_id="fixture", url=FEED)]))
    store = _store()
    transport = RecordedFeedTransport({FEED: xml})
    assert poll_configured_feeds(config=config, store=store, transport=transport) == 1
    assert poll_configured_feeds(config=config, store=store, transport=transport) == 0


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Jordan Vale appointed by Synthetic Labs", "milestone"),
        ("Jordan Vale death announced by Synthetic Labs", "awareness"),
        ("Jordan Vale divorce at Synthetic Labs", None),
        ("Jordan Vale shooting near Synthetic Labs", None),
        ("Jordan Vale mentioned by Synthetic Labs", None),
    ],
    ids=[
        "milestone",
        "awareness",
        "keyword-unclassified",
        "incident-out-of-scope",
        "unclassified",
    ],
)
def test_classification_complement_routes_only_owned_event_kinds(
    title: str, expected: str | None
) -> None:
    store = _store()
    _index(store)
    events = ingest_hit(_hit(title), store=store)
    assert [event.kind.value for event in events] == ([] if expected is None else [expected])


def test_a_subscribed_prospect_with_no_movement_becomes_a_quiet_event() -> None:
    store = _store(kind=PersonKind.prospect)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    store.transition(render_id, RenderStatus.review_passed, "gates")
    store.transition(render_id, RenderStatus.delivered, "delivery")
    store.record_appearance(HH, render_id, NOW - timedelta(days=40))
    [event] = route_quiet_prospects(
        store=store,
        config=AppConfig(watch=WatchConfig(quiet_days=30)),
        clock=lambda: NOW,
    )
    assert event.kind.value == "quiet_prospect"


def test_quiet_event_needs_no_separate_permission_state() -> None:
    store = _store(kind=PersonKind.prospect)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    store.transition(render_id, RenderStatus.review_passed, "gates")
    store.transition(render_id, RenderStatus.delivered, "delivery")
    store.record_appearance(HH, render_id, NOW - timedelta(days=40))

    [event] = route_quiet_prospects(
        store=store,
        config=AppConfig(watch=WatchConfig(quiet_days=30)),
        clock=lambda: NOW,
    )
    assert event.kind is EventKind.quiet_prospect


def test_match_and_classification_fail_closed_without_a_person_resolver() -> None:
    store = _store()
    _index(store)
    store.person_by_id = None  # type: ignore[method-assign]
    store.effective_household_for_person = None  # type: ignore[method-assign]
    hit = _hit("Jordan Vale appointed by Synthetic Labs")

    assert match_hit(hit, store=store) == []
    confirmed = Match(
        match_id=MatchId("match-no-owner"),
        hit_id=hit.hit_id,
        person_id=PERSON,
        score=1.0,
        anchors_hit=[AnchorKind.name_variant, AnchorKind.employer],
        state="confirmed",
    )
    assert classify_and_route(hit, confirmed, store=store) is None
    assert not store.events


def test_stale_tombstoned_anchor_resolves_the_effective_household() -> None:
    store = InMemoryStore()
    primary_household = HouseholdId("hh-watch-effective-primary")
    stale_household = HouseholdId("hh-watch-effective-stale")
    primary = Person(
        person_id=PersonId("person-watch-effective-primary"),
        household_id=primary_household,
        full_name="Alex Effective",
        kind=PersonKind.member,
    )
    stale = Person(
        person_id=PersonId("person-watch-effective-stale"),
        household_id=stale_household,
        full_name="Casey Legacy",
        kind=PersonKind.member,
    )
    store.create_household(
        primary_household, "Primary", people=[primary], municipality="Alderbrook"
    )
    store.create_household(stale_household, "Stale", people=[stale], municipality="Alderbrook")
    ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="watch-stale-source",
        observed_at=NOW,
        payload_fingerprint="a" * 64,
    )
    store.record_source_ref(stale.person_id, ref)
    store.repair_merge(
        primary.person_id,
        stale.person_id,
        reason="operator repair",
        operator="operator",
        apply=True,
    )
    rows = [
        AnchorIndexRow(
            person_id=stale.person_id,
            household_id=stale_household,
            anchor_kind=AnchorKind.name_variant,
            value_normalized="casey legacy",
            confirmed_at=NOW.date(),
        ),
        AnchorIndexRow(
            person_id=stale.person_id,
            household_id=stale_household,
            anchor_kind=AnchorKind.employer,
            value_normalized="synthetic labs",
            confirmed_at=NOW.date(),
        ),
    ]
    hit = _hit("Casey Legacy appointed by Synthetic Labs")

    [matched] = match_hit(hit, store=store, rows=rows)
    assert matched.person_id == stale.person_id
    stale_match = Match(
        match_id=MatchId("match-stale-tombstone"),
        hit_id=hit.hit_id,
        person_id=stale.person_id,
        household_id=stale_household,
        score=1.0,
        anchors_hit=[AnchorKind.name_variant, AnchorKind.employer],
        state=MatchState.confirmed,
    )
    event = classify_and_route(hit, stale_match, store=store)
    assert event is not None and event.kind is EventKind.milestone
    assert store.events and store.matches


def test_recorded_rss_items_are_deduplicated_at_the_store_boundary() -> None:
    xml = """<rss><channel><item><title>Jordan Vale appointed</title>
    <link>https://news.test/item</link><pubDate>Fri, 31 Jul 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>"""
    poller = RSSAtomPoller(
        feed_id="fixture",
        url=FEED,
        transport=RecordedFeedTransport({FEED: xml}),
        clock=lambda: NOW,
    )
    [hit] = poller.poll()
    store = _store()
    assert store.record_raw_hit(hit) is True
    assert store.record_raw_hit(hit) is False


def test_anchor_rotation_and_quiet_clock_key_on_households_not_people() -> None:
    """A two-person folio is one R4 unit and has one quiet-prospect clock."""
    second = PersonId("person-watch-spouse")
    store = InMemoryStore()
    store.create_household(
        HH,
        "Two Person Synthetic Household",
        people=[
            Person(
                person_id=PERSON,
                household_id=HH,
                full_name="Jordan Vale",
                kind=PersonKind.prospect,
            ),
            Person(
                person_id=second,
                household_id=HH,
                full_name="Casey Vale",
                kind=PersonKind.prospect,
            ),
        ],
        municipality="Alderbrook",
        geo_anchors={"residence": {"municipality": "Alderbrook"}},
    )
    stamp = rebuild_anchor_index(store=store, clock=lambda: NOW)
    rows, _ = store.read_anchor_index()
    assert stamp.folio_count == 1
    assert {row.household_id for row in rows} == {HH}

    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    store.transition(render_id, RenderStatus.review_passed, "gates")
    store.transition(render_id, RenderStatus.delivered, "delivery")
    store.record_appearance(HH, render_id, NOW - timedelta(days=40))
    # A prior quiet event on the spouse must suppress a duplicate alert for Jordan.
    store.record(
        WatchEvent(
            person_id=second,
            kind=EventKind.quiet_prospect,
            occurred_at=NOW - timedelta(days=1),
            summary="Existing household quiet clock",
        )
    )
    assert (
        route_quiet_prospects(
            store=store,
            config=AppConfig(watch=WatchConfig(quiet_days=30)),
            clock=lambda: NOW,
        )
        == []
    )
