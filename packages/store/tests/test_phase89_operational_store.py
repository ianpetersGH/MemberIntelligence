"""Phase 8.9 memory/PostgreSQL parity and database-only authority proof."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mip_contracts.operational import (
    ALERT_RUNBOOK_ANCHORS,
    ALERT_SEVERITIES,
    AlertEvaluation,
    AlertId,
    AlertState,
    DrillReceipt,
    OperationalStage,
    StageSuccess,
    SupervisedUnit,
    SupervisionHeartbeat,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing import InMemoryStore

NOW = datetime(2026, 8, 9, 20, 0, tzinfo=UTC)
CHECKSUM = "8" * 64


def _exercise(store):
    stage = StageSuccess(
        success_id="stage-phase89",
        source_id="synthetic-crm",
        evidence_scope=EvidenceScope.fixture,
        stage=OperationalStage.canonicalize,
        evidence_ref="apply-phase89",
        succeeded_at=NOW,
        received_count=100,
        parsed_count=100,
        unknown_state_count=2,
        schema_fingerprint=CHECKSUM,
        completeness="complete",
    )
    heartbeat = SupervisionHeartbeat(
        heartbeat_id="heartbeat-phase89",
        unit=SupervisedUnit.fastlane,
        source_id="synthetic-crm",
        evidence_ref="poll-phase89",
        observed_at=NOW,
    )
    alert = AlertEvaluation(
        evaluation_id="alert-phase89",
        source_id="synthetic-crm",
        evidence_scope=EvidenceScope.fixture,
        alert_id=AlertId.schema_drift,
        severity=ALERT_SEVERITIES[AlertId.schema_drift],
        state=AlertState.clear,
        evaluated_at=NOW,
        predicate_inputs={"current": CHECKSUM, "approved": CHECKSUM},
        runbook_anchor=ALERT_RUNBOOK_ANCHORS[AlertId.schema_drift],
    )
    drill = DrillReceipt(
        receipt_id="drill-phase89",
        drill_kind="adapter_replay",
        evidence_scope=EvidenceScope.fixture,
        evidence_ref="specs/evidence/phase-8/onboarding-drill/2026-08-09.md",
        operator="phase89-test",
        started_at=NOW,
        completed_at=NOW + timedelta(seconds=2),
        duration_seconds=2,
        outcome="passed",
        corpus_rows=10_000,
        corpus_sha256=CHECKSUM,
    )
    assert store.append_stage_success(stage) == stage
    assert store.append_stage_success(stage) == stage
    assert store.append_supervision_heartbeat(heartbeat) == heartbeat
    assert store.append_alert_evaluations((alert,)) == (alert,)
    assert store.append_drill_receipt(drill) == drill
    assert store.latest_alert_evaluations("synthetic-crm", EvidenceScope.fixture) == (alert,)
    snapshot = store.operational_source_snapshot("synthetic-crm", EvidenceScope.fixture)
    assert snapshot.unknown_state_count == 2
    assert snapshot.fastlane_heartbeat_at == NOW
    assert (
        next(row for row in snapshot.stages if row.stage is OperationalStage.canonicalize).at == NOW
    )
    return stage, heartbeat, alert, drill, snapshot


def test_phase89_memory_and_postgres_stores_share_one_operational_contract(pg_store) -> None:
    memory_result = _exercise(InMemoryStore())
    postgres_result = _exercise(pg_store)
    assert postgres_result == memory_result


def test_phase89_operational_history_is_append_only_below_the_api(pg_store, raw_conn) -> None:
    _exercise(pg_store)
    for table in (
        "operational_stage_success",
        "operational_supervision_heartbeat",
        "operational_alert_evaluation",
        "operational_drill_receipt",
    ):
        with pytest.raises(psycopg.DatabaseError, match="append-only"):
            raw_conn.execute(f"DELETE FROM {table}")
        with pytest.raises(psycopg.DatabaseError, match="append-only"):
            raw_conn.execute(f"UPDATE {table} SET event_seq=event_seq")


def test_runtime_role_cannot_migrate_or_bypass_activation_and_quarantine_controls(
    pg_store, raw_conn
) -> None:
    del pg_store
    raw_conn.execute("SET ROLE operator")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            raw_conn.execute("CREATE TABLE phase89_runtime_forbidden(id integer)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            raw_conn.execute(
                """INSERT INTO operational_stage_success
                   (success_id,source_id,evidence_scope,stage,evidence_ref,succeeded_at,document)
                   VALUES ('forged','synthetic-crm','fixture','capture','forged',now(),'{}')"""
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            raw_conn.execute("SELECT operational_append_stage('{}'::jsonb)")
    finally:
        raw_conn.execute("RESET ROLE")

    raw_conn.execute("SET ROLE operational_writer")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            raw_conn.execute("CREATE TABLE phase89_writer_forbidden(id integer)")
        privileges = raw_conn.execute(
            """SELECT has_table_privilege(current_user,'operational_supervision_heartbeat',
                                          'INSERT') AS can_insert,
                      has_table_privilege(current_user,'operational_supervision_heartbeat',
                                          'UPDATE,DELETE,TRUNCATE') AS can_mutate"""
        ).fetchone()
        assert privileges == {"can_insert": True, "can_mutate": False}
        document = SupervisionHeartbeat(
            heartbeat_id="phase89-narrow-writer",
            unit=SupervisedUnit.nightly,
            evidence_ref="fixture:phase89:narrow-writer",
            observed_at=NOW,
        ).model_dump(mode="json")
        raw_conn.execute("SELECT operational_append_heartbeat(%s)", (Jsonb(document),))
    finally:
        raw_conn.execute("RESET ROLE")


def test_hot_read_query_plans_use_expected_indexes_at_volume(pg_store, raw_conn) -> None:
    del pg_store
    raw_conn.execute(
        """INSERT INTO operational_alert_evaluation
             (evaluation_id,source_id,evidence_scope,alert_id,severity,state,evaluated_at,
              runbook_anchor,predicate_inputs,document)
           SELECT 'volume-'||n,'volume-source','fixture','backlog','degraded','clear',
             now()-(n||' seconds')::interval,'phase-89-alert-backlog',
             jsonb_build_object('count',n),
             jsonb_build_object(
               'evaluation_id','volume-'||n,'source_id','volume-source',
               'evidence_scope','fixture','alert_id','backlog','severity','degraded',
               'state','clear','evaluated_at',to_jsonb(now()-(n||' seconds')::interval),
               'runbook_anchor','phase-89-alert-backlog',
               'predicate_inputs',jsonb_build_object('count',n))
           FROM generate_series(1,10000) AS n"""
    )
    raw_conn.execute("ANALYZE operational_alert_evaluation")
    plan = "\n".join(
        row["QUERY PLAN"]
        for row in raw_conn.execute(
            """EXPLAIN (COSTS OFF)
               SELECT document FROM operational_alert_evaluation
                WHERE source_id='volume-source' AND evidence_scope='fixture'
                  AND alert_id='backlog'
                ORDER BY evaluated_at DESC,event_seq DESC LIMIT 1"""
        ).fetchall()
    )
    assert "operational_alert_latest_idx" in plan
    assert "Seq Scan" not in plan
