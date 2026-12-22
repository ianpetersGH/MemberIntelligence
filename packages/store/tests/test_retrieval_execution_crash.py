"""S10 crash-window proofs over the durable retrieval ledger.

Each worker is genuinely SIGKILLed after a durable boundary.  The parent then uses
the production executor to prove the resume behaviour; these are deliberately not
mock-only state-machine tests.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

# Reuse the dedicated-store fixture and authority builder that exercise the exact
# runtime grants/migrations.  They are tests-only helpers, never production imports.
from test_retrieval_results_postgres import (  # noqa: F401
    _execution_authority_fixture,
)
from test_retrieval_results_postgres import (
    result_database as _retrieval_result_database_fixture,
)
from test_retrieval_results_postgres import (
    result_store as _retrieval_result_store_fixture,
)

from mip_contracts.errors import ConfigError
from mip_contracts.ids import (
    RetrievalBatchId,
    RetrievalCallEventId,
    RetrievalCallId,
    RetrievalResultId,
)
from mip_contracts.retrieval import (
    RetrievalArtifactReference,
    RetrievalArtifactRole,
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalEventOutcome,
    RetrievalRequest,
    RetrievalUsage,
    retrieval_request_checksum,
)
from mip_ingest import (
    RETRIEVAL_ADMITTED_NAMESPACE,
    RETRIEVAL_VAULT_EPOCH,
    RetrievalVaultSink,
    Vault,
)
from mip_orchestrator.retrieval_execution import (
    CLOCK_STEP,
    LIFECYCLE_EPOCH,
    RetrievalBatchBindings,
    _sealed_call_id,
    execute_sealed_retrieval_plan,
)
from mip_retrieval.admission import ContentAdmissionFilter
from mip_retrieval.providers.parallel import parallel_capabilities
from mip_retrieval.service import ConfiguredRetrievalService

# This file deliberately has the plan-mandated ``*_crash.py`` name rather than
# the legacy ``*_postgres.py`` suffix, so declare both database markers here.
pytestmark = [pytest.mark.postgres, pytest.mark.retrieval_postgres]


@pytest.fixture(scope="module")
def crash_result_database(destructive_postgres_guard):
    """Reuse the dedicated retrieval DB setup without widening the shared harness."""
    yield from _retrieval_result_database_fixture.__wrapped__(destructive_postgres_guard)


@pytest.fixture()
def crash_result_store(crash_result_database, destructive_postgres_guard):
    """A clean runtime-principal store for each crash window."""
    yield from _retrieval_result_store_fixture.__wrapped__(
        crash_result_database, destructive_postgres_guard
    )


def _killed_worker(script: str, *args: str) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", script, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    stdout, stderr = process.communicate(timeout=20)
    assert process.returncode == -signal.SIGKILL, (process.returncode, stdout, stderr)


def _call_details(
    bindings: RetrievalBatchBindings, index: int = 0
) -> tuple[str, str, RetrievalRequest]:
    manifest = bindings.manifest
    row = manifest.requests[index]
    return (
        _sealed_call_id(manifest.manifest_checksum, row.profile_id, row.repeat_ordinal, index),
        f"batch-{manifest.manifest_checksum[:24]}",
        row.request,
    )


def _run(
    bindings: RetrievalBatchBindings,
    store: Any,
    vault_root: Path,
    *,
    crash_on_call: int | None = None,
    calls: list[str] | None = None,
) -> dict[str, Any]:
    """Run the normal service with a deterministic no-network provider."""

    from decimal import Decimal

    from mip_contracts.retrieval import (
        ProviderRetrievalResult,
        RawArtifactKind,
        RawArtifactPayload,
        RetrievalConfidence,
        RetrievalFinding,
        RetrievalUsage,
    )

    sent = calls if calls is not None else []

    class Provider:
        name = "parallel"
        capabilities = parallel_capabilities()

        def __init__(self, capture: Any) -> None:
            self._capture = capture

        def retrieve(self, request: RetrievalRequest) -> ProviderRetrievalResult:
            sent.append(request.idempotency_key)
            if len(sent) == crash_on_call:
                raise SystemExit("crash after send, before response persistence")
            self._capture(
                RawArtifactPayload(
                    kind=RawArtifactKind.create,
                    media_type="application/json",
                    body=b'{"run_id":"crash-window-run"}',
                )
            )
            self._capture(
                RawArtifactPayload(
                    kind=RawArtifactKind.final,
                    media_type="application/json",
                    body=b'{"status":"complete"}',
                )
            )
            return ProviderRetrievalResult(
                provider_name=self.name,
                status="completed",
                mode=request.mode,
                tier=request.tier,
                provider_request_id="crash-window-request",
                provider_run_id="crash-window-run",
                usage=RetrievalUsage(
                    requests=1,
                    billable_units=1,
                    configured_price=Decimal("0.40"),
                    computed_cost=Decimal("0.40"),
                ),
                findings=(
                    RetrievalFinding(
                        field_path="identity.status",
                        citations=(),
                        reasoning="deterministic crash-window fixture",
                        confidence=RetrievalConfidence.high,
                    ),
                ),
            )

    vault = Vault(vault_root)
    return execute_sealed_retrieval_plan(
        bindings,
        store=store,
        provider_factory=Provider,
        raw_sink=RetrievalVaultSink(vault_root),
        content_admission=ContentAdmissionFilter(now=LIFECYCLE_EPOCH),
        vault_store=vault.store,
        admitted_namespace=RETRIEVAL_ADMITTED_NAMESPACE,
        artifact_epoch=RETRIEVAL_VAULT_EPOCH,
        service_factory=ConfiguredRetrievalService,
    )


def _append_intent_in_killed_process(
    runtime_dsn: str,
    call_id: str,
    batch_id: str,
    request: RetrievalRequest,
    *,
    dispatched: bool,
    index: int = 0,
    subject_ref: str = "profile-pg-admission",
    repeat_ordinal: int = 1,
) -> None:
    payload = json.dumps(request.model_dump(mode="json"))
    script = """
import json, os, signal, sys
from mip_contracts.retrieval import RetrievalCallEvent, RetrievalCallIntent, RetrievalRequest, retrieval_request_checksum
from mip_orchestrator.retrieval_execution import CLOCK_STEP, LIFECYCLE_EPOCH, _CALL_SLOT
from mip_store.retrieval_postgres import PostgresRetrievalStore
dsn, call_id, batch_id, document, dispatched, index, subject_ref, repeat_ordinal = sys.argv[1:]
request = RetrievalRequest.model_validate(json.loads(document))
at = LIFECYCLE_EPOCH + CLOCK_STEP * (_CALL_SLOT * int(index) + 1)
store = PostgresRetrievalStore.connect(dsn)
store.append_call_intent(RetrievalCallIntent(call_id=call_id, batch_id=batch_id, subject_ref=subject_ref, repeat_ordinal=int(repeat_ordinal), provider_name='parallel', mode=request.mode, tier=request.tier, request_checksum=retrieval_request_checksum(request), idempotency_key=request.idempotency_key, created_at=at), request)
if dispatched == 'yes':
    store.append_call_event(RetrievalCallEvent(event_id=f'event:{call_id}:dispatch', call_id=call_id, kind='dispatch', occurred_at=at + CLOCK_STEP))
    store.append_call_event(RetrievalCallEvent(event_id=f'event:{call_id}:raw:create:1', call_id=call_id, kind='poll', occurred_at=at + CLOCK_STEP * 2, payload_artifact_id=f'create:{call_id}:durable'))
os.kill(os.getpid(), signal.SIGKILL)
"""
    _killed_worker(
        script,
        runtime_dsn,
        call_id,
        batch_id,
        payload,
        "yes" if dispatched else "no",
        str(index),
        subject_ref,
        str(repeat_ordinal),
    )


def _record_prior_accepted_call(
    store: Any, call_id: str, batch_id: str, request: RetrievalRequest
) -> None:
    """Seed a completed sibling through the durable public ledger surface."""

    intent_at = LIFECYCLE_EPOCH + CLOCK_STEP
    store.append_call_intent(
        RetrievalCallIntent(
            call_id=RetrievalCallId(call_id),
            batch_id=RetrievalBatchId(batch_id),
            subject_ref="profile-pg-admission",
            repeat_ordinal=1,
            provider_name="parallel",
            mode=request.mode,
            tier=request.tier,
            request_checksum=retrieval_request_checksum(request),
            idempotency_key=request.idempotency_key,
            created_at=intent_at,
        ),
        request,
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=RetrievalCallEventId(f"event:{call_id}:dispatch"),
            call_id=RetrievalCallId(call_id),
            kind=RetrievalCallEventKind.dispatch,
            occurred_at=intent_at + CLOCK_STEP,
            provider_run_id="accepted-sibling-run",
        )
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=RetrievalCallEventId(f"event:{call_id}:terminal"),
            call_id=RetrievalCallId(call_id),
            kind=RetrievalCallEventKind.terminal,
            occurred_at=intent_at + CLOCK_STEP * 2,
            provider_run_id="accepted-sibling-run",
            outcome=RetrievalEventOutcome.ok,
        )
    )
    store.record_result(
        RetrievalCallResult(
            result_id=RetrievalResultId(f"result:{call_id}"),
            call_id=RetrievalCallId(call_id),
            outcome=RetrievalCallStatus.completed,
            usage=RetrievalUsage(),
            admitted_artifacts=(
                RetrievalArtifactReference(
                    artifact_id=f"admitted:{call_id}",
                    role=RetrievalArtifactRole.admitted,
                    checksum="a" * 64,
                    byte_size=1,
                ),
            ),
            provider_run_id="accepted-sibling-run",
            recorded_at=intent_at + CLOCK_STEP * 3,
        )
    )


def test_crash_after_intent_before_dispatch_dispatches_once(
    crash_result_store, monkeypatch, tmp_path: Path
) -> None:
    store, runtime_dsn, _owner = crash_result_store
    bindings, policy = _execution_authority_fixture(crash_result_store, monkeypatch)
    store.create_policy(policy)
    call_id, batch_id, request = _call_details(bindings)
    # The worker commits the intent and dies before the production dispatch path.
    store.create_batch(
        __import__("mip_contracts.retrieval", fromlist=["RetrievalBatch"]).RetrievalBatch(
            batch_id=batch_id,
            manifest_checksum=bindings.manifest.manifest_checksum,
            config_version=bindings.manifest.retrieval_config_format_version,
            config_checksum=bindings.manifest.retrieval_config_checksum,
            pricing_version=bindings.estimate.pricing_version,
            pricing_checksum=bindings.estimate.pricing_checksum,
            schema_version=bindings.manifest.request_schema_version,
            schema_checksum=bindings.manifest.request_schema_checksum,
            requested_ceiling=policy.budget_ceiling_calls,
            policy_id=policy.policy_id,
            policy_version=policy.policy_version,
            created_at=LIFECYCLE_EPOCH,
            sealed_at=LIFECYCLE_EPOCH,
            total_calls=1,
        )
    )
    _append_intent_in_killed_process(runtime_dsn, call_id, batch_id, request, dispatched=False)
    assert _run(bindings, store, tmp_path)["completed_calls"] == 1
    assert len(store.batch_calls(batch_id)) == 1
    assert [event.kind for event in store.call_events(call_id)].count(
        RetrievalCallEventKind.dispatch
    ) == 1


def test_crash_between_stages_loses_no_accepted_evidence(
    crash_result_store, monkeypatch, tmp_path: Path
) -> None:
    store, runtime_dsn, _owner = crash_result_store
    bindings, policy = _execution_authority_fixture(crash_result_store, monkeypatch, repeats=2)
    store.create_policy(policy)
    accepted_call_id, batch_id, accepted_request = _call_details(bindings)
    call_id, _same_batch, request = _call_details(bindings, index=1)
    store.create_batch(
        __import__("mip_contracts.retrieval", fromlist=["RetrievalBatch"]).RetrievalBatch(
            batch_id=batch_id,
            manifest_checksum=bindings.manifest.manifest_checksum,
            config_version=bindings.manifest.retrieval_config_format_version,
            config_checksum=bindings.manifest.retrieval_config_checksum,
            pricing_version=bindings.estimate.pricing_version,
            pricing_checksum=bindings.estimate.pricing_checksum,
            schema_version=bindings.manifest.request_schema_version,
            schema_checksum=bindings.manifest.request_schema_checksum,
            requested_ceiling=policy.budget_ceiling_calls,
            policy_id=policy.policy_id,
            policy_version=policy.policy_version,
            created_at=LIFECYCLE_EPOCH,
            sealed_at=LIFECYCLE_EPOCH,
            total_calls=2,
        )
    )
    _record_prior_accepted_call(store, accepted_call_id, batch_id, accepted_request)
    accepted_before = store.call_result(accepted_call_id)
    assert accepted_before is not None and accepted_before.admitted_artifacts
    _append_intent_in_killed_process(
        runtime_dsn,
        call_id,
        batch_id,
        request,
        dispatched=True,
        index=1,
        repeat_ordinal=bindings.manifest.requests[1].repeat_ordinal,
    )
    before = store.call_events(call_id)
    summary = execute_sealed_retrieval_plan(
        bindings,
        store=store,
        provider_factory=lambda _: pytest.fail("duplicate provider dispatch"),
        raw_sink=None,
        content_admission=None,
        vault_store=lambda **_: "",
        admitted_namespace="admitted",
        artifact_epoch=LIFECYCLE_EPOCH,
        provider_run_id_recovery=lambda artifact_id: "crash-window-run",
    )
    assert summary["reconcilable_calls"] == 1
    assert store.call(call_id).status is RetrievalCallStatus.outcome_unknown
    assert store.call_result(call_id) is None
    assert set(before) <= set(store.call_events(call_id)), "durable capture evidence was lost"
    assert store.call_result(accepted_call_id) == accepted_before


def test_crash_after_provider_request_parks_outcome_unknown_without_retry(
    crash_result_store, monkeypatch
) -> None:
    store, runtime_dsn, _owner = crash_result_store
    bindings, policy = _execution_authority_fixture(crash_result_store, monkeypatch)
    store.create_policy(policy)
    call_id, batch_id, request = _call_details(bindings)
    store.create_batch(
        __import__("mip_contracts.retrieval", fromlist=["RetrievalBatch"]).RetrievalBatch(
            batch_id=batch_id,
            manifest_checksum=bindings.manifest.manifest_checksum,
            config_version=bindings.manifest.retrieval_config_format_version,
            config_checksum=bindings.manifest.retrieval_config_checksum,
            pricing_version=bindings.estimate.pricing_version,
            pricing_checksum=bindings.estimate.pricing_checksum,
            schema_version=bindings.manifest.request_schema_version,
            schema_checksum=bindings.manifest.request_schema_checksum,
            requested_ceiling=policy.budget_ceiling_calls,
            policy_id=policy.policy_id,
            policy_version=policy.policy_version,
            created_at=LIFECYCLE_EPOCH,
            sealed_at=LIFECYCLE_EPOCH,
            total_calls=1,
        )
    )
    _append_intent_in_killed_process(runtime_dsn, call_id, batch_id, request, dispatched=True)
    execute_sealed_retrieval_plan(
        bindings,
        store=store,
        provider_factory=lambda _: pytest.fail("automatic retry"),
        raw_sink=None,
        content_admission=None,
        vault_store=lambda **_: "",
        admitted_namespace="admitted",
        artifact_epoch=LIFECYCLE_EPOCH,
        provider_run_id_recovery=lambda artifact_id: "crash-window-run",
    )
    assert store.call(call_id).status is RetrievalCallStatus.outcome_unknown
    assert not store.call_result(call_id)
    assert [event.kind for event in store.call_events(call_id)].count(
        RetrievalCallEventKind.dispatch
    ) == 1

    class ReconciliationTransport:
        def fetch_run(self, *, provider_run_id: str, mode: Any, tier: Any) -> Any:
            assert provider_run_id == "crash-window-run"
            return SimpleNamespace(status="failed")

    from mip_orchestrator.retrieval_status import reconcile_batch

    # Reconciliation is GET-only and can close the parked call without another
    # create/dispatch.  A failed observation is used because it must produce a
    # terminal/result record rather than merely a completed projection.
    outcomes = reconcile_batch(
        store,
        batch_id,
        transport=ReconciliationTransport(),
        now=lambda: LIFECYCLE_EPOCH,
    )
    assert len(outcomes) == 1
    assert outcomes[0].result_recorded is True
    assert store.call(call_id).status is RetrievalCallStatus.failed
    assert [event.kind for event in store.call_events(call_id)].count(
        RetrievalCallEventKind.dispatch
    ) == 1


def test_crash_between_policy_check_and_intent_rechecks_policy(
    crash_result_store, monkeypatch
) -> None:
    store, runtime_dsn, owner = crash_result_store
    bindings, policy = _execution_authority_fixture(crash_result_store, monkeypatch)
    store.create_policy(policy)
    # The worker reaches the durable policy reader and dies before any batch/intent write.
    _killed_worker(
        """
import os, signal, sys
from mip_store.retrieval_postgres import PostgresRetrievalStore
store = PostgresRetrievalStore.connect(sys.argv[1])
assert store.active_policy(sys.argv[2]) is not None
os.kill(os.getpid(), signal.SIGKILL)
""",
        runtime_dsn,
        policy.policy_id,
    )
    successor = policy.model_copy(
        update={"policy_id": "policy-crash-successor", "policy_version": 2}
    )
    store.create_policy(successor)
    # The test's migration owner advances authority between worker instances; the
    # restarted runtime reader must observe that durable state before its first write.
    owner.execute(
        "UPDATE retrieval.execution_policy SET superseded_by=%s WHERE policy_id=%s",
        (successor.policy_id, policy.policy_id),
    )
    tables = ("retrieval_batch", "retrieval_call", "retrieval_call_event", "retrieval_result")
    before = [owner.execute(f"SELECT * FROM retrieval.{table}").fetchall() for table in tables]
    with pytest.raises(ConfigError, match="^retrieval execution authority validation failed$"):
        execute_sealed_retrieval_plan(
            bindings,
            store=store,
            provider_factory=lambda _: pytest.fail("provider reached"),
            raw_sink=None,
            content_admission=None,
            vault_store=lambda **_: "",
            admitted_namespace="admitted",
            artifact_epoch=LIFECYCLE_EPOCH,
        )
    assert [
        owner.execute(f"SELECT * FROM retrieval.{table}").fetchall() for table in tables
    ] == before


def _promotable(runtime_dsn: str, batch_id: str, root: Path) -> Any:
    from mip_orchestrator.retrieval_promotion import read_batch_for_promotion
    from mip_store.retrieval_postgres import PostgresRetrievalStore

    reader = PostgresRetrievalStore.connect_read_only(runtime_dsn)
    try:
        return read_batch_for_promotion(
            retrieval_store=reader,
            retrieval_vault=Vault(root),
            batch_id=batch_id,
        )
    finally:
        reader.close()


@pytest.mark.parametrize("parked", [False, True])
@pytest.mark.parametrize("failure", [None, "capture", "result"])
def test_completed_remote_run_recovers_content_after_restart(
    crash_result_store,
    monkeypatch,
    tmp_path: Path,
    parked: bool,
    failure: str | None,
) -> None:
    from pydantic import SecretStr

    from mip_orchestrator.retrieval_execution import recover_completed_call
    from mip_orchestrator.retrieval_status import reconcile_batch
    from mip_retrieval.providers.parallel_task import ParallelTaskProvider, TransportResponse
    from mip_store.retrieval_postgres import PostgresRetrievalStore

    store, dsn, _owner = crash_result_store
    bindings, policy = _execution_authority_fixture(crash_result_store, monkeypatch, repeats=2)
    store.create_policy(policy)
    sends: list[str] = []
    with pytest.raises(SystemExit):
        _run(bindings, store, tmp_path, crash_on_call=2, calls=sends)
    call_id, batch_id, _ = _call_details(bindings, 1)
    store.append_call_event(
        RetrievalCallEvent(
            event_id="lost-timeout",
            call_id=call_id,
            kind="timeout",
            occurred_at=store.call_events(call_id)[-1].occurred_at + CLOCK_STEP,
            provider_run_id="recovered-run",
            outcome="outcome_unknown",
        )
    )
    if parked:
        store.append_call_event(
            RetrievalCallEvent(
                event_id="old-completed-observation",
                call_id=call_id,
                kind="reconciliation",
                occurred_at=store.call_events(call_id)[-1].occurred_at + CLOCK_STEP,
                provider_run_id="recovered-run",
                outcome="ok",
            )
        )
    store.close()
    store = PostgresRetrievalStore.connect(dsn)
    requests = []

    class Transport:
        def fetch_run(self, **kwargs: Any) -> Any:
            return SimpleNamespace(status="completed")

        def request(self, method: str, url: str, **kwargs: Any) -> Any:
            assert method == "GET", "a recovered run must never be sent again"
            requests.append(url)
            run = {"run_id": "recovered-run", "status": "completed"}
            body = (
                {
                    "run": run,
                    "output": {
                        "type": "json",
                        "content": {},
                        "basis": [
                            {
                                "field": "identity.status",
                                "reasoning": "fixture",
                                "confidence": "high",
                                "citations": [],
                            }
                        ],
                    },
                }
                if url.endswith("/result")
                else run
            )
            return TransportResponse(200, json.dumps(body).encode())

    transport = Transport()

    def factory(capture: Any) -> Any:
        return ParallelTaskProvider(
            parallel_capabilities(),
            transport,
            api_key=SecretStr("fake-test-key"),
            pricing=bindings.config.pricing,
            raw_capture=capture,
            clock=SimpleNamespace(now=lambda: LIFECYCLE_EPOCH),
            sleeper=SimpleNamespace(sleep=lambda _: None),
        )

    sink = RetrievalVaultSink(tmp_path)

    def recover(call: Any, run_id: str) -> bool:
        return recover_completed_call(
            call,
            run_id,
            store=store,
            provider_factory=factory,
            raw_sink=sink,
            content_admission=ContentAdmissionFilter(now=LIFECYCLE_EPOCH),
            vault_store=Vault(tmp_path).store,
            admitted_namespace=RETRIEVAL_ADMITTED_NAMESPACE,
            artifact_epoch=RETRIEVAL_VAULT_EPOCH,
        )

    try:
        if failure:
            target, attribute = (
                (sink, "put_raw_artifact") if failure == "capture" else (store, "record_result")
            )
            original = getattr(target, attribute)

            def fail(*args: Any, **kwargs: Any) -> Any:
                raise ValueError("injected persistence failure")

            monkeypatch.setattr(target, attribute, fail)
            reconcile_batch(
                store,
                batch_id,
                transport=transport,
                now=lambda: LIFECYCLE_EPOCH,
                recover_completed=recover,
            )
            assert store.call(call_id).status is RetrievalCallStatus.reconciled
            assert store.call_result(call_id) is None
            monkeypatch.setattr(target, attribute, original)
            store.close()
            store = PostgresRetrievalStore.connect(dsn)
        outcomes = reconcile_batch(
            store,
            batch_id,
            transport=transport,
            now=lambda: LIFECYCLE_EPOCH,
            recover_completed=recover,
        )
        assert outcomes[0].result_recorded
        assert store.call(call_id).status is RetrievalCallStatus.completed
        result = store.call_result(call_id)
        assert result.raw_artifacts and result.admitted_artifacts
        assert len(sends) == 2
        assert store.batch(batch_id).computed_cost == bindings.estimate.computed_cost
        assert len(_promotable(dsn, batch_id, tmp_path)[0].interpretations) == 2
        before = len(requests)
        assert (
            reconcile_batch(
                store,
                batch_id,
                transport=transport,
                now=lambda: LIFECYCLE_EPOCH,
                recover_completed=recover,
            )
            == ()
        )
        assert len(requests) == before
    finally:
        store.close()


def test_resume_near_money_limit_and_abandon_lost_id_leave_batch_promotable(
    crash_result_store,
    monkeypatch,
    tmp_path: Path,
) -> None:
    from decimal import Decimal

    from mip_orchestrator.retrieval_status import abandon_call
    from mip_store.retrieval_postgres import PostgresRetrievalStore

    store, dsn, _owner = crash_result_store
    bindings, policy = _execution_authority_fixture(crash_result_store, monkeypatch, repeats=3)
    # Full estimate is $1.20; completed cost plus full estimate would be $1.60.
    store.create_policy(policy.model_copy(update={"budget_ceiling_money": Decimal("1.30")}))
    sends: list[str] = []
    with pytest.raises(SystemExit):
        _run(bindings, store, tmp_path, crash_on_call=2, calls=sends)
    call_id, batch_id, _ = _call_details(bindings, 1)
    store.close()
    store = PostgresRetrievalStore.connect(dsn)
    try:
        assert _run(bindings, store, tmp_path, calls=sends)["completed_calls"] == 1
        assert len(sends) == 3 and len(set(sends)) == 3
        assert store.call(call_id).status is RetrievalCallStatus.dispatched
        # Kill an operator process between terminal projection and result insertion.
        # The transaction must roll back so the same command can finish after restart.
        _killed_worker(
            """
import os, signal, sys
from mip_orchestrator.retrieval_execution import LIFECYCLE_EPOCH
from mip_orchestrator.retrieval_status import abandon_call
from mip_store.retrieval_postgres import PostgresRetrievalStore
store = PostgresRetrievalStore.connect(sys.argv[1])
store.record_result = lambda *args, **kwargs: os.kill(os.getpid(), signal.SIGKILL)
abandon_call(store, sys.argv[2], now=lambda: LIFECYCLE_EPOCH)
""",
            dsn,
            call_id,
        )
        assert store.call(call_id).status is RetrievalCallStatus.dispatched
        assert store.call_result(call_id) is None
        abandon_call(store, call_id, now=lambda: LIFECYCLE_EPOCH)
        abandon_call(store, call_id, now=lambda: LIFECYCLE_EPOCH)
        profiles = _promotable(dsn, batch_id, tmp_path)
        assert len(profiles[0].interpretations) == 2
        assert len(profiles[0].failed_calls) == 1
        assert store.call_result(call_id).outcome is RetrievalCallStatus.cancelled
        assert "missing-provider-run-id" in store.call_events(call_id)[-1].event_id
        assert store.batch(batch_id).computed_cost == Decimal("0.80")
        assert _run(bindings, store, tmp_path, calls=sends)["skipped_calls"] == 3
        assert len(sends) == 3
    finally:
        store.close()
