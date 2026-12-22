"""Issue #450 S5: the co-presence input contract and its labelled fixtures.

This is not the RFID gate (#620 owns W09/W12) and not the live feed (#623). It is the
boundary a scan feed — fixture or eventually live — hands data across before
:mod:`mip_graph.copresence` ever sees a bucket, and it exists so a real feed's shape can
be checked against the algorithm's expectations before #623 ever runs one.

Every corpus here is built from :class:`~mip_contracts.copresence_input.CoPresenceCorpus`
directly; nothing here touches a store.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mip_contracts.config import mvp_config
from mip_contracts.copresence_input import (
    CoPresenceCorpus,
    CoPresenceMediaResolution,
    CoPresenceScanRecord,
)
from mip_contracts.graph_core import GraphSignalKind, GraphSkipReason, graph_edge_set_checksum
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope
from mip_graph.copresence import build_copresence_edges, resolve_media
from mip_graph.inputs import GraphInputs, ScanInput, graph_inputs_from_copresence_corpus
from mip_graph.synthetic import (
    CORPUS_EPOCH,
    SYNTHETIC_CORPORA,
    congestion_corpus,
    cross_season_corpus,
    persistence_corpus,
    single_season_corpus,
    unresolved_media_corpus,
)

AS_OF = CORPUS_EPOCH
CONFIG = mvp_config()
GRAPH = CONFIG.graph


def _identity(count: int, *, members: set[int]) -> tuple[dict, dict, frozenset]:
    person_household = {
        PersonId(f"person-{index}"): HouseholdId(f"hh-{index}") for index in range(count)
    }
    member_people = frozenset(PersonId(f"person-{index}") for index in sorted(members))
    return {}, person_household, member_people


# ---------------------------------------------------------------------------------------
# The refactored SYNTHETIC_CORPORA still produce byte-identical edges
# ---------------------------------------------------------------------------------------


def _legacy_congestion_inputs() -> GraphInputs:
    """Rebuilds :func:`congestion_corpus` the pre-#450-S5 way: ``ScanInput`` by hand.

    This is the oracle for the round-trip proof: the contract-and-adapter path
    (:func:`congestion_corpus`, now expressed as a ``CoPresenceCorpus``) must produce the
    exact same edges as constructing ``GraphInputs`` directly always did.
    """

    scans: list[ScanInput] = []
    for day in range(1, 256):
        moment = CORPUS_EPOCH.replace() + __import__("datetime").timedelta(days=day)
        for person in range(8):
            if (day >> person) & 1:
                index = len(scans)
                scans.append(
                    ScanInput(
                        revision_id=f"first-party-revision-{index:064d}",
                        scan_key=f"scan-{index:06d}",
                        media_key=f"media-{person}",
                        subject_node_id=None,
                        location_key="gate-summit",
                        occurred_at=moment,
                    )
                )
    media_map = {f"media-{index}": PersonId(f"person-{index}") for index in range(20)}
    _, person_household, member_people = _identity(20, members={1})
    return GraphInputs(
        scans=tuple(scans),
        media_map=media_map,
        person_household=person_household,
        member_people=member_people,
    )


def test_the_refactored_synthetic_corpus_round_trips_to_identical_edges() -> None:
    """The contract-and-adapter path produces byte-identical edges to hand-built inputs."""

    legacy_edges, legacy_skips = build_copresence_edges(
        _legacy_congestion_inputs(),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="test",
        scope=EvidenceScope.fixture,
    )
    contract_edges, contract_skips = build_copresence_edges(
        congestion_corpus(),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="test",
        scope=EvidenceScope.fixture,
    )
    assert graph_edge_set_checksum(legacy_edges) == graph_edge_set_checksum(contract_edges)
    assert sorted(legacy_skips) == sorted(contract_skips)


@pytest.mark.parametrize(
    "corpus_factory",
    [
        congestion_corpus,
        cross_season_corpus,
        persistence_corpus,
        single_season_corpus,
        unresolved_media_corpus,
    ],
)
def test_every_synthetic_corpus_is_a_copresence_corpus_shaped_input(corpus_factory) -> None:
    """Every ``SYNTHETIC_CORPORA`` entry is still a plain ``GraphInputs`` downstream."""

    inputs = corpus_factory()
    assert isinstance(inputs, GraphInputs)
    edges, _skips = build_copresence_edges(
        inputs, config=GRAPH, as_of=AS_OF, rebuild_version="test", scope=EvidenceScope.fixture
    )
    assert {edge.scope for edge in edges} <= {EvidenceScope.fixture}


def test_exported_synthetic_fixtures_are_labelled_copresence_corpora() -> None:
    """The fixture inventory is the published input contract, not hidden builder state."""

    assert set(SYNTHETIC_CORPORA) == {
        "congestion",
        "cross_season",
        "persistence",
        "single_season",
        "unresolved_media",
    }
    assert all(isinstance(corpus, CoPresenceCorpus) for corpus in SYNTHETIC_CORPORA.values())
    assert all(corpus.label == "fixture" for corpus in SYNTHETIC_CORPORA.values())


# ---------------------------------------------------------------------------------------
# Negative: co-presence that should not become a connection
# ---------------------------------------------------------------------------------------


def test_a_busy_gate_pair_with_no_excess_lift_becomes_no_edge() -> None:
    """Congestion alone never becomes a connection (the base-rate trap, F5.4)."""

    edges, skips = build_copresence_edges(
        congestion_corpus(),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="test",
        scope=EvidenceScope.fixture,
    )
    assert edges == []
    assert GraphSkipReason.copresence_below_lift in skips


def test_a_single_day_guest_becomes_no_edge_even_with_ample_lift() -> None:
    """A one-day pairing is refused by the persistence floor, not by lift."""

    edges, skips = build_copresence_edges(
        persistence_corpus(),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="test",
        scope=EvidenceScope.fixture,
    )
    guest_edges = [
        edge
        for edge in edges
        if {str(edge.endpoint_a.person_id), str(edge.endpoint_b.person_id)}
        == {"person-0", "person-2"}
    ]
    assert guest_edges == []
    assert GraphSkipReason.copresence_below_persistence in skips


# ---------------------------------------------------------------------------------------
# Negative: unresolved and transferable media produce no person edge
# ---------------------------------------------------------------------------------------


def test_transferable_media_is_dropped_before_resolve_media_and_counted() -> None:
    """A source-marked-transferable medium never reaches ``resolve_media`` and is counted.

    ``media-shared`` co-scans in the exact same buckets as the real pair, so a bug that
    let it through would visibly add a third person to the pair rather than silently
    disappearing.
    """

    moments = [
        CORPUS_EPOCH.replace() + __import__("datetime").timedelta(days=day) for day in range(4)
    ]
    resolutions = [
        CoPresenceMediaResolution(
            media_key="media-0", person_id=PersonId("person-0"), resolution_basis="test"
        ),
        CoPresenceMediaResolution(
            media_key="media-1", person_id=PersonId("person-1"), resolution_basis="test"
        ),
        CoPresenceMediaResolution(
            media_key="media-shared", transferable=True, resolution_basis="household pass"
        ),
    ]
    records = [
        CoPresenceScanRecord(
            scan_key=f"scan-{index}-{media}",
            media_key=media,
            location_key="gate-base",
            occurred_at=moment,
            revision_ref=f"rev-{index}-{media}",
            timestamp_precision_seconds=0,
        )
        for index, moment in enumerate(moments)
        for media in ("media-0", "media-1", "media-shared")
    ]
    corpus = CoPresenceCorpus(
        label="fixture", records=tuple(records), resolutions=tuple(resolutions)
    )
    _, person_household, member_people = _identity(3, members={1})
    base = GraphInputs(person_household=person_household, member_people=member_people)
    inputs = graph_inputs_from_copresence_corpus(corpus, base=base)

    assert "media-shared" not in inputs.media_map
    assert GraphSkipReason.media_transferable in inputs.collection_skips

    resolved, resolve_skips = resolve_media(inputs, config=GRAPH)
    assert {scan.person_id for scan in resolved} == {PersonId("person-0"), PersonId("person-1")}
    assert GraphSkipReason.media_unresolved not in resolve_skips


def test_unmapped_media_produces_no_person_edge() -> None:
    """A medium with no resolution at all is unresolved, not silently attributed."""

    resolved, skips = resolve_media(unresolved_media_corpus(), config=GRAPH)
    resolved_media_keys = {scan.person_id for scan in resolved}
    assert PersonId("person-1") in resolved_media_keys
    # media-guest-1 (marker) and media-unknown (no mapping) never resolve to a person.
    assert len(resolved) == len(unresolved_media_corpus().scans) - 8


# ---------------------------------------------------------------------------------------
# Negative: repeated records of one underlying event (event dedup, ADR-0026 protected)
# ---------------------------------------------------------------------------------------


def test_a_retransmitted_scan_record_is_one_credit_not_two() -> None:
    """Two records sharing one ``scan_key`` describe one event; the adapter collapses them.

    Built so a bug that failed to dedup would be visible rather than a silent miscount:
    the retransmission is timestamped a few seconds later than the original, which — if
    counted as a second scan — falls in the *same* bucket (the window is 300s) and would
    not even move ``co_scans``, so the retransmission additionally crosses a day the
    original did not, which *would* move ``distinct_days`` if double-counted.
    """

    import datetime as _dt

    background = [
        CoPresenceScanRecord(
            scan_key=f"bg-{day}",
            media_key=f"media-bg-{day % 6}",
            location_key="gate-summit",
            occurred_at=CORPUS_EPOCH + _dt.timedelta(days=day),
            revision_ref=f"bg-rev-{day}",
            timestamp_precision_seconds=0,
        )
        for day in range(18)
    ]
    pair_days = (0, 1, 2, 3)
    single_records = list(background)
    duplicated_records = list(background)
    resolutions = (
        CoPresenceMediaResolution(
            media_key="media-0", person_id=PersonId("person-0"), resolution_basis="test"
        ),
        CoPresenceMediaResolution(
            media_key="media-1", person_id=PersonId("person-1"), resolution_basis="test"
        ),
        *(
            CoPresenceMediaResolution(
                media_key=f"media-bg-{index}",
                person_id=PersonId(f"person-bg-{index}"),
                resolution_basis="test-background",
            )
            for index in range(6)
        ),
    )
    for day in pair_days:
        moment = CORPUS_EPOCH + _dt.timedelta(days=day, hours=2)
        for media in ("media-0", "media-1"):
            record = CoPresenceScanRecord(
                scan_key=f"pair-{day}-{media}",
                media_key=media,
                location_key="gate-base",
                occurred_at=moment,
                revision_ref=f"pair-rev-a-{day}-{media}",
                timestamp_precision_seconds=0,
            )
            single_records.append(record)
            duplicated_records.append(record)
            # A retransmission of the very same event: same scan_key, a later
            # revision_ref (an ingest retry always gets a fresh revision), and a
            # different underlying-event day (day + 365) it would fabricate a season
            # apart if double-counted rather than deduped by scan_key.
            duplicated_records.append(
                CoPresenceScanRecord(
                    scan_key=f"pair-{day}-{media}",
                    media_key=media,
                    location_key="gate-base",
                    occurred_at=moment + _dt.timedelta(days=365),
                    revision_ref=f"pair-rev-b-{day}-{media}",
                    timestamp_precision_seconds=0,
                )
            )

    _, person_household, member_people = _identity(20, members={1})
    for index in range(6):
        person_household[PersonId(f"person-bg-{index}")] = HouseholdId(f"hh-bg-{index}")
    base = GraphInputs(person_household=person_household, member_people=member_people)

    single_inputs = graph_inputs_from_copresence_corpus(
        CoPresenceCorpus(label="fixture", records=tuple(single_records), resolutions=resolutions),
        base=base,
    )
    duplicated_inputs = graph_inputs_from_copresence_corpus(
        CoPresenceCorpus(
            label="fixture", records=tuple(duplicated_records), resolutions=resolutions
        ),
        base=base,
    )

    assert len(duplicated_inputs.scans) == len(single_inputs.scans)

    single_edges, _ = build_copresence_edges(
        single_inputs,
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="test",
        scope=EvidenceScope.fixture,
    )
    duplicated_edges, _ = build_copresence_edges(
        duplicated_inputs,
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="test",
        scope=EvidenceScope.fixture,
    )
    assert graph_edge_set_checksum(single_edges) == graph_edge_set_checksum(duplicated_edges)
    (edge,) = single_edges
    assert edge.evidence.distinct_days == 4
    assert tuple(edge.evidence.seasons) == ("2025-2026",)


# ---------------------------------------------------------------------------------------
# Contract validators: ambiguity and mislabelling are refused, not silently accepted
# ---------------------------------------------------------------------------------------


def test_a_medium_resolved_twice_in_one_corpus_is_refused() -> None:
    """One medium, two competing resolutions in the same corpus: the ambiguity gate."""

    with pytest.raises(ValidationError, match="resolved more than once"):
        CoPresenceCorpus(
            label="fixture",
            resolutions=(
                CoPresenceMediaResolution(
                    media_key="media-0", person_id=PersonId("person-0"), resolution_basis="a"
                ),
                CoPresenceMediaResolution(
                    media_key="media-0", person_id=PersonId("person-9"), resolution_basis="b"
                ),
            ),
        )


def test_a_transferable_resolution_cannot_also_name_a_person() -> None:
    with pytest.raises(ValidationError, match="not evidence about a person"):
        CoPresenceMediaResolution(
            media_key="media-0",
            person_id=PersonId("person-0"),
            transferable=True,
            resolution_basis="guest card",
        )


def test_a_live_corpus_must_name_its_source() -> None:
    with pytest.raises(ValidationError, match="must name the source contract"):
        CoPresenceCorpus(label="live")


def test_a_fixture_corpus_refuses_a_real_looking_source_ref() -> None:
    with pytest.raises(ValidationError, match="refuses a real-looking"):
        CoPresenceCorpus(label="fixture", source_contract_ref="access_rfid")


def test_a_fixture_corpus_may_name_itself() -> None:
    corpus = CoPresenceCorpus(label="fixture", source_contract_ref="fixture:demo-alderbrook")
    assert corpus.source_contract_ref == "fixture:demo-alderbrook"


# ---------------------------------------------------------------------------------------
# A live label changes nothing about scope: the caller still decides (P86-29)
# ---------------------------------------------------------------------------------------


def test_a_live_labelled_corpus_still_yields_only_the_scope_the_caller_asserts() -> None:
    """Labelling a corpus ``live`` does not itself write production-scope edges.

    Scope comes from the caller of :func:`build_copresence_edges`, never from the input
    corpus's own label — the same invariant
    ``test_a_fixture_scope_rebuild_stays_fixture_scoped_even_with_every_gate_open``
    (this file's sibling suite) proves end-to-end through a store. #623 still owns
    whether a ``live`` corpus may ever be constructed from a real feed at all.
    """

    resolutions = (
        CoPresenceMediaResolution(
            media_key="media-0", person_id=PersonId("person-0"), resolution_basis="test"
        ),
        CoPresenceMediaResolution(
            media_key="media-1", person_id=PersonId("person-1"), resolution_basis="test"
        ),
        *(
            CoPresenceMediaResolution(
                media_key=f"media-bg-{index}",
                person_id=PersonId(f"person-bg-{index}"),
                resolution_basis="test-background",
            )
            for index in range(6)
        ),
    )
    import datetime as _dt

    pair_records = tuple(
        CoPresenceScanRecord(
            scan_key=f"scan-{day}-{media}",
            media_key=media,
            location_key="gate-base",
            occurred_at=CORPUS_EPOCH + _dt.timedelta(days=day, hours=2),
            revision_ref=f"rev-{day}-{media}",
            timestamp_precision_seconds=0,
        )
        for day in (0, 1, 2, 3)
        for media in ("media-0", "media-1")
    )
    background_records = tuple(
        CoPresenceScanRecord(
            scan_key=f"bg-{day}",
            media_key=f"media-bg-{day % 6}",
            location_key="gate-summit",
            occurred_at=CORPUS_EPOCH + _dt.timedelta(days=day),
            revision_ref=f"bg-rev-{day}",
            timestamp_precision_seconds=0,
        )
        for day in range(18)
    )
    corpus = CoPresenceCorpus(
        label="live",
        source_contract_ref="access_rfid",
        records=pair_records + background_records,
        resolutions=resolutions,
    )
    _, person_household, member_people = _identity(2, members={1})
    for index in range(6):
        person_household[PersonId(f"person-bg-{index}")] = HouseholdId(f"hh-bg-{index}")
    base = GraphInputs(person_household=person_household, member_people=member_people)
    inputs = graph_inputs_from_copresence_corpus(corpus, base=base)

    edges, _ = build_copresence_edges(
        inputs, config=GRAPH, as_of=AS_OF, rebuild_version="test", scope=EvidenceScope.fixture
    )
    assert edges
    assert {edge.scope for edge in edges} == {EvidenceScope.fixture}
    assert {edge.signal_kind for edge in edges} == {GraphSignalKind.rfid_copresence}
