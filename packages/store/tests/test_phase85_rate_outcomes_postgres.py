from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from mip_contracts.activation import CAPABILITY_REQUIREMENTS, CapabilityKey
from mip_contracts.enums import ActivationState, CapabilityKind, RequirementPredicateKind
from mip_contracts.first_party import (
    CanonicalCRMLead,
    CanonicalEventRevision,
    FirstPartyProvenance,
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    OriginClass,
    PipelineClass,
)
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorMappingVersion,
    RateDecision,
    RateDecisionState,
    behavior_mapping_checksum,
)
from mip_contracts.source_chassis import EvidenceScope, canonical_json
from mip_contracts.testing import InMemoryStore
from mip_store import PostgresStore


def _mapping() -> BehaviorMappingVersion:
    mapping = BehaviorMappingVersion(
        version="phase85-postgres-parity-v1",
        mapping_checksum="0" * 64,
        admitted_binding_ids=("fixture-binding",),
        pipeline_map={PipelineClass.contacted: BehaviorClass.contacted},
        omitted_pipeline_classes=tuple(
            item for item in PipelineClass if item is not PipelineClass.contacted
        ),
        created_at=datetime(2026, 8, 9, 12, tzinfo=UTC),
    )
    return mapping.model_copy(update={"mapping_checksum": behavior_mapping_checksum(mapping)})


@pytest.fixture()
def phase85_writer_store(dsn: str, migrated_store: PostgresStore, destructive_postgres_guard):
    suffix = uuid4().hex[:12]
    login_name = f"phase85_writer_test_{suffix}"
    password = f"phase85-{suffix}"
    login = sql.Identifier(login_name)
    admin = migrated_store._conn
    destructive_postgres_guard.execute(
        admin,
        sql.SQL("CREATE ROLE {} LOGIN INHERIT PASSWORD {}").format(login, sql.Literal(password)),
        scope="primary",
        family="create-role",
    )
    admin.execute(sql.SQL("GRANT phase85_writer TO {}").format(login))
    writer_dsn = psycopg.conninfo.make_conninfo(dsn, user=login_name, password=password)
    store = PostgresStore.connect(writer_dsn, migrate=False, actor="phase85-test")
    try:
        yield store
    finally:
        store.close()
        admin.execute(sql.SQL("DROP OWNED BY {}").format(login))
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("DROP ROLE {}").format(login),
            scope="primary",
            family="drop-role",
        )


def _complete_empty(store: object) -> None:
    store.complete_rate_outcome_sync(  # type: ignore[attr-defined]
        source_id="fixture-crm",
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        mapping_version="phase85-postgres-parity-v1",
        cutoff=datetime(2026, 8, 9, 13, tzinfo=UTC),
        decisions=(),
        transitions=(),
        quarantines=(),
        folio_entries=(),
        pretour_requests=(),
    )


def _checksum(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _seed_production_lead(store: PostgresStore) -> tuple[CanonicalEventRevision, CapabilityKey]:
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    registration = FirstPartySourceRegistration(
        source_id="phase85-production-crm",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        source_class=FirstPartySourceClass.crm,
        capability=capability,
        registered_at=datetime.now(tz=UTC),
    )
    store.register_first_party_source(registration)
    now = datetime.now(tz=UTC)
    body = CanonicalCRMLead(
        logical_source_event_key="lead",
        effective_at=now,
        subject_node_id="subject",
        lead_key="lead",
        received_at=now,
    )
    provenance = FirstPartyProvenance(
        source_id=registration.source_id,
        evidence_scope=registration.evidence_scope,
        origin_class=registration.origin_class,
        replay_id="replay",
        observation_id="observation",
        artifact_checksum="1" * 64,
        row_ordinal=0,
        source_record_id="record",
        mapping_id="mapping",
        mapping_version="v1",
        approved_mapping_checksum="2" * 64,
        binding_id="binding",
        binding_version="v1",
        binding_checksum="3" * 64,
        canonical_schema_version="v1",
        history_complete=True,
        mapping_approved_at=now,
        binding_approved_at=now,
        observed_at=now,
        effective_at=now,
        applied_at=now,
        content_checksum="4" * 64,
    )
    revision = CanonicalEventRevision(
        revision_id="first-party-revision-" + "5" * 64,
        event_id="first-party-event-" + "6" * 64,
        body=body,
        provenance=provenance,
        effective_at=now,
        observed_at=now,
        applied_at=now,
        content_checksum=_checksum(body.model_dump(mode="json")),
    )
    connection = store._conn
    connection.execute("SET session_replication_role=replica")
    try:
        connection.execute(
            """INSERT INTO canonical_event_revision
               (revision_id,event_id,source_id,evidence_scope,origin_class,replay_id,
                observation_id,artifact_checksum,row_ordinal,source_record_id,mapping_id,
                mapping_version,approved_mapping_checksum,binding_id,binding_version,
                binding_checksum,canonical_schema_version,history_complete,mapping_approved_at,
                binding_approved_at,effective_at,observed_at,applied_at,
                provenance_content_checksum,content_checksum,canonical_body,provenance_json,
                revision_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                       %s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                revision.revision_id,
                revision.event_id,
                provenance.source_id,
                provenance.evidence_scope.value,
                provenance.origin_class.value,
                provenance.replay_id,
                provenance.observation_id,
                provenance.artifact_checksum,
                provenance.row_ordinal,
                provenance.source_record_id,
                provenance.mapping_id,
                provenance.mapping_version,
                provenance.approved_mapping_checksum,
                provenance.binding_id,
                provenance.binding_version,
                provenance.binding_checksum,
                provenance.canonical_schema_version,
                provenance.history_complete,
                provenance.mapping_approved_at,
                provenance.binding_approved_at,
                revision.effective_at,
                revision.observed_at,
                revision.applied_at,
                provenance.content_checksum,
                revision.content_checksum,
                Jsonb(body.model_dump(mode="json")),
                Jsonb(provenance.model_dump(mode="json")),
                Jsonb(revision.model_dump(mode="json")),
            ),
        )
    finally:
        connection.execute("SET session_replication_role=origin")
    return revision, capability


def test_memory_and_postgres_rate_outcome_histories_are_identical(
    phase85_writer_store: PostgresStore,
) -> None:
    memory = InMemoryStore()
    mapping = _mapping()
    assert memory.persist_behavior_mapping(mapping) == mapping
    assert phase85_writer_store.persist_behavior_mapping(mapping) == mapping
    _complete_empty(memory)
    _complete_empty(phase85_writer_store)

    for method in (
        "rate_decisions",
        "behavior_transitions",
        "outcome_quarantines",
        "folios",
        "pretour_requests",
    ):
        assert getattr(phase85_writer_store, method)() == getattr(memory, method)()


def test_phase85_complete_sync_admits_current_source_score_and_names_lost_predicate(
    dsn: str,
    phase85_writer_store: PostgresStore,
    migrated_store: PostgresStore,
) -> None:
    revision, capability = _seed_production_lead(migrated_store)
    mapping = _mapping()
    phase85_writer_store.persist_behavior_mapping(mapping)
    fingerprint = "7" * 64
    authority = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    authority.execute("SET SESSION AUTHORIZATION activation_operator")
    try:
        for sequence, predicate in enumerate(
            CAPABILITY_REQUIREMENTS[capability.kind][ActivationState.active], start=300
        ):
            authority.execute(
                """INSERT INTO activation_requirement_observation
                   (observation_id,event_seq,capability_kind,predicate_kind,inspected,satisfied,
                    subject,observed,observed_at,request_fingerprint)
                   VALUES (%s,%s,'patron_crm',%s,true,true,'test','satisfied',%s,%s)""",
                (
                    f"phase85-score-{predicate.value}-{uuid4().hex}",
                    sequence,
                    predicate.value,
                    datetime.now(tz=UTC),
                    uuid4().hex * 2,
                ),
            )
        authority.execute(
            """INSERT INTO activation_transition
               (transition_id,event_seq,capability_kind,prior_state,new_state,actor,evidence_ref,
                config_checksum,capability_fingerprint,trigger,observed_state,
                request_fingerprint,recorded_at)
               VALUES (%s,400,'patron_crm','disabled','active','test','test',%s,%s,
                       'requirement','active',%s,%s)""",
            (
                f"phase85-score-active-{uuid4().hex}",
                "6" * 64,
                fingerprint,
                uuid4().hex * 2,
                datetime.now(tz=UTC),
            ),
        )
        decision = RateDecision(
            decision_id="phase85-production-decision",
            source_id=revision.provenance.source_id,
            evidence_scope=EvidenceScope.production,
            origin_class=OriginClass.live,
            subject_node_id="subject",
            assignment_id="assignment",
            product_household_id="household",
            product_person_id="person",
            lead_event_id=revision.event_id,
            lead_revision_id=revision.revision_id,
            policy_version=mapping.version,
            policy_checksum=mapping.mapping_checksum,
            provenance_checksum=_checksum(revision.provenance.model_dump(mode="json")),
            source_effective_at=revision.effective_at,
            source_observed_at=revision.observed_at or revision.effective_at,
            canonical_applied_at=revision.applied_at,
            safety_checksum="8" * 64,
            capability_fingerprint=fingerprint,
            state=RateDecisionState.surfaced,
            score_id="score",
            model_version="rate-v1",
            reason_input_checksum="9" * 64,
            production_effect=True,
            decided_at=revision.applied_at,
            content_checksum="0" * 64,
        )
        decision = decision.model_copy(
            update={
                "content_checksum": _checksum(
                    decision.model_dump(mode="json", exclude={"content_checksum"})
                )
            }
        )
        phase85_writer_store.complete_rate_outcome_sync(
            source_id=revision.provenance.source_id,
            evidence_scope=EvidenceScope.production,
            origin_class=OriginClass.live,
            mapping_version=mapping.version,
            cutoff=revision.applied_at,
            decisions=(decision,),
            transitions=(),
            quarantines=(),
            folio_entries=(),
            pretour_requests=(),
        )
        [persisted] = phase85_writer_store.rate_decisions()
        assert persisted.production_effect is True
        assert persisted.capability_fingerprint == fingerprint

        authority.execute(
            """INSERT INTO activation_requirement_observation
               (observation_id,event_seq,capability_kind,predicate_kind,inspected,satisfied,
                subject,observed,observed_at,request_fingerprint)
               VALUES (%s,401,'patron_crm',%s,true,false,'test','lost',%s,%s)""",
            (
                f"phase85-score-lost-{uuid4().hex}",
                RequirementPredicateKind.source_configured.value,
                datetime.now(tz=UTC),
                uuid4().hex * 2,
            ),
        )
        with pytest.raises(psycopg.Error, match="patron_crm.*source_configured"):
            phase85_writer_store.complete_rate_outcome_sync(
                source_id=revision.provenance.source_id,
                evidence_scope=EvidenceScope.production,
                origin_class=OriginClass.live,
                mapping_version=mapping.version,
                cutoff=revision.applied_at,
                decisions=(decision,),
                transitions=(),
                quarantines=(),
                folio_entries=(),
                pretour_requests=(),
            )
    finally:
        authority.close()


def test_phase85_runtime_acl_cannot_forge_history_attribution_or_delivery(
    phase85_writer_store: PostgresStore, migrated_store: PostgresStore
) -> None:
    for statement in (
        "INSERT INTO phase85_rate_decision DEFAULT VALUES",
        "UPDATE phase85_behavior_transition SET source_id='forged'",
        "DELETE FROM phase85_pretour_request",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            phase85_writer_store._conn.execute(statement)

    for signature in (
        "phase85_complete_sync(name,text,text,text,text,timestamptz,jsonb,jsonb,jsonb,jsonb,jsonb)",
        "phase85_persist_mapping(name,jsonb)",
        "phase85_record_appearance(name,jsonb)",
    ):
        assert not migrated_store._conn.execute(
            "SELECT has_function_privilege('operator', %s, 'EXECUTE') AS allowed",
            (signature,),
        ).fetchone()["allowed"]


def test_phase85_security_definer_refuses_attacker_owned_lookalike_schema(
    phase85_writer_store: PostgresStore,
    migrated_store: PostgresStore,
    destructive_postgres_guard,
) -> None:
    schema_name = f"phase85_hostile_{uuid4().hex[:12]}"
    schema = sql.Identifier(schema_name)
    admin = migrated_store._conn
    destructive_postgres_guard.execute(
        admin,
        sql.SQL("CREATE SCHEMA {} AUTHORIZATION phase85_writer").format(schema),
        scope="primary",
        family="create-schema",
    )
    try:
        for relation in (
            "source_chassis_installation",
            "activation_transition",
            "activation_required_predicate",
            "activation_requirement_observation",
        ):
            admin.execute(
                sql.SQL("CREATE TABLE {}.{} (payload text)").format(
                    schema, sql.Identifier(relation)
                )
            )
        with pytest.raises(psycopg.Error, match="unmanaged or incorrectly owned activation"):
            phase85_writer_store._conn.execute(
                "SELECT public.phase85_capability_effect_authorized(%s,'patron_crm',NULL,"
                "'score',%s)",
                (schema_name, "a" * 64),
            )
        with pytest.raises(psycopg.Error, match="unmanaged or incorrectly owned Phase 8.5"):
            phase85_writer_store._conn.execute(
                "SELECT public.phase85_complete_sync(%s,'source','fixture','synthetic',"
                "'mapping',%s,%s,%s,%s,%s,%s)",
                (
                    schema_name,
                    datetime.now(tz=UTC),
                    Jsonb([]),
                    Jsonb([]),
                    Jsonb([]),
                    Jsonb([]),
                    Jsonb([]),
                ),
            )
    finally:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("DROP SCHEMA {} CASCADE").format(schema),
            scope="primary",
            family="drop-schema",
        )


def test_phase85_delivery_commit_lock_serializes_a_concurrent_deactivation(
    dsn: str,
    phase85_writer_store: PostgresStore,
    migrated_store: PostgresStore,
) -> None:
    fingerprint = "7" * 64
    observed_at = datetime.now(tz=UTC)
    authority = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    authority.execute("SET SESSION AUTHORIZATION activation_operator")
    try:
        for sequence, predicate in enumerate(
            CAPABILITY_REQUIREMENTS[CapabilityKind.new_flow_delivery][ActivationState.active],
            start=100,
        ):
            authority.execute(
                """INSERT INTO activation_requirement_observation
                   (observation_id,event_seq,capability_kind,predicate_kind,inspected,satisfied,
                    subject,observed,observed_at,request_fingerprint)
                   VALUES (%s,%s,'new_flow_delivery',%s,true,true,'test','satisfied',%s,%s)""",
                (
                    f"phase85-delivery-{predicate.value}-{uuid4().hex}",
                    sequence,
                    predicate.value,
                    observed_at,
                    uuid4().hex * 2,
                ),
            )
        authority.execute(
            """INSERT INTO activation_transition
               (transition_id,event_seq,capability_kind,prior_state,new_state,actor,evidence_ref,
                config_checksum,capability_fingerprint,trigger,observed_state,
                request_fingerprint,recorded_at)
               VALUES ('phase85-delivery-active',200,'new_flow_delivery','disabled','active',
                       'test','test',%s,%s,'requirement','active',%s,%s)""",
            ("6" * 64, fingerprint, uuid4().hex * 2, observed_at),
        )

        request = {
            "request_id": "phase85-delivery-lock",
            "household_id": "household",
            "source_id": None,
            "evidence_scope": "production",
            "origin_class": "live",
            "triggering_transition_id": None,
            "triggering_canonical_revision_id": None,
            "render_id": None,
            "safety_checksum": "1" * 64,
            "gate_checksum": "2" * 64,
            "state": "requested",
            "delivery_allowed": True,
            "delivery_capability_fingerprint": fingerprint,
            "requested_at": observed_at.isoformat(),
            "content_checksum": "3" * 64,
        }
        transaction_holds_lock = Event()
        release_transaction = Event()
        deactivation_started = Event()
        deactivation_finished = Event()
        failures: list[BaseException] = []

        def persist_delivery() -> None:
            try:
                with phase85_writer_store._conn.transaction():
                    phase85_writer_store._conn.execute(
                        "SELECT public.phase85_complete_sync('public','fixture-crm','fixture',"
                        "'synthetic','phase85-postgres-parity-v1',%s,%s,%s,%s,%s,%s)",
                        (
                            observed_at,
                            Jsonb([]),
                            Jsonb([]),
                            Jsonb([]),
                            Jsonb([]),
                            Jsonb([request]),
                        ),
                    )
                    transaction_holds_lock.set()
                    assert release_transaction.wait(5)
            except BaseException as exc:  # pragma: no cover - surfaced below
                failures.append(exc)

        def deactivate() -> None:
            connection = psycopg.connect(
                psycopg.conninfo.make_conninfo(dsn, application_name="phase85_deactivator"),
                autocommit=True,
            )
            try:
                connection.execute("SET SESSION AUTHORIZATION activation_operator")
                deactivation_started.set()
                connection.execute(
                    """INSERT INTO activation_transition
                       (transition_id,event_seq,capability_kind,prior_state,new_state,actor,
                        evidence_ref,config_checksum,trigger,request_fingerprint,recorded_at)
                       VALUES ('phase85-delivery-disabled',201,'new_flow_delivery','active',
                               'disabled','test','test',%s,'operator',%s,%s)""",
                    ("4" * 64, uuid4().hex * 2, observed_at),
                )
            except BaseException as exc:  # pragma: no cover - surfaced below
                failures.append(exc)
            finally:
                deactivation_finished.set()
                connection.close()

        persist_thread = Thread(target=persist_delivery)
        persist_thread.start()
        assert transaction_holds_lock.wait(5)
        deactivation_thread = Thread(target=deactivate)
        deactivation_thread.start()
        assert deactivation_started.wait(5)
        blocked = None
        deadline = monotonic() + 5
        while monotonic() < deadline:
            blocked = migrated_store._conn.execute(
                """SELECT wait_event='advisory' AS blocked FROM pg_stat_activity
                   WHERE application_name='phase85_deactivator' AND state='active'"""
            ).fetchone()
            if blocked is not None and blocked["blocked"] is True:
                break
            sleep(0.01)
        assert blocked is not None and blocked["blocked"] is True
        assert deactivation_finished.is_set() is False

        release_transaction.set()
        persist_thread.join(5)
        deactivation_thread.join(5)
        assert failures == []
        assert deactivation_finished.is_set()
    finally:
        authority.close()
