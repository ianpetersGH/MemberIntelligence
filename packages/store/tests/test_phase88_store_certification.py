from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Literal
from uuid import uuid4

import psycopg
import pytest
from pydantic import ValidationError

from mip_contracts.watch import (
    PHASE88_WHITESPACE,
    FeedCertificationPack,
    FeedTimingSample,
    RecordedFeedObservation,
    SmtpDrillAttempt,
    SmtpDrillResult,
    recorded_observation_checksum,
    recorded_observation_id,
    smtp_drill_request_fingerprint,
)
from mip_store import PostgresStore, discover

NOW = datetime(2026, 8, 8, 12, tzinfo=UTC)
SMTP_CLAIM_TOKEN = "phase88-store-test-claim"


def _pack() -> FeedCertificationPack:
    return FeedCertificationPack(
        certification_id="cert-pg-1",
        feed_id="fixture-feed",
        capability_kind="incident_feed",
        scope="recorded_fixture",
        revision=1,
        capture_provenance_ref="fixture:pg",
        capture_sha256="a" * 64,
        automated_access="fixture_only",
        permitted_use_ref="fixture:test-only",
        transport="recorded",
        latency_semantics="fixture timestamps",
        event_identity_fields=("event",),
        revision_identity_fields=("revision",),
        correction_semantics="single parent chain",
        deletion_semantics="content-free tombstone",
        outage_semantics="recorded failure",
        reviewed_by="pg-test",
        review_evidence_ref="test:phase88",
        reviewed_at=NOW,
    )


def _observation() -> RecordedFeedObservation:
    raw: dict[str, object] = {
        "replay_id": "replay-pg",
        "feed_id": "fixture-feed",
        "upstream_event_id": "event-pg",
        "upstream_revision_id": "revision-pg",
        "operation": "upsert",
        "supersedes_revision_id": None,
        "published_at": NOW,
        "available_at": NOW + timedelta(seconds=1),
        "captured_at": NOW + timedelta(seconds=2),
        "source_url": "https://fixture.example.test/event-pg",
        "title": "fixture",
        "body_snippet": "bounded",
        "incident_location": None,
        "dnt_class": False,
    }
    raw["observation_id"] = recorded_observation_id(raw)
    raw["content_sha256"] = recorded_observation_checksum(raw)
    return RecordedFeedObservation.model_validate(raw)


def _smtp_attempt() -> SmtpDrillAttempt:
    request_key = "b" * 64
    payload = "c" * 64
    return SmtpDrillAttempt(
        drill_id="drill-pg",
        request_key_sha256=request_key,
        request_fingerprint=smtp_drill_request_fingerprint(
            request_key_sha256=request_key,
            operator="operator",
            recipient="club@example.test",
            payload_sha256=payload,
        ),
        operator="operator",
        recipient="club@example.test",
        payload_sha256=payload,
        attempted_at=NOW,
        send_claim_sha256=hashlib.sha256(SMTP_CLAIM_TOKEN.encode()).hexdigest(),
        send_lease_expires_at=NOW + timedelta(minutes=5),
    )


def _smtp_terminal(
    attempt: SmtpDrillAttempt,
    *,
    status: Literal["accepted", "rejected"] = "accepted",
    completion_kind: Literal["sender", "reconciliation"] = "sender",
    attended_takeover: bool = False,
) -> SmtpDrillResult:
    return SmtpDrillResult(
        result_id=f"{attempt.drill_id}-{status}-{completion_kind}",
        drill_id=attempt.drill_id,
        status=status,
        completed_at=datetime.now(tz=UTC),
        transport_message_id="<accepted@example.test>" if status == "accepted" else None,
        failure_type="operator_confirmed_not_accepted" if status == "rejected" else "",
        completed_by=attempt.operator,
        evidence_ref=f"test:{completion_kind}:{status}",
        evidence_checksum="f" * 64,
        completion_kind=completion_kind,
        attended_takeover=attended_takeover,
    )


def _json_array_checksum(values: list[object]) -> str:
    payload = json.dumps(values, ensure_ascii=False, separators=(", ", ": "))
    return hashlib.sha256(payload.encode()).hexdigest()


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _cert_checksum(
    pack: FeedCertificationPack,
    *,
    event_fields: list[object],
    geography_fields: list[object] | None = None,
) -> str:
    return _json_array_checksum(
        [
            pack.certification_id,
            pack.feed_id,
            pack.capability_kind,
            pack.scope,
            pack.revision,
            pack.capture_provenance_ref,
            pack.capture_sha256,
            pack.automated_access,
            pack.permitted_use_ref,
            pack.transport,
            pack.cadence_seconds,
            pack.latency_semantics,
            event_fields,
            list(pack.revision_identity_fields),
            pack.correction_semantics,
            pack.deletion_semantics,
            list(pack.geography_fields) if geography_fields is None else geography_fields,
            list(pack.entity_fields),
            pack.retention_days,
            pack.outage_semantics,
            pack.reviewed_by,
            pack.review_evidence_ref,
            _stamp(pack.reviewed_at),
        ]
    )


def test_phase88_migration_reserves_exact_append_only_runtime_surfaces() -> None:
    ddl = discover()[0].sql.replace("public.", "")
    for table in (
        "feed_certification",
        "recorded_feed_revision",
        "recorded_feed_observation",
        "feed_timing_sample",
        "feed_quality_report",
        "smtp_drill_attempt",
        "smtp_drill_result",
    ):
        assert f"CREATE TABLE {table}" in ddl
    assert "phase88_watch_writer" in ddl
    assert "phase88_timing_writer" in ddl
    assert "phase88_smtp_writer" in ddl
    assert "GRANT SELECT ON TABLE" in ddl
    assert "phase88_append_only" in ddl
    assert "recorded_feed_one_child_uq" in ddl
    assert "certification checksum does not match immutable content" in ddl
    assert "recorded revision checksum does not match immutable source content" in ddl
    assert "pg_catalog.sha256" in ddl
    assert "CREATE EXTENSION" not in ddl
    assert "public.digest" not in ddl
    assert "DEFERRABLE" not in ddl


def test_raw_sql_cannot_mutate_certification_or_forge_live_completeness(
    phase88_watch_store, raw_conn
) -> None:
    phase88_watch_store.append_feed_certification(_pack())
    with pytest.raises(psycopg.Error):
        raw_conn.execute(
            "UPDATE feed_certification SET automated_access='permitted' "
            "WHERE certification_id='cert-pg-1'"
        )
    with pytest.raises(psycopg.Error):
        raw_conn.execute(
            """INSERT INTO feed_certification (
                certification_id,feed_id,capability_kind,scope,revision,capture_provenance_ref,
                capture_sha256,automated_access,permitted_use_ref,transport,cadence_seconds,
                latency_semantics,event_identity_fields,revision_identity_fields,
                correction_semantics,deletion_semantics,geography_fields,entity_fields,
                retention_days,outage_semantics,reviewed_by,review_evidence_ref,reviewed_at,
                content_checksum
            ) VALUES (
                'forged','live-feed','incident_feed','live',1,'ref',%s,'unknown','ref','rss',60,
                'declared','["id"]','["revision"]','replace','tombstone','["geo"]','["entity"]',
                30,'unknown','actor','evidence',%s,%s
            )""",
            ("b" * 64, NOW, "c" * 64),
        )


def test_raw_sql_cannot_forge_phase88_content_hashes(raw_conn) -> None:
    pack = _pack()
    with pytest.raises(psycopg.Error, match="certification checksum"):
        raw_conn.execute(
            """INSERT INTO feed_certification (
                certification_id,feed_id,capability_kind,scope,revision,capture_provenance_ref,
                capture_sha256,automated_access,permitted_use_ref,transport,cadence_seconds,
                latency_semantics,event_identity_fields,revision_identity_fields,
                correction_semantics,deletion_semantics,geography_fields,entity_fields,
                retention_days,outage_semantics,reviewed_by,review_evidence_ref,reviewed_at,
                content_checksum
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
            )""",
            (
                pack.certification_id,
                pack.feed_id,
                pack.capability_kind,
                pack.scope,
                pack.revision,
                pack.capture_provenance_ref,
                pack.capture_sha256,
                pack.automated_access,
                pack.permitted_use_ref,
                pack.transport,
                pack.cadence_seconds,
                pack.latency_semantics,
                '["event"]',
                '["revision"]',
                pack.correction_semantics,
                pack.deletion_semantics,
                "[]",
                "[]",
                pack.retention_days,
                pack.outage_semantics,
                pack.reviewed_by,
                pack.review_evidence_ref,
                pack.reviewed_at,
                "0" * 64,
            ),
        )
    with pytest.raises(psycopg.Error, match="recorded revision checksum"):
        raw_conn.execute(
            """INSERT INTO recorded_feed_revision (
                feed_id,upstream_event_id,upstream_revision_id,operation,
                supersedes_revision_id,published_at,available_at,source_url,title,
                body_snippet,incident_location,dnt_class,content_sha256
            ) VALUES ('fixture-feed','event','root','upsert',NULL,%s,%s,
                'https://fixture.example.test/event','fixture','body',NULL,FALSE,%s)""",
            (NOW, NOW, "0" * 64),
        )


def test_raw_sql_rejects_coercible_array_values_and_malformed_incident_json(raw_conn) -> None:
    pack = _pack()
    with pytest.raises(psycopg.Error, match="identity fields must contain only strings"):
        raw_conn.execute(
            """INSERT INTO feed_certification (
                certification_id,feed_id,capability_kind,scope,revision,capture_provenance_ref,
                capture_sha256,automated_access,permitted_use_ref,transport,cadence_seconds,
                latency_semantics,event_identity_fields,revision_identity_fields,
                correction_semantics,deletion_semantics,geography_fields,entity_fields,
                retention_days,outage_semantics,reviewed_by,review_evidence_ref,reviewed_at,
                content_checksum
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
            )""",
            (
                pack.certification_id,
                pack.feed_id,
                pack.capability_kind,
                pack.scope,
                pack.revision,
                pack.capture_provenance_ref,
                pack.capture_sha256,
                pack.automated_access,
                pack.permitted_use_ref,
                pack.transport,
                pack.cadence_seconds,
                pack.latency_semantics,
                "[123]",
                '["revision"]',
                pack.correction_semantics,
                pack.deletion_semantics,
                "[]",
                "[]",
                pack.retention_days,
                pack.outage_semantics,
                pack.reviewed_by,
                pack.review_evidence_ref,
                pack.reviewed_at,
                _cert_checksum(pack, event_fields=[123]),
            ),
        )
    with pytest.raises(psycopg.Error, match="geography/entity fields must contain only strings"):
        raw_conn.execute(
            """INSERT INTO feed_certification (
                certification_id,feed_id,capability_kind,scope,revision,capture_provenance_ref,
                capture_sha256,automated_access,permitted_use_ref,transport,cadence_seconds,
                latency_semantics,event_identity_fields,revision_identity_fields,
                correction_semantics,deletion_semantics,geography_fields,entity_fields,
                retention_days,outage_semantics,reviewed_by,review_evidence_ref,reviewed_at,
                content_checksum
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
            )""",
            (
                pack.certification_id,
                pack.feed_id,
                pack.capability_kind,
                pack.scope,
                pack.revision,
                pack.capture_provenance_ref,
                pack.capture_sha256,
                pack.automated_access,
                pack.permitted_use_ref,
                pack.transport,
                pack.cadence_seconds,
                pack.latency_semantics,
                '["event"]',
                '["revision"]',
                pack.correction_semantics,
                pack.deletion_semantics,
                "[123]",
                "[]",
                pack.retention_days,
                pack.outage_semantics,
                pack.reviewed_by,
                pack.review_evidence_ref,
                pack.reviewed_at,
                _cert_checksum(pack, event_fields=["event"], geography_fields=[123]),
            ),
        )
    with pytest.raises(psycopg.Error, match="geography/entity fields must be unique and non-empty"):
        raw_conn.execute(
            """INSERT INTO feed_certification (
                certification_id,feed_id,capability_kind,scope,revision,capture_provenance_ref,
                capture_sha256,automated_access,permitted_use_ref,transport,cadence_seconds,
                latency_semantics,event_identity_fields,revision_identity_fields,
                correction_semantics,deletion_semantics,geography_fields,entity_fields,
                retention_days,outage_semantics,reviewed_by,review_evidence_ref,reviewed_at,
                content_checksum
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
            )""",
            (
                "cert-blank-dimension",
                pack.feed_id,
                pack.capability_kind,
                pack.scope,
                pack.revision,
                pack.capture_provenance_ref,
                pack.capture_sha256,
                pack.automated_access,
                pack.permitted_use_ref,
                pack.transport,
                pack.cadence_seconds,
                pack.latency_semantics,
                '["event"]',
                '["revision"]',
                pack.correction_semantics,
                pack.deletion_semantics,
                '["   "]',
                "[]",
                pack.retention_days,
                pack.outage_semantics,
                pack.reviewed_by,
                pack.review_evidence_ref,
                pack.reviewed_at,
                _cert_checksum(pack, event_fields=["event"], geography_fields=["   "]),
            ),
        )
    malformed_location = {"latitude": 42, "longitude": -74, "label": 7}
    malformed_checksum = _json_array_checksum(
        [
            "fixture-feed",
            "event",
            "root",
            "upsert",
            None,
            _stamp(NOW),
            _stamp(NOW),
            "https://fixture.example.test/event",
            "fixture",
            "body",
            [42, -74, 7],
            False,
        ]
    )
    with pytest.raises(psycopg.Error, match="invalid JSON types"):
        raw_conn.execute(
            """INSERT INTO recorded_feed_revision (
                feed_id,upstream_event_id,upstream_revision_id,operation,
                supersedes_revision_id,published_at,available_at,source_url,title,
                body_snippet,incident_location,dnt_class,content_sha256
            ) VALUES ('fixture-feed','event','root','upsert',NULL,%s,%s,
                'https://fixture.example.test/event','fixture','body',%s::JSONB,FALSE,%s)""",
            (NOW, NOW, json.dumps(malformed_location), malformed_checksum),
        )
    with pytest.raises(psycopg.Error, match="false-positive ids must contain only strings"):
        raw_conn.execute(
            """INSERT INTO feed_quality_report (
                report_id,feed_id,scope,corpus_sha256,corpus_size,true_positive,
                false_positive,abstained,false_positive_item_ids,recorded_at
            ) VALUES ('quality-numeric','fixture-feed','recorded_fixture',%s,1,0,1,0,'[123]',%s)
            """,
            ("a" * 64, NOW),
        )


def test_contract_and_database_reject_blank_live_dimensions_and_null_duration(raw_conn) -> None:
    with pytest.raises(ValidationError, match="geographic fields must be unique and non-empty"):
        FeedCertificationPack.model_validate(
            {
                **_pack().model_dump(),
                "scope": "live",
                "automated_access": "permitted",
                "cadence_seconds": 60,
                "retention_days": 30,
                "geography_fields": ("   ",),
                "entity_fields": ("entity",),
            }
        )
    with pytest.raises(psycopg.Error):
        raw_conn.execute(
            """INSERT INTO feed_timing_sample (
                sample_id,feed_id,upstream_event_id,upstream_revision_id,scope,stage,
                started_at,completed_at,duration_seconds,evidence_ref
            ) VALUES ('null-duration','fixture-feed','event','revision','live','matching',
                %s,%s,NULL,'test:null-duration')""",
            (NOW, NOW + timedelta(seconds=1)),
        )


def test_database_rejects_observation_captured_before_source_availability(
    phase88_watch_store, raw_conn
) -> None:
    row = _observation()
    assert phase88_watch_store.append_recorded_feed_observation(row)
    with pytest.raises(psycopg.Error, match="capture cannot precede source availability"):
        raw_conn.execute(
            """INSERT INTO recorded_feed_observation (
                observation_id,replay_id,feed_id,upstream_event_id,upstream_revision_id,captured_at
            ) VALUES ('early-capture','replay-early',%s,%s,%s,%s)""",
            (*row.identity_key(), row.available_at - timedelta(microseconds=1)),
        )


def test_identical_observation_writes_converge_under_real_concurrency(
    phase88_watch_store,
) -> None:
    row = _observation()
    writer_dsn = phase88_watch_store._phase88_test_dsn

    def append() -> bool:
        store = PostgresStore.connect(writer_dsn, migrate=False, actor="watch-concurrent")
        try:
            return store.append_recorded_feed_observation(row)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(lambda _index: append(), range(12)))
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 11
    assert phase88_watch_store.recorded_feed_observations(row.replay_id) == [row]


def test_terminal_result_is_actor_bound_chronological_and_session_audited(
    phase88_smtp_store, raw_conn
) -> None:
    attempt = _smtp_attempt()
    phase88_smtp_store.begin_smtp_drill(attempt)
    with pytest.raises(psycopg.Error, match="append-only"):
        phase88_smtp_store._conn.execute(
            "UPDATE smtp_drill_attempt SET operator='mallory' WHERE drill_id=%s",
            (attempt.drill_id,),
        )
    result_sql = """INSERT INTO smtp_drill_result (
        result_id,drill_id,status,completed_at,transport_message_id,failure_type,
        completed_by,evidence_ref,evidence_checksum,completion_kind
    ) VALUES (%s,%s,'accepted',%s,'<accepted@example.test>','',%s,'provider:test',%s,
        'sender')"""
    with pytest.raises(psycopg.Error, match="cannot precede its attempt"):
        raw_conn.execute(
            result_sql,
            (
                "raw-early",
                attempt.drill_id,
                attempt.attempted_at - timedelta(microseconds=1),
                attempt.operator,
                "d" * 64,
            ),
        )
    with pytest.raises(psycopg.Error, match="actor must own its attempt"):
        raw_conn.execute(
            result_sql,
            (
                "raw-wrong-actor",
                attempt.drill_id,
                attempt.attempted_at + timedelta(seconds=1),
                "mallory",
                "d" * 64,
            ),
        )
    too_early = SmtpDrillResult(
        result_id="result-early",
        drill_id=attempt.drill_id,
        status="accepted",
        completed_at=attempt.attempted_at - timedelta(microseconds=1),
        transport_message_id="<accepted@example.test>",
        completed_by=attempt.operator,
        evidence_ref="provider:early",
        evidence_checksum="d" * 64,
        completion_kind="sender",
    )
    with pytest.raises(ValueError, match="cannot precede"):
        phase88_smtp_store.finish_smtp_drill(too_early)
    wrong_actor = too_early.model_copy(
        update={
            "result_id": "result-wrong-actor",
            "completed_at": attempt.attempted_at + timedelta(seconds=1),
            "completed_by": "mallory",
        }
    )
    with pytest.raises(PermissionError, match="attempt operator"):
        phase88_smtp_store.finish_smtp_drill(wrong_actor)
    accepted = wrong_actor.model_copy(
        update={"result_id": "result-ok", "completed_by": attempt.operator}
    )
    with phase88_smtp_store.smtp_drill_send_operation(attempt.drill_id, SMTP_CLAIM_TOKEN):
        phase88_smtp_store.finish_smtp_drill(accepted, send_claim_token=SMTP_CLAIM_TOKEN)
    session_login = phase88_smtp_store._conn.info.user
    rows = raw_conn.execute(
        """SELECT actor, action FROM audit
             WHERE object_kind='smtp_drill_result' AND object_id=%s
             ORDER BY audit_id""",
        (accepted.drill_id,),
    ).fetchall()
    assert {row["action"] for row in rows} == {"insert", "authenticated_session_insert"}
    assert next(row["actor"] for row in rows if row["action"] == "insert") == attempt.operator
    assert (
        next(row["actor"] for row in rows if row["action"] == "authenticated_session_insert")
        == session_login
    )


def test_smtp_result_round_trips_pending_and_reconciled_without_column_collisions(
    phase88_smtp_store,
) -> None:
    now = datetime.now(tz=UTC)
    attempt = _smtp_attempt().model_copy(
        update={
            "attempted_at": now - timedelta(seconds=1),
            "send_lease_expires_at": now + timedelta(minutes=5),
        }
    )
    assert phase88_smtp_store.begin_smtp_drill(attempt) == attempt
    assert phase88_smtp_store.smtp_drill_results() == [(attempt, None)]

    reconciled = _smtp_terminal(attempt, completion_kind="reconciliation", attended_takeover=True)
    assert phase88_smtp_store.finish_smtp_drill(reconciled) == reconciled
    assert phase88_smtp_store.smtp_drill_results() == [(attempt, reconciled)]


def test_smtp_sender_completion_requires_live_plaintext_capability_and_never_persists_it(
    phase88_smtp_store, raw_conn
) -> None:
    now = datetime.now(tz=UTC)
    attempt = _smtp_attempt().model_copy(
        update={
            "attempted_at": now - timedelta(seconds=1),
            "send_lease_expires_at": now + timedelta(minutes=5),
        }
    )
    result = _smtp_terminal(attempt)
    phase88_smtp_store.begin_smtp_drill(attempt)

    with pytest.raises(PermissionError, match="active plaintext send claim"):
        phase88_smtp_store.finish_smtp_drill(result, send_claim_token=SMTP_CLAIM_TOKEN)
    with (
        phase88_smtp_store.smtp_drill_send_operation(attempt.drill_id, SMTP_CLAIM_TOKEN),
        pytest.raises(PermissionError, match="active plaintext send claim"),
    ):
        phase88_smtp_store.finish_smtp_drill(result, send_claim_token=attempt.send_claim_sha256)

    # Possession of the readable durable hash is not the live sender capability.  Even
    # SQL issued by the SMTP writer is rejected when it fabricates transaction settings
    # from that hash instead of presenting the unrecoverable plaintext token.
    with (
        pytest.raises(psycopg.Error, match="active plaintext send claim"),
        phase88_smtp_store._conn.transaction(),
    ):
        phase88_smtp_store._conn.execute(
            "SELECT set_config('mip.smtp_send_claim', %s, true)",
            (attempt.send_claim_sha256,),
        )
        phase88_smtp_store._conn.execute(
            "SELECT set_config('mip.smtp_send_drill', %s, true)",
            (attempt.drill_id,),
        )
        phase88_smtp_store._conn.execute(
            """INSERT INTO smtp_drill_result (
                result_id,drill_id,status,completed_at,transport_message_id,failure_type,
                completed_by,evidence_ref,evidence_checksum,completion_kind,attended_takeover
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                result.result_id,
                result.drill_id,
                result.status,
                result.completed_at,
                result.transport_message_id,
                result.failure_type,
                result.completed_by,
                result.evidence_ref,
                result.evidence_checksum,
                result.completion_kind,
                result.attended_takeover,
            ),
        )

    with phase88_smtp_store.smtp_drill_send_operation(attempt.drill_id, SMTP_CLAIM_TOKEN):
        assert (
            phase88_smtp_store.finish_smtp_drill(result, send_claim_token=SMTP_CLAIM_TOKEN)
            == result
        )
    persisted = raw_conn.execute(
        """SELECT pg_catalog.jsonb_build_object(
                   'attempt', pg_catalog.to_jsonb(attempt),
                   'result', pg_catalog.to_jsonb(result),
                   'audit', COALESCE(pg_catalog.jsonb_agg(audit), '[]'::jsonb)
               ) AS evidence
             FROM smtp_drill_attempt AS attempt
             JOIN smtp_drill_result AS result USING (drill_id)
             LEFT JOIN audit ON audit.object_id=attempt.drill_id
            WHERE attempt.drill_id=%s
            GROUP BY attempt.drill_id, result.result_id""",
        (attempt.drill_id,),
    ).fetchone()["evidence"]
    assert SMTP_CLAIM_TOKEN not in json.dumps(persisted)


def test_smtp_sender_lock_blocks_takeover_and_sender_terminal_wins(
    phase88_smtp_store,
) -> None:
    claim_token = "sender-secret"
    now = datetime.now(tz=UTC)
    attempt = _smtp_attempt().model_copy(
        update={
            "attempted_at": now - timedelta(seconds=1),
            "send_claim_sha256": hashlib.sha256(claim_token.encode()).hexdigest(),
            "send_lease_expires_at": now + timedelta(minutes=5),
        }
    )
    phase88_smtp_store.begin_smtp_drill(attempt)
    writer_dsn = phase88_smtp_store._phase88_test_dsn
    sender_locked = Event()
    reconcile_started = Event()
    release_sender = Event()

    def sender() -> SmtpDrillResult:
        store = PostgresStore.connect(writer_dsn, migrate=False, actor=attempt.operator)
        try:
            with store.smtp_drill_send_operation(attempt.drill_id, claim_token):
                sender_locked.set()
                assert release_sender.wait(timeout=5)
                return store.finish_smtp_drill(
                    _smtp_terminal(attempt), send_claim_token=claim_token
                )
        finally:
            store.close()

    def takeover() -> SmtpDrillResult:
        store = PostgresStore.connect(writer_dsn, migrate=False, actor=attempt.operator)
        try:
            assert sender_locked.wait(timeout=5)
            reconcile_started.set()
            return store.finish_smtp_drill(
                _smtp_terminal(
                    attempt,
                    status="rejected",
                    completion_kind="reconciliation",
                    attended_takeover=True,
                )
            )
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        sender_future = pool.submit(sender)
        takeover_future = pool.submit(takeover)
        assert reconcile_started.wait(timeout=5)
        with pytest.raises(FutureTimeoutError):
            takeover_future.result(timeout=0.2)
        release_sender.set()
        assert sender_future.result(timeout=5).status == "accepted"
        with pytest.raises(ValueError, match="different terminal result"):
            takeover_future.result(timeout=5)

    [(persisted_attempt, terminal)] = phase88_smtp_store.smtp_drill_results()
    assert persisted_attempt == attempt
    assert terminal is not None and terminal.status == "accepted"
    assert terminal.completion_kind == "sender"


def test_smtp_reconciliation_requires_database_expiry_unless_attended_takeover(
    phase88_smtp_store,
) -> None:
    claim_token = "takeover-race-secret"
    now = datetime.now(tz=UTC)
    attempt = _smtp_attempt().model_copy(
        update={
            "attempted_at": now - timedelta(seconds=1),
            "send_claim_sha256": hashlib.sha256(claim_token.encode()).hexdigest(),
            "send_lease_expires_at": now + timedelta(minutes=5),
        }
    )
    phase88_smtp_store.begin_smtp_drill(attempt)
    result = _smtp_terminal(attempt, completion_kind="reconciliation")
    with pytest.raises(PermissionError, match="lease is still live"):
        phase88_smtp_store.finish_smtp_drill(result)

    takeover = result.model_copy(update={"attended_takeover": True})
    assert phase88_smtp_store.finish_smtp_drill(takeover) == takeover
    with (
        pytest.raises(ValueError, match="already terminal"),
        phase88_smtp_store.smtp_drill_send_operation(attempt.drill_id, claim_token),
    ):
        pytest.fail("terminal attempt reached transport")


def test_smtp_crashed_attempt_reconciles_after_database_lease_expiry(
    phase88_smtp_store,
) -> None:
    now = datetime.now(tz=UTC)
    attempt = _smtp_attempt().model_copy(
        update={
            "attempted_at": now - timedelta(minutes=10),
            "send_lease_expires_at": now - timedelta(minutes=5),
        }
    )
    phase88_smtp_store.begin_smtp_drill(attempt)
    reconciled = _smtp_terminal(attempt, completion_kind="reconciliation")
    assert phase88_smtp_store.finish_smtp_drill(reconciled) == reconciled


@pytest.mark.parametrize("blank", tuple(PHASE88_WHITESPACE))
def test_canonical_sql_blank_policy_matches_python_for_scalars_arrays_and_smtp(
    raw_conn, blank: str
) -> None:
    assert (
        raw_conn.execute("SELECT phase88_nonblank(%s) AS nonblank", (blank,)).fetchone()["nonblank"]
        is False
    )
    with pytest.raises(psycopg.Error):
        raw_conn.execute(
            """INSERT INTO feed_timing_sample (
                sample_id,feed_id,upstream_event_id,upstream_revision_id,scope,stage,
                started_at,completed_at,duration_seconds,evidence_ref
            ) VALUES (%s,'feed','event','revision','live','matching',%s,%s,0,'test')""",
            (blank, NOW, NOW),
        )

    pack = _pack()
    with pytest.raises(psycopg.Error, match="identity fields must be unique and non-empty"):
        raw_conn.execute(
            """INSERT INTO feed_certification (
                certification_id,feed_id,capability_kind,scope,revision,capture_provenance_ref,
                capture_sha256,automated_access,permitted_use_ref,transport,cadence_seconds,
                latency_semantics,event_identity_fields,revision_identity_fields,
                correction_semantics,deletion_semantics,geography_fields,entity_fields,
                retention_days,outage_semantics,reviewed_by,review_evidence_ref,reviewed_at,
                content_checksum
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                pack.certification_id,
                pack.feed_id,
                pack.capability_kind,
                pack.scope,
                pack.revision,
                pack.capture_provenance_ref,
                pack.capture_sha256,
                pack.automated_access,
                pack.permitted_use_ref,
                pack.transport,
                pack.cadence_seconds,
                pack.latency_semantics,
                json.dumps([blank]),
                json.dumps(list(pack.revision_identity_fields)),
                pack.correction_semantics,
                pack.deletion_semantics,
                "[]",
                "[]",
                pack.retention_days,
                pack.outage_semantics,
                pack.reviewed_by,
                pack.review_evidence_ref,
                pack.reviewed_at,
                _cert_checksum(pack, event_fields=[blank]),
            ),
        )

    request_key = "b" * 64
    payload = "c" * 64
    with pytest.raises(psycopg.Error):
        raw_conn.execute(
            """INSERT INTO smtp_drill_attempt (
                drill_id,request_key_sha256,request_fingerprint,operator,recipient,
                payload_sha256,attempted_at,send_claim_sha256,send_lease_expires_at
            ) VALUES ('blank-smtp',%s,%s,%s,'club@example.test',%s,%s,%s,%s)""",
            (
                request_key,
                smtp_drill_request_fingerprint(
                    request_key_sha256=request_key,
                    operator=blank,
                    recipient="club@example.test",
                    payload_sha256=payload,
                ),
                blank,
                payload,
                NOW,
                "e" * 64,
                NOW + timedelta(minutes=5),
            ),
        )


def test_writer_principals_are_exact_and_sibling_isolated(phase88_writer_stores) -> None:
    expected_roles = {
        "watch": "phase88_watch_writer",
        "timing": "phase88_timing_writer",
        "smtp": "phase88_smtp_writer",
    }
    methods = {
        "watch": ("append_feed_timing_sample", "phase88_timing_writer"),
        "timing": ("append_feed_certification", "phase88_watch_writer"),
        "smtp": ("append_feed_certification", "phase88_watch_writer"),
    }
    for kind, store in phase88_writer_stores.items():
        store._require_phase88_writer(expected_roles[kind])
        method, sibling = methods[kind]
        value = (
            FeedTimingSample(
                sample_id=f"timing-sibling-{kind}",
                feed_id="fixture-feed",
                upstream_event_id="event",
                upstream_revision_id="revision",
                scope="live",
                stage="matching",
                started_at=NOW,
                completed_at=NOW + timedelta(seconds=1),
                duration_seconds=1,
                evidence_ref="test:sibling",
            )
            if method == "append_feed_timing_sample"
            else _pack().model_copy(update={"certification_id": f"cert-sibling-{kind}"})
        )
        with pytest.raises(PermissionError, match="isolated"):
            getattr(store, method)(value)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            store._conn.execute(f"SET ROLE {sibling}")

    smtp_update = (
        phase88_writer_stores["smtp"]
        ._conn.execute(
            """SELECT has_table_privilege(
                       session_user, 'smtp_drill_attempt', 'UPDATE'
                   ) AS attempt_table_update,
                  has_column_privilege(
                       session_user, 'smtp_drill_attempt', 'drill_id', 'UPDATE'
                   ) AS attempt_column_update,
                  has_table_privilege(
                       session_user, 'smtp_drill_result', 'UPDATE'
                   ) AS result_table_update,
                  has_column_privilege(
                       session_user, 'smtp_drill_result', 'drill_id', 'UPDATE'
                   ) AS result_column_update"""
        )
        .fetchone()
    )
    assert smtp_update is not None
    assert smtp_update == {
        "attempt_table_update": True,
        "attempt_column_update": True,
        "result_table_update": False,
        "result_column_update": False,
    }


@pytest.mark.parametrize(
    "expected_role",
    ["phase88_watch_writer", "phase88_timing_writer", "phase88_smtp_writer"],
)
@pytest.mark.parametrize(
    "contamination",
    [
        "unrelated_role",
        "operator_role",
        "activation_role",
        "sibling_writer",
        "privileged_login",
        "database_owner",
        "schema_owner",
        "relation_owner",
        "function_owner",
        "type_owner",
        "schema_create",
        "unrelated_write",
        "nested_writer",
        "membership_admin",
        "surface_grant_option",
    ],
)
def test_writer_principals_reject_every_reachable_authority_outside_exact_surface(
    dsn: str,
    migrated_store: PostgresStore,
    destructive_postgres_guard,
    expected_role: str,
    contamination: str,
) -> None:
    suffix = uuid4().hex[:12]
    login_name = f"phase88_guard_{suffix}"
    extra_name = f"phase88_extra_{suffix}"
    object_name = f"phase88_owned_{suffix}"
    password = f"phase88-{suffix}"
    login = psycopg.sql.Identifier(login_name)
    extra = psycopg.sql.Identifier(extra_name)
    object_identifier = psycopg.sql.Identifier(object_name)
    admin = migrated_store._conn
    database_row = admin.execute(
        """SELECT database.datname, owner.rolname AS owner
             FROM pg_catalog.pg_database AS database
             JOIN pg_catalog.pg_roles AS owner ON owner.oid = database.datdba
            WHERE database.datname = pg_catalog.current_database()"""
    ).fetchone()
    assert database_row is not None
    database = psycopg.sql.Identifier(database_row["datname"])
    original_database_owner = psycopg.sql.Identifier(database_row["owner"])
    database_owner_changed = False
    extra_created = False
    destructive_postgres_guard.execute(
        admin,
        psycopg.sql.SQL("CREATE ROLE {} LOGIN INHERIT PASSWORD {}").format(
            login, psycopg.sql.Literal(password)
        ),
        scope="primary",
        family="create-role",
    )
    try:
        if contamination != "nested_writer":
            admin.execute(
                psycopg.sql.SQL("GRANT {} TO {}").format(
                    psycopg.sql.Identifier(expected_role), login
                )
            )

        if contamination == "unrelated_role":
            destructive_postgres_guard.execute(
                admin,
                psycopg.sql.SQL("CREATE ROLE {} NOLOGIN").format(extra),
                scope="primary",
                family="create-role",
            )
            extra_created = True
            admin.execute(psycopg.sql.SQL("GRANT {} TO {}").format(extra, login))
        elif contamination == "operator_role":
            admin.execute(psycopg.sql.SQL("GRANT operator TO {}").format(login))
        elif contamination == "activation_role":
            admin.execute(psycopg.sql.SQL("GRANT activation_operator TO {}").format(login))
        elif contamination == "sibling_writer":
            sibling = next(
                role
                for role in (
                    "phase88_watch_writer",
                    "phase88_timing_writer",
                    "phase88_smtp_writer",
                )
                if role != expected_role
            )
            admin.execute(
                psycopg.sql.SQL("GRANT {} TO {}").format(psycopg.sql.Identifier(sibling), login)
            )
        elif contamination == "privileged_login":
            destructive_postgres_guard.execute(
                admin,
                psycopg.sql.SQL("ALTER ROLE {} CREATEDB").format(login),
                scope="primary",
                family="alter-role",
            )
        elif contamination == "database_owner":
            admin.execute(psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(database, login))
            database_owner_changed = True
        elif contamination == "schema_owner":
            destructive_postgres_guard.execute(
                admin,
                psycopg.sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(
                    object_identifier, login
                ),
                scope="primary",
                family="create-schema",
            )
        elif contamination == "relation_owner":
            admin.execute(
                psycopg.sql.SQL("CREATE TABLE public.{} (value INTEGER)").format(object_identifier)
            )
            admin.execute(
                psycopg.sql.SQL("ALTER TABLE public.{} OWNER TO {}").format(
                    object_identifier, login
                )
            )
        elif contamination == "function_owner":
            admin.execute(
                psycopg.sql.SQL(
                    "CREATE FUNCTION public.{}() RETURNS INTEGER LANGUAGE SQL AS 'SELECT 1'"
                ).format(object_identifier)
            )
            admin.execute(
                psycopg.sql.SQL("ALTER FUNCTION public.{}() OWNER TO {}").format(
                    object_identifier, login
                )
            )
        elif contamination == "type_owner":
            admin.execute(
                psycopg.sql.SQL("CREATE TYPE public.{} AS ENUM ('fixture')").format(
                    object_identifier
                )
            )
            admin.execute(
                psycopg.sql.SQL("ALTER TYPE public.{} OWNER TO {}").format(object_identifier, login)
            )
        elif contamination == "schema_create":
            admin.execute(psycopg.sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(login))
        elif contamination == "unrelated_write":
            admin.execute(psycopg.sql.SQL("GRANT INSERT ON household TO {}").format(login))
        elif contamination == "nested_writer":
            destructive_postgres_guard.execute(
                admin,
                psycopg.sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(extra),
                scope="primary",
                family="create-role",
            )
            extra_created = True
            admin.execute(
                psycopg.sql.SQL("GRANT {} TO {}").format(
                    psycopg.sql.Identifier(expected_role), extra
                )
            )
            admin.execute(psycopg.sql.SQL("GRANT {} TO {}").format(extra, login))
        elif contamination == "membership_admin":
            admin.execute(
                psycopg.sql.SQL("GRANT {} TO {} WITH ADMIN OPTION").format(
                    psycopg.sql.Identifier(expected_role), login
                )
            )
        elif contamination == "surface_grant_option":
            surface_relation = {
                "phase88_watch_writer": "feed_certification",
                "phase88_timing_writer": "feed_timing_sample",
                "phase88_smtp_writer": "smtp_drill_attempt",
            }[expected_role]
            admin.execute(
                psycopg.sql.SQL("GRANT SELECT ON {} TO {} WITH GRANT OPTION").format(
                    psycopg.sql.Identifier(surface_relation), login
                )
            )
        else:  # pragma: no cover - parameter list is closed
            raise AssertionError(f"unknown contamination: {contamination}")

        writer_dsn = psycopg.conninfo.make_conninfo(dsn, user=login_name, password=password)
        with pytest.raises(PermissionError, match=f"isolated {expected_role}"):
            migrated_store.open_phase88_writer(
                writer_dsn, expected_role=expected_role, actor="phase88-guard-test"
            )
    finally:
        if database_owner_changed:
            admin.execute(
                psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                    database, original_database_owner
                )
            )
        admin.execute(psycopg.sql.SQL("DROP OWNED BY {}").format(login))
        destructive_postgres_guard.execute(
            admin,
            psycopg.sql.SQL("DROP ROLE {}").format(login),
            scope="primary",
            family="drop-role",
        )
        if extra_created:
            destructive_postgres_guard.execute(
                admin,
                psycopg.sql.SQL("DROP ROLE {}").format(extra),
                scope="primary",
                family="drop-role",
            )


@pytest.mark.parametrize(
    ("expected_role", "kind"),
    [
        ("phase88_watch_writer", "watch"),
        ("phase88_timing_writer", "timing"),
        ("phase88_smtp_writer", "smtp"),
    ],
)
@pytest.mark.parametrize("privilege", ["SELECT", "INSERT", "UPDATE", "REFERENCES"])
@pytest.mark.parametrize("grant_mode", ["direct", "inherited", "public"])
@pytest.mark.parametrize("grant_option", [False, True], ids=["plain", "grant-option"])
def test_writer_principals_reject_effective_column_authority_outside_exact_surface(
    migrated_store: PostgresStore,
    phase88_writer_stores,
    expected_role: str,
    kind: str,
    privilege: str,
    grant_mode: str,
    grant_option: bool,
) -> None:
    store = phase88_writer_stores[kind]
    login_name = store._conn.execute("SELECT session_user AS name").fetchone()["name"]
    grantee_name = {
        "direct": login_name,
        "inherited": expected_role,
        "public": "PUBLIC",
    }[grant_mode]
    grantee = (
        psycopg.sql.SQL("PUBLIC")
        if grant_mode == "public"
        else psycopg.sql.Identifier(grantee_name)
    )
    grant = psycopg.sql.SQL("GRANT {} (label) ON public.household TO {}").format(
        psycopg.sql.SQL(privilege), grantee
    )
    if grant_option:
        grant += psycopg.sql.SQL(" WITH GRANT OPTION")

    if grant_mode == "public" and grant_option:
        with pytest.raises(
            psycopg.errors.InvalidGrantOperation,
            match="grant options can only be granted to roles",
        ):
            migrated_store._conn.execute(grant)
        store._require_phase88_writer(expected_role)
        return

    migrated_store._conn.execute(grant)
    try:
        privilege_row = store._conn.execute(
            """SELECT has_table_privilege(
                           session_user, 'public.household', %s
                       ) AS table_authority,
                      has_column_privilege(
                           session_user, 'public.household', 'label', %s
                       ) AS column_authority,
                      has_column_privilege(
                           session_user, 'public.household', 'label',
                           %s || ' WITH GRANT OPTION'
                       ) AS column_grant_option""",
            (privilege, privilege, privilege),
        ).fetchone()
        assert privilege_row is not None
        assert not privilege_row["table_authority"]
        assert privilege_row["column_authority"]
        assert privilege_row["column_grant_option"] is grant_option
        with pytest.raises(PermissionError, match=f"isolated {expected_role}"):
            store._require_phase88_writer(expected_role)
    finally:
        migrated_store._conn.execute(
            psycopg.sql.SQL("REVOKE {} (label) ON public.household FROM {}").format(
                psycopg.sql.SQL(privilege), grantee
            )
        )
    store._require_phase88_writer(expected_role)


@pytest.mark.parametrize(
    ("expected_role", "kind", "relation"),
    [
        ("phase88_watch_writer", "watch", "feed_certification"),
        ("phase88_watch_writer", "watch", "recorded_feed_revision"),
        ("phase88_watch_writer", "watch", "recorded_feed_observation"),
        ("phase88_watch_writer", "watch", "feed_quality_report"),
        ("phase88_timing_writer", "timing", "feed_timing_sample"),
        ("phase88_smtp_writer", "smtp", "smtp_drill_attempt"),
        ("phase88_smtp_writer", "smtp", "smtp_drill_result"),
    ],
)
@pytest.mark.parametrize("missing_privilege", ["SELECT", "INSERT"])
def test_writer_principals_require_each_table_privilege_independently(
    migrated_store: PostgresStore,
    phase88_writer_stores,
    expected_role: str,
    kind: str,
    relation: str,
    missing_privilege: str,
) -> None:
    store = phase88_writer_stores[kind]
    retained_privilege = "INSERT" if missing_privilege == "SELECT" else "SELECT"
    role = psycopg.sql.Identifier(expected_role)
    table = psycopg.sql.Identifier(relation)
    migrated_store._conn.execute(
        psycopg.sql.SQL("REVOKE {} ON {} FROM {}").format(
            psycopg.sql.SQL(missing_privilege), table, role
        )
    )
    try:
        privilege_row = store._conn.execute(
            """SELECT has_table_privilege(session_user, %s, %s) AS missing,
                      has_table_privilege(session_user, %s, %s) AS retained""",
            (relation, missing_privilege, relation, retained_privilege),
        ).fetchone()
        assert privilege_row == {"missing": False, "retained": True}
        with pytest.raises(PermissionError, match=f"isolated {expected_role}"):
            store._require_phase88_writer(expected_role)
    finally:
        migrated_store._conn.execute(
            psycopg.sql.SQL("GRANT {} ON {} TO {}").format(
                psycopg.sql.SQL(missing_privilege), table, role
            )
        )
    store._require_phase88_writer(expected_role)


def test_generic_operator_has_no_phase88_write_or_writer_membership(dsn, migrated_store) -> None:
    conn = psycopg.connect(dsn, autocommit=True)
    try:
        for role in (
            "phase88_watch_writer",
            "phase88_timing_writer",
            "phase88_smtp_writer",
        ):
            assert not conn.execute(
                "SELECT pg_has_role('operator', %s, 'MEMBER')", (role,)
            ).fetchone()[0]
        for table in (
            "feed_certification",
            "recorded_feed_revision",
            "recorded_feed_observation",
            "feed_quality_report",
            "feed_timing_sample",
            "smtp_drill_attempt",
            "smtp_drill_result",
        ):
            assert not conn.execute(
                "SELECT has_table_privilege('operator', %s, 'INSERT')", (table,)
            ).fetchone()[0], table
    finally:
        conn.close()
