"""Focused D2 acceptance for the dedicated retrieval call/event ledger."""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import mip_store.retrieval_postgres as retrieval_postgres
from mip_contracts.retrieval import (
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallIntent,
    RetrievalCallStatus,
    RetrievalEventOutcome,
    RetrievalRequest,
    retrieval_request_checksum,
)
from mip_store.retrieval_migrations import DSN_ENV_VAR, migrate_database
from mip_store.retrieval_postgres import (
    PostgresRetrievalStore,
    RetrievalStoreConflict,
    RetrievalStoreNotConfigured,
    _request_checksum,
    _status_after_event,
    harden_retrieval_runtime_grants,
)

_NOW = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)


def _configured_dsn() -> str:
    dsn = os.environ.get(DSN_ENV_VAR)
    if not dsn:
        pytest.skip(
            f"no retrieval Postgres DSN: run scripts/test-retrieval-postgres.sh or set {DSN_ENV_VAR}"
        )
    return dsn


def _request(key: str, subject: str = "subject-a") -> RetrievalRequest:
    return RetrievalRequest(
        objective=f"evaluate {subject}",
        queries=(f"{subject} background",),
        mode="research",
        idempotency_key=key,
    )


def _intent(
    call_id: str,
    *,
    batch_id: str = "batch-d2",
    subject: str = "subject-a",
    repeat: int = 1,
    key: str | None = None,
    provider: str = "fake-provider",
    created_at: datetime = _NOW,
) -> tuple[RetrievalCallIntent, RetrievalRequest]:
    idempotency_key = key or f"idem:{call_id}"
    request = _request(idempotency_key, subject)
    return (
        RetrievalCallIntent(
            call_id=call_id,
            batch_id=batch_id,
            subject_ref=subject,
            repeat_ordinal=repeat,
            provider_name=provider,
            mode=request.mode,
            tier=request.tier,
            request_checksum=retrieval_request_checksum(request),
            idempotency_key=idempotency_key,
            created_at=created_at,
        ),
        request,
    )


def _event(
    event_id: str,
    call_id: str,
    kind: RetrievalCallEventKind,
    offset: int,
    *,
    outcome: RetrievalEventOutcome | None = None,
    provider_run_id: str | None = None,
    provider_request_id: str | None = None,
) -> RetrievalCallEvent:
    return RetrievalCallEvent(
        event_id=event_id,
        call_id=call_id,
        kind=kind,
        occurred_at=_NOW + timedelta(seconds=offset),
        outcome=outcome,
        provider_run_id=provider_run_id,
        provider_request_id=provider_request_id,
    )


@pytest.fixture(scope="module")
def retrieval_database(destructive_postgres_guard) -> Iterator[tuple[str, str, psycopg.Connection]]:
    owner_dsn = _configured_dsn()
    migration_dsn = os.environ.get("MIP_RETRIEVAL_PG_MIGRATE_DSN")
    destructive_postgres_guard.migrate(
        owner_dsn,
        migration_dsn,
        lambda: migrate_database(owner_dsn, migrate_dsn=migration_dsn),
        scope="retrieval",
    )
    suffix = uuid4().hex[:12]
    login = f"retrieval_d2_{suffix}"
    password = f"retrieval-d2-{suffix}"
    owner = psycopg.connect(owner_dsn, autocommit=True, row_factory=dict_row)
    destructive_postgres_guard.execute(
        owner,
        "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
        "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
        "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
        "retrieval.retrieval_call_event, retrieval.retrieval_call, retrieval.retrieval_batch",
        scope="retrieval",
        family="truncate",
    )
    destructive_postgres_guard.execute(
        owner,
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(login), sql.Literal(password)
        ),
        scope="retrieval",
        family="create-role",
    )
    owner.execute(sql.SQL("GRANT retrieval_operator TO {}").format(sql.Identifier(login)))
    runtime_dsn = psycopg.conninfo.make_conninfo(owner_dsn, user=login, password=password)
    harden_retrieval_runtime_grants(owner)
    try:
        yield owner_dsn, runtime_dsn, owner
    finally:
        destructive_postgres_guard.execute(
            owner,
            "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
            "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
            "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
            "retrieval.retrieval_call_event, retrieval.retrieval_call, retrieval.retrieval_batch",
            scope="retrieval",
            family="truncate",
        )
        destructive_postgres_guard.execute(
            owner,
            sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login)),
            scope="retrieval",
            family="drop-role",
        )
        owner.close()


@pytest.fixture()
def ledger(
    retrieval_database: tuple[str, str, psycopg.Connection],
    destructive_postgres_guard,
) -> Iterator[tuple[PostgresRetrievalStore, str, psycopg.Connection]]:
    _owner_dsn, runtime_dsn, owner = retrieval_database
    destructive_postgres_guard.execute(
        owner,
        "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
        "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
        "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
        "retrieval.retrieval_call_event, retrieval.retrieval_call, retrieval.retrieval_batch",
        scope="retrieval",
        family="truncate",
    )
    checksum = "a" * 64
    owner.execute(
        """INSERT INTO retrieval.retrieval_batch (
               batch_id,manifest_checksum,config_version,config_checksum,
               schema_version,schema_checksum,pricing_version,pricing_checksum,
               requested_ceiling,created_at,sealed_at,total_calls
           ) VALUES ('batch-d2',%s,'config-v1',%s,'schema-v1',%s,'pricing-v1',%s,
                     20,%s,%s,20)""",
        (checksum, checksum, checksum, checksum, _NOW, _NOW),
    )
    store = PostgresRetrievalStore.connect(runtime_dsn)
    try:
        yield store, runtime_dsn, owner
    finally:
        store.close()


def test_request_checksum_and_closed_status_projection_are_deterministic() -> None:
    request = _request("idem:unit")
    assert _request_checksum(request) == retrieval_request_checksum(request)
    dispatch = _event("e-dispatch", "c", RetrievalCallEventKind.dispatch, 1)
    assert (
        _status_after_event(RetrievalCallStatus.intent_recorded, dispatch)
        is RetrievalCallStatus.dispatched
    )
    assert (
        _status_after_event(
            RetrievalCallStatus.dispatched,
            _event(
                "e-refused",
                "c",
                RetrievalCallEventKind.terminal,
                2,
                outcome=RetrievalEventOutcome.refused,
            ),
        )
        is RetrievalCallStatus.failed
    )


def test_intent_request_mismatch_is_rejected_before_sql() -> None:
    intent, request = _intent("call-unit")
    mismatched = request.model_copy(update={"idempotency_key": "other"})
    with pytest.raises(ValueError, match="idempotency_key, request_checksum"):
        PostgresRetrievalStore._validate_intent_request(intent, mismatched)


def test_connect_requires_the_dedicated_least_privilege_runtime_role(
    retrieval_database: tuple[str, str, psycopg.Connection],
) -> None:
    owner_dsn, runtime_dsn, _owner = retrieval_database
    with pytest.raises(RetrievalStoreNotConfigured, match="least-privilege"):
        PostgresRetrievalStore.connect(owner_dsn)
    with PostgresRetrievalStore.connect(runtime_dsn) as store:
        assert store.call("missing") is None

    # Reintroducing D1's bootstrap table-wide UPDATE makes startup fail closed.  The
    # owner-only hardener restores exactly the D2 status-projection column grant.
    _owner.execute("GRANT UPDATE ON retrieval.retrieval_call TO retrieval_operator")
    try:
        with pytest.raises(RetrievalStoreNotConfigured, match="hardened least-privilege"):
            PostgresRetrievalStore.connect(runtime_dsn)
    finally:
        harden_retrieval_runtime_grants(_owner)
    with (
        psycopg.connect(runtime_dsn, autocommit=True, row_factory=dict_row) as runtime,
        pytest.raises(RetrievalStoreNotConfigured, match="database owner"),
    ):
        harden_retrieval_runtime_grants(runtime)


def test_call_intent_is_committed_before_return_and_exact_replay_is_idempotent(
    ledger: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, runtime_dsn, _owner = ledger
    intent, request = _intent("call-durable")
    first = store.append_call_intent(intent, request)
    again = store.append_call_intent(intent, request)
    assert again == first
    assert first.status is RetrievalCallStatus.intent_recorded

    # A separate connection sees the intent immediately: return happened after COMMIT.
    with psycopg.connect(runtime_dsn, autocommit=True, row_factory=dict_row) as observer:
        row = observer.execute(
            """SELECT status,request_checksum,provider_name
                 FROM retrieval.retrieval_call WHERE call_id=%s""",
            (intent.call_id,),
        ).fetchone()
    assert row == {
        "status": "intent_recorded",
        "request_checksum": intent.request_checksum,
        "provider_name": "fake-provider",
    }

    changed_provider = intent.model_copy(update={"provider_name": "different-provider"})
    with pytest.raises(RetrievalStoreConflict, match="different content"):
        store.append_call_intent(changed_provider, request)

    crossed_call, crossed_request = _intent("call-crossed", key=intent.idempotency_key)
    with pytest.raises(RetrievalStoreConflict, match="different content"):
        store.append_call_intent(crossed_call, crossed_request)
    repeated_subject, repeated_request = _intent(
        "call-repeat-collision", subject=intent.subject_ref, repeat=intent.repeat_ordinal
    )
    with pytest.raises(RetrievalStoreConflict, match="different content"):
        store.append_call_intent(repeated_subject, repeated_request)

    # The accepted runtime principal cannot rewrite any stable intent field even when it
    # bypasses the Python API.  Including status reproduces the original adversarial probe
    # while proving the immutable columns make the whole rewrite fail atomically.
    with (
        psycopg.connect(runtime_dsn, autocommit=True) as runtime,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        runtime.execute(
            """UPDATE retrieval.retrieval_call
                  SET subject_ref='rewritten', request_document='{}'::jsonb,
                      request_checksum=repeat('f',64), idempotency_key='rewritten',
                      provider_name='rewritten', status='completed'
                WHERE call_id='call-durable'"""
        )
    assert store.call(intent.call_id) == first


def test_two_repeat_intents_coexist_with_exact_request_keys_and_provider_identity(
    ledger: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, _runtime_dsn, owner = ledger
    first_intent, first_request = _intent("call-repeat-1", repeat=1)
    second_intent, second_request = _intent("call-repeat-2", repeat=2)

    first = store.append_call_intent(first_intent, first_request)
    second = store.append_call_intent(second_intent, second_request)

    assert first.repeat_ordinal == 1
    assert second.repeat_ordinal == 2
    assert first.provider_name == second.provider_name == "fake-provider"
    assert first.request.idempotency_key == first_intent.idempotency_key
    assert second.request.idempotency_key == second_intent.idempotency_key
    assert first.request.idempotency_key != second.request.idempotency_key
    assert store.append_call_intent(first_intent, first_request) == first
    assert store.append_call_intent(second_intent, second_request) == second
    rows = owner.execute(
        """SELECT repeat_ordinal,provider_name,idempotency_key
             FROM retrieval.retrieval_call
            WHERE subject_ref='subject-a' ORDER BY repeat_ordinal"""
    ).fetchall()
    assert rows == [
        {
            "repeat_ordinal": 1,
            "provider_name": "fake-provider",
            "idempotency_key": first_request.idempotency_key,
        },
        {
            "repeat_ordinal": 2,
            "provider_name": "fake-provider",
            "idempotency_key": second_request.idempotency_key,
        },
    ]


def test_concurrent_identical_intent_has_one_durable_winner(
    ledger: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    _store, runtime_dsn, owner = ledger
    intent, request = _intent("call-concurrent")

    def append() -> str:
        with PostgresRetrievalStore.connect(runtime_dsn) as concurrent:
            return str(concurrent.append_call_intent(intent, request).call_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _index: append(), range(2))) == [
            "call-concurrent",
            "call-concurrent",
        ]
    count = owner.execute(
        "SELECT count(*) AS n FROM retrieval.retrieval_call WHERE call_id='call-concurrent'"
    ).fetchone()
    assert count == {"n": 1}


def test_event_ledger_preserves_provider_ids_and_projects_status_atomically(
    ledger: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, runtime_dsn, _owner = ledger
    intent, request = _intent("call-events")
    store.append_call_intent(intent, request)
    dispatch = _event(
        "event-dispatch",
        intent.call_id,
        RetrievalCallEventKind.dispatch,
        1,
        provider_request_id="request-7",
    )
    observed = _event(
        "event-provider-id",
        intent.call_id,
        RetrievalCallEventKind.provider_id_observed,
        2,
        provider_run_id="run-77",
        provider_request_id="request-7",
    )
    timeout = _event(
        "event-timeout",
        intent.call_id,
        RetrievalCallEventKind.timeout,
        3,
        outcome=RetrievalEventOutcome.outcome_unknown,
        provider_run_id="run-77",
        provider_request_id="request-7",
    )
    for event in (dispatch, observed, timeout):
        store.append_call_event(event)

    assert store.call(intent.call_id).status is RetrievalCallStatus.outcome_unknown  # type: ignore[union-attr]
    # A process restart may replay the original intent after dispatch uncertainty.  It
    # recovers the advanced durable header rather than creating or resetting a call.
    replayed = store.append_call_intent(intent, request)
    assert replayed.status is RetrievalCallStatus.outcome_unknown
    assert [row.event_id for row in store.call_events(intent.call_id)] == [
        "event-dispatch",
        "event-provider-id",
        "event-timeout",
    ]
    assert [row.call_id for row in store.calls_requiring_reconciliation("batch-d2")] == [
        intent.call_id
    ]
    with psycopg.connect(runtime_dsn, autocommit=True, row_factory=dict_row) as observer:
        durable = observer.execute(
            """SELECT call.status,event.provider_run_id,event.provider_request_id
                 FROM retrieval.retrieval_call AS call
                 JOIN retrieval.retrieval_call_event AS event USING (call_id)
                WHERE event.event_id='event-timeout'"""
        ).fetchone()
    assert durable == {
        "status": "outcome_unknown",
        "provider_run_id": "run-77",
        "provider_request_id": "request-7",
    }

    reconciliation = _event(
        "event-reconcile",
        intent.call_id,
        RetrievalCallEventKind.reconciliation,
        4,
        outcome=RetrievalEventOutcome.ok,
        provider_run_id="run-77",
        provider_request_id="request-7",
    )
    terminal = _event(
        "event-terminal",
        intent.call_id,
        RetrievalCallEventKind.terminal,
        5,
        outcome=RetrievalEventOutcome.ok,
        provider_run_id="run-77",
        provider_request_id="request-7",
    )
    store.append_call_event(reconciliation)
    assert store.call(intent.call_id).status is RetrievalCallStatus.reconciled  # type: ignore[union-attr]
    store.append_call_event(terminal)
    assert store.call(intent.call_id).status is RetrievalCallStatus.completed  # type: ignore[union-attr]
    assert store.calls_requiring_reconciliation("batch-d2") == ()


def test_event_replay_order_and_provider_id_changes_are_refused(
    ledger: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, _runtime_dsn, _owner = ledger
    intent, request = _intent("call-event-conflicts")
    store.append_call_intent(intent, request)
    dispatch = _event(
        "event-conflict-dispatch",
        intent.call_id,
        RetrievalCallEventKind.dispatch,
        2,
        provider_run_id="run-stable",
    )
    store.append_call_event(dispatch)
    with pytest.raises(RetrievalStoreConflict, match="already durable"):
        store.append_call_event(dispatch)
    with pytest.raises(ValueError, match="strictly increase"):
        store.append_call_event(_event("event-old", intent.call_id, RetrievalCallEventKind.poll, 1))
    with pytest.raises(ValueError, match="strictly increase"):
        store.append_call_event(
            _event(
                "a-terminal-would-sort-first",
                intent.call_id,
                RetrievalCallEventKind.terminal,
                2,
                outcome=RetrievalEventOutcome.ok,
                provider_run_id="run-stable",
            )
        )
    assert [event.event_id for event in store.call_events(intent.call_id)] == [
        "event-conflict-dispatch"
    ]
    with pytest.raises(RetrievalStoreConflict, match="provider_run_id cannot change"):
        store.append_call_event(
            _event(
                "event-new-id",
                intent.call_id,
                RetrievalCallEventKind.poll,
                3,
                provider_run_id="run-different",
            )
        )


def test_concurrent_terminal_append_has_one_winner_and_runtime_cannot_mutate_it(
    ledger: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, runtime_dsn, owner = ledger
    intent, request = _intent("call-terminal-race")
    store.append_call_intent(intent, request)
    store.append_call_event(
        _event("event-race-dispatch", intent.call_id, RetrievalCallEventKind.dispatch, 1)
    )
    terminal_events = (
        _event(
            "event-race-terminal-a",
            intent.call_id,
            RetrievalCallEventKind.terminal,
            2,
            outcome=RetrievalEventOutcome.ok,
        ),
        _event(
            "event-race-terminal-b",
            intent.call_id,
            RetrievalCallEventKind.terminal,
            2,
            outcome=RetrievalEventOutcome.provider_failed,
        ),
    )

    def append(event: RetrievalCallEvent) -> str:
        try:
            with PostgresRetrievalStore.connect(runtime_dsn) as concurrent:
                concurrent.append_call_event(event)
            return "committed"
        except RetrievalStoreConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(append, terminal_events))
    assert sorted(outcomes) == ["committed", "conflict"]
    assert owner.execute(
        """SELECT count(*) AS n FROM retrieval.retrieval_call_event
            WHERE call_id='call-terminal-race' AND kind='terminal'"""
    ).fetchone() == {"n": 1}

    with psycopg.connect(runtime_dsn, autocommit=True) as runtime:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            runtime.execute(
                """UPDATE retrieval.retrieval_call_event SET occurred_at=now()
                    WHERE call_id='call-terminal-race'"""
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            runtime.execute(
                "DELETE FROM retrieval.retrieval_call_event WHERE call_id='call-terminal-race'"
            )


def test_concurrent_global_event_id_collision_is_a_store_conflict(
    ledger: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, runtime_dsn, owner = ledger
    calls = (
        _intent("call-global-a", subject="subject-a"),
        _intent("call-global-b", subject="subject-b"),
    )
    for intent, request in calls:
        store.append_call_intent(intent, request)
        store.append_call_event(
            _event(
                f"dispatch:{intent.call_id}",
                intent.call_id,
                RetrievalCallEventKind.dispatch,
                1,
            )
        )

    events = tuple(
        _event("global-event-id", intent.call_id, RetrievalCallEventKind.poll, 2)
        for intent, _request_value in calls
    )
    preinsert = Barrier(2)

    class _RacingStore(PostgresRetrievalStore):
        def _fetchone(self, statement: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
            row = super()._fetchone(statement, params)
            if "retrieval_call_event WHERE event_id" in statement and row is None:
                preinsert.wait()
            return row

    def append(event: RetrievalCallEvent) -> str:
        try:
            with _RacingStore.connect(runtime_dsn) as concurrent:
                concurrent.append_call_event(event)
            return "committed"
        except RetrievalStoreConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(append, events))
    assert sorted(outcomes) == ["committed", "conflict"]
    assert owner.execute(
        """SELECT count(*) AS n FROM retrieval.retrieval_call_event
            WHERE event_id='global-event-id'"""
    ).fetchone() == {"n": 1}


def test_event_insert_rolls_back_when_status_projection_fails(
    ledger: tuple[PostgresRetrievalStore, str, psycopg.Connection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _runtime_dsn, owner = ledger
    intent, request = _intent("call-rollback")
    store.append_call_intent(intent, request)

    class _InvalidStatus:
        value = "not-a-call-status"

    monkeypatch.setattr(
        retrieval_postgres,
        "_status_after_event",
        lambda _current, _event_value: _InvalidStatus(),
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        store.append_call_event(
            _event(
                "event-must-roll-back",
                intent.call_id,
                RetrievalCallEventKind.dispatch,
                1,
            )
        )
    assert owner.execute(
        """SELECT status,(
               SELECT count(*) FROM retrieval.retrieval_call_event
                WHERE event_id='event-must-roll-back'
           ) AS event_count
           FROM retrieval.retrieval_call WHERE call_id='call-rollback'"""
    ).fetchone() == {"status": "intent_recorded", "event_count": 0}
