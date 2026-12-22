"""Unit + conformance tests for retrieval store records, fakes, and fixtures
(Issue #465, Slice C4)."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Iterator

import pytest
from pydantic import ValidationError

from mip_contracts.ids import (
    RetrievalBatchId,
    RetrievalCallId,
    RetrievalQuarantineId,
    RetrievalResultId,
)
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionOutcome,
    RawArtifactPayload,
    RetrievalArtifactReference,
    RetrievalArtifactRole,
    RetrievalBatch,
    RetrievalCall,
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalEventOutcome,
    RetrievalProvider,
    RetrievalQuarantineRecord,
    RetrievalRequest,
    RetrievalStore,
    RetrievalStoreQuarantineRecord,
    RetrievalUsage,
    retrieval_request_checksum,
)
from mip_contracts.testing import FakeRawArtifactSink, FakeRetrievalProvider
from mip_contracts.testing.conformance.retrieval import (
    check_incomplete_retrieval_store_fails_conformance,
    check_raw_artifact_sink_conformance,
    check_retrieval_provider_conformance,
    check_retrieval_store_conformance,
    conformance_batch,
    conformance_call_intent,
    conformance_request,
)

_NOW = datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)


def _sha(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Closed-record validation + JSON round trips
# ---------------------------------------------------------------------------


def test_batch_record_roundtrip_and_invariants() -> None:
    batch = conformance_batch("batch-rt")
    payload = json.loads(batch.model_dump_json())
    assert payload["batch_id"] == "batch-rt"
    assert payload["created_at"] == "2026-09-01T12:00:00Z"
    assert payload["config_version"] == "conf-config-v1"
    assert payload["schema_version"] == "conf-schema-v1"
    assert payload["pricing_version"] == "conf-pricing-v1"
    assert payload["config_checksum"] == _sha("conf-config-v1")
    assert payload["schema_checksum"] == _sha("conf-schema-v1")
    assert payload["pricing_checksum"] == _sha("conf-pricing-v1")
    assert payload["computed_cost"] == "0"
    assert payload["provider_reported_cost"] is None
    restored = RetrievalBatch.model_validate_json(batch.model_dump_json())
    assert restored == batch

    with pytest.raises(ValidationError, match="SHA-256"):
        RetrievalBatch(
            batch_id="x",
            manifest_checksum="nope",
            config_version="config-v1",
            config_checksum=_sha("config"),
            pricing_version="p",
            pricing_checksum=_sha("pricing"),
            schema_version="s",
            schema_checksum=_sha("schema"),
            requested_ceiling=1,
            created_at=_NOW,
        )
    with pytest.raises(ValidationError, match="completed_calls cannot exceed"):
        RetrievalBatch(
            batch_id="x",
            manifest_checksum=_sha("m"),
            config_version="config-v1",
            config_checksum=_sha("config"),
            pricing_version="p",
            pricing_checksum=_sha("pricing"),
            schema_version="s",
            schema_checksum=_sha("schema"),
            requested_ceiling=1,
            created_at=_NOW,
            total_calls=1,
            completed_calls=2,
        )


def test_batch_metadata_schema_matches_the_durable_contract() -> None:
    fields = RetrievalBatch.model_fields
    for required in (
        "config_version",
        "config_checksum",
        "schema_checksum",
        "pricing_checksum",
    ):
        assert fields[required].is_required()
    assert fields["computed_cost"].get_default(call_default_factory=True) == Decimal(0)
    assert fields["provider_reported_cost"].get_default() is None

    schema = RetrievalBatch.model_json_schema(mode="serialization")
    assert set(schema["required"]) >= {
        "config_version",
        "config_checksum",
        "schema_checksum",
        "pricing_checksum",
    }
    assert "computed_cost" not in schema["required"]
    assert "provider_reported_cost" not in schema["required"]
    assert "computed_cost" in schema["properties"]
    assert "provider_reported_cost" in schema["properties"]


@pytest.mark.parametrize("field", ["config_checksum", "schema_checksum", "pricing_checksum"])
@pytest.mark.parametrize("invalid", ["a" * 63, "A" * 64, "g" * 64, 7])
def test_batch_snapshot_checksums_reject_non_lowercase_sha256(field: str, invalid: object) -> None:
    payload = conformance_batch().model_dump()
    payload[field] = invalid
    with pytest.raises(ValidationError, match="lowercase SHA-256"):
        RetrievalBatch.model_validate(payload)


@pytest.mark.parametrize("field", ["config_version", "schema_version", "pricing_version"])
@pytest.mark.parametrize("invalid", ["", "   ", 7, None])
def test_batch_versions_must_be_nonblank(field: str, invalid: object) -> None:
    payload = conformance_batch().model_dump()
    payload[field] = invalid
    with pytest.raises(ValidationError, match=rf"{field} must be a non-empty string"):
        RetrievalBatch.model_validate(payload)


def test_batch_versions_normalize_before_json_roundtrip() -> None:
    payload = conformance_batch().model_dump()
    payload.update(
        config_version="  config-v2  ",
        schema_version="  schema-v2  ",
        pricing_version="  pricing-v2  ",
    )
    batch = RetrievalBatch.model_validate(payload)
    restored = RetrievalBatch.model_validate_json(batch.model_dump_json())
    assert restored == batch
    assert (
        restored.config_version,
        restored.schema_version,
        restored.pricing_version,
    ) == ("config-v2", "schema-v2", "pricing-v2")


@pytest.mark.parametrize("field", ["computed_cost", "provider_reported_cost"])
@pytest.mark.parametrize("invalid", ["-0.01", "NaN", "Infinity", "-Infinity"])
def test_batch_costs_must_be_finite_and_nonnegative(field: str, invalid: str) -> None:
    payload = conformance_batch().model_dump()
    payload[field] = invalid
    with pytest.raises(ValidationError, match="finite|negative"):
        RetrievalBatch.model_validate(payload)


def test_batch_nonzero_costs_roundtrip_as_money() -> None:
    batch = conformance_batch().model_copy(
        update={
            "computed_cost": Decimal("1.25"),
            "provider_reported_cost": Decimal("1.20"),
        }
    )
    restored = RetrievalBatch.model_validate_json(batch.model_dump_json())
    assert restored == batch
    assert restored.computed_cost == Decimal("1.25")
    assert restored.provider_reported_cost == Decimal("1.20")


def test_artifact_reference_requires_closed_role_and_digest() -> None:
    ref = RetrievalArtifactReference(
        artifact_id="art-1",
        role=RetrievalArtifactRole.raw,
        checksum=_sha(b"x"),
        byte_size=1,
    )
    assert RetrievalArtifactReference.model_validate_json(ref.model_dump_json()) == ref
    with pytest.raises(ValidationError):
        RetrievalArtifactReference(
            artifact_id="art-1",
            role="cache",
            checksum=_sha(b"x"),
            byte_size=1,
        )
    with pytest.raises(ValidationError):
        RetrievalArtifactReference(
            artifact_id="art-1",
            role=RetrievalArtifactRole.admitted,
            checksum="short",
            byte_size=1,
        )


def test_call_intent_identity_and_checksum() -> None:
    intent, request = conformance_call_intent("call-1", "batch-1", "subj", 2)
    assert intent.call_id == "call-1"
    assert intent.repeat_ordinal == 2
    assert intent.provider_name == "fake-provider"
    assert intent.request_checksum == retrieval_request_checksum(request)
    restored = RetrievalCallIntent.model_validate_json(intent.model_dump_json())
    assert restored == intent
    with pytest.raises(ValidationError, match="repeat_ordinal"):
        conformance_call_intent(repeat_ordinal=0)
    normalized, _request = conformance_call_intent(provider_name="  zeta-provider  ")
    assert normalized.provider_name == "zeta-provider"
    with pytest.raises(ValidationError, match="provider_name"):
        conformance_call_intent(provider_name="   ")
    with pytest.raises(ValidationError, match="provider_name"):
        RetrievalCallIntent.model_validate(intent.model_dump(exclude={"provider_name"}))


def test_event_outcome_rules_enforce_closed_vocabulary() -> None:
    dispatch = RetrievalCallEvent(
        event_id="e1",
        call_id="c1",
        kind=RetrievalCallEventKind.dispatch,
        occurred_at=_NOW,
        provider_request_id="req-1",
    )
    assert dispatch.outcome is None
    terminal = RetrievalCallEvent(
        event_id="e2",
        call_id="c1",
        kind=RetrievalCallEventKind.terminal,
        occurred_at=_NOW,
        outcome=RetrievalEventOutcome.provider_failed,
        provider_run_id="run-9",
    )
    assert terminal.outcome is RetrievalEventOutcome.provider_failed
    # terminal/timeout/reconciliation MUST carry an outcome
    with pytest.raises(ValidationError, match="must carry a closed outcome"):
        RetrievalCallEvent(
            event_id="e3",
            call_id="c1",
            kind=RetrievalCallEventKind.terminal,
            occurred_at=_NOW,
        )
    # dispatch/poll MUST NOT carry one
    with pytest.raises(ValidationError, match="must not carry an outcome"):
        RetrievalCallEvent(
            event_id="e4",
            call_id="c1",
            kind=RetrievalCallEventKind.dispatch,
            occurred_at=_NOW,
            outcome=RetrievalEventOutcome.ok,
        )
    # unknown vocabulary values are rejected at the enum
    with pytest.raises(ValidationError):
        RetrievalCallEvent(
            event_id="e5",
            call_id="c1",
            kind="resurrect",  # type: ignore[arg-type]
            occurred_at=_NOW,
        )


def test_call_result_requires_terminal_state() -> None:
    result = RetrievalCallResult(
        result_id=RetrievalResultId("r1"),
        call_id=RetrievalCallId("c1"),
        outcome=RetrievalCallStatus.completed,
        usage=RetrievalUsage(requests=1),
        recorded_at=_NOW,
    )
    assert RetrievalCallResult.model_validate_json(result.model_dump_json()) == result
    with pytest.raises(ValidationError, match="terminal state"):
        RetrievalCallResult(
            result_id=RetrievalResultId("r2"),
            call_id=RetrievalCallId("c1"),
            outcome=RetrievalCallStatus.dispatched,
            recorded_at=_NOW,
        )
    # Artifact references ride on the result, not artifact bodies.
    ref = RetrievalArtifactReference(
        artifact_id="a1",
        role=RetrievalArtifactRole.raw,
        checksum=_sha(b"r"),
        byte_size=1,
    )
    with_ref = RetrievalCallResult(
        result_id=RetrievalResultId("r3"),
        call_id=RetrievalCallId("c1"),
        outcome=RetrievalCallStatus.completed,
        raw_artifacts=(ref,),
        recorded_at=_NOW,
    )
    assert with_ref.raw_artifacts[0].checksum == _sha(b"r")


# ---------------------------------------------------------------------------
# Stable IDs / idempotency identity in the contract
# ---------------------------------------------------------------------------


def test_ids_are_dedicated_newtypes() -> None:
    # Retrieval IDs are distinct types from plain str namespace (runtime: NewType).
    assert RetrievalBatchId("b") is not None
    assert RetrievalCallId("c") is not None
    # The call record does NOT pin idempotency_key to call_id: the two are distinct
    # concepts (call identity vs stable request correlation key), and the issue
    # establishes no equality invariant between them.
    intent, request = conformance_call_intent("call-pin", "batch-pin", "s", 1)
    call = RetrievalCall(
        call_id=intent.call_id,
        batch_id=intent.batch_id,
        subject_ref=intent.subject_ref,
        repeat_ordinal=intent.repeat_ordinal,
        request=request,
        provider_name=intent.provider_name,
        created_at=_NOW,
    )
    assert call.request.idempotency_key == "call-pin"
    with pytest.raises(ValidationError, match="provider_name"):
        RetrievalCall.model_validate(call.model_dump(exclude={"provider_name"}))
    distinct = RetrievalCall(
        call_id="call-pin",
        batch_id="batch-pin",
        subject_ref="s",
        repeat_ordinal=1,
        request=conformance_request("stable-request-key-7f3a", "s"),
        provider_name=intent.provider_name,
        created_at=_NOW,
    )
    assert distinct.call_id == "call-pin"
    assert distinct.request.idempotency_key == "stable-request-key-7f3a"


# ---------------------------------------------------------------------------
# Fakes satisfy the C3 protocols with contracts types only
# ---------------------------------------------------------------------------


def test_fake_provider_passes_conformance_and_is_neutral() -> None:
    provider = FakeRetrievalProvider()
    assert isinstance(provider, RetrievalProvider)
    check_retrieval_provider_conformance(provider)
    # A second, differently-named provider passes unchanged — no vendor fields.
    other = FakeRetrievalProvider(name="zeta-synthetic")
    check_retrieval_provider_conformance(other)
    # Scriptable errors propagate the typed error.
    from mip_contracts.retrieval import RetrievalOutcomeUnknown

    failing = FakeRetrievalProvider(
        error=RetrievalOutcomeUnknown("fake", "reset", provider_run_id="run-1")
    )
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        failing.retrieve(conformance_request("call-x"))
    assert excinfo.value.provider_run_id == "run-1"


def test_fake_sink_passes_conformance_and_content_addresses() -> None:
    sink = FakeRawArtifactSink()
    check_raw_artifact_sink_conformance(sink)
    payload = b"identical"
    r1 = sink.put_raw_artifact(
        "c1", RawArtifactPayload(kind="create", media_type="application/json", body=payload)
    )
    r2 = sink.put_raw_artifact(
        "c2", RawArtifactPayload(kind="error", media_type="application/json", body=payload)
    )
    assert r1.checksum == r2.checksum == _sha(payload)
    assert sink.stored[r1.artifact_id] == payload


# ---------------------------------------------------------------------------
# A conformant minimal store passes the suite; an incomplete store fails it
# ---------------------------------------------------------------------------


class MinimalConformanceStore:
    """The smallest honest RetrievalStore: just enough for the conformance suite.

    Deliberately NOT the D3 InMemoryRetrievalStore — this exists only to prove the
    suite is passable and meaningful.
    """

    def __init__(self) -> None:
        self.batches: dict[str, RetrievalBatch] = {}
        self.calls: dict[str, RetrievalCall] = {}
        self.events: dict[str, list[RetrievalCallEvent]] = {}
        self.results: dict[str, RetrievalCallResult] = {}
        self.quarantines: dict[str, list[RetrievalStoreQuarantineRecord]] = {}

    def create_policy(self, policy):
        raise NotImplementedError("this minimal lifecycle fake has no execution authority")

    def active_policy(self, policy_id):
        return None

    def policy(self, policy_id):
        return None

    def supersede_policy(self, policy_id, superseded_by):
        raise ValueError("this minimal lifecycle fake has no execution authority")

    def create_batch(self, batch: RetrievalBatch) -> RetrievalBatch:
        existing = self.batches.get(batch.batch_id)
        if existing is not None:
            projection_fields = {
                "completed_calls",
                "failed_calls",
                "computed_cost",
                "provider_reported_cost",
            }
            if existing.model_dump(exclude=projection_fields) != batch.model_dump(
                exclude=projection_fields
            ):
                raise ValueError("batch identity conflicts with existing batch")
            return existing
        self.batches[batch.batch_id] = batch
        return batch

    @contextmanager
    def read_only_transaction(self) -> Iterator[MinimalConformanceStore]:
        yield self

    def batch(self, batch_id: str) -> RetrievalBatch | None:
        return self.batches.get(batch_id)

    def batch_calls(self, batch_id: str) -> tuple[RetrievalCall, ...]:
        calls = [c for c in self.calls.values() if c.batch_id == batch_id]
        calls.sort(key=lambda c: (c.created_at, str(c.call_id)))
        return tuple(calls)

    def append_call_intent(
        self, intent: RetrievalCallIntent, request: RetrievalRequest
    ) -> RetrievalCall:
        existing = self.calls.get(intent.call_id)
        if existing is not None:
            return existing
        call = RetrievalCall(
            call_id=intent.call_id,
            batch_id=intent.batch_id,
            subject_ref=intent.subject_ref,
            repeat_ordinal=intent.repeat_ordinal,
            request=request,
            provider_name=intent.provider_name,
            created_at=intent.created_at,
        )
        self.calls[call.call_id] = call
        self.events.setdefault(call.call_id, [])
        return call

    def append_call_event(self, event: RetrievalCallEvent) -> RetrievalCallEvent:
        history = self.events.setdefault(event.call_id, [])
        if any(e.event_id == event.event_id for e in history):
            raise ValueError(f"event {event.event_id} already appended (append-only)")
        history.append(event)
        return event

    def record_result(
        self,
        result: RetrievalCallResult,
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...] = (),
    ) -> RetrievalCallResult:
        self.results[result.call_id] = result
        self.quarantines.setdefault(result.call_id, []).extend(quarantines)
        call = self.calls.get(result.call_id)
        if call is not None and call.batch_id in self.batches:
            batch = self.batches[call.batch_id]
            self.batches[call.batch_id] = batch.model_copy(
                update={"completed_calls": batch.completed_calls + 1}
            )
        return result

    def call(self, call_id: str) -> RetrievalCall | None:
        return self.calls.get(call_id)

    def call_events(self, call_id: str) -> tuple[RetrievalCallEvent, ...]:
        return tuple(self.events.get(call_id, ()))

    def call_result(self, call_id: str) -> RetrievalCallResult | None:
        return self.results.get(call_id)

    def quarantine_records(self, call_id: str) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        return tuple(
            row
            for row in self.quarantines.get(call_id, ())
            if row.source.outcome is not AdmissionOutcome.admitted
        )

    def quarantine_count(self, call_id: str) -> int:
        return len(self.quarantine_records(call_id))

    def quarantine_total(self) -> int:
        return sum(len(self.quarantine_records(call_id)) for call_id in self.calls)

    def admission_audit_records(self, call_id: str) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        return tuple(self.quarantines.get(call_id, ()))

    def calls_requiring_reconciliation(self, batch_id: str) -> tuple[RetrievalCall, ...]:
        needing: list[RetrievalCall] = []
        for call in self.calls.values():
            if call.batch_id != batch_id or call.call_id in self.results:
                continue
            history = self.events.get(call.call_id, ())
            if any(
                e.kind is RetrievalCallEventKind.timeout
                or (
                    e.kind
                    in (RetrievalCallEventKind.terminal, RetrievalCallEventKind.reconciliation)
                    and e.outcome is RetrievalEventOutcome.outcome_unknown
                )
                for e in history
            ):
                needing.append(call)
        return tuple(needing)


def test_minimal_store_passes_full_conformance_suite() -> None:
    check_retrieval_store_conformance(MinimalConformanceStore())


def test_incomplete_store_fails_conformance_suite() -> None:
    # The built-in probe: missing calls_requiring_reconciliation must fail the suite.
    check_incomplete_retrieval_store_fails_conformance()

    # And the suite has teeth against a hand-rolled broken store too: a store that
    # allows duplicate event appends must be caught by the append-only assertion.
    class PermissiveStore(MinimalConformanceStore):
        def append_call_event(self, event: RetrievalCallEvent) -> RetrievalCallEvent:
            self.events.setdefault(event.call_id, []).append(event)  # no append-only guard
            return event

    with pytest.raises(AssertionError, match="append-only"):
        check_retrieval_store_conformance(PermissiveStore())


def test_store_protocol_is_runtime_checkable() -> None:
    assert isinstance(MinimalConformanceStore(), RetrievalStore)


def test_quarantine_rows_stay_redacted_through_the_store_contract() -> None:
    decision = AdmissionDecision(
        outcome=AdmissionOutcome.quarantined,
        quarantines=(
            RetrievalQuarantineRecord(
                rule="phone",
                location="sources[0].excerpts[0]",
                detail="digest=abcd1234 length=10",
                detected_at=_NOW,
            ),
        ),
    )
    row = RetrievalStoreQuarantineRecord(
        quarantine_id=RetrievalQuarantineId("q1"),
        call_id=RetrievalCallId("c1"),
        source=decision,
        recorded_at=_NOW,
    )
    raw = row.model_dump_json()
    # No plaintext can appear: the row is the redacted decision verbatim.
    assert "digest=abcd1234" in raw
    assert "sources[0].excerpts[0]" in raw
