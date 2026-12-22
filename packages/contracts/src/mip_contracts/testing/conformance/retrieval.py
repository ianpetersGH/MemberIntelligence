"""Conformance suites for the retrieval seam (issue #465, slice C4).

One suite per protocol — provider, raw sink, retrieval store — so any implementation
(in-memory fake, Postgres D2/D3 store, Parallel adapter) passes the same expectations
before integration. The suites import no test framework, so they run equally under
pytest and a plain script (Architecture F.2 seam contracts).

The store suite also requires a deliberately incomplete store to fail
(:func:`check_incomplete_retrieval_store_fails_conformance`), proving the suite has
teeth: a store missing a lifecycle surface is a conformance failure, not a silent pass.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionDisposition,
    AdmissionOutcome,
    AdmittedRetrievalResult,
    ProviderRetrievalResult,
    RawArtifactPayload,
    RawArtifactReceipt,
    RetrievalAdmissionAudit,
    RetrievalArtifactReference,
    RetrievalBatch,
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalEventOutcome,
    RetrievalExecutionPolicy,
    RetrievalProviderCapabilities,
    RetrievalQuarantineRecord,
    RetrievalRedactionRecord,
    RetrievalRequest,
    RetrievalStoreQuarantineRecord,
    RetrievalUsage,
    effective_deadline,
    retrieval_request_checksum,
)

_NOW = datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)


def conformance_execution_policy(**updates: Any) -> RetrievalExecutionPolicy:
    """A deterministic authority fixture, with explicit binding overrides."""
    values = dict(
        policy_id="policy-conf-1",
        policy_version=1,
        created_at=_NOW,
        budget_ceiling_money="4.00",
        budget_ceiling_calls=4,
        cohort_scope_checksum="a" * 64,
        cohort_scope_label="conformance",
        provider_set=("parallel",),
        config_checksum="b" * 64,
        pricing_version="test-v1",
        pricing_checksum="c" * 64,
        database_name="mip_retrieval_eval",
        cluster_fingerprint="c" * 64,
        runtime_role="retrieval_test_runtime",
    )
    return RetrievalExecutionPolicy.model_validate({**values, **updates})


def check_retrieval_policy_store_conformance(store: Any) -> None:
    """Policy history is immutable; only a newer same-cohort successor retires it."""
    policy = conformance_execution_policy()
    assert store.active_policy("missing-policy") is None
    assert store.policy("missing-policy") is None
    assert store.create_policy(policy) == policy
    assert store.create_policy(policy) == policy
    assert store.active_policy(policy.policy_id) == policy
    for changed in (
        policy.model_copy(update={"budget_ceiling_calls": 100}),
        policy.model_copy(update={"policy_id": "duplicate-version"}),
    ):
        try:
            store.create_policy(changed)
        except ValueError:
            pass
        else:
            raise AssertionError("conflicting execution authority was accepted")
    successor = conformance_execution_policy(policy_id="policy-conf-2", policy_version=2)
    store.create_policy(successor)
    for target in (policy.policy_id, "missing-policy"):
        try:
            store.supersede_policy(policy.policy_id, target)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid execution authority successor was accepted")
    retired = store.supersede_policy(policy.policy_id, successor.policy_id)
    assert retired.superseded_by == successor.policy_id
    assert store.active_policy(policy.policy_id) is None
    assert store.active_policy(successor.policy_id) == successor
    assert store.supersede_policy(policy.policy_id, successor.policy_id) == retired
    assert store.create_policy(policy) == retired
    assert store.policy(policy.policy_id) == retired
    third = conformance_execution_policy(policy_id="policy-conf-3", policy_version=3)
    store.create_policy(third)
    store.supersede_policy(successor.policy_id, third.policy_id)
    assert store.supersede_policy(policy.policy_id, successor.policy_id) == retired


def conformance_request(call_id: str, subject_ref: str = "subject-1") -> RetrievalRequest:
    """A deterministic conformance request; idempotency key equals the call id."""
    return RetrievalRequest(
        objective=f"evaluate {subject_ref}",
        queries=(f"{subject_ref} background",),
        mode="search",
        idempotency_key=call_id,
    )


def conformance_call_intent(
    call_id: str = "call-conf-1",
    batch_id: str = "batch-conf-1",
    subject_ref: str = "subject-a",
    repeat_ordinal: int = 1,
    provider_name: str = "fake-provider",
) -> tuple[RetrievalCallIntent, RetrievalRequest]:
    """The (intent, request) pair for one conformance call."""
    request = conformance_request(call_id, subject_ref)
    intent = RetrievalCallIntent(
        call_id=call_id,
        batch_id=batch_id,
        subject_ref=subject_ref,
        repeat_ordinal=repeat_ordinal,
        provider_name=provider_name,
        mode=request.mode,
        tier=request.tier,
        request_checksum=retrieval_request_checksum(request),
        idempotency_key=call_id,
        created_at=_NOW,
    )
    return intent, request


def conformance_batch(batch_id: str = "batch-conf-1") -> RetrievalBatch:
    """A deterministic open batch with capacity for the conformance calls."""
    config_version = "conf-config-v1"
    schema_version = "conf-schema-v1"
    pricing_version = "conf-pricing-v1"
    return RetrievalBatch(
        batch_id=batch_id,
        manifest_checksum="b" * 64,
        config_version=config_version,
        config_checksum=hashlib.sha256(config_version.encode()).hexdigest(),
        pricing_version=pricing_version,
        pricing_checksum=hashlib.sha256(pricing_version.encode()).hexdigest(),
        schema_version=schema_version,
        schema_checksum=hashlib.sha256(schema_version.encode()).hexdigest(),
        requested_ceiling=4,
        created_at=_NOW,
        total_calls=3,
    )


def _event(
    call_id: str,
    kind: RetrievalCallEventKind,
    *,
    outcome: RetrievalEventOutcome | None = None,
    provider_run_id: str | None = None,
    provider_request_id: str | None = None,
) -> RetrievalCallEvent:
    # D2 requires append timestamps to increase strictly.  The C4 fixture originally
    # stamped every event at _NOW, which meant the real ledger could never run the suite.
    offsets = {
        RetrievalCallEventKind.call_intent: 0,
        RetrievalCallEventKind.dispatch: 1,
        RetrievalCallEventKind.poll: 2,
        RetrievalCallEventKind.provider_id_observed: 2,
        RetrievalCallEventKind.timeout: 3,
        RetrievalCallEventKind.reconciliation: 4,
        RetrievalCallEventKind.terminal: 5,
    }
    return RetrievalCallEvent(
        event_id=f"{call_id}:event:{kind.value}",
        call_id=call_id,
        kind=kind,
        occurred_at=_NOW + timedelta(seconds=offsets[kind]),
        outcome=outcome,
        provider_run_id=provider_run_id,
        provider_request_id=provider_request_id,
    )


def _quarantine_decision() -> AdmissionDecision:
    return AdmissionDecision(
        outcome=AdmissionOutcome.quarantined,
        admitted=AdmittedRetrievalResult(),
        quarantines=(
            RetrievalQuarantineRecord(
                rule="phone",
                location="sources[0].excerpts[0]",
                detail="digest=" + ("d" * 8) + " length=10",
                detected_at=_NOW,
            ),
        ),
        redactions=(
            RetrievalRedactionRecord(
                rule="email",
                location="sources[1].excerpts[0]",
                count=1,
                digest="a" * 16,
            ),
        ),
    )


# --------------------------------------------------------------------------------------
# Provider + raw sink
# --------------------------------------------------------------------------------------


def check_retrieval_provider_conformance(provider: Any) -> None:
    """**The suite every RetrievalProvider implementation must pass** (issue #465 C4).

    Proves provider neutrality: contracts-typed capabilities, exactly one semantic
    provider operation per ``retrieve`` call, and no vendor-specific fields — the
    capabilities must round-trip through the closed model (which forbids unknown
    keys) unchanged.
    """
    assert isinstance(provider.name, str) and provider.name.strip()
    caps = provider.capabilities
    assert caps.provider == provider.name
    for mode_caps in caps.modes.values():
        assert mode_caps.tier_products, "capabilities must map at least one tier per mode"
    RetrievalProviderCapabilities.model_validate(caps.model_dump())

    request = conformance_request(f"call-conf-{provider.name}")
    result = provider.retrieve(request)
    assert isinstance(result, ProviderRetrievalResult)
    assert result.provider_name == provider.name
    assert len(provider.requests) == 1, "retrieve() must record exactly one operation"
    # A repeat is a NEW semantic operation, decided above the protocol.
    provider.retrieve(request)
    assert len(provider.requests) == 2


def check_raw_artifact_sink_conformance(sink: Any) -> None:
    """**The suite every RawArtifactSink implementation must pass.**

    Receipts are immutable, checksummed, sized, and carry no key material.
    """
    body = b"conformance raw payload"
    receipt = sink.put_raw_artifact(
        "call-conf-1",
        RawArtifactPayload(kind="create", media_type="application/json", body=body),
    )
    assert receipt.artifact_id
    assert receipt.byte_size == len(body)
    assert len(receipt.checksum) == 64
    assert not any("key" in field for field in RawArtifactReceipt.model_fields), (
        "receipts carry location/checksum metadata, never encryption keys"
    )
    # Identical bytes re-captured yield an identical checksum (content addressing).
    again = sink.put_raw_artifact(
        "call-conf-1",
        RawArtifactPayload(kind="final", media_type="application/json", body=body),
    )
    assert again.checksum == receipt.checksum


# --------------------------------------------------------------------------------------
# RetrievalStore
# --------------------------------------------------------------------------------------


def check_retrieval_store_conformance(store: Any) -> None:
    """**The suite every RetrievalStore implementation must pass** (issue #465 C4).

    Exercises the full durable lifecycle: batch → call intent (idempotent on the
    batch/subject/repeat identity triple) → append-only immutable event history →
    terminal result + redacted quarantine recorded together → inspection →
    reconciliation enumeration. The D2 Postgres store and the D3 in-memory store
    must pass this unchanged.
    """
    batch = conformance_batch()
    stored_batch = store.create_batch(batch)
    assert stored_batch == batch
    assert store.batch(batch.batch_id) == batch
    # Re-creating the same batch is idempotent, never a duplicate.
    assert store.create_batch(batch) == batch

    # --- call intent: append-before-dispatch, idempotent on identity triple ---
    call_id = "call-conf-1"
    intent, request = conformance_call_intent(call_id, batch.batch_id, "subject-a", 1)
    call = store.append_call_intent(intent, request)
    assert call.call_id == call_id
    assert call.status.value == "intent_recorded"
    assert call.request.idempotency_key == call_id
    assert call.provider_name == intent.provider_name
    # Idempotent re-append: the same (batch, subject, repeat) returns the same call.
    again = store.append_call_intent(intent, request)
    assert again.call_id == call.call_id

    # Independent repeats for one subject have distinct operation keys and coexist.
    repeat_intent, repeat_request = conformance_call_intent(
        "call-conf-2", batch.batch_id, "subject-a", 2
    )
    repeated = store.append_call_intent(repeat_intent, repeat_request)
    assert repeated.repeat_ordinal == 2
    assert repeated.provider_name == repeat_intent.provider_name
    assert repeated.request.idempotency_key != call.request.idempotency_key
    assert store.call(call_id) is not None
    assert store.call(repeated.call_id) is not None

    # --- events: append-only, immutable, closed vocabulary ---
    dispatch = store.append_call_event(
        _event(call_id, RetrievalCallEventKind.dispatch, provider_request_id="prov-req-1")
    )
    assert dispatch.kind.value == "dispatch"
    observed = store.append_call_event(
        _event(call_id, RetrievalCallEventKind.provider_id_observed, provider_run_id="run-77")
    )
    assert observed.provider_run_id == "run-77"
    terminal = _event(call_id, RetrievalCallEventKind.terminal, outcome=RetrievalEventOutcome.ok)
    store.append_call_event(terminal)

    history = store.call_events(call_id)
    assert [e.kind for e in history] == [
        RetrievalCallEventKind.dispatch,
        RetrievalCallEventKind.provider_id_observed,
        RetrievalCallEventKind.terminal,
    ]
    assert all(e.call_id == call_id for e in history)
    # Append-only: re-appending an already-recorded event must be refused.
    try:
        store.append_call_event(terminal)
    except Exception:
        pass  # any rejection (value error / duplicate key) is conformant
    else:
        raise AssertionError("re-appending an existing event must be refused (append-only)")

    # --- terminal result + redacted quarantine recorded together ---
    result = RetrievalCallResult(
        result_id="result-conf-1",
        call_id=call_id,
        outcome=RetrievalCallStatus.completed,
        usage=RetrievalUsage(requests=1, billable_units=1),
        admitted_artifacts=(
            RetrievalArtifactReference(
                artifact_id="admitted-conf-1",
                role="admitted",
                checksum="a" * 64,
                byte_size=1,
            ),
        ),
        provider_run_id="run-77",
        recorded_at=_NOW + timedelta(seconds=6),
    )
    quarantine = RetrievalStoreQuarantineRecord(
        quarantine_id="q-conf-1",
        call_id=call_id,
        source=_quarantine_decision(),
        recorded_at=_NOW + timedelta(seconds=6),
    )
    stored_result = store.record_result(result, quarantines=(quarantine,))
    assert stored_result.result_id == result.result_id
    assert store.call(call_id) is not None
    assert store.call_result(call_id) is not None
    assert len(store.quarantine_records(call_id)) == 1
    assert store.quarantine_total() == 1
    assert store.quarantine_count(call_id) == 1
    assert store.quarantine_records(call_id)[0].source.redactions == quarantine.source.redactions

    # --- resume-safe batch identity replay after projections advance ---
    replayed_batch = store.create_batch(batch)
    assert replayed_batch.completed_calls == 1
    assert replayed_batch == store.batch(batch.batch_id)
    try:
        store.create_batch(batch.model_copy(update={"manifest_checksum": "f" * 64}))
    except Exception:
        pass
    else:
        raise AssertionError("replaying a batch with a changed sealed field must be refused")

    # --- reconciliation enumeration: outcome-unknown/timeout with remote ID ---
    unknown_call_id = "call-conf-unknown"
    unknown_intent, unknown_request = conformance_call_intent(
        unknown_call_id, batch.batch_id, "subject-b", 1
    )
    store.append_call_intent(unknown_intent, unknown_request)
    store.append_call_event(_event(unknown_call_id, RetrievalCallEventKind.dispatch))
    store.append_call_event(
        _event(
            unknown_call_id,
            RetrievalCallEventKind.timeout,
            provider_run_id="run-unknown",
            outcome=RetrievalEventOutcome.outcome_unknown,
        )
    )
    needing = store.calls_requiring_reconciliation(batch.batch_id)
    # A cleanly completed call never needs reconciliation.
    assert not any(c.call_id == call_id for c in needing)

    # --- batch_calls: list one batch's calls in stable lifecycle order ---
    batch_calls = store.batch_calls(batch.batch_id)
    assert tuple(c.call_id for c in batch_calls) == (call_id, repeated.call_id, unknown_call_id)
    assert store.batch_calls("batch-conf-nonexistent") == ()


def check_retrieval_result_store_conformance(store: Any) -> None:
    """Shared D3 result/quarantine acceptance suite for every store implementation."""
    batch = conformance_batch("batch-d3-conf")
    store.create_batch(batch)
    call_id = "call-d3-conf-ok"
    intent, request = conformance_call_intent(call_id, batch.batch_id, "subject-d3-ok", 1)
    store.append_call_intent(intent, request)
    store.append_call_event(_event(call_id, RetrievalCallEventKind.dispatch))
    store.append_call_event(
        _event(call_id, RetrievalCallEventKind.terminal, outcome=RetrievalEventOutcome.ok)
    )
    result = RetrievalCallResult(
        result_id="result-d3-conf-ok",
        call_id=call_id,
        outcome=RetrievalCallStatus.completed,
        admitted_artifacts=(
            RetrievalArtifactReference(
                artifact_id="admitted-d3-conf-ok",
                role="admitted",
                checksum="a" * 64,
                byte_size=1,
            ),
        ),
        recorded_at=_NOW + timedelta(seconds=6),
    )
    quarantine = RetrievalStoreQuarantineRecord(
        quarantine_id="q-d3-conf-ok",
        call_id=call_id,
        source=_quarantine_decision(),
        recorded_at=_NOW + timedelta(seconds=6),
    )
    invalid_results = (
        result.model_copy(update={"result_id": ""}),
        result.model_copy(update={"recorded_at": _NOW + timedelta(seconds=4)}),
        result.model_copy(update={"admitted_artifacts": ()}),
    )
    for invalid in invalid_results:
        try:
            store.record_result(invalid, quarantines=(quarantine,))
        except Exception:
            pass
        else:
            raise AssertionError("invalid terminal result must be refused atomically")
    invalid_quarantines = (
        quarantine.model_copy(update={"quarantine_id": ""}),
        quarantine.model_copy(update={"recorded_at": _NOW + timedelta(seconds=4)}),
        quarantine.model_copy(
            update={
                "source": AdmissionDecision(
                    outcome=AdmissionOutcome.rejected,
                    quarantines=quarantine.source.quarantines,
                )
            }
        ),
    )
    for invalid in invalid_quarantines:
        try:
            store.record_result(result, quarantines=(invalid,))
        except Exception:
            pass
        else:
            raise AssertionError("incoherent quarantine metadata must be refused atomically")
    assert store.call_result(call_id) is None
    assert store.quarantine_records(call_id) == ()
    assert store.quarantine_count(call_id) == 0
    assert store.record_result(result, quarantines=(quarantine,)) == result
    assert store.quarantine_records(call_id)[0].source.redactions == quarantine.source.redactions

    failed_call_id = "call-d3-conf-failed"
    failed_intent, failed_request = conformance_call_intent(
        failed_call_id, batch.batch_id, "subject-d3-failed", 1
    )
    store.append_call_intent(failed_intent, failed_request)
    store.append_call_event(_event(failed_call_id, RetrievalCallEventKind.dispatch))
    store.append_call_event(
        _event(
            failed_call_id,
            RetrievalCallEventKind.terminal,
            outcome=RetrievalEventOutcome.provider_failed,
        )
    )
    failed_result = RetrievalCallResult(
        result_id="result-d3-conf-failed",
        call_id=failed_call_id,
        outcome=RetrievalCallStatus.failed,
        recorded_at=_NOW + timedelta(seconds=6),
    )
    rejected_quarantine = RetrievalStoreQuarantineRecord(
        quarantine_id="q-d3-conf-failed",
        call_id=failed_call_id,
        source=AdmissionDecision(
            outcome=AdmissionOutcome.rejected,
            quarantines=_quarantine_decision().quarantines,
        ),
        recorded_at=_NOW + timedelta(seconds=6),
    )
    incoherent_quarantine = rejected_quarantine.model_copy(
        update={"source": _quarantine_decision()}
    )
    try:
        store.record_result(failed_result, quarantines=(incoherent_quarantine,))
    except Exception:
        pass
    else:
        raise AssertionError("failed result cannot carry a quarantined admission")
    assert store.record_result(failed_result, quarantines=(rejected_quarantine,)) == failed_result

    admitted_call_id = "call-d3-conf-redacted"
    admitted_intent, admitted_request = conformance_call_intent(
        admitted_call_id, batch.batch_id, "subject-d3-redacted", 1
    )
    store.append_call_intent(admitted_intent, admitted_request)
    store.append_call_event(_event(admitted_call_id, RetrievalCallEventKind.dispatch))
    store.append_call_event(
        _event(
            admitted_call_id,
            RetrievalCallEventKind.terminal,
            outcome=RetrievalEventOutcome.ok,
        )
    )
    admitted_result = RetrievalCallResult(
        result_id="result-d3-conf-redacted",
        call_id=admitted_call_id,
        outcome=RetrievalCallStatus.completed,
        admitted_artifacts=(
            RetrievalArtifactReference(
                artifact_id="admitted-d3-conf-redacted",
                role="admitted",
                checksum="b" * 64,
                byte_size=1,
            ),
        ),
        recorded_at=_NOW + timedelta(seconds=6),
    )
    admitted_audit = RetrievalStoreQuarantineRecord(
        quarantine_id="admission-d3-conf-redacted",
        call_id=admitted_call_id,
        source=AdmissionDecision(
            outcome=AdmissionOutcome.admitted,
            admitted=AdmittedRetrievalResult(structured_output={"safe": "retained"}),
            redactions=(
                RetrievalRedactionRecord(
                    rule="email",
                    location="sources[0].excerpts[0]",
                    count=1,
                    digest="c" * 16,
                    disposition="retain",
                ),
                RetrievalRedactionRecord(
                    rule="phone",
                    location="findings[0].reasoning",
                    count=1,
                    digest="d" * 16,
                    disposition="retain",
                ),
            ),
        ),
        recorded_at=_NOW + timedelta(seconds=6),
    )
    assert store.record_result(admitted_result, quarantines=(admitted_audit,)) == admitted_result
    # Exact replay compares the normalized metadata-only audit already stored, rather
    # than treating admitted audits as absent from idempotency checks.
    assert store.record_result(admitted_result, quarantines=(admitted_audit,)) == admitted_result
    audits = store.admission_audit_records(admitted_call_id)
    assert len(audits) == 1
    assert isinstance(audits[0].source, RetrievalAdmissionAudit)
    assert audits[0].source.outcome is AdmissionOutcome.admitted
    assert audits[0].source.redactions == admitted_audit.source.redactions
    assert {row.disposition for row in audits[0].source.redactions} == {AdmissionDisposition.retain}
    assert store.quarantine_records(admitted_call_id) == ()
    assert store.quarantine_count(admitted_call_id) == 0
    projected_batch = store.batch(batch.batch_id)
    assert projected_batch.completed_calls == 2
    assert projected_batch.failed_calls == 1


def check_retrieval_retention_store_conformance(store: Any) -> None:
    """Shared D4 append-only liveness/tombstone suite for memory and PostgreSQL."""

    batch = conformance_batch("batch-d4-conf")
    store.create_batch(batch)
    checksum = "4" * 64
    call_id = "call-d4-conf-old"
    intent, request = conformance_call_intent(call_id, batch.batch_id, "subject-d4-old", 1)
    store.append_call_intent(intent, request)
    store.append_call_event(_event(call_id, RetrievalCallEventKind.dispatch))
    store.append_call_event(
        _event(call_id, RetrievalCallEventKind.terminal, outcome=RetrievalEventOutcome.ok)
    )
    result = RetrievalCallResult(
        result_id="result-d4-conf-old",
        call_id=call_id,
        outcome=RetrievalCallStatus.completed,
        admitted_artifacts=(
            RetrievalArtifactReference(
                artifact_id="admitted-d4-conf-old",
                role="admitted",
                checksum=checksum,
                byte_size=1,
            ),
        ),
        recorded_at=_NOW + timedelta(seconds=6),
    )
    store.record_result(result)
    cutoff = _NOW + timedelta(days=1)
    candidates = store.retention_candidates(cutoff=cutoff)
    active = tuple(row for row in candidates.active_references if row.checksum == checksum)
    eligible = tuple(row for row in candidates.eligible_references if row.checksum == checksum)
    assert len(active) == len(eligible) == 1
    keys = tuple(sorted(row.reference_key for row in active))
    tombstoned_at = cutoff + timedelta(days=1)
    tombstone = store.tombstone_retention_artifact(
        checksum,
        expected_reference_keys=keys,
        cutoff=cutoff,
        tombstoned_at=tombstoned_at,
    )
    assert tombstone.reference_count == 1
    assert (
        store.tombstone_retention_artifact(
            checksum,
            expected_reference_keys=keys,
            cutoff=cutoff,
            tombstoned_at=tombstoned_at,
        )
        == tombstone
    )
    assert not any(
        row.checksum == checksum
        for row in store.retention_candidates(cutoff=cutoff).active_references
    )

    late_call = "call-d4-conf-late"
    late_intent, late_request = conformance_call_intent(
        late_call, batch.batch_id, "subject-d4-late", 1
    )
    store.append_call_intent(late_intent, late_request)
    store.append_call_event(_event(late_call, RetrievalCallEventKind.dispatch))
    store.append_call_event(
        _event(late_call, RetrievalCallEventKind.terminal, outcome=RetrievalEventOutcome.ok)
    )
    late_result = result.model_copy(
        update={
            "result_id": "result-d4-conf-late",
            "call_id": late_call,
            "recorded_at": _NOW + timedelta(seconds=6),
        }
    )
    try:
        store.record_result(late_result)
    except Exception:
        pass
    else:
        raise AssertionError("a live reference cannot be appended after artifact tombstone")
    assert store.call_result(late_call) is None


class _IncompleteRetrievalStore:
    """Every C4 lifecycle method EXCEPT ``calls_requiring_reconciliation``.

    Used by :func:`check_incomplete_retrieval_store_fails_conformance` to prove the
    conformance suite detects a missing surface instead of silently passing it.
    """

    def __init__(self) -> None:
        self._batches: dict[str, RetrievalBatch] = {}

    def create_batch(self, batch: RetrievalBatch) -> RetrievalBatch:
        self._batches.setdefault(batch.batch_id, batch)
        return self._batches[batch.batch_id]

    def batch(self, batch_id: str) -> RetrievalBatch | None:
        return self._batches.get(batch_id)

    def batch_calls(self, batch_id: str) -> tuple[Any, ...]:
        return ()

    def append_call_intent(self, intent: RetrievalCallIntent, request: RetrievalRequest) -> Any: ...

    def append_call_event(self, event: RetrievalCallEvent) -> RetrievalCallEvent: ...

    def record_result(
        self,
        result: RetrievalCallResult,
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...] = (),
    ) -> RetrievalCallResult: ...

    def call(self, call_id: str) -> None:
        return None

    def call_events(self, call_id: str) -> tuple[RetrievalCallEvent, ...]:
        return ()

    def call_result(self, call_id: str) -> RetrievalCallResult | None:
        return None

    def quarantine_records(self, call_id: str) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        return ()

    def quarantine_count(self, call_id: str) -> int:
        return 0


def check_incomplete_retrieval_store_fails_conformance() -> None:
    """A deliberately incomplete store must FAIL the suite — the suite has teeth."""
    incomplete = _IncompleteRetrievalStore()
    # Sanity: the probe really is missing the reconciliation surface.
    assert not hasattr(incomplete, "calls_requiring_reconciliation")
    # The conformance suite must fail on it: run the full suite and expect an error.
    try:
        check_retrieval_store_conformance(incomplete)
    except (AttributeError, AssertionError):
        return  # missing-surface or mid-suite failure — the suite caught it
    raise AssertionError(
        "the conformance suite passed a store missing calls_requiring_reconciliation; "
        "the suite is not meaningful"
    )


__all__ = [
    "check_incomplete_retrieval_store_fails_conformance",
    "check_raw_artifact_sink_conformance",
    "check_retrieval_provider_conformance",
    "check_retrieval_result_store_conformance",
    "check_retrieval_retention_store_conformance",
    "check_retrieval_store_conformance",
    "conformance_batch",
    "conformance_call_intent",
    "conformance_request",
    "effective_deadline",
]
