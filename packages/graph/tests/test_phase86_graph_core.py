"""Phase 8.6 acceptance: graph core and gated co-presence.

The frozen names from the parent plan and the subphase spec are here verbatim. Where a
test needs a store it uses ``InMemoryStore``; the PostgreSQL half of every store-level
claim runs from the shared conformance suite in ``packages/store/tests``.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from mip_contracts.activation import (
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
)
from mip_contracts.config import GraphConfig, mvp_config
from mip_contracts.domain import (
    Household,
    NewFact,
    Person,
    Slot,
    TieSummary,
)
from mip_contracts.enums import (
    ActivationState,
    AnchorKind,
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    PersonKind,
    RequirementPredicateKind,
    ResolvedBy,
    SignalFamily,
    SlotState,
    SourceKind,
    TieKind,
    TransitionTrigger,
)
from mip_contracts.errors import CoPresenceGateClosed, GraphRebuildConcurrent
from mip_contracts.first_party import CanonicalEventKind
from mip_contracts.graph_core import (
    FORBIDDEN_RELATIONSHIP_WORDS,
    TIE_EVIDENCE_PHRASE,
    GraphCoreEdge,
    GraphEndpoint,
    GraphEndpointKind,
    GraphSignalKind,
    GraphSkipReason,
    NeighborBand,
    NeighborEvidence,
    canonical_endpoints,
    graph_edge_id,
    graph_edge_set_checksum,
    precise_coordinate_like,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing.conformance.graph import copresence_edge, receipt_for
from mip_contracts.testing.memory_store import InMemoryStore
from mip_contracts.watch import AnchorIndexRow
from mip_graph import GraphEngine, build_graph_engine
from mip_graph.copresence import build_copresence_edges, lift_for, resolve_media, season_of
from mip_graph.inputs import GraphInputs, HouseholdInput, collect_inputs
from mip_graph.signals import (
    build_employer_edges,
    build_neighbor_edges,
    build_party_edges,
    normalize_employer,
)
from mip_graph.synthetic import (
    congestion_corpus,
    cross_season_corpus,
    persistence_corpus,
    single_season_corpus,
    unresolved_media_corpus,
)

AS_OF = datetime(2026, 2, 1, tzinfo=UTC)
CONFIG = mvp_config()
GRAPH = CONFIG.graph

# Two points ~110 m apart at Alderbrook's latitude: same-street band, comfortably inside it.
POINT_A = (40.3100, -100.2500)
POINT_B = (40.3110, -100.2500)
# ~1.2 km away: within two miles, outside half a mile.
POINT_C = (40.3210, -100.2500)
# ~11 km away: outside every band.
POINT_D = (40.4100, -100.2500)


# ---------------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------------


def _household(
    name: str, *, member: bool = False, geo: tuple[float, float] | None = None
) -> HouseholdInput:
    return HouseholdInput(
        household_id=HouseholdId(name),
        member_person=PersonId(f"person-{name}") if member else None,
        geo=geo,
        anchor_ref=f"anchor:person-{name}:residence_geo" if geo else None,
    )


def _inputs(*households: HouseholdInput, **kwargs) -> GraphInputs:
    members = frozenset(
        household.member_person for household in households if household.member_person is not None
    )
    return GraphInputs(households=households, member_people=members, **kwargs)


def _seed_store() -> InMemoryStore:
    """Two households — one member, one candidate — geocoded 110 m apart.

    Both hold a CONFIRMED, enrichment-sourced employment fact naming the same employer in
    two different spellings, so one seeded store exercises neighbour and employer at once.
    """

    store = InMemoryStore()
    for name, kind in (
        ("hh-member", PersonKind.member),
        ("hh-candidate", PersonKind.candidate),
    ):
        store.households[HouseholdId(name)] = Household(household_id=HouseholdId(name), label=name)
        store.people[PersonId(f"person-{name}")] = Person(
            person_id=PersonId(f"person-{name}"),
            household_id=HouseholdId(name),
            full_name=f"Person {name}",
            kind=kind,
        )
    anchors = [
        AnchorIndexRow(
            person_id=PersonId(f"person-{name}"),
            household_id=HouseholdId(name),
            anchor_kind=AnchorKind.residence_geo,
            value_normalized="alderbrook",
            geo=geo,
        )
        for name, geo in (("hh-member", POINT_A), ("hh-candidate", POINT_B))
    ]
    store.replace_anchor_index(anchors)
    for name, employer in (
        ("hh-member", "Larkmoor Paper, Inc."),
        ("hh-candidate", "larkmoor paper"),
    ):
        fact_id = store.append(
            NewFact(
                household_id=HouseholdId(name),
                category="exec_or_founder_role",
                body={"employer": employer},
                source_kind=SourceKind.enrichment,
                source_ref="parcel-1",
                source_date=AS_OF.date(),
                created_by="enrichment",
            )
        )
        store.initialize(
            HouseholdId(name),
            [
                Slot(
                    household_id=HouseholdId(name),
                    slot_name="exec_or_founder_role",
                    family=SignalFamily.capacity,
                )
            ],
        )
        store.resolve(
            HouseholdId(name),
            "exec_or_founder_role",
            SlotState.CONFIRMED,
            fact_id,
            ResolvedBy.deterministic,
        )
    return store


class _StubStore:
    """The narrow read surface ``collect_inputs`` uses, and nothing else.

    A stub rather than a seeded ``InMemoryStore`` because the claim under test is about
    what collection *counts*, and driving two booking-party revisions through the whole
    Phase 8.3 admission pipeline to reach an unassigned subject node would put the
    machinery under test somewhere other than where the assertion is.
    """

    def read_anchor_index(self):
        return [], None

    def list_households(self):
        return [HouseholdId("hh-open"), HouseholdId("hh-unassigned")]

    def snapshot(self, household_id, as_of=None):
        return SimpleNamespace(people=[], slots=[], facts=[])

    def canonical_revisions_by_kind(self, event_kind, scope, cutoff):
        if event_kind is not CanonicalEventKind.booking_party:
            return ()
        return tuple(
            SimpleNamespace(
                revision_id=f"first-party-revision-{index}",
                body=SimpleNamespace(
                    subject_node_id=f"subject-{index}", booking_key=f"booking-{index}"
                ),
            )
            for index in range(2)
        )

    def first_party_assignment(self, subject_node_id):
        return None  # Phase 8.15's authority; 8.6 never guesses one.


def _observe_access_requirements(
    store: InMemoryStore,
    *,
    include_terms: bool = True,
    record_terms: bool = True,
    terms: SourceUseTerms | None = None,
    terms_observed_at: datetime | None = None,
) -> None:
    """Record the five current access-control predicates, including source-use terms when requested."""

    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    observations = {
        RequirementPredicateKind.source_configured: ("source:access", "configured"),
        RequirementPredicateKind.source_contract_recorded: (
            "terms:access-contract",
            "recorded",
        ),
        RequirementPredicateKind.identity_map_available: ("identity-map:v1", "available"),
        RequirementPredicateKind.source_use_terms_recorded: (
            terms.terms_ref if terms is not None else "terms:access-v1",
            "copresence",
        ),
        RequirementPredicateKind.schema_version_supported: ("schema:access-v1", "supported"),
    }
    for predicate, (subject, observed) in observations.items():
        if predicate is RequirementPredicateKind.source_use_terms_recorded and not include_terms:
            continue
        store.append_requirement_observation(
            RequirementPredicateResult(
                capability=capability,
                predicate=predicate,
                satisfied=True,
                subject=subject,
                observed=observed,
                observed_at=(
                    terms_observed_at
                    if predicate is RequirementPredicateKind.source_use_terms_recorded
                    and terms_observed_at is not None
                    else AS_OF
                ),
            )
        )
    if include_terms and record_terms:
        terms = terms or SourceUseTerms(
            capability=capability,
            terms_ref="terms:access-v1",
            permitted_uses=("copresence",),
            prohibited_uses=("delivery",),
            commercial_basis=CommercialBasis.none_required,
            recorded_by="operator",
            recorded_at=AS_OF,
        )
        store.append_source_use_terms(terms)


def _open_every_access_predicate(
    store: InMemoryStore,
    *,
    record_terms: bool = True,
    terms: SourceUseTerms | None = None,
    terms_observed_at: datetime | None = None,
) -> None:
    """Flip the Phase 8.1 capability to active with every current predicate."""

    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    _observe_access_requirements(
        store,
        record_terms=record_terms,
        terms=terms,
        terms_observed_at=terms_observed_at,
    )
    store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.disabled,
            new_state=ActivationState.active,
            actor="operator",
            evidence_ref="evidence-activation",
            config_checksum="b" * 64,
            capability_fingerprint="c" * 64,
            trigger=TransitionTrigger.requirement,
            observed_state=CapabilityState.active,
        )
    )


# ---------------------------------------------------------------------------------------
# Frozen parent-plan acceptance
# ---------------------------------------------------------------------------------------


def test_graph_round_trips_and_rebuilds_identically_in_memory_and_postgres() -> None:
    """The in-memory half. ``packages/store`` runs the same claim against PostgreSQL.

    Two *independently seeded* stores rebuilt at the same as-of produce the same edge ids
    and the same content checksum. Determinism is the property the whole nightly job rests
    on: without it "the graph changed" is not information.

    Two rebuilds of one store would be the weaker claim, and it is no longer available:
    a ``rebuild_version`` names exactly one rebuild in both stores, so replaying an as-of
    instant is refused rather than silently recorded twice. Edge *identity* surviving a
    later rebuild unchanged is proved separately, by the expiry test.
    """

    first_store, second_store = _seed_store(), _seed_store()
    first = build_graph_engine(store=first_store, config=CONFIG).rebuild(as_of=AS_OF)
    second = build_graph_engine(store=second_store, config=CONFIG).rebuild(as_of=AS_OF)

    assert first.content_checksum == second.content_checksum
    assert first.rebuild_version == second.rebuild_version
    assert [edge.edge_id for edge in first_store.current_graph_edges()] == [
        edge.edge_id for edge in second_store.current_graph_edges()
    ]
    assert graph_edge_set_checksum(first_store.current_graph_edges()) == first.content_checksum
    assert first.edge_count == 2  # one neighbour edge, one shared-employer edge
    assert dict(first.by_signal) == {
        GraphSignalKind.neighbor_proximity: 1,
        GraphSignalKind.shared_employer: 1,
    }


def test_neighbor_edge_uses_distance_but_never_exposes_a_precise_coordinate() -> None:
    edges, _ = build_neighbor_edges(
        _inputs(
            _household("hh-member", member=True, geo=POINT_A),
            _household("hh-candidate", geo=POINT_B),
        ),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
    )
    assert len(edges) == 1
    evidence = edges[0].evidence
    assert isinstance(evidence, NeighborEvidence)
    assert evidence.band is NeighborBand.same_street
    assert evidence.distance_meters % 100 == 0
    assert evidence.distance_meters > 0
    serialized = edges[0].model_dump_json()
    assert "74.25" not in serialized and "40.31" not in serialized
    for anchor in evidence.anchor_refs:
        assert not precise_coordinate_like(anchor)

    # A street address in an anchor reference is ordinary content (ADR-0029, issue #589);
    # a precise coordinate is what the band abstraction exists to keep off the edge.
    accepted = NeighborEvidence(
        band=NeighborBand.same_street,
        distance_meters=100,
        anchor_refs=("12 Juniper Meadow Road", "anchor:b:residence_geo"),
    )
    assert accepted.anchor_refs[0] == "12 Juniper Meadow Road"

    with pytest.raises(ValueError, match="precise coordinate"):
        NeighborEvidence(
            band=NeighborBand.same_street,
            distance_meters=100,
            anchor_refs=("40.3115,-100.2504", "anchor:b:residence_geo"),
        )


def test_shared_employer_and_party_edges_require_source_backed_confirmed_inputs() -> None:
    """An UNCONFIRMED slot, an operator-seeded fact, or a missing assignment builds nothing."""

    store = _seed_store()
    engine = build_graph_engine(store=store, config=CONFIG)
    assert any(
        edge.signal_kind is GraphSignalKind.shared_employer for edge in store.current_graph_edges()
    ) or engine.rebuild(as_of=AS_OF)
    employer_edges = [
        edge
        for edge in store.current_graph_edges()
        if edge.signal_kind is GraphSignalKind.shared_employer
    ]
    assert len(employer_edges) == 1
    assert len(employer_edges[0].evidence.fact_refs) == 2

    # Correct the slot back to UNKNOWN: an unconfirmed employment never forms an edge.
    store.correct(HouseholdId("hh-candidate"), "exec_or_founder_role", reason="test")
    engine.rebuild(as_of=AS_OF + timedelta(days=1))
    assert not [
        edge
        for edge in store.current_graph_edges()
        if edge.signal_kind is GraphSignalKind.shared_employer
    ]

    # A party observation with no product assignment contributes nothing rather than a guess.
    edges, skips = build_party_edges(
        _inputs(_household("hh-member", member=True)),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
    )
    assert edges == []
    assert GraphSkipReason.no_member_endpoint not in skips


def test_unresolved_or_transferable_media_never_creates_a_person_edge() -> None:
    resolved, skips = resolve_media(unresolved_media_corpus(), config=GRAPH)
    counted = Counter(skips)
    assert counted[GraphSkipReason.media_unresolved] == 4
    assert counted[GraphSkipReason.media_transferable] == 4
    people = {scan.person_id for scan in resolved}
    assert {PersonId("person-0"), PersonId("person-1")} <= people
    # The transferable pass and the unmapped medium resolve to nobody at all: they are
    # not "resolved to a weak person", they are absent from the resolved set entirely.
    assert all(str(person).startswith("person-") for person in people)
    assert len(resolved) == len(unresolved_media_corpus().scans) - 8

    edges, _ = build_copresence_edges(
        unresolved_media_corpus(),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
        scope=EvidenceScope.fixture,
    )
    assert len(edges) == 1
    endpoints = {edges[0].endpoint_a.person_id, edges[0].endpoint_b.person_id}
    assert endpoints == {PersonId("person-0"), PersonId("person-1")}


def test_rfid_edges_are_impossible_to_read_or_render_while_any_gate_is_false() -> None:
    """Three layers, checked one at a time: write refusal, read exclusion, snapshot."""

    store = InMemoryStore()
    edge = copresence_edge(scope=EvidenceScope.production)
    receipt = receipt_for([edge], version="v1")

    with store.graph_rebuild_lease(rebuild_version="v1"), pytest.raises(CoPresenceGateClosed):
        store.commit_graph_rebuild(edges=[edge], receipt=receipt)

    # A fixture-scoped edge is durable, and still unreadable by every production path.
    fixture = copresence_edge(scope=EvidenceScope.fixture)
    with store.graph_rebuild_lease(rebuild_version="v2"):
        store.commit_graph_rebuild(edges=[fixture], receipt=receipt_for([fixture], version="v2"))
    engine = build_graph_engine(store=store, config=CONFIG)
    assert engine.ties(HouseholdId("hh-member-3")) == []
    assert engine.strongest_member_tie(HouseholdId("hh-member-3")) is None
    assert store.snapshot(HouseholdId("hh-member-3")).graph.strongest_tie is None

    # Open every gate and the same production edge commits and reads.
    _open_every_access_predicate(store)
    assert store.copresence_capability_active() is True
    with store.graph_rebuild_lease(rebuild_version="v3"):
        store.commit_graph_rebuild(edges=[edge], receipt=receipt_for([edge], version="v3"))
    ties = engine.ties(HouseholdId("hh-guest-9"))
    assert [tie.kind for tie in ties] == [TieKind.copresence]


def test_copresence_stays_shut_with_no_recorded_source_use_terms() -> None:
    store = InMemoryStore()
    _open_every_access_predicate(store, record_terms=False)
    assert store.copresence_capability_active() is False


def test_copresence_opens_on_recorded_terms_and_identity_map() -> None:
    store = InMemoryStore()
    _open_every_access_predicate(store)
    assert store.copresence_capability_active() is True


@pytest.mark.parametrize(
    ("case", "terms", "terms_observed_at"),
    [
        (
            "unknown_basis",
            SourceUseTerms(
                capability=CapabilityKey(kind=CapabilityKind.access_rfid),
                terms_ref="terms:unknown",
                permitted_uses=("copresence",),
                prohibited_uses=("delivery",),
                commercial_basis=CommercialBasis.unknown,
                recorded_by="operator",
                recorded_at=AS_OF,
            ),
            None,
        ),
        (
            "empty_permitted",
            SourceUseTerms(
                capability=CapabilityKey(kind=CapabilityKind.access_rfid),
                terms_ref="terms:empty",
                permitted_uses=(),
                prohibited_uses=("delivery",),
                commercial_basis=CommercialBasis.none_required,
                recorded_by="operator",
                recorded_at=AS_OF,
            ),
            None,
        ),
        (
            "future_terms",
            SourceUseTerms(
                capability=CapabilityKey(kind=CapabilityKind.access_rfid),
                terms_ref="terms:future",
                permitted_uses=("copresence",),
                prohibited_uses=("delivery",),
                commercial_basis=CommercialBasis.none_required,
                recorded_by="operator",
                recorded_at=AS_OF + timedelta(days=1),
            ),
            AS_OF,
        ),
        (
            "stale_observation",
            SourceUseTerms(
                capability=CapabilityKey(kind=CapabilityKind.access_rfid),
                terms_ref="terms:stale",
                permitted_uses=("copresence",),
                prohibited_uses=("delivery",),
                commercial_basis=CommercialBasis.none_required,
                recorded_by="operator",
                recorded_at=AS_OF,
            ),
            AS_OF - timedelta(days=1),
        ),
    ],
)
def test_invalid_or_stale_source_terms_keep_copresence_shut(
    case: str,
    terms: SourceUseTerms,
    terms_observed_at: datetime | None,
) -> None:
    store = InMemoryStore()
    _open_every_access_predicate(
        store,
        terms=terms,
        terms_observed_at=terms_observed_at,
    )
    assert store.copresence_capability_active() is False, case


def test_unicode_source_terms_overlap_keeps_copresence_shut() -> None:
    terms = SourceUseTerms(
        capability=CapabilityKey(kind=CapabilityKind.access_rfid),
        terms_ref="terms:unicode",
        permitted_uses=("Straße",),
        prohibited_uses=("STRASSE",),
        commercial_basis=CommercialBasis.none_required,
        recorded_by="operator",
        recorded_at=AS_OF,
    )
    store = InMemoryStore()
    _open_every_access_predicate(store, terms=terms)
    assert store.copresence_capability_active() is False


def test_newer_source_terms_revision_rejects_an_older_observation() -> None:
    current = SourceUseTerms(
        capability=CapabilityKey(kind=CapabilityKind.access_rfid),
        terms_ref="terms:revisioned",
        permitted_uses=("copresence",),
        prohibited_uses=("delivery",),
        commercial_basis=CommercialBasis.none_required,
        recorded_by="operator",
        recorded_at=AS_OF,
    )
    newer = current.model_copy(update={"recorded_at": AS_OF + timedelta(hours=1)})
    store = InMemoryStore()
    _open_every_access_predicate(store, terms=current)
    store.append_source_use_terms(newer)
    assert store.copresence_capability_active() is False


def test_latest_disabled_transition_closes_copresence() -> None:
    store = InMemoryStore()
    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    _open_every_access_predicate(store)
    assert store.copresence_capability_active() is True
    store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.active,
            new_state=ActivationState.disabled,
            actor="operator",
            evidence_ref="evidence-disabled",
            config_checksum="d" * 64,
            capability_fingerprint="e" * 64,
            trigger=TransitionTrigger.config,
            observed_state=CapabilityState.disabled,
        )
    )
    assert store.copresence_capability_active() is False


def test_fixture_scope_copresence_is_unaffected_by_the_capability_state() -> None:
    store = InMemoryStore()
    fixture = copresence_edge(scope=EvidenceScope.fixture)
    with store.graph_rebuild_lease(rebuild_version="fixture-gated"):
        store.commit_graph_rebuild(
            edges=[fixture], receipt=receipt_for([fixture], version="fixture-gated")
        )
    assert store.copresence_capability_active() is False
    assert store.current_graph_edges(scope=EvidenceScope.fixture) == [fixture]
    assert build_graph_engine(store=store, config=CONFIG).ties(HouseholdId("hh-member-3")) == []


def test_referral_output_never_asserts_friend_family_or_other_relationship_type() -> None:
    """Not "discouraged" — unrepresentable, at the model, the phrase and the enum."""

    for phrase in TIE_EVIDENCE_PHRASE.values():
        words = set(phrase.replace("[", "").replace("]", "").lower().split())
        assert not words & FORBIDDEN_RELATIONSHIP_WORDS, phrase

    assert set(TIE_EVIDENCE_PHRASE) == set(GraphSignalKind)
    assert not {"relationship", "relationship_type", "relation"} & set(TieSummary.model_fields)
    assert not {"relationship", "relationship_type", "relation"} & set(GraphCoreEdge.model_fields)
    with pytest.raises(ValueError):
        NeighborEvidence(
            band=NeighborBand.same_street,
            distance_meters=100,
            anchor_refs=("anchor:a:residence_geo", "anchor:b:residence_geo"),
            relationship="friend",  # type: ignore[call-arg]
        )

    store = _seed_store()
    engine = build_graph_engine(store=store, config=CONFIG)
    engine.rebuild(as_of=AS_OF)
    tie = engine.strongest_member_tie(HouseholdId("hh-candidate"))
    assert tie is not None
    assert tie.evidence_phrase == "lives near [Member]"


# ---------------------------------------------------------------------------------------
# Additional locked names
# ---------------------------------------------------------------------------------------


def test_edge_identity_is_deterministic_undirected_and_duplicate_proof() -> None:
    member = GraphEndpoint(
        endpoint_kind=GraphEndpointKind.person,
        household_id=HouseholdId("hh-member"),
        person_id=PersonId("person-1"),
        is_member=True,
        identity_provenance="roster",
    )
    candidate = GraphEndpoint(
        endpoint_kind=GraphEndpointKind.household,
        household_id=HouseholdId("hh-candidate"),
        identity_provenance="household",
    )
    forward = graph_edge_id(
        signal_kind=GraphSignalKind.neighbor_proximity,
        endpoint_a=member,
        endpoint_b=candidate,
        evidence_key="same_street",
    )
    reverse = graph_edge_id(
        signal_kind=GraphSignalKind.neighbor_proximity,
        endpoint_a=candidate,
        endpoint_b=member,
        evidence_key="same_street",
    )
    assert forward == reverse
    assert forward.startswith("graph-edge-")
    assert (
        graph_edge_id(
            signal_kind=GraphSignalKind.shared_employer,
            endpoint_a=member,
            endpoint_b=candidate,
            evidence_key="same_street",
        )
        != forward
    )
    # The stored order is canonical, so a caller cannot persist the pair "backwards".
    ordered_a, ordered_b = canonical_endpoints(member, candidate)
    assert ordered_a.sort_key < ordered_b.sort_key
    assert canonical_endpoints(candidate, member) == (ordered_a, ordered_b)


def test_congestion_normalization_defeats_base_rate_false_pairs() -> None:
    """The corpus is exactly independent, so the expected lift is arithmetic, not luck."""

    assert lift_for(64, 128, 128, 255) == pytest.approx(0.99609, rel=1e-4)
    edges, skips = build_copresence_edges(
        congestion_corpus(),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
        scope=EvidenceScope.fixture,
    )
    assert edges == []
    counted = Counter(skips)
    assert counted[GraphSkipReason.copresence_below_lift] == 28  # every pair of eight
    assert counted[GraphSkipReason.copresence_below_persistence] == 0

    # Naive counting would have built all 28: each pair shares 64 distinct days.
    resolved, _ = resolve_media(congestion_corpus(), config=GRAPH)
    assert len({scan.person_id for scan in resolved}) == 8


def test_persistence_requires_distinct_days_and_weights_cross_season_recurrence() -> None:
    edges, skips = build_copresence_edges(
        persistence_corpus(),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
        scope=EvidenceScope.fixture,
    )
    assert len(edges) == 1
    assert edges[0].evidence.distinct_days == 4
    # The guest is refused for persistence, not for lift — the distinction under test.
    assert Counter(skips)[GraphSkipReason.copresence_below_persistence] == 1
    assert Counter(skips)[GraphSkipReason.copresence_below_lift] == 0

    def strength(corpus) -> float:
        built, _ = build_copresence_edges(
            corpus,
            config=GRAPH,
            as_of=AS_OF,
            rebuild_version="v1",
            scope=EvidenceScope.fixture,
        )
        assert len(built) == 1
        return built[0].strength

    cross = strength(cross_season_corpus())
    same = strength(single_season_corpus())
    assert cross > same
    assert cross == pytest.approx(same * GRAPH.copresence_cross_season_multiplier, rel=1e-6)
    assert season_of(datetime(2026, 3, 1, tzinfo=UTC)) == "2025-2026"
    assert season_of(datetime(2026, 12, 1, tzinfo=UTC)) == "2026-2027"


def test_superseded_employment_or_moved_anchor_expires_the_edge_on_rebuild() -> None:
    store = _seed_store()
    engine = build_graph_engine(store=store, config=CONFIG)
    engine.rebuild(as_of=AS_OF)
    assert len(store.current_graph_edges()) == 2

    # The candidate household moves out of every band. Its neighbour edge stops standing.
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=PersonId("person-hh-member"),
                household_id=HouseholdId("hh-member"),
                anchor_kind=AnchorKind.residence_geo,
                value_normalized="alderbrook",
                geo=POINT_A,
            ),
            AnchorIndexRow(
                person_id=PersonId("person-hh-candidate"),
                household_id=HouseholdId("hh-candidate"),
                anchor_kind=AnchorKind.residence_geo,
                value_normalized="brackett",
                geo=POINT_D,
            ),
        ]
    )
    receipt = engine.rebuild(as_of=AS_OF + timedelta(days=1))
    # Only the neighbour edge is retired: the employer edge keeps its deterministic id,
    # so an edge whose evidence still stands survives a rebuild rather than churning.
    assert receipt.expired_count == 1
    kinds = {edge.signal_kind for edge in store.current_graph_edges()}
    assert kinds == {GraphSignalKind.shared_employer}

    history = store.expired_graph_edges()
    assert any(row.edge.signal_kind is GraphSignalKind.neighbor_proximity for row in history)
    assert all(row.expiry_reason.value == "superseded_by_rebuild" for row in history)


def test_strongest_tie_is_deterministic() -> None:
    store = _seed_store()
    engine = build_graph_engine(store=store, config=CONFIG)
    engine.rebuild(as_of=AS_OF)

    ties = engine.ties(HouseholdId("hh-candidate"))
    assert [tie.kind for tie in ties] == [TieKind.neighbor, TieKind.employer]
    assert ties == engine.ties(HouseholdId("hh-candidate"))  # stable across calls
    strongest = engine.strongest_member_tie(HouseholdId("hh-candidate"))
    assert strongest is not None and strongest.kind is TieKind.neighbor


def test_missing_tie_returns_none_with_no_boost_and_no_penalty() -> None:
    """The F4.4 asymmetry the stub used to exercise for free, now against real machinery."""

    store = _seed_store()
    engine = build_graph_engine(store=store, config=CONFIG)
    engine.rebuild(as_of=AS_OF)

    assert engine.strongest_member_tie(HouseholdId("hh-nobody")) is None
    assert engine.ties(HouseholdId("hh-nobody")) == []
    snapshot = store.snapshot(HouseholdId("hh-member"))
    assert snapshot.graph.strongest_tie is None or isinstance(
        snapshot.graph.strongest_tie, TieSummary
    )


def test_rebuild_lease_recovery_never_exposes_a_partial_edge_set() -> None:
    """A crashed rebuild leaves the prior set intact and releases the lease."""

    store = _seed_store()
    engine = build_graph_engine(store=store, config=CONFIG)
    engine.rebuild(as_of=AS_OF)
    before = [edge.edge_id for edge in store.current_graph_edges()]

    class _Boom(RuntimeError):
        pass

    with pytest.raises(_Boom), store.graph_rebuild_lease(rebuild_version="crashing"):
        raise _Boom("the rebuild died mid-flight")

    assert [edge.edge_id for edge in store.current_graph_edges()] == before
    engine.rebuild(as_of=AS_OF + timedelta(days=1))  # lease released, next rebuild proceeds
    assert [edge.edge_id for edge in store.current_graph_edges()] != []

    with store.graph_rebuild_lease(rebuild_version="holder"):
        loser = store.graph_rebuild_lease(rebuild_version="loser")
        with pytest.raises(GraphRebuildConcurrent):
            loser.__enter__()


# ---------------------------------------------------------------------------------------
# Builder behaviour and configuration
# ---------------------------------------------------------------------------------------


def test_neighbor_bands_are_configuration_and_strength_falls_monotonically() -> None:
    for geo, expected in (
        (POINT_B, NeighborBand.same_street),
        (POINT_C, NeighborBand.within_two_miles),
    ):
        edges, _ = build_neighbor_edges(
            _inputs(
                _household("hh-member", member=True, geo=POINT_A),
                _household("hh-candidate", geo=geo),
            ),
            config=GRAPH,
            as_of=AS_OF,
            rebuild_version="v1",
        )
        assert edges[0].evidence.band is expected
        assert edges[0].strength == GRAPH.band_strength[expected]

    edges, skips = build_neighbor_edges(
        _inputs(
            _household("hh-member", member=True, geo=POINT_A),
            _household("hh-candidate", geo=POINT_D),
        ),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
    )
    # A pair outside every band is the ordinary case, not a counted skip: nothing was
    # refused, there was simply no edge to build.
    assert edges == []
    assert skips == []

    with pytest.raises(ValueError, match="monotonically"):
        GraphConfig(
            band_strength={
                NeighborBand.same_street: 0.1,
                NeighborBand.within_half_mile: 0.5,
                NeighborBand.within_two_miles: 0.2,
            }
        )
    with pytest.raises(ValueError, match="TTL of zero days"):
        GraphConfig(ttl_days={kind: 0 for kind in GraphSignalKind})


def test_an_ungeocoded_household_produces_no_edge_rather_than_a_weak_negative() -> None:
    edges, skips = build_neighbor_edges(
        _inputs(
            _household("hh-member", member=True, geo=POINT_A),
            _household("hh-candidate"),
        ),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
    )
    assert edges == []
    assert Counter(skips)[GraphSkipReason.anchor_missing] == 1


def test_an_invalid_input_skips_one_edge_with_a_reason_and_never_aborts_the_rebuild() -> None:
    """Spec §9. The rail firing is the rail working; the nightly job must survive it.

    An anchor reference carrying a precise coordinate is refused by the contract
    validator. That must cost exactly one edge — the *other* pair still builds — rather
    than raising out of the builder and killing the whole rebuild.
    """

    poisoned = _household("hh-poison", geo=POINT_B)
    poisoned = HouseholdInput(
        household_id=poisoned.household_id,
        member_person=None,
        geo=POINT_B,
        anchor_ref="anchor:40.3115,-100.2504:residence_geo",
    )
    edges, skips = build_neighbor_edges(
        _inputs(
            _household("hh-member", member=True, geo=POINT_A),
            _household("hh-candidate", geo=POINT_B),
            poisoned,
        ),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
    )
    assert Counter(skips)[GraphSkipReason.evidence_refused] == 1
    # The clean member/candidate pair is unaffected.
    assert [edge.endpoint_a.household_id for edge in edges] == [HouseholdId("hh-candidate")]
    for edge in edges:
        for anchor in edge.evidence.anchor_refs:
            assert not precise_coordinate_like(anchor)


def test_employer_normalization_is_recorded_and_unnormalizable_names_are_skipped() -> None:
    assert normalize_employer("Larkmoor Paper, Inc.") == normalize_employer("larkmoor paper")
    assert normalize_employer("The Company LLC") == ""

    member = _household("hh-member", member=True)
    candidate = _household("hh-candidate")
    edges, _ = build_employer_edges(
        _inputs(
            member.__class__(**{**member.__dict__, "employer_facts": (("fact-1", "Acme Inc"),)}),
            candidate.__class__(
                **{**candidate.__dict__, "employer_facts": (("fact-2", "ACME, Incorporated"),)}
            ),
        ),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
    )
    assert len(edges) == 1
    assert edges[0].evidence.normalization_rule == "employer-normalization-v1"
    assert edges[0].evidence.fact_refs == ("fact-1", "fact-2")

    _, skips = build_employer_edges(
        _inputs(
            member.__class__(**{**member.__dict__, "employer_facts": (("fact-1", "The LLC"),)}),
        ),
        config=GRAPH,
        as_of=AS_OF,
        rebuild_version="v1",
    )
    assert GraphSkipReason.employer_unnormalizable in skips


def test_every_edge_expires_and_the_ttl_is_per_kind_configuration() -> None:
    store = _seed_store()
    build_graph_engine(store=store, config=CONFIG).rebuild(as_of=AS_OF)
    for edge in store.current_graph_edges():
        expected = timedelta(days=GRAPH.ttl_days[edge.signal_kind])
        assert edge.expires_at == edge.as_of + expected
        assert edge.expires_at > edge.as_of


def test_a_fixture_scope_rebuild_stays_fixture_scoped_even_with_every_gate_open() -> None:
    """The caller's scope wins over the capability state.

    A fixture-scope rebuild reads fixture-scope scans, so its co-presence edges are
    fixture-scope too. Deriving the scope from the capability alone let a synthetic corpus
    write *production* edges into the flat projection the dossier and the digest read —
    synthetic scan data reaching a real render, which is the one failure the three gate
    layers exist to make impossible and which all three of them passed.
    """

    store = _seed_store()
    _open_every_access_predicate(store)
    engine = build_graph_engine(store=store, config=CONFIG)
    receipt = engine.rebuild(as_of=AS_OF, inputs=persistence_corpus(), scope=EvidenceScope.fixture)

    built = store.current_graph_edges()
    assert [edge.signal_kind for edge in built] == [GraphSignalKind.rfid_copresence]
    assert {edge.scope for edge in built} == {EvidenceScope.fixture}
    assert receipt.copresence_included is True
    # Fixture scope is excluded from the projection, so nothing renderable was produced.
    assert store.snapshot(HouseholdId("hh-0")).graph.strongest_tie is None

    # The production rebuild that follows is unaffected: gates open, scope production.
    production = engine.rebuild(
        as_of=AS_OF + timedelta(days=1),
        inputs=persistence_corpus(),
        scope=EvidenceScope.production,
    )
    assert production.copresence_gated is False
    assert {edge.scope for edge in store.current_graph_edges()} == {EvidenceScope.production}


def test_a_dropped_party_assignment_is_counted_rather_than_silently_missing() -> None:
    """Spec §9. A read-time drop is still a skip the receipt has to name.

    An observation whose subject node has no product assignment never reaches a builder,
    so the builders' own ``party_link_incomplete`` rail cannot see it. Once linking is
    live this is the likeliest reason an expected party edge is absent, and an operator
    reading a silent receipt has no way to tell it from a party that never happened.
    """

    inputs = collect_inputs(_StubStore(), as_of=AS_OF, scope=EvidenceScope.production)
    counted = Counter(inputs.collection_skips)

    assert inputs.party_observations == ()
    assert counted[GraphSkipReason.party_link_incomplete] == 2


def test_a_rebuild_receipt_states_its_skips_and_partitions_its_edge_count() -> None:
    store = _seed_store()
    receipt = build_graph_engine(store=store, config=CONFIG).rebuild(as_of=AS_OF)
    assert sum(count for _, count in receipt.by_signal) == receipt.edge_count
    assert receipt.copresence_included is False
    assert receipt.copresence_gated is True
    assert receipt.engine_version.startswith("graph-engine-")


def test_the_engine_satisfies_the_graph_conformance_suite() -> None:
    from mip_contracts.testing.conformance import check_graph_conformance

    store = _seed_store()
    engine: GraphEngine = build_graph_engine(store=store, config=CONFIG)
    engine.rebuild(as_of=AS_OF)
    check_graph_conformance(engine)
