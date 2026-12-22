"""Phase 8.6 graph core, held to the same suite as the in-memory store.

The shared conformance checks run here against PostgreSQL 16, plus the things only a real
database can prove: that the co-presence guard refuses a raw-SQL bypass, that edge history
cannot be rewritten below the write API, and that a gate revoked after activation closes
co-presence again immediately.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from mip_contracts.activation import (
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
)
from mip_contracts.enums import (
    ActivationState,
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    RequirementPredicateKind,
    TransitionTrigger,
)
from mip_contracts.errors import CoPresenceGateClosed
from mip_contracts.graph_core import GraphSignalKind, graph_edge_set_checksum
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing.conformance.graph import (
    GRAPH_CORE_CHECKS,
    commit,
    copresence_edge,
    employer_edge,
    neighbor_edge,
    receipt_for,
    seed_conformance_households,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_store import PostgresStore

AS_OF = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.mark.parametrize("check", GRAPH_CORE_CHECKS, ids=lambda check: check.__name__)
def test_memory_and_postgres_graph_stores_pass_the_same_conformance_suite(pg_store, check) -> None:
    check(pg_store)


def test_graph_round_trips_and_rebuilds_identically_in_memory_and_postgres(pg_store) -> None:
    """The PostgreSQL half of the frozen name.

    The same edge set committed to both stores has to produce the same content checksum,
    which is what "identically" has to mean for a claim anyone can check: not that the two
    implementations look alike, but that they hash alike.
    """

    memory = InMemoryStore()
    seed_conformance_households(memory)
    seed_conformance_households(pg_store)

    edges = [neighbor_edge(), employer_edge()]
    memory_receipt = commit(memory, edges, version="graph-rebuild-1")
    pg_receipt = commit(pg_store, edges, version="graph-rebuild-1")

    assert memory_receipt.content_checksum == pg_receipt.content_checksum
    assert graph_edge_set_checksum(memory.current_graph_edges()) == graph_edge_set_checksum(
        pg_store.current_graph_edges()
    )
    assert [edge.edge_id for edge in memory.current_graph_edges()] == [
        edge.edge_id for edge in pg_store.current_graph_edges()
    ]


def test_forged_production_rfid_row_is_refused_by_the_database_guard(pg_store) -> None:
    """A caller that skips the repository is still refused, by name, inside the database."""

    seed_conformance_households(pg_store)
    edge = copresence_edge(scope=EvidenceScope.production)
    with (
        pg_store.graph_rebuild_lease(rebuild_version="v1"),
        pytest.raises(CoPresenceGateClosed),
    ):
        pg_store.commit_graph_rebuild(edges=[edge], receipt=receipt_for([edge], version="v1"))

    # Now go around the repository entirely and INSERT the row by hand.
    commit(pg_store, [neighbor_edge()], version="v-seed")
    document = edge.model_copy(update={"rebuild_version": "v-seed"}).model_dump(mode="json")
    with pytest.raises(psycopg.DatabaseError, match="access_rfid"):
        pg_store._conn.execute(
            """INSERT INTO graph_core_edge(edge_id,signal_kind,endpoint_a_kind,
                   endpoint_a_household,endpoint_a_person,endpoint_a_is_member,
                   endpoint_b_kind,endpoint_b_household,endpoint_b_person,
                   endpoint_b_is_member,evidence_json,strength,as_of,expires_at,
                   source_records,rebuild_version,scope,edge_json)
               VALUES(%s,'rfid_copresence','person',%s,%s,TRUE,'person',%s,%s,TRUE,
                   %s,%s,%s,%s,%s,'v-seed','production',%s)""",
            (
                document["edge_id"],
                document["endpoint_a"]["household_id"],
                document["endpoint_a"]["person_id"],
                document["endpoint_b"]["household_id"],
                document["endpoint_b"]["person_id"],
                Jsonb(document["evidence"]),
                document["strength"],
                document["as_of"],
                document["expires_at"],
                Jsonb(document["source_records"]),
                Jsonb(document),
            ),
        )
    pg_store._conn.rollback()


def test_graph_edge_history_cannot_be_rewritten_below_the_write_api(pg_store) -> None:
    seed_conformance_households(pg_store)
    commit(pg_store, [neighbor_edge(), employer_edge()], version="v1")
    commit(pg_store, [neighbor_edge()], version="v2", expired=1)
    assert len(pg_store.expired_graph_edges()) == 1

    with pytest.raises(psycopg.DatabaseError, match="append-only"):
        pg_store._conn.execute("UPDATE graph_edge_history SET expiry_reason='ttl_elapsed'")
    pg_store._conn.rollback()
    with pytest.raises(psycopg.DatabaseError, match="append-only"):
        pg_store._conn.execute("DELETE FROM graph_edge_history")
    pg_store._conn.rollback()


def test_neighbor_evidence_with_an_address_is_refused_by_the_ddl_not_only_the_model(
    pg_store,
) -> None:
    """The Python validator and the DDL CHECK are two layers of one privacy rail."""

    seed_conformance_households(pg_store)
    commit(pg_store, [neighbor_edge()], version="v1")
    hit = pg_store._conn.execute(
        "SELECT graph_precise_coordinate_like('anchor at 40.3115,-100.2504') AS hit"
    ).fetchone()
    assert hit["hit"] is True
    for clean_ref in ("anchor:person-a:residence_geo", "12 Juniper Meadow Road"):
        clean = pg_store._conn.execute(
            "SELECT graph_precise_coordinate_like(%s) AS hit", (clean_ref,)
        ).fetchone()
        assert clean["hit"] is False, clean_ref
    gone = pg_store._conn.execute(
        "SELECT 1 FROM pg_proc WHERE proname = 'graph_address_like'"
    ).fetchone()
    assert gone is None, "ADR-0029 dropped the address-shape DDL function"


def test_the_flat_projection_is_derived_and_carries_the_conservative_phrase(pg_store) -> None:
    seed_conformance_households(pg_store)
    commit(pg_store, [neighbor_edge()], version="v1")
    rows = pg_store._conn.execute(
        "SELECT kind, evidence_phrase, edge_id FROM graph_edge ORDER BY household_id"
    ).fetchall()
    assert [row["kind"] for row in rows] == ["neighbor"]
    assert [row["evidence_phrase"] for row in rows] == ["lives near [Member]"]
    assert all(row["edge_id"].startswith("graph-edge-") for row in rows)

    # The snapshot reads the projection, so the conservative phrase reaches the tie the
    # assembler already consumes — without the edge evidence following it out of the store.
    snapshot = pg_store.snapshot("hh-candidate")
    assert snapshot.graph.strongest_tie is not None
    assert snapshot.graph.strongest_tie.evidence_phrase == "lives near [Member]"
    assert snapshot.graph.strongest_tie.evidence.distance_band == "same_street"


def _activation_store(dsn: str) -> PostgresStore:
    """A store speaking with the dedicated Phase 8.1 activation authority.

    Opening a gate is not an ordinary runtime write, and the registry says so with a
    separate role. The graph gets no say in it — which is the point of a gate.
    """

    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    connection.execute("SET SESSION AUTHORIZATION activation_operator")
    return PostgresStore(connection)


def _observe_access_requirements(
    activation: PostgresStore,
    *,
    include_terms: bool = True,
    record_terms: bool = True,
    terms: SourceUseTerms | None = None,
    terms_observed_at: datetime | None = None,
) -> None:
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
        activation.append_requirement_observation(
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
        activation.append_source_use_terms(
            terms
            or SourceUseTerms(
                capability=capability,
                terms_ref="terms:access-v1",
                permitted_uses=("copresence",),
                prohibited_uses=("delivery",),
                commercial_basis=CommercialBasis.none_required,
                recorded_by="operator",
                recorded_at=AS_OF,
            )
        )


def _activate_access(
    activation: PostgresStore,
    *,
    record_terms: bool = True,
    terms: SourceUseTerms | None = None,
    terms_observed_at: datetime | None = None,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    _observe_access_requirements(
        activation,
        record_terms=record_terms,
        terms=terms,
        terms_observed_at=terms_observed_at,
    )
    activation.append_activation_transition(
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


def test_an_active_capability_with_a_revoked_gate_closes_copresence_again(dsn, pg_store) -> None:
    """Activation alone is not the gate: a later revocation shuts co-presence immediately."""

    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    activation = _activation_store(dsn)
    try:
        _activate_access(activation)

        seed_conformance_households(pg_store)
        assert pg_store.copresence_capability_active() is True
        edge = copresence_edge(scope=EvidenceScope.production)
        commit(pg_store, [edge], version="v1")
        assert len(pg_store.current_graph_edges(scope=EvidenceScope.production)) == 1

        activation.append_requirement_observation(
            RequirementPredicateResult(
                capability=capability,
                predicate=RequirementPredicateKind.source_use_terms_recorded,
                satisfied=False,
                subject="terms:access-v2",
                observed="terms withdrawn",
                observed_at=AS_OF,
            )
        )
        assert pg_store.copresence_capability_active() is False
        with (
            pg_store.graph_rebuild_lease(rebuild_version="v2"),
            pytest.raises(CoPresenceGateClosed),
        ):
            pg_store.commit_graph_rebuild(edges=[edge], receipt=receipt_for([edge], version="v2"))

        # And the store is not trapped: a rebuild that *drops* the now-ungated edge has to
        # succeed, or revocation would be the one act the system cannot carry out. History
        # records what an edge was, so it is deliberately not behind the same guard.
        commit(pg_store, [neighbor_edge()], version="v3", expired=1)
        assert pg_store.current_graph_edges(scope=EvidenceScope.production) == [
            edge_row
            for edge_row in pg_store.current_graph_edges()
            if edge_row.signal_kind is not GraphSignalKind.rfid_copresence
        ]
        assert [row.edge.edge_id for row in pg_store.expired_graph_edges()] == [edge.edge_id]
    finally:
        activation.close()


def test_copresence_stays_shut_with_no_recorded_source_use_terms(dsn, pg_store) -> None:
    activation = _activation_store(dsn)
    try:
        _activate_access(activation, record_terms=False)
        assert pg_store.copresence_capability_active() is False
    finally:
        activation.close()


def test_copresence_opens_on_recorded_terms_and_identity_map(dsn, pg_store) -> None:
    activation = _activation_store(dsn)
    try:
        _activate_access(activation)
        assert pg_store.copresence_capability_active() is True
        seed_conformance_households(pg_store)
        edge = copresence_edge(scope=EvidenceScope.production)
        commit(pg_store, [edge], version="terms-open")
        assert [
            row.edge_id for row in pg_store.current_graph_edges(scope=EvidenceScope.production)
        ] == [edge.edge_id]
    finally:
        activation.close()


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
    dsn,
    pg_store,
    case: str,
    terms: SourceUseTerms,
    terms_observed_at: datetime | None,
) -> None:
    activation = _activation_store(dsn)
    try:
        _activate_access(
            activation,
            terms=terms,
            terms_observed_at=terms_observed_at,
        )
        assert pg_store.copresence_capability_active() is False, case
    finally:
        activation.close()


def test_unicode_source_terms_overlap_keeps_copresence_shut(dsn, pg_store) -> None:
    terms = SourceUseTerms(
        capability=CapabilityKey(kind=CapabilityKind.access_rfid),
        terms_ref="terms:unicode",
        permitted_uses=("Straße",),
        prohibited_uses=("STRASSE",),
        commercial_basis=CommercialBasis.none_required,
        recorded_by="operator",
        recorded_at=AS_OF,
    )
    activation = _activation_store(dsn)
    try:
        _activate_access(activation, terms=terms)
        assert pg_store.copresence_capability_active() is False
    finally:
        activation.close()


def test_newer_source_terms_revision_rejects_an_older_observation(dsn, pg_store) -> None:
    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    current = SourceUseTerms(
        capability=capability,
        terms_ref="terms:revisioned",
        permitted_uses=("copresence",),
        prohibited_uses=("delivery",),
        commercial_basis=CommercialBasis.none_required,
        recorded_by="operator",
        recorded_at=AS_OF,
    )
    newer = current.model_copy(update={"recorded_at": AS_OF + timedelta(hours=1)})
    activation = _activation_store(dsn)
    try:
        _activate_access(activation, terms=current)
        activation.append_source_use_terms(newer)
        assert pg_store.copresence_capability_active() is False
    finally:
        activation.close()


def test_python_and_sql_copresence_gate_answers_agree(dsn, pg_store) -> None:
    activation = _activation_store(dsn)
    try:
        _activate_access(activation)
        sql_answer = pg_store._conn.execute(
            "SELECT graph_copresence_gates_open() AS open"
        ).fetchone()["open"]
        assert pg_store.copresence_capability_active() is sql_answer is True

        activation.append_requirement_observation(
            RequirementPredicateResult(
                capability=CapabilityKey(kind=CapabilityKind.access_rfid),
                predicate=RequirementPredicateKind.identity_map_available,
                satisfied=False,
                subject="identity-map:v2",
                observed="identity map withdrawn",
                observed_at=AS_OF,
            )
        )
        sql_answer = pg_store._conn.execute(
            "SELECT graph_copresence_gates_open() AS open"
        ).fetchone()["open"]
        assert pg_store.copresence_capability_active() is sql_answer is False
    finally:
        activation.close()


def test_latest_disabled_transition_closes_copresence(dsn, pg_store) -> None:
    activation = _activation_store(dsn)
    try:
        capability = CapabilityKey(kind=CapabilityKind.access_rfid)
        _activate_access(activation)
        assert pg_store.copresence_capability_active() is True
        activation.append_activation_transition(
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
        assert pg_store.copresence_capability_active() is False
    finally:
        activation.close()


def test_fixture_scope_copresence_is_unaffected_by_the_capability_state(pg_store) -> None:
    fixture = copresence_edge(scope=EvidenceScope.fixture)
    commit(pg_store, [fixture], version="fixture-gated")
    assert pg_store.copresence_capability_active() is False
    assert [row.edge_id for row in pg_store.current_graph_edges(scope=EvidenceScope.fixture)] == [
        fixture.edge_id
    ]
