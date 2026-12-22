"""Phase 8.1 activation persistence, authority and raw-SQL enforcement proofs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, Thread
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    REQUIRED_ACTIVATION_GATES,
    ActivationGateEvidenceRequest,
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
)
from mip_contracts.enums import (
    ActivationGateKind,
    ActivationState,
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    ProductionEffect,
    RenderKind,
    RenderStatus,
    RequirementPredicateKind,
    TransitionTrigger,
)
from mip_contracts.errors import (
    ActivationConcurrentTransition,
    ActivationGateMissing,
    ActivationHistoryImmutable,
    ActivationIdempotencyConflict,
    ConfigError,
)
from mip_contracts.render import RenderDoc
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import (
    check_every_activation_change_is_append_only_audited,
    check_requirement_observations_and_terms_are_append_only_audited,
    check_retired_abstract_gates_match_both_transition_stores,
)
from mip_store import PostgresStore
from mip_store.errors import translate


def _role_store(dsn: str, role: str) -> PostgresStore:
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    connection.execute(f"SET SESSION AUTHORIZATION {role}")
    return PostgresStore(connection)


@pytest.fixture()
def activation_pg_store(dsn: str, pg_store: PostgresStore):
    del pg_store  # dependency guarantees the shared database was cleaned first
    store = _role_store(dsn, "activation_operator")
    try:
        yield store
    finally:
        store.close()


@pytest.fixture()
def activation_pg_factory(dsn: str, pg_store: PostgresStore):
    opened: list[PostgresStore] = []

    class StoreWithAdminAudit:
        def __init__(self, store: PostgresStore) -> None:
            self._store = store

        def __getattr__(self, name: str):
            return getattr(self._store, name)

        @property
        def audit(self):
            return pg_store.audit

    def factory() -> StoreWithAdminAudit:
        store = _role_store(dsn, "activation_operator")
        opened.append(store)
        return StoreWithAdminAudit(store)

    yield factory
    for store in opened:
        store.close()


def _gate_request(capability: CapabilityKey) -> ActivationGateEvidenceRequest:
    return ActivationGateEvidenceRequest(
        capability=capability,
        gate=ActivationGateKind.source_contract,
        satisfied=True,
        decision_ref="decision:source-contract",
        evidence_ref="evidence:source-contract",
        actor="activation-test",
    )


def _transition_request(
    capability: CapabilityKey,
    new_state: ActivationState,
    *,
    checksum: str = "a" * 64,
) -> ActivationTransitionRequest:
    return ActivationTransitionRequest(
        capability=capability,
        expected_prior_state=ActivationState.disabled,
        new_state=new_state,
        actor="activation-test",
        evidence_ref=f"change:{new_state.value}",
        config_checksum=checksum,
    )


def _activate(store: object, capability: CapabilityKey) -> None:
    for gate in REQUIRED_ACTIVATION_GATES[capability.kind]:
        store.append_activation_gate_evidence(  # type: ignore[attr-defined]
            ActivationGateEvidenceRequest(
                capability=capability,
                gate=gate,
                satisfied=True,
                decision_ref=f"decision:{gate.value}",
                evidence_ref=f"evidence:{gate.value}",
                actor="activation-test",
            )
        )
    store.append_activation_transition(  # type: ignore[attr-defined]
        _transition_request(capability, ActivationState.active)
    )


def _deactivation_request(capability: CapabilityKey) -> ActivationTransitionRequest:
    return ActivationTransitionRequest(
        capability=capability,
        expected_prior_state=ActivationState.active,
        new_state=ActivationState.disabled,
        actor="activation-test",
        evidence_ref="change:disabled",
        config_checksum="b" * 64,
    )


def _observation(
    capability: CapabilityKey,
    predicate: RequirementPredicateKind = RequirementPredicateKind.source_contract_recorded,
) -> RequirementPredicateResult:
    return RequirementPredicateResult(
        capability=capability,
        predicate=predicate,
        inspected=True,
        satisfied=True,
        subject=f"subject:{predicate.value}",
        observed=f"observed:{predicate.value}",
        observed_at=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
    )


def _terms(capability: CapabilityKey) -> SourceUseTerms:
    return SourceUseTerms(
        capability=capability,
        terms_ref="terms:source-use",
        permitted_uses=("research",),
        prohibited_uses=("delivery",),
        commercial_basis=CommercialBasis.included,
        credential_reference="MIP_SOURCE_TOKEN",
        recorded_by="activation-test",
        recorded_at=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
    )


def test_every_activation_change_is_append_only_audited_in_both_stores(
    activation_pg_factory,
) -> None:
    check_every_activation_change_is_append_only_audited(InMemoryStore)
    check_every_activation_change_is_append_only_audited(activation_pg_factory)


def test_requirement_observations_and_terms_are_append_only_audited_in_both_stores(
    activation_pg_factory,
) -> None:
    check_requirement_observations_and_terms_are_append_only_audited(InMemoryStore)
    check_requirement_observations_and_terms_are_append_only_audited(activation_pg_factory)


def test_retired_abstract_gates_match_both_transition_stores(
    activation_pg_factory,
) -> None:
    check_retired_abstract_gates_match_both_transition_stores(InMemoryStore)
    check_retired_abstract_gates_match_both_transition_stores(activation_pg_factory)


def test_requirement_matrix_matches_contract_exactly(
    activation_pg_store: PostgresStore,
) -> None:
    actual = {
        (row["capability_kind"], row["declared_mode"], row["predicate_kind"])
        for row in activation_pg_store._fetchall(
            """SELECT capability_kind::text, declared_mode::text, predicate_kind::text
                 FROM activation_required_predicate"""
        )
    }
    expected = {
        (capability.value, mode.value, predicate.value)
        for capability, modes in CAPABILITY_REQUIREMENTS.items()
        for mode, predicates in modes.items()
        for predicate in predicates
    }
    assert actual == expected


def test_transition_scoped_fields_round_trip_in_both_stores(
    activation_pg_store: PostgresStore,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    request = _transition_request(capability, ActivationState.disabled).model_copy(
        update={
            "capability_fingerprint": "f" * 64,
            "trigger": TransitionTrigger.config,
            "observed_state": CapabilityState.pending,
        }
    )
    for store in (InMemoryStore(), activation_pg_store):
        row = store.append_activation_transition(request)
        assert row.capability_fingerprint == "f" * 64
        assert row.trigger is TransitionTrigger.config
        assert row.observed_state is CapabilityState.pending
        assert store.append_activation_transition(request) == row


def _append_active_predicate_authority(store, capability, fingerprint: str) -> None:
    for predicate in CAPABILITY_REQUIREMENTS[capability.kind][ActivationState.active]:
        store.append_requirement_observation(
            _observation(capability, predicate).model_copy(
                update={"observed_at": datetime.now(tz=UTC)}
            )
        )
    store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.disabled,
            new_state=ActivationState.active,
            actor="activation-test",
            evidence_ref="automatic:requirement",
            config_checksum="a" * 64,
            capability_fingerprint=fingerprint,
            trigger=TransitionTrigger.requirement,
            observed_state=CapabilityState.active,
        )
    )


def _raw_capability_authorized(store, capability, fingerprint: str) -> bool:
    return bool(
        store._fetchone(
            "SELECT public.activation_capability_authorized('public',%s,%s,%s) AS allowed",
            (capability.kind.value, capability.instance, fingerprint),
        )["allowed"]
    )


def _raw_phase85_effect_authorized(
    store, capability: CapabilityKey, effect: ProductionEffect, fingerprint: str
) -> bool:
    return bool(
        store._fetchone(
            "SELECT public.phase85_capability_effect_authorized('public',%s,%s,%s,%s) AS allowed",
            (capability.kind.value, capability.instance, effect.value, fingerprint),
        )["allowed"]
    )


def test_raw_sql_phase85_score_requires_exact_current_authority(
    activation_pg_store: PostgresStore, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance="phase85-score")
    fingerprint = "8" * 64
    _append_active_predicate_authority(activation_pg_store, capability, fingerprint)

    assert _raw_phase85_effect_authorized(pg_store, capability, ProductionEffect.score, fingerprint)
    assert not _raw_phase85_effect_authorized(
        pg_store, capability, ProductionEffect.score, "9" * 64
    )
    assert not _raw_phase85_effect_authorized(
        pg_store, capability, ProductionEffect.delivery, fingerprint
    )

    activation_pg_store.append_requirement_observation(
        _observation(capability, RequirementPredicateKind.source_configured).model_copy(
            update={"satisfied": False, "observed_at": datetime.now(tz=UTC)}
        )
    )
    assert not _raw_phase85_effect_authorized(
        pg_store, capability, ProductionEffect.score, fingerprint
    )


def test_raw_sql_phase85_delivery_has_separate_latest_transition(
    activation_pg_store: PostgresStore, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.new_flow_delivery)
    fingerprint = "7" * 64
    _append_active_predicate_authority(activation_pg_store, capability, fingerprint)

    assert _raw_phase85_effect_authorized(
        pg_store, capability, ProductionEffect.delivery, fingerprint
    )
    assert not _raw_phase85_effect_authorized(
        pg_store, capability, ProductionEffect.score, fingerprint
    )
    activation_pg_store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.active,
            new_state=ActivationState.disabled,
            actor="activation-test",
            evidence_ref="manual:disable-delivery",
            config_checksum="7" * 64,
            trigger=TransitionTrigger.operator,
        )
    )
    assert not _raw_phase85_effect_authorized(
        pg_store, capability, ProductionEffect.delivery, fingerprint
    )


@pytest.mark.parametrize("terminal_state", [CapabilityState.disabled, CapabilityState.suspended])
def test_raw_sql_authorization_uses_latest_transition_only(
    activation_pg_store: PostgresStore,
    pg_store: PostgresStore,
    terminal_state: CapabilityState,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    fingerprint = "b" * 64
    _append_active_predicate_authority(activation_pg_store, capability, fingerprint)
    assert _raw_capability_authorized(pg_store, capability, fingerprint)

    activation_pg_store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.active,
            new_state=(
                ActivationState.disabled
                if terminal_state is CapabilityState.disabled
                else ActivationState.active
            ),
            actor="activation-test",
            evidence_ref=f"automatic:{terminal_state.value}",
            config_checksum="a" * 64,
            capability_fingerprint=fingerprint,
            trigger=(
                TransitionTrigger.config
                if terminal_state is CapabilityState.disabled
                else TransitionTrigger.requirement
            ),
            observed_state=terminal_state,
        )
    )
    assert not _raw_capability_authorized(pg_store, capability, fingerprint)


@pytest.mark.parametrize(
    "declared_mode",
    [ActivationState.capture_only, ActivationState.fixture, ActivationState.shadow],
)
def test_raw_sql_nonproduction_mode_never_authorizes_production(
    activation_pg_store: PostgresStore,
    pg_store: PostgresStore,
    declared_mode: ActivationState,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance=declared_mode.value)
    fingerprint = "c" * 64
    activation_pg_store.append_requirement_observation(
        _observation(capability, RequirementPredicateKind.source_configured).model_copy(
            update={"observed_at": datetime.now(tz=UTC)}
        )
    )
    activation_pg_store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.disabled,
            new_state=declared_mode,
            actor="activation-test",
            evidence_ref=f"automatic:{declared_mode.value}",
            config_checksum="c" * 64,
            capability_fingerprint=fingerprint,
            trigger=TransitionTrigger.requirement,
            observed_state=CapabilityState.active,
        )
    )
    assert not _raw_capability_authorized(pg_store, capability, fingerprint)


def test_raw_sql_future_latest_observation_cannot_authorize_active(
    activation_pg_store: PostgresStore,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    for predicate in CAPABILITY_REQUIREMENTS[capability.kind][ActivationState.active]:
        observed_at = datetime.now(tz=UTC)
        if predicate is RequirementPredicateKind.identity_map_available:
            observed_at += timedelta(days=1)
        activation_pg_store.append_requirement_observation(
            _observation(capability, predicate).model_copy(update={"observed_at": observed_at})
        )
    with pytest.raises(psycopg.Error) as caught, activation_pg_store._conn.transaction():
        activation_pg_store._conn.execute(
            """INSERT INTO activation_transition
                   (transition_id,event_seq,capability_kind,capability_instance,
                    prior_state,new_state,actor,evidence_ref,config_checksum,
                    capability_fingerprint,trigger,observed_state,request_fingerprint)
               VALUES ('future-refused',0,'patron_crm',NULL,'disabled','active','test','future',
                       %s,%s,'requirement','active',%s)""",
            ("d" * 64, "e" * 64, "f" * 64),
        )
    assert caught.value.sqlstate == "MI041"


def test_requirement_fact_transaction_rollback_matches_both_stores(
    activation_pg_store: PostgresStore, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    for store in (InMemoryStore(), activation_pg_store):
        with pytest.raises(RuntimeError), store.transaction():
            store.append_requirement_observation(_observation(capability))
            store.append_source_use_terms(_terms(capability))
            raise RuntimeError("roll back")
        assert store.requirement_observations(capability) == ()
        assert store.source_use_terms(capability) == ()
    assert not [
        row
        for row in pg_store.audit
        if row.object_kind in {"activation_requirement_observation", "activation_source_use_terms"}
    ]


def test_raw_sql_observation_for_an_inapplicable_predicate_raises_MI063(
    activation_pg_store: PostgresStore,
) -> None:
    with pytest.raises(psycopg.Error) as caught, activation_pg_store._conn.transaction():
        activation_pg_store._conn.execute(
            """INSERT INTO activation_requirement_observation
                   (observation_id, event_seq, capability_kind, capability_instance,
                    predicate_kind, inspected, satisfied, subject, observed, observed_at,
                    request_fingerprint)
               VALUES ('inapplicable-observation', 0, 'patron_crm', NULL,
                       'recipient_allowed', TRUE, TRUE, 'recipient', 'allowed', now(), %s)""",
            ("8" * 64,),
        )
    assert caught.value.sqlstate == "MI063"
    assert isinstance(translate(caught.value), ActivationGateMissing)


@pytest.mark.parametrize(
    ("table", "id_column", "append"),
    [
        (
            "activation_requirement_observation",
            "observation_id",
            lambda store, capability: store.append_requirement_observation(
                _observation(capability)
            ),
        ),
        (
            "activation_source_use_terms",
            "terms_id",
            lambda store, capability: store.append_source_use_terms(_terms(capability)),
        ),
    ],
)
@pytest.mark.parametrize("statement", ["UPDATE", "DELETE"])
def test_requirement_observation_history_is_immutable(
    activation_pg_store: PostgresStore,
    pg_store: PostgresStore,
    table: str,
    id_column: str,
    append,
    statement: str,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    append(activation_pg_store, capability)
    row_id = pg_store._fetchone(
        f"SELECT {id_column} AS id FROM {table} ORDER BY event_seq DESC LIMIT 1"
    )["id"]
    sql = (
        f"UPDATE {table} SET {id_column}={id_column} WHERE {id_column}=%s"
        if statement == "UPDATE"
        else f"DELETE FROM {table} WHERE {id_column}=%s"
    )
    with pytest.raises(psycopg.Error) as caught, pg_store._conn.transaction():
        pg_store._conn.execute(sql, (row_id,))
    assert isinstance(translate(caught.value), ActivationHistoryImmutable)


def test_raw_sql_requirement_id_and_fingerprint_collisions_are_refused(
    activation_pg_store: PostgresStore,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.access_rfid)
    activation_pg_store.append_requirement_observation(_observation(capability))
    stored = activation_pg_store._fetchone(
        "SELECT observation_id, request_fingerprint FROM activation_requirement_observation"
    )
    assert stored is not None
    with pytest.raises(psycopg.errors.UniqueViolation):
        activation_pg_store._conn.execute(
            """INSERT INTO activation_requirement_observation
                   (observation_id, event_seq, capability_kind, capability_instance,
                    predicate_kind, inspected, satisfied, subject, observed, observed_at,
                    request_fingerprint)
               VALUES (%s, 0, 'access_rfid', NULL, 'identity_map_available',
                       TRUE, TRUE, 'identity', 'present', now(), %s)""",
            (stored["observation_id"], "9" * 64),
        )
    with pytest.raises(psycopg.Error) as caught, activation_pg_store._conn.transaction():
        activation_pg_store._conn.execute(
            """INSERT INTO activation_requirement_observation
                   (observation_id, event_seq, capability_kind, capability_instance,
                    predicate_kind, inspected, satisfied, subject, observed, observed_at,
                    request_fingerprint)
               VALUES ('fingerprint-conflict', 0, 'access_rfid', NULL,
                       'identity_map_available', TRUE, TRUE, 'identity', 'present', now(), %s)""",
            (stored["request_fingerprint"],),
        )
    assert caught.value.sqlstate == "MI064"
    assert isinstance(translate(caught.value), ActivationIdempotencyConflict)

    activation_pg_store.append_source_use_terms(_terms(capability))
    stored_terms = activation_pg_store._fetchone(
        "SELECT terms_id, request_fingerprint FROM activation_source_use_terms"
    )
    assert stored_terms is not None
    with pytest.raises(psycopg.errors.UniqueViolation):
        activation_pg_store._conn.execute(
            """INSERT INTO activation_source_use_terms
                   (terms_id, event_seq, capability_kind, capability_instance, terms_ref,
                    permitted_uses, prohibited_uses, commercial_basis, credential_reference,
                    recorded_by, recorded_at, request_fingerprint)
               VALUES (%s, 0, 'access_rfid', NULL, 'different', '{}', '{}', 'unknown',
                       NULL, 'activation-test', now(), %s)""",
            (stored_terms["terms_id"], "7" * 64),
        )
    with pytest.raises(psycopg.Error) as caught, activation_pg_store._conn.transaction():
        activation_pg_store._conn.execute(
            """INSERT INTO activation_source_use_terms
                   (terms_id, event_seq, capability_kind, capability_instance, terms_ref,
                    permitted_uses, prohibited_uses, commercial_basis, credential_reference,
                    recorded_by, recorded_at, request_fingerprint)
               VALUES ('terms-fingerprint-conflict', 0, 'access_rfid', NULL, 'different',
                       '{}', '{}', 'unknown', NULL, 'activation-test', now(), %s)""",
            (stored_terms["request_fingerprint"],),
        )
    assert caught.value.sqlstate == "MI065"
    assert isinstance(translate(caught.value), ActivationIdempotencyConflict)


@pytest.mark.parametrize(("inspected", "satisfied"), [(True, None), (False, True), (False, False)])
def test_raw_sql_requirement_observation_enforces_inspected_satisfaction_shape(
    activation_pg_store: PostgresStore, inspected: bool, satisfied: bool | None
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        activation_pg_store._conn.execute(
            """INSERT INTO activation_requirement_observation
                   (observation_id, event_seq, capability_kind, capability_instance,
                    predicate_kind, inspected, satisfied, subject, observed, observed_at,
                    request_fingerprint)
               VALUES (%s, 0, 'access_rfid', NULL, 'identity_map_available',
                       %s, %s, 'identity', 'observation', now(), %s)""",
            (f"shape-{uuid4().hex}", inspected, satisfied, uuid4().hex.ljust(64, "0")),
        )


@pytest.mark.parametrize("invalid_use", ["", "   ", "\t", "\u00a0", "\u2003"])
@pytest.mark.parametrize("column", ["permitted_uses", "prohibited_uses"])
def test_raw_sql_source_use_terms_rejects_blank_array_elements(
    activation_pg_store: PostgresStore, column: str, invalid_use: str
) -> None:
    permitted = [invalid_use] if column == "permitted_uses" else []
    prohibited = [invalid_use] if column == "prohibited_uses" else []
    with pytest.raises(psycopg.errors.CheckViolation):
        activation_pg_store._conn.execute(
            """INSERT INTO activation_source_use_terms
                   (terms_id, event_seq, capability_kind, capability_instance,
                    terms_ref, permitted_uses, prohibited_uses, commercial_basis,
                    credential_reference, recorded_by, recorded_at, request_fingerprint)
               VALUES (%s, 0, 'access_rfid', NULL, 'terms:test', %s, %s, 'unknown',
                       NULL, 'activation-test', now(), %s)""",
            (
                f"terms-shape-{uuid4().hex}",
                permitted,
                prohibited,
                uuid4().hex.ljust(64, "0"),
            ),
        )


def test_postgres_activation_outer_transaction_rolls_back_event_and_audit(
    activation_pg_store: PostgresStore, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    with pytest.raises(RuntimeError), activation_pg_store.transaction():
        activation_pg_store.append_activation_gate_evidence(_gate_request(capability))
        raise RuntimeError("roll back")
    assert activation_pg_store.activation_gate_evidence(capability) == ()
    assert not [row for row in pg_store.audit if row.object_kind.startswith("activation_")]


@pytest.mark.parametrize("table", ["activation_gate_evidence", "activation_transition"])
@pytest.mark.parametrize("statement", ["UPDATE", "DELETE"])
def test_raw_sql_activation_history_mutation_translates_to_typed_error(
    activation_pg_store: PostgresStore,
    pg_store: PostgresStore,
    table: str,
    statement: str,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    if table == "activation_gate_evidence":
        row = activation_pg_store.append_activation_gate_evidence(_gate_request(capability))
        row_id = row.evidence_id
        id_column = "evidence_id"
    else:
        row = activation_pg_store.append_activation_transition(
            _transition_request(capability, ActivationState.disabled)
        )
        row_id = row.transition_id
        id_column = "transition_id"
    sql = (
        f"UPDATE {table} SET actor='rewritten' WHERE {id_column}=%s"
        if statement == "UPDATE"
        else f"DELETE FROM {table} WHERE {id_column}=%s"
    )
    with pytest.raises(psycopg.Error) as caught, pg_store._conn.transaction():
        pg_store._conn.execute(sql, (row_id,))
    translated = translate(caught.value)
    assert isinstance(translated, ActivationHistoryImmutable)
    if table == "activation_gate_evidence":
        assert activation_pg_store.activation_gate_evidence(capability) == (row,)
    else:
        assert activation_pg_store.activation_transitions(capability) == (row,)


def test_raw_sql_activation_fingerprint_reuse_with_different_payload_is_rejected(
    activation_pg_store: PostgresStore,
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    row = activation_pg_store.append_activation_gate_evidence(_gate_request(capability))
    with pytest.raises(psycopg.Error) as caught, activation_pg_store._conn.transaction():
        activation_pg_store._conn.execute(
            """INSERT INTO activation_gate_evidence
                   (evidence_id, event_seq, capability_kind, capability_instance,
                    gate_kind, satisfied, decision_ref, evidence_ref, actor,
                    request_fingerprint)
               VALUES ('activation-gate-conflict', 0, 'patron_crm', NULL,
                       'source_contract', FALSE, 'different', 'different', 'different', %s)""",
            (row.request_fingerprint,),
        )
    assert isinstance(translate(caught.value), ActivationIdempotencyConflict)
    assert activation_pg_store.activation_gate_evidence(capability) == (row,)


def test_raw_sql_active_transition_cannot_bypass_current_predicate_observations(
    activation_pg_store: PostgresStore,
) -> None:
    with pytest.raises(psycopg.Error) as caught, activation_pg_store._conn.transaction():
        activation_pg_store._conn.execute(
            """INSERT INTO activation_transition
                   (transition_id, event_seq, capability_kind, capability_instance,
                    prior_state, new_state, actor, evidence_ref, config_checksum,
                    capability_fingerprint, trigger, observed_state, request_fingerprint)
               VALUES ('activation-transition-bypass', 0, 'patron_crm', NULL,
                       'disabled', 'active', 'bypass', 'bypass', %s, %s,
                       'requirement', 'active', %s)""",
            ("c" * 64, "e" * 64, "d" * 64),
        )
    assert isinstance(translate(caught.value), ActivationGateMissing)


def test_raw_sql_active_transition_cannot_use_temp_shadow_predicates(
    activation_pg_store: PostgresStore,
) -> None:
    connection = activation_pg_store._conn
    connection.execute(
        """CREATE TEMP TABLE activation_required_predicate (
               capability_kind public.capability_kind NOT NULL,
               declared_mode public.activation_state NOT NULL,
               predicate_kind public.requirement_predicate_kind NOT NULL
           )"""
    )
    connection.execute("SET search_path TO pg_temp, public")
    with pytest.raises(psycopg.Error) as caught, connection.transaction():
        connection.execute(
            """INSERT INTO public.activation_transition
                   (transition_id, event_seq, capability_kind, capability_instance,
                    prior_state, new_state, actor, evidence_ref, config_checksum,
                    capability_fingerprint, trigger, observed_state, request_fingerprint)
               VALUES ('activation-transition-temp-shadow', 0, 'patron_crm', NULL,
                       'disabled', 'active', 'bypass', 'bypass', %s, %s,
                       'requirement', 'active', %s)""",
            ("c" * 64, "e" * 64, "f" * 64),
        )
    assert isinstance(translate(caught.value), ActivationGateMissing)
    assert (
        connection.execute(
            """SELECT count(*) AS n FROM public.activation_transition
            WHERE transition_id='activation-transition-temp-shadow'"""
        ).fetchone()["n"]
        == 0
    )


@pytest.mark.parametrize("invalid_text", ["   ", "\t", "\n", " padded ", "\tvalue\n"])
@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("activation_gate_evidence", "evidence_id"),
        ("activation_gate_evidence", "decision_ref"),
        ("activation_gate_evidence", "evidence_ref"),
        ("activation_gate_evidence", "actor"),
        ("activation_transition", "transition_id"),
        ("activation_transition", "evidence_ref"),
        ("activation_transition", "actor"),
    ],
)
def test_raw_sql_rejects_whitespace_only_non_empty_activation_text(
    activation_pg_store: PostgresStore, table: str, column: str, invalid_text: str
) -> None:
    token = uuid4().hex
    if table == "activation_gate_evidence":
        values = {
            "evidence_id": f"activation-gate-{token}",
            "decision_ref": "decision",
            "evidence_ref": "evidence",
            "actor": "activation-test",
        }
        values[column] = invalid_text
        statement = """INSERT INTO public.activation_gate_evidence
                (evidence_id, event_seq, capability_kind, capability_instance,
                 gate_kind, satisfied, decision_ref, evidence_ref, actor,
                 request_fingerprint)
            VALUES (%s, 0, 'patron_crm', NULL, 'source_contract', TRUE,
                    %s, %s, %s, %s)"""
        params = (
            values["evidence_id"],
            values["decision_ref"],
            values["evidence_ref"],
            values["actor"],
            token.ljust(64, "0"),
        )
    else:
        values = {
            "transition_id": f"activation-transition-{token}",
            "evidence_ref": "evidence",
            "actor": "activation-test",
        }
        values[column] = invalid_text
        statement = """INSERT INTO public.activation_transition
                (transition_id, event_seq, capability_kind, capability_instance,
                 prior_state, new_state, actor, evidence_ref, config_checksum,
                 request_fingerprint)
            VALUES (%s, 0, 'patron_crm', NULL, 'disabled', 'disabled',
                    %s, %s, %s, %s)"""
        params = (
            values["transition_id"],
            values["actor"],
            values["evidence_ref"],
            "a" * 64,
            token.ljust(64, "0"),
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        activation_pg_store._conn.execute(statement, params)


@pytest.mark.parametrize("table", ["activation_gate_evidence", "activation_transition"])
@pytest.mark.parametrize(
    "instance",
    ["   ", "\t", "\n", "unconfigured", "UNCONFIGURED", " padded ", "\tfeed\t"],
)
def test_raw_sql_capability_instance_matches_contract_validation(
    activation_pg_store: PostgresStore, table: str, instance: str
) -> None:
    if table == "activation_gate_evidence":
        statement = """INSERT INTO activation_gate_evidence
                (evidence_id, event_seq, capability_kind, capability_instance,
                 gate_kind, satisfied, decision_ref, evidence_ref, actor, request_fingerprint)
            VALUES ('invalid-instance-gate', 0, 'watch_feed', %s, 'source_contract', TRUE,
                    'decision', 'evidence', 'activation-test', %s)"""
    else:
        statement = """INSERT INTO activation_transition
                (transition_id, event_seq, capability_kind, capability_instance,
                 prior_state, new_state, actor, evidence_ref, config_checksum,
                 request_fingerprint)
            VALUES ('invalid-instance-transition', 0, 'watch_feed', %s,
                    'disabled', 'disabled', 'activation-test', 'evidence', %s, %s)"""
    params = (
        (instance, "e" * 64)
        if table == "activation_gate_evidence"
        else (instance, "a" * 64, "e" * 64)
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        activation_pg_store._conn.execute(statement, params)


def test_activation_authority_can_append_while_ordinary_operator_is_read_only(
    dsn: str, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    request = _gate_request(capability)
    pg_store._conn.execute(
        "INSERT INTO household (household_id, label) VALUES ('unrelated-household', 'original')"
    )
    operator = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    authority = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        operator.execute("SET SESSION AUTHORIZATION operator")
        with pytest.raises(ConfigError, match="activation_operator"):
            PostgresStore(operator).require_activation_operator()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            PostgresStore(operator).append_activation_gate_evidence(request)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            PostgresStore(operator).append_requirement_observation(
                _observation(CapabilityKey(kind=CapabilityKind.access_rfid))
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            PostgresStore(operator).append_source_use_terms(
                _terms(CapabilityKey(kind=CapabilityKind.access_rfid))
            )
        assert (
            operator.execute("SELECT count(*) AS n FROM activation_gate_evidence").fetchone()["n"]
            == 0
        )

        authority.execute("SET SESSION AUTHORIZATION activation_operator")
        authority_store = PostgresStore(authority)
        authority_store.require_activation_operator()

        unrelated_dml = (
            "INSERT INTO household (household_id, label) VALUES ('forged-household', 'forged')",
            "UPDATE household SET label='forged' WHERE household_id='unrelated-household'",
            "DELETE FROM household WHERE household_id='unrelated-household'",
        )
        for statement in unrelated_dml:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                authority.execute(statement)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            authority.execute(
                """INSERT INTO audit (actor, action, object_kind, object_id)
                   VALUES ('forger', 'forged', 'activation_transition', 'forged')"""
            )

        row = authority_store.append_activation_gate_evidence(request)
        observation = authority_store.append_requirement_observation(
            _observation(CapabilityKey(kind=CapabilityKind.access_rfid))
        )
        terms = authority_store.append_source_use_terms(
            _terms(CapabilityKey(kind=CapabilityKind.access_rfid))
        )
        assert row == pg_store.latest_activation_gate_evidence(capability, request.gate)
        assert observation == pg_store.latest_requirement_observation(
            observation.capability, observation.predicate
        )
        assert terms == pg_store.latest_source_use_terms(terms.capability)
        _activate(authority_store, capability)
        latest = pg_store.latest_activation_transition(capability)
        assert latest is not None and latest.new_state is ActivationState.active
        assert len(pg_store.audit_for("activation_gate_evidence", row.evidence_id)) == 1
        assert len(pg_store.audit_for("activation_transition", latest.transition_id)) == 1
        with pytest.raises(psycopg.Error) as mutation_error:
            authority.execute(
                "UPDATE activation_gate_evidence SET actor='rewritten' WHERE evidence_id=%s",
                (row.evidence_id,),
            )
        assert mutation_error.value.sqlstate == "42501" or isinstance(
            translate(mutation_error.value), ActivationHistoryImmutable
        )
        unrelated = pg_store._conn.execute(
            "SELECT label FROM household WHERE household_id='unrelated-household'"
        ).fetchone()
        assert unrelated is not None and unrelated["label"] == "original"
        assert (
            pg_store._conn.execute(
                "SELECT count(*) AS n FROM audit WHERE actor='forger'"
            ).fetchone()["n"]
            == 0
        )
    finally:
        operator.close()
        authority.close()


def test_activation_authority_rejects_dual_operator_membership(
    dsn: str, pg_store: PostgresStore, destructive_postgres_guard
) -> None:
    role_name = f"phase81_dual_{uuid4().hex}"
    identifier = psycopg.sql.Identifier(role_name)
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(identifier),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(
        psycopg.sql.SQL("GRANT activation_operator, operator TO {}").format(identifier)
    )
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        connection.execute(psycopg.sql.SQL("SET SESSION AUTHORIZATION {}").format(identifier))
        store = PostgresStore(connection)
        with pytest.raises(ConfigError, match="least-privilege"):
            store.require_activation_operator()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            store.append_activation_gate_evidence(
                _gate_request(CapabilityKey(kind=CapabilityKind.patron_crm))
            )
        connection.execute("SET ROLE activation_operator")
        with pytest.raises(ConfigError, match="least-privilege"):
            store.require_activation_operator()
    finally:
        connection.execute("RESET SESSION AUTHORIZATION")
        connection.close()
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP ROLE {}").format(identifier),
            scope="primary",
            family="drop-role",
        )


@pytest.mark.parametrize("grant_kind", ["inherited_writer", "direct_update"])
def test_activation_authority_rejects_unrelated_write_authority(
    dsn: str, pg_store: PostgresStore, destructive_postgres_guard, grant_kind: str
) -> None:
    suffix = uuid4().hex
    subject_name = f"phase81_subject_{suffix}"
    writer_name = f"phase81_writer_{suffix}"
    subject = psycopg.sql.Identifier(subject_name)
    writer = psycopg.sql.Identifier(writer_name)
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(subject),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(psycopg.sql.SQL("GRANT activation_operator TO {}").format(subject))
    if grant_kind == "inherited_writer":
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(writer),
            scope="primary",
            family="create-role",
        )
        pg_store._conn.execute(psycopg.sql.SQL("GRANT UPDATE ON household TO {}").format(writer))
        pg_store._conn.execute(psycopg.sql.SQL("GRANT {} TO {}").format(writer, subject))
    else:
        pg_store._conn.execute(psycopg.sql.SQL("GRANT UPDATE ON household TO {}").format(subject))
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        connection.execute(psycopg.sql.SQL("SET SESSION AUTHORIZATION {}").format(subject))
        store = PostgresStore(connection)
        with pytest.raises(ConfigError, match="least-privilege"):
            store.require_activation_operator()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            store.append_activation_gate_evidence(
                _gate_request(CapabilityKey(kind=CapabilityKind.patron_crm))
            )
    finally:
        connection.execute("RESET SESSION AUTHORIZATION")
        connection.close()
        if grant_kind == "inherited_writer":
            pg_store._conn.execute(psycopg.sql.SQL("REVOKE {} FROM {}").format(writer, subject))
            pg_store._conn.execute(
                psycopg.sql.SQL("REVOKE UPDATE ON household FROM {}").format(writer)
            )
            destructive_postgres_guard.execute(
                pg_store._conn,
                psycopg.sql.SQL("DROP ROLE {}").format(writer),
                scope="primary",
                family="drop-role",
            )
        else:
            pg_store._conn.execute(
                psycopg.sql.SQL("REVOKE UPDATE ON household FROM {}").format(subject)
            )
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP ROLE {}").format(subject),
            scope="primary",
            family="drop-role",
        )


@pytest.mark.parametrize(
    ("privilege_sql", "revoke_sql"),
    [
        (
            "GRANT INSERT ON activation_required_gate TO {}",
            "REVOKE INSERT ON activation_required_gate FROM {}",
        ),
        (
            "GRANT UPDATE ON SEQUENCE activation_event_seq TO {}",
            "REVOKE UPDATE ON SEQUENCE activation_event_seq FROM {}",
        ),
    ],
)
def test_activation_authority_rejects_excess_activation_object_privileges(
    dsn: str,
    pg_store: PostgresStore,
    destructive_postgres_guard,
    privilege_sql: str,
    revoke_sql: str,
) -> None:
    role_name = f"phase81_excess_{uuid4().hex}"
    identifier = psycopg.sql.Identifier(role_name)
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(identifier),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(psycopg.sql.SQL("GRANT activation_operator TO {}").format(identifier))
    pg_store._conn.execute(psycopg.sql.SQL(privilege_sql).format(identifier))
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        connection.execute(psycopg.sql.SQL("SET SESSION AUTHORIZATION {}").format(identifier))
        with pytest.raises(ConfigError, match="least-privilege"):
            PostgresStore(connection).require_activation_operator()
    finally:
        connection.execute("RESET SESSION AUTHORIZATION")
        connection.close()
        pg_store._conn.execute(psycopg.sql.SQL(revoke_sql).format(identifier))
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP ROLE {}").format(identifier),
            scope="primary",
            family="drop-role",
        )


@pytest.mark.parametrize("privilege", ["CREATEDB", "CREATEROLE", "REPLICATION", "BYPASSRLS"])
def test_activation_authority_rejects_privileged_login_attributes(
    dsn: str, pg_store: PostgresStore, destructive_postgres_guard, privilege: str
) -> None:
    role_name = f"phase81_privileged_{uuid4().hex}"
    identifier = psycopg.sql.Identifier(role_name)
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT " + privilege).format(identifier),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(psycopg.sql.SQL("GRANT activation_operator TO {}").format(identifier))
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        connection.execute(psycopg.sql.SQL("SET SESSION AUTHORIZATION {}").format(identifier))
        store = PostgresStore(connection)
        with pytest.raises(ConfigError, match="least-privilege"):
            store.require_activation_operator()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            store.append_activation_gate_evidence(
                _gate_request(CapabilityKey(kind=CapabilityKind.patron_crm))
            )
    finally:
        connection.execute("RESET SESSION AUTHORIZATION")
        connection.close()
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP ROLE {}").format(identifier),
            scope="primary",
            family="drop-role",
        )


def test_activation_authority_rejects_database_owner(
    dsn: str, pg_store: PostgresStore, destructive_postgres_guard
) -> None:
    database_row = pg_store._conn.execute(
        """SELECT database.datname, owner.rolname AS owner
             FROM pg_database AS database
             JOIN pg_roles AS owner ON owner.oid = database.datdba
            WHERE database.datname = current_database()"""
    ).fetchone()
    assert database_row is not None
    role_name = f"phase81_owner_{uuid4().hex}"
    identifier = psycopg.sql.Identifier(role_name)
    database_identifier = psycopg.sql.Identifier(database_row["datname"])
    original_owner = psycopg.sql.Identifier(database_row["owner"])
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(identifier),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(psycopg.sql.SQL("GRANT activation_operator TO {}").format(identifier))
    pg_store._conn.execute(
        psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(database_identifier, identifier)
    )
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        connection.execute(psycopg.sql.SQL("SET SESSION AUTHORIZATION {}").format(identifier))
        store = PostgresStore(connection)
        with pytest.raises(ConfigError, match="least-privilege"):
            store.require_activation_operator()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            store.append_activation_gate_evidence(
                _gate_request(CapabilityKey(kind=CapabilityKind.patron_crm))
            )
    finally:
        connection.execute("RESET SESSION AUTHORIZATION")
        connection.close()
        pg_store._conn.execute(
            psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                database_identifier, original_owner
            )
        )
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP ROLE {}").format(identifier),
            scope="primary",
            family="drop-role",
        )


def test_activation_authority_rejects_database_owner_membership(
    dsn: str, pg_store: PostgresStore, destructive_postgres_guard
) -> None:
    database_row = pg_store._conn.execute(
        """SELECT database.datname, owner.rolname AS owner
             FROM pg_database AS database
             JOIN pg_roles AS owner ON owner.oid = database.datdba
            WHERE database.datname = current_database()"""
    ).fetchone()
    assert database_row is not None
    suffix = uuid4().hex
    owner_name = f"phase81_owner_group_{suffix}"
    subject_name = f"phase81_owner_member_{suffix}"
    owner = psycopg.sql.Identifier(owner_name)
    subject = psycopg.sql.Identifier(subject_name)
    database = psycopg.sql.Identifier(database_row["datname"])
    original_owner = psycopg.sql.Identifier(database_row["owner"])
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(owner),
        scope="primary",
        family="create-role",
    )
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(subject),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(
        psycopg.sql.SQL("GRANT activation_operator, {} TO {}").format(owner, subject)
    )
    pg_store._conn.execute(psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(database, owner))
    connection = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    try:
        connection.execute(psycopg.sql.SQL("SET SESSION AUTHORIZATION {}").format(subject))
        with pytest.raises(ConfigError, match="least-privilege"):
            PostgresStore(connection).require_activation_operator()
    finally:
        connection.execute("RESET SESSION AUTHORIZATION")
        connection.close()
        pg_store._conn.execute(
            psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(database, original_owner)
        )
        pg_store._conn.execute(psycopg.sql.SQL("REVOKE {} FROM {}").format(owner, subject))
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP ROLE {}").format(subject),
            scope="primary",
            family="drop-role",
        )
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP ROLE {}").format(owner),
            scope="primary",
            family="drop-role",
        )


def test_activation_authority_rejects_superuser_and_current_database_owner(
    pg_store: PostgresStore,
) -> None:
    with pytest.raises(ConfigError, match="least-privilege"):
        pg_store.require_activation_operator()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        pg_store.append_activation_gate_evidence(
            _gate_request(CapabilityKey(kind=CapabilityKind.patron_crm))
        )


def test_principal_posture_distinguishes_runtime_activation_and_privileged_admin(
    dsn: str, activation_pg_store: PostgresStore, pg_store: PostgresStore
) -> None:
    runtime = _role_store(dsn, "operator")
    try:
        runtime_posture = runtime.activation_principal_posture()
        activation_posture = activation_pg_store.activation_principal_posture()
        admin_posture = pg_store.activation_principal_posture()
        assert runtime_posture.principal == "operator"
        assert runtime_posture.runtime_authority_allowed
        assert not runtime_posture.activation_authority_allowed
        assert activation_posture.principal == "activation_operator"
        assert activation_posture.activation_authority_allowed
        assert not activation_posture.runtime_authority_allowed
        assert not admin_posture.activation_authority_allowed
        assert not admin_posture.runtime_authority_allowed
    finally:
        runtime.close()


def test_migration_refuses_unsafe_preexisting_activation_role_without_mutating_it(
    dsn: str, pg_store: PostgresStore, destructive_postgres_guard
) -> None:
    suffix = uuid4().hex
    inherited_name = f"phase81_preexisting_{suffix}"
    database_name = f"mip_test_phase81_role_refusal_{suffix}"
    inherited = psycopg.sql.Identifier(inherited_name)
    database = psycopg.sql.Identifier(database_name)
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE ROLE {} NOLOGIN").format(inherited),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(psycopg.sql.SQL("GRANT {} TO activation_operator").format(inherited))
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE DATABASE {}").format(database),
        scope="primary",
        family="create-database",
    )
    parameters = psycopg.conninfo.conninfo_to_dict(dsn)
    parameters["dbname"] = database_name
    fresh_dsn = psycopg.conninfo.make_conninfo(**parameters)
    try:
        with pytest.raises(
            psycopg.Error,
            match="unsafe pre-existing managed role: activation_operator",
        ):
            destructive_postgres_guard.migrate(
                fresh_dsn,
                fresh_dsn,
                lambda: PostgresStore.connect(fresh_dsn, migrate=True, migrate_dsn=fresh_dsn),
                scope="primary",
                database=database_name,
            )
        assert pg_store._conn.execute(
            "SELECT pg_has_role('activation_operator', %s, 'MEMBER') AS inherited",
            (inherited_name,),
        ).fetchone()["inherited"]
        assert (
            pg_store._conn.execute(
                """SELECT shobj_description(oid, 'pg_authid') AS marker
                     FROM pg_roles WHERE rolname='activation_operator'"""
            ).fetchone()["marker"]
            == "MIP_MANAGED_ROLE:baseline:activation-operator:v1"
        )
    finally:
        pg_store._conn.execute(
            psycopg.sql.SQL("REVOKE {} FROM activation_operator").format(inherited)
        )
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP DATABASE {}").format(database),
            scope="primary",
            family="drop-database",
        )
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP ROLE {}").format(inherited),
            scope="primary",
            family="drop-role",
        )


def _assert_inflight_operation_wins(
    operation_store: object, writer_store: object, capability: CapabilityKey
) -> None:
    _activate(writer_store, capability)
    entered = Event()
    release = Event()
    attempting = Event()
    changed = Event()
    failures: list[BaseException] = []

    def effect() -> None:
        try:
            with operation_store.activation_operation(capability):  # type: ignore[attr-defined]
                latest = operation_store.latest_activation_transition(  # type: ignore[attr-defined]
                    capability
                )
                assert latest is not None and latest.new_state is ActivationState.active
                entered.set()
                assert release.wait(timeout=5)
        except BaseException as exc:  # noqa: BLE001 - asserted in parent thread
            failures.append(exc)

    def deactivate() -> None:
        try:
            assert entered.wait(timeout=5)
            attempting.set()
            writer_store.append_activation_transition(  # type: ignore[attr-defined]
                _deactivation_request(capability)
            )
            changed.set()
        except BaseException as exc:  # noqa: BLE001 - asserted in parent thread
            failures.append(exc)

    effect_thread = Thread(target=effect)
    change_thread = Thread(target=deactivate)
    effect_thread.start()
    assert entered.wait(timeout=5)
    change_thread.start()
    assert attempting.wait(timeout=5)
    assert not changed.wait(timeout=0.2)
    release.set()
    effect_thread.join(timeout=5)
    change_thread.join(timeout=5)
    assert not failures
    assert changed.is_set()
    latest = writer_store.latest_activation_transition(capability)  # type: ignore[attr-defined]
    assert latest is not None and latest.new_state is ActivationState.disabled


def _assert_deactivation_wins(
    operation_store: object, writer_store: object, capability: CapabilityKey
) -> None:
    _activate(writer_store, capability)
    appended = Event()
    release = Event()
    attempting = Event()
    observed = Event()
    observed_states: list[ActivationState] = []
    failures: list[BaseException] = []

    def deactivate() -> None:
        try:
            with writer_store.activation_operation(capability):  # type: ignore[attr-defined]
                writer_store.append_activation_transition(  # type: ignore[attr-defined]
                    _deactivation_request(capability)
                )
                appended.set()
                assert release.wait(timeout=5)
        except BaseException as exc:  # noqa: BLE001 - asserted in parent thread
            failures.append(exc)

    def effect() -> None:
        try:
            assert appended.wait(timeout=5)
            attempting.set()
            with operation_store.activation_operation(capability):  # type: ignore[attr-defined]
                latest = operation_store.latest_activation_transition(  # type: ignore[attr-defined]
                    capability
                )
                assert latest is not None
                observed_states.append(latest.new_state)
            observed.set()
        except BaseException as exc:  # noqa: BLE001 - asserted in parent thread
            failures.append(exc)

    change_thread = Thread(target=deactivate)
    effect_thread = Thread(target=effect)
    change_thread.start()
    assert appended.wait(timeout=5)
    effect_thread.start()
    assert attempting.wait(timeout=5)
    assert not observed.wait(timeout=0.2)
    release.set()
    change_thread.join(timeout=5)
    effect_thread.join(timeout=5)
    assert not failures
    assert observed_states == [ActivationState.disabled]


def test_inflight_operation_linearizes_before_deactivation_in_both_stores(
    dsn: str, activation_pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    memory = InMemoryStore()
    _assert_inflight_operation_wins(memory, memory, capability)

    operation = _role_store(dsn, "operator")
    try:
        _assert_inflight_operation_wins(operation, activation_pg_store, capability)
    finally:
        operation.close()


def test_deactivation_linearizes_before_later_operation_in_both_stores(
    dsn: str, activation_pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    memory = InMemoryStore()
    _assert_deactivation_wins(memory, memory, capability)

    operation = _role_store(dsn, "operator")
    try:
        _assert_deactivation_wins(operation, activation_pg_store, capability)
    finally:
        operation.close()


def test_same_store_same_capability_operations_are_thread_serialized(
    dsn: str, pg_store: PostgresStore
) -> None:
    del pg_store
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    operation = _role_store(dsn, "operator")
    entered = Event()
    release = Event()
    second_entered = Event()
    failures: list[BaseException] = []

    def first() -> None:
        try:
            with operation.activation_operation(capability):
                entered.set()
                assert release.wait(timeout=5)
        except BaseException as exc:  # noqa: BLE001 - asserted by parent
            failures.append(exc)

    def second() -> None:
        try:
            assert entered.wait(timeout=5)
            with operation.activation_operation(capability):
                second_entered.set()
        except BaseException as exc:  # noqa: BLE001 - asserted by parent
            failures.append(exc)

    first_thread = Thread(target=first)
    second_thread = Thread(target=second)
    try:
        first_thread.start()
        assert entered.wait(timeout=5)
        second_thread.start()
        assert not second_entered.wait(timeout=0.2)
        release.set()
        first_thread.join(timeout=5)
        second_thread.join(timeout=5)
        assert not failures
        assert second_entered.is_set()
    finally:
        release.set()
        first_thread.join(timeout=5)
        second_thread.join(timeout=5)
        operation.close()


def test_nested_same_capability_operation_pairs_session_lock_counts(
    dsn: str, activation_pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    _activate(activation_pg_store, capability)
    operation = _role_store(dsn, "operator")
    changed = Event()
    failures: list[BaseException] = []

    def deactivate() -> None:
        try:
            activation_pg_store.append_activation_transition(_deactivation_request(capability))
            changed.set()
        except BaseException as exc:  # noqa: BLE001 - asserted by parent
            failures.append(exc)

    change_thread = Thread(target=deactivate)
    try:
        with operation.activation_operation(capability):
            with operation.activation_operation(capability):
                pass
            change_thread.start()
            assert not changed.wait(timeout=0.2)
        change_thread.join(timeout=5)
        assert not failures
        assert changed.is_set()
    finally:
        change_thread.join(timeout=5)
        operation.close()


def test_activation_operation_refuses_preexisting_transaction(
    dsn: str, pg_store: PostgresStore
) -> None:
    del pg_store
    operation = _role_store(dsn, "operator")
    try:
        with (
            operation.transaction(),
            pytest.raises(RuntimeError, match="pre-existing"),
            operation.activation_operation(CapabilityKey(kind=CapabilityKind.patron_crm)),
        ):
            pass
    finally:
        operation.close()


def test_activation_operation_refuses_idle_non_autocommit_connection(
    dsn: str, pg_store: PostgresStore
) -> None:
    del pg_store
    connection = psycopg.connect(dsn, autocommit=False, row_factory=dict_row)
    connection.execute("SET SESSION AUTHORIZATION operator")
    connection.commit()
    operation = PostgresStore(connection)
    try:
        with (
            pytest.raises(RuntimeError, match="requires autocommit"),
            operation.activation_operation(CapabilityKey(kind=CapabilityKind.patron_crm)),
        ):
            pass
    finally:
        operation.close()


def test_activation_operation_closes_connection_when_unlock_cannot_execute(
    dsn: str, pg_store: PostgresStore
) -> None:
    del pg_store
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    broken = _role_store(dsn, "operator")
    successor = _role_store(dsn, "operator")
    try:
        with (
            pytest.raises(RuntimeError, match="failed to release its session lock"),
            broken.activation_operation(capability),
        ):
            broken._conn.execute("BEGIN")
            with pytest.raises(psycopg.errors.DivisionByZero):
                broken._conn.execute("SELECT 1 / 0")
        assert broken._conn.closed
        with successor.activation_operation(capability):
            pass
    finally:
        broken.close()
        successor.close()


def test_activation_operation_does_not_rollback_smtp_acceptance_marker_after_fault(
    dsn: str, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.new_flow_delivery)
    operation = _role_store(dsn, "operator")
    now = datetime.now(UTC)
    try:
        render_id = operation.create_draft(RenderDoc(kind=RenderKind.dossier))
        operation.transition(render_id, RenderStatus.review_pending, by="assembler")
        operation.transition(render_id, RenderStatus.review_passed, by="gates")
        claim = operation.claim_delivery(
            "receipt-accepted-crash-case",
            render_id=render_id,
            channel="email",
            event_id=None,
            now=now,
            lease_seconds=300,
        )
        assert claim is not None and claim.claim_token is not None
        with (
            pytest.raises(RuntimeError, match="fault after transport acceptance"),
            operation.activation_operation(capability),
        ):
            operation.mark_delivery_accepted(
                "receipt-accepted-crash-case",
                claim.claim_token,
                transport_message_id="smtp-message-accepted",
                accepted_at=now,
            )
            raise RuntimeError("fault after transport acceptance")
        recoverable = pg_store.delivery_claims_for_recovery(channel="email", now=now)
        accepted = [
            claim for claim in recoverable if claim.delivery_key == "receipt-accepted-crash-case"
        ]
        assert len(accepted) == 1
        assert accepted[0].accepted_at == now
        assert accepted[0].transport_message_id == "smtp-message-accepted"
        assert pg_store.delivery_receipt("receipt-accepted-crash-case") is None
    finally:
        operation.close()


def test_activation_durability_marker_is_explicit_on_both_stores(
    pg_store: PostgresStore,
) -> None:
    assert InMemoryStore().activation_history_durable() is False
    assert pg_store.activation_history_durable() is True
    assert InMemoryStore().activation_target_identity() is None
    assert pg_store.activation_target_identity()[0]


def test_activation_target_identity_distinguishes_a_different_database(
    dsn: str, pg_store: PostgresStore, destructive_postgres_guard
) -> None:
    database_name = f"mip_test_phase81_wrong_target_{uuid4().hex}"
    identifier = psycopg.sql.Identifier(database_name)
    destructive_postgres_guard.execute(
        pg_store._conn,
        psycopg.sql.SQL("CREATE DATABASE {}").format(identifier),
        scope="primary",
        family="create-database",
    )
    wrong_store: PostgresStore | None = None
    try:
        parameters = psycopg.conninfo.conninfo_to_dict(dsn)
        parameters["dbname"] = database_name
        wrong_dsn = psycopg.conninfo.make_conninfo(**parameters)
        wrong_store = PostgresStore(
            psycopg.connect(wrong_dsn, autocommit=True, row_factory=dict_row)
        )
        assert wrong_store.activation_target_identity() != pg_store.activation_target_identity()
    finally:
        if wrong_store is not None:
            wrong_store.close()
        destructive_postgres_guard.execute(
            pg_store._conn,
            psycopg.sql.SQL("DROP DATABASE {}").format(identifier),
            scope="primary",
            family="drop-database",
        )


def test_concurrent_compare_and_append_serializes_one_winner(
    dsn: str, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    barrier = Barrier(2)
    successes: list[ActivationState] = []
    expected_failures: list[ActivationConcurrentTransition] = []
    unexpected: list[BaseException] = []

    def append(new_state: ActivationState) -> None:
        store = _role_store(dsn, "activation_operator")
        try:
            barrier.wait(timeout=5)
            store.append_activation_transition(_transition_request(capability, new_state))
            successes.append(new_state)
        except ActivationConcurrentTransition as exc:
            expected_failures.append(exc)
        except BaseException as exc:  # noqa: BLE001 - surfaced in the parent assertion
            unexpected.append(exc)
        finally:
            store.close()

    threads = [
        Thread(target=append, args=(ActivationState.shadow,)),
        Thread(target=append, args=(ActivationState.fixture,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not unexpected
    assert len(successes) == 1
    assert len(expected_failures) == 1
    assert len(pg_store.activation_transitions(capability)) == 1


def test_concurrent_exact_replay_returns_one_event_and_one_audit(
    dsn: str, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    request = _gate_request(capability)
    barrier = Barrier(2)
    results: list[object] = []
    failures: list[BaseException] = []

    def append() -> None:
        store = _role_store(dsn, "activation_operator")
        try:
            barrier.wait(timeout=5)
            results.append(store.append_activation_gate_evidence(request))
        except BaseException as exc:  # noqa: BLE001 - surfaced in the parent assertion
            failures.append(exc)
        finally:
            store.close()

    threads = [Thread(target=append), Thread(target=append)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not failures
    assert len(results) == 2 and results[0] == results[1]
    rows = pg_store.activation_gate_evidence(capability)
    assert len(rows) == 1
    assert len(pg_store.audit_for("activation_gate_evidence", rows[0].evidence_id)) == 1


def test_same_state_reapply_is_a_new_audited_event_in_both_stores(
    activation_pg_store: PostgresStore, pg_store: PostgresStore
) -> None:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    memory = InMemoryStore()
    for store in (memory, activation_pg_store):
        first = store.append_activation_transition(
            _transition_request(capability, ActivationState.disabled, checksum="1" * 64)
        )
        second = store.append_activation_transition(
            _transition_request(capability, ActivationState.disabled, checksum="2" * 64)
        )
        assert first.sequence < second.sequence
        assert store.activation_transitions(capability) == (first, second)
    assert len([row for row in memory.audit if row.object_kind == "activation_transition"]) == 2
    transitions = activation_pg_store.activation_transitions(capability)
    assert (
        sum(
            len(pg_store.audit_for("activation_transition", row.transition_id))
            for row in transitions
        )
        == 2
    )
