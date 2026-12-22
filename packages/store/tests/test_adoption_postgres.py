from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from threading import Event

import psycopg
import pytest
from mip_learning.promotion import promote_automatically, rollback_automatically
from psycopg.types.json import Jsonb

from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    AdoptionEventKind,
    AdoptionMetric,
    CandidateSubjectKind,
    RollbackTrigger,
    ServiceRegressionSignal,
    adoption_checksum,
    build_adoption_event,
    build_canary_assessment,
    build_canary_window,
    build_preregistration,
)
from mip_contracts.learning import (
    LearningCandidateKind,
    ModelPayload,
    ModelPromotionKind,
    TrainingLease,
    build_learning_candidate,
    build_model_promotion_event,
)
from mip_contracts.testing.conformance.adoption import (
    adoption_chain,
    check_adoption_store,
    check_automatic_model_adoption_store,
)
from mip_contracts.testing.conformance.exploration_learning import (
    check_exploration_learning_store,
    live_batch_fixture,
)
from mip_store import PostgresStore


@pytest.mark.postgres
def test_postgres_adoption_store_conformance(pg_store) -> None:
    check_adoption_store(pg_store)


def _persist_decision_chain(pg_store, chain) -> None:
    for writer, record in zip(
        (
            pg_store.put_adoption_candidate,
            pg_store.put_preregistration,
            pg_store.put_integrity_floor_result,
            pg_store.put_evaluation,
            pg_store.put_acceptance_evidence,
            pg_store.put_acceptance_decision,
        ),
        chain[:6],
        strict=True,
    ):
        writer(record)


def _qualified_native(pg_store, raw_conn):
    assembled_at = datetime.now(tz=UTC)
    fixture = live_batch_fixture(prefix="pg-adoption", assembled_at=assembled_at)
    pg_store.put_outcome_batch_spec(fixture.spec)
    token = "8" * 64
    assert (
        pg_store.claim_training_run(
            TrainingLease(
                spec_ref=fixture.spec.content_checksum,
                claim_token=token,
                owner="pg-adoption-test",
                claimed_at=assembled_at - timedelta(minutes=1),
                expires_at=assembled_at + timedelta(minutes=5),
            )
        )
        is not None
    )
    pg_store.complete_training_batch(fixture.batch, token)
    raw_conn.execute("SET session_replication_role=replica")
    try:
        for transition, appearance, decision in fixture.lineage:
            for table, column, value in (
                ("phase85_rate_decision", "decision_json", decision),
                ("phase85_outcome_appearance", "appearance_json", appearance),
                ("phase85_behavior_transition", "transition_json", transition),
            ):
                document = value.model_dump(mode="json")
                row = document | {column: document}
                raw_conn.execute(
                    f"INSERT INTO {table} SELECT (jsonb_populate_record(NULL::{table},%s)).*",
                    (Jsonb(row),),
                )
    finally:
        raw_conn.execute("SET session_replication_role=origin")
    pg_store.put_batch_assembly_report(fixture.report)
    return pg_store.put_learning_candidate(
        build_learning_candidate(
            training_batch_ref=fixture.batch.content_checksum,
            kind=LearningCandidateKind.heuristic_weights,
            payload=ModelPayload(label="pg-qualified-native", weights={"intent": 1.0}),
            created_at=assembled_at,
        )
    )


@pytest.mark.postgres
def test_postgres_automatic_model_promotion_and_exact_rollback(pg_store, raw_conn) -> None:
    native = _qualified_native(pg_store, raw_conn)
    check_automatic_model_adoption_store(pg_store, native)
    scoring = adoption_chain(
        subject_kind=CandidateSubjectKind.scoring_model,
        subject_key="production-score",
        payload_ref=native.content_checksum,
        incumbent_ref=pg_store.active_model_version().version_checksum,
        cohort_ref=native.training_batch_ref,
        seed="postgres-scoring-adoption",
    )
    _persist_decision_chain(pg_store, scoring)
    decision = scoring[5]

    wrong_kind = adoption_chain(
        subject_kind=CandidateSubjectKind.feature_set,
        subject_key="not-a-scoring-model",
        payload_ref=native.content_checksum,
        incumbent_ref=pg_store.active_model_version().version_checksum,
        cohort_ref=native.training_batch_ref,
        seed="postgres-wrong-kind-adoption",
    )
    _persist_decision_chain(pg_store, wrong_kind)
    current = pg_store.active_model_version()
    bypass = build_model_promotion_event(
        sequence=current.sequence + 1,
        kind=ModelPromotionKind.promotion,
        actor="adoption-test",
        confirmation=f"decision:{wrong_kind[5].content_checksum}",
        prior_version_checksum=current.version_checksum,
        new_payload=native.payload,
        candidate_ref=native.content_checksum,
        backtest_before_ref=current.version_checksum,
        backtest_after_ref=wrong_kind[3].content_checksum,
        shadow_ref=None,
        caller_context="service.adoption.promote",
        recorded_at=datetime.now(tz=UTC),
    )
    for invalid_context in (None, "unknown.writer"):
        malformed = bypass.model_dump(mode="json")
        malformed["caller_context"] = invalid_context
        malformed = _rechecksum(malformed, "event_id", "model-promotion-")
        with pytest.raises(Exception, match="allowed caller context"):
            raw_conn.execute(
                "SELECT learning_append_promotion(%s,%s)",
                (Jsonb(malformed), current.version_checksum),
            )
        raw_conn.rollback()
    with pytest.raises(Exception, match="does not match its decision"):
        raw_conn.execute(
            "SELECT learning_append_promotion(%s,%s)",
            (Jsonb(bypass.model_dump(mode="json")), current.version_checksum),
        )
    raw_conn.rollback()

    promotion = promote_automatically(
        pg_store,
        candidate=native,
        decision=decision,
        expected_current=current.version_checksum,
        backtest_before_ref=current.version_checksum,
        backtest_after_ref=scoring[3].content_checksum,
        actor="adoption-test",
        now=datetime.now(tz=UTC),
    )
    wrong_payload = ModelPayload(label="wrong-rollback-payload", weights={"x": 1.0})
    wrong_rollback = build_model_promotion_event(
        sequence=promotion.sequence + 1,
        kind=ModelPromotionKind.rollback,
        actor="adoption-test",
        confirmation=f"decision:{decision.content_checksum}",
        prior_version_checksum=promotion.new_version_checksum,
        new_payload=wrong_payload,
        reverts_event_id=promotion.event_id,
        caller_context="service.adoption.rollback",
        recorded_at=datetime.now(tz=UTC),
    )
    with pytest.raises(Exception, match="exact live affected decision"):
        raw_conn.execute(
            "SELECT learning_append_promotion(%s,%s)",
            (
                Jsonb(wrong_rollback.model_dump(mode="json")),
                promotion.new_version_checksum,
            ),
        )
    raw_conn.rollback()

    # An upgraded deployment may have a live pre-report promotion. The new eligibility
    # guard applies to forward promotion only; it must never strand the rollback route.
    raw_conn.execute("SET session_replication_role=replica")
    try:
        raw_conn.execute(
            "DELETE FROM batch_assembly_report WHERE batch_ref=%s",
            (native.training_batch_ref,),
        )
    finally:
        raw_conn.execute("SET session_replication_role=origin")

    rollback = rollback_automatically(
        pg_store,
        decision=decision,
        expected_current=promotion.new_version_checksum,
        actor="adoption-test",
        now=datetime.now(tz=UTC),
    )
    assert rollback.new_version_checksum == current.version_checksum
    assert pg_store.active_model_version().payload == current.payload


@pytest.mark.parametrize("fault", ["experimental_report", "missing_report"])
def test_qualified_scoring_candidate_requires_its_exact_qualified_report(
    pg_store, raw_conn, fault: str
) -> None:
    if fault == "experimental_report":
        for household in ("hh-forged-a", "hh-forged-b"):
            pg_store.create_household(household, label=household)
        native = check_exploration_learning_store(
            pg_store, household="hh-forged-a", other="hh-forged-b"
        )
    else:
        native = _qualified_native(pg_store, raw_conn)
        raw_conn.execute("SET session_replication_role=replica")
        try:
            raw_conn.execute(
                "DELETE FROM batch_assembly_report WHERE batch_ref=%s",
                (native.training_batch_ref,),
            )
        finally:
            raw_conn.execute("SET session_replication_role=origin")
    candidate = adoption_chain(
        subject_kind=CandidateSubjectKind.scoring_model,
        payload_ref=native.content_checksum,
        cohort_ref=native.training_batch_ref,
        seed=f"qualified-{fault}",
    )[0]

    with pytest.raises(ValueError, match="assembly report"):
        pg_store.put_adoption_candidate(candidate)
    with pytest.raises(psycopg.DatabaseError, match="exact qualified batch report"):
        raw_conn.execute(
            "INSERT INTO adoption_candidate(candidate_id,content_checksum,document) "
            "VALUES(%s,%s,%s)",
            (
                candidate.candidate_id,
                candidate.content_checksum,
                Jsonb(candidate.model_dump(mode="json")),
            ),
        )


@pytest.mark.postgres
def test_postgres_qualification_snapshot_never_mixes_concurrent_rollback(
    pg_store, dsn: str
) -> None:
    candidate, preregistration, integrity, evaluation, evidence, decision, event = adoption_chain()
    pg_store.put_adoption_candidate(candidate)
    pg_store.put_preregistration(preregistration)
    pg_store.put_integrity_floor_result(integrity)
    pg_store.put_evaluation(evaluation)
    pg_store.put_acceptance_evidence(evidence)
    pg_store.put_acceptance_decision(decision)
    pg_store.append_adoption_event(event, expected_current=preregistration.incumbent_ref)
    rollback = build_adoption_event(
        sequence=2,
        subject_kind=candidate.subject_kind,
        subject_key=candidate.subject_key,
        kind=AdoptionEventKind.rollback,
        decision_ref=decision.content_checksum,
        prior_version_checksum=candidate.payload_ref,
        new_version_checksum=preregistration.incumbent_ref,
        new_payload_ref=preregistration.incumbent_ref,
        trigger=RollbackTrigger.integrity_violation,
        reverts_event_id=event.event_id,
        caller_context="service.adoption.rollback",
        recorded_at=event.recorded_at + timedelta(seconds=1),
    )
    reader = PostgresStore.connect(dsn, migrate=False, actor="qualification-reader")
    start = Event()

    def read_snapshots():
        start.wait()
        return tuple(
            reader.active_adoption_qualification(
                candidate_ref=candidate.content_checksum,
                decision_ref=decision.content_checksum,
            )
            for _ in range(100)
        )

    def roll_back() -> None:
        start.wait()
        pg_store.append_adoption_event(rollback, expected_current=candidate.payload_ref)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            reads = pool.submit(read_snapshots)
            write = pool.submit(roll_back)
            start.set()
            snapshots = reads.result()
            write.result()
    finally:
        reader.close()

    assert all(snapshot is None or snapshot.event == event for snapshot in snapshots)


@pytest.mark.postgres
@pytest.mark.parametrize("invalid", ["now", "2026-09-08T12:00:00"])
def test_adoption_timestamp_parser_rejects_relative_and_naive_values(
    pg_store, raw_conn, invalid: str
) -> None:
    candidate, preregistration, *_ = adoption_chain()
    pg_store.put_adoption_candidate(candidate)
    document = preregistration.model_dump(mode="json")
    document["frozen_at"] = invalid
    with pytest.raises(Exception, match="canonical ISO-8601 with an explicit offset"):
        raw_conn.execute(
            "INSERT INTO adoption_preregistration"
            "(preregistration_id,content_checksum,document) VALUES(%s,%s,%s)",
            (preregistration.preregistration_id, preregistration.content_checksum, Jsonb(document)),
        )
    raw_conn.rollback()


@pytest.mark.postgres
def test_adoption_timestamp_is_timezone_invariant(pg_store, raw_conn) -> None:
    candidate, *_ = adoption_chain()
    pg_store.put_adoption_candidate(candidate)
    frozen = datetime(2026, 9, 8, 17, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    preregistration = build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        incumbent_ref="b" * 64,
        baseline_ref=None,
        target_spec_ref=None,
        cohort_ref="c" * 64,
        primary_metric=AdoptionMetric.replay_correction,
        secondary_metrics=(AdoptionMetric.unavailable_input_exposure,),
        metric_parameters=(),
        top_k=1,
        materiality=0.01,
        non_inferiority_bound=-0.01,
        min_relative_improvement=0.05,
        resampling_unit="household",
        resamples=2,
        seed="timezone-invariant",
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=frozen,
    )
    pg_store.put_preregistration(preregistration)
    raw_conn.execute("SET TIME ZONE 'Pacific/Honolulu'")
    row = raw_conn.execute(
        "SELECT frozen_at FROM adoption_preregistration WHERE preregistration_id=%s",
        (preregistration.preregistration_id,),
    ).fetchone()
    assert row is not None
    assert row["frozen_at"].astimezone(UTC) == datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
    raw_conn.execute("RESET TIME ZONE")


def _rechecksum(document: dict, id_field: str, prefix: str) -> dict:
    payload = {
        key: value for key, value in document.items() if key not in {id_field, "content_checksum"}
    }
    checksum = adoption_checksum(payload)
    payload["content_checksum"] = checksum
    payload[id_field] = prefix + checksum
    return payload


@pytest.mark.postgres
def test_raw_sql_cannot_bypass_required_fields_canary_bounds_or_event_cas(
    pg_store, raw_conn
) -> None:
    candidate, preregistration, integrity, evaluation, evidence, decision, event = adoption_chain()
    pg_store.put_adoption_candidate(candidate)
    pg_store.put_preregistration(preregistration)
    pg_store.put_integrity_floor_result(integrity)
    pg_store.put_evaluation(evaluation)
    pg_store.put_acceptance_evidence(evidence)
    pg_store.put_acceptance_decision(decision)

    missing = candidate.model_dump(mode="json")
    del missing["qualification"]
    missing = _rechecksum(missing, "candidate_id", "adoption-candidate-")
    with pytest.raises(psycopg.Error):
        raw_conn.execute(
            "INSERT INTO adoption_candidate(candidate_id,content_checksum,document) VALUES(%s,%s,%s)",
            (missing["candidate_id"], missing["content_checksum"], Jsonb(missing)),
        )
    raw_conn.rollback()

    null_qualification = candidate.model_dump(mode="json")
    null_qualification["qualification"] = None
    null_qualification = _rechecksum(null_qualification, "candidate_id", "adoption-candidate-")
    with pytest.raises(psycopg.Error):
        raw_conn.execute(
            "INSERT INTO adoption_candidate(candidate_id,content_checksum,document) VALUES(%s,%s,%s)",
            (
                null_qualification["candidate_id"],
                null_qualification["content_checksum"],
                Jsonb(null_qualification),
            ),
        )
    raw_conn.rollback()

    valid_window = build_canary_window(
        decision_ref=decision.content_checksum,
        candidate_ref=candidate.content_checksum,
        subject_key=candidate.subject_key,
        share=0.2,
        max_units=25,
        opens_at=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
        closes_at=datetime(2026, 9, 9, 12, 0, tzinfo=UTC),
        unit_refs=("unit-1",),
        shadow_cohort_ref=adoption_checksum(("unit-1",)),
    )
    for field, value in (("share", 0.5), ("max_units", 26)):
        oversized = valid_window.model_dump(mode="json")
        oversized[field] = value
        oversized = _rechecksum(oversized, "window_id", "canary-window-")
        with pytest.raises(psycopg.Error):
            raw_conn.execute(
                "INSERT INTO canary_window(window_id,content_checksum,document) VALUES(%s,%s,%s)",
                (oversized["window_id"], oversized["content_checksum"], Jsonb(oversized)),
            )
        raw_conn.rollback()

    pg_store.put_canary_window(valid_window)
    assessment = build_canary_assessment(
        window_ref=valid_window.content_checksum,
        candidate_ref=candidate.content_checksum,
        integrity_result_ref=integrity.content_checksum,
        signal_values={
            signal: 0.0 for signal in ServiceRegressionSignal if signal.value != "integrity_failure"
        },
        trigger=None,
        observed_at=valid_window.closes_at,
    )
    with pytest.raises(Exception, match="lineage"):
        pg_store.put_canary_assessment(assessment)

    empty_execution = _rechecksum(
        {
            "window_ref": valid_window.content_checksum,
            "decision_ref": decision.content_checksum,
            "candidate_ref": candidate.content_checksum,
            "unit_refs": ["unit-1"],
            "output_refs": [],
            "executed_at": valid_window.opens_at.isoformat(),
        },
        "execution_id",
        "canary-execution-",
    )
    with pytest.raises(psycopg.Error):
        raw_conn.execute(
            "INSERT INTO canary_execution_receipt(execution_id,content_checksum,document) VALUES(%s,%s,%s)",
            (
                empty_execution["execution_id"],
                empty_execution["content_checksum"],
                Jsonb(empty_execution),
            ),
        )
    raw_conn.rollback()

    mismatched = event.model_dump(mode="json")
    mismatched["new_version_checksum"] = "e" * 64
    mismatched = _rechecksum(mismatched, "event_id", "adoption-event-")
    with pytest.raises(Exception, match="does not match its candidate"):
        raw_conn.execute(
            "SELECT learning_append_adoption(%s,%s)",
            (Jsonb(mismatched), preregistration.incumbent_ref),
        )
    raw_conn.rollback()

    raw_conn.execute("SET ROLE learning_operator")
    with pytest.raises(Exception, match="permission denied"):
        raw_conn.execute(
            "INSERT INTO adoption_event(event_id,subject_kind,subject_key,sequence,decision_ref,"
            "prior_version_checksum,new_version_checksum,content_checksum,document) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                event.event_id,
                event.subject_kind.value,
                event.subject_key,
                event.sequence,
                event.decision_ref,
                event.prior_version_checksum,
                event.new_version_checksum,
                event.content_checksum,
                Jsonb(event.model_dump(mode="json")),
            ),
        )
    raw_conn.rollback()
    raw_conn.execute("RESET ROLE")
