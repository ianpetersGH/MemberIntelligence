"""D3 conformance and adversarial coverage for InMemoryRetrievalStore."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import quote

import pytest

import mip_contracts.testing.retrieval_store as retrieval_store_module
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionOutcome,
    AdmittedRetrievalResult,
    QuarantineRule,
    RetrievalArtifactReference,
    RetrievalBatch,
    RetrievalCallEvent,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalQuarantineRecord,
    RetrievalRequest,
    RetrievalStoreQuarantineRecord,
    RetrievalUsage,
    retrieval_request_checksum,
)
from mip_contracts.testing import InMemoryRetrievalStore
from mip_contracts.testing.conformance import check_retrieval_store_conformance
from mip_contracts.testing.conformance.retrieval import (
    check_retrieval_result_store_conformance,
    check_retrieval_retention_store_conformance,
)

_NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)


def _deeply_encoded(value: str, layers: int = 10) -> str:
    for _layer in range(layers):
        value = quote(value, safe="")
    return value


def _ready_store(call_id: str = "call-result") -> InMemoryRetrievalStore:
    store = InMemoryRetrievalStore()
    store.create_batch(
        RetrievalBatch(
            batch_id="batch-result",
            manifest_checksum="a" * 64,
            config_version="config-v1",
            config_checksum="b" * 64,
            pricing_version="pricing-v1",
            pricing_checksum="c" * 64,
            schema_version="schema-v1",
            schema_checksum="d" * 64,
            requested_ceiling=4,
            total_calls=1,
            created_at=_NOW,
        )
    )
    request = RetrievalRequest(
        objective="evaluate subject",
        queries=("subject background",),
        mode="research",
        idempotency_key=f"idem:{call_id}",
    )
    store.append_call_intent(
        RetrievalCallIntent(
            call_id=call_id,
            batch_id="batch-result",
            subject_ref="subject-a",
            repeat_ordinal=1,
            provider_name="fake-provider",
            mode=request.mode,
            tier=request.tier,
            request_checksum=retrieval_request_checksum(request),
            idempotency_key=request.idempotency_key,
            created_at=_NOW,
        ),
        request,
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=f"{call_id}:dispatch",
            call_id=call_id,
            kind="dispatch",
            occurred_at=_NOW + timedelta(seconds=1),
            provider_request_id="provider-request-1",
        )
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=f"{call_id}:provider",
            call_id=call_id,
            kind="provider_id_observed",
            occurred_at=_NOW + timedelta(seconds=2),
            provider_run_id="provider-run-1",
            provider_request_id="provider-request-1",
        )
    )
    store.append_call_event(
        RetrievalCallEvent(
            event_id=f"{call_id}:terminal",
            call_id=call_id,
            kind="terminal",
            outcome="ok",
            occurred_at=_NOW + timedelta(seconds=3),
            provider_run_id="provider-run-1",
            provider_request_id="provider-request-1",
        )
    )
    return store


def _result(call_id: str = "call-result", *, cost: str = "1.25") -> RetrievalCallResult:
    return RetrievalCallResult(
        result_id=f"result:{call_id}",
        call_id=call_id,
        outcome="completed",
        usage=RetrievalUsage(
            requests=2,
            billable_units=3,
            configured_price=Decimal("0.50"),
            computed_cost=Decimal(cost),
            provider_reported_cost=Decimal("1.20"),
        ),
        raw_artifacts=(
            RetrievalArtifactReference(
                artifact_id="raw:1", role="raw", checksum="b" * 64, byte_size=81
            ),
        ),
        admitted_artifacts=(
            RetrievalArtifactReference(
                artifact_id="admitted:1",
                role="admitted",
                checksum="c" * 64,
                byte_size=40,
            ),
        ),
        provider_run_id="provider-run-1",
        provider_request_id="provider-request-1",
        recorded_at=_NOW + timedelta(seconds=4),
    )


def _quarantine(
    *,
    quarantine_id: str = "quarantine:1",
    location: str = "sources[0].excerpts[0]",
    source_url: str | None = "https://arbitrary.example/profile",
    detail: str = "digest sha256:" + ("d" * 64) + "; redacted",
) -> RetrievalStoreQuarantineRecord:
    return RetrievalStoreQuarantineRecord(
        quarantine_id=quarantine_id,
        call_id="call-result",
        source=AdmissionDecision(
            outcome="quarantined",
            admitted=AdmittedRetrievalResult(structured_output={"safe": "retained"}),
            quarantines=(
                RetrievalQuarantineRecord(
                    rule="phone",
                    location=location,
                    source_url=source_url,
                    detail=detail,
                    detected_at=_NOW,
                ),
            ),
        ),
        recorded_at=_NOW + timedelta(seconds=4),
    )


def test_in_memory_retrieval_store_passes_the_c4_suite() -> None:
    store = InMemoryRetrievalStore()
    check_retrieval_store_conformance(store)
    check_retrieval_result_store_conformance(store)


def test_in_memory_retrieval_store_passes_d4_retention_conformance() -> None:
    check_retrieval_retention_store_conformance(InMemoryRetrievalStore())


def test_result_usage_references_and_redacted_quarantine_round_trip() -> None:
    store = _ready_store()
    expected = _result()
    assert store.record_result(expected, (_quarantine(),)) == expected
    assert store.call_result("call-result") == expected
    rows = store.quarantine_records("call-result")
    assert store.quarantine_count("call-result") == 1
    assert len(rows) == 1
    assert isinstance(rows[0].source, AdmissionDecision)
    assert rows[0].source.admitted is None
    assert rows[0].source.quarantines[0].source_url == "https://arbitrary.example/profile"
    batch = store.batch("batch-result")
    assert batch is not None
    assert batch.completed_calls == 1
    assert batch.computed_cost == Decimal("1.25")
    assert batch.provider_reported_cost == Decimal("1.20")


def test_batch_creation_replays_exactly_and_conflicts_on_changed_metadata() -> None:
    store = _ready_store()
    store.record_result(_result())
    durable = store.batch("batch-result")
    assert durable is not None
    assert durable.completed_calls == 1
    sealed = RetrievalBatch(
        batch_id="batch-result",
        manifest_checksum="a" * 64,
        config_version="config-v1",
        config_checksum="b" * 64,
        pricing_version="pricing-v1",
        pricing_checksum="c" * 64,
        schema_version="schema-v1",
        schema_checksum="d" * 64,
        requested_ceiling=4,
        total_calls=1,
        created_at=_NOW,
    )
    replayed = store.create_batch(sealed)
    assert replayed == durable
    with pytest.raises(ValueError, match="different content"):
        store.create_batch(sealed.model_copy(update={"manifest_checksum": "f" * 64}))


def test_exact_result_replay_is_idempotent_and_changed_replay_conflicts() -> None:
    store = _ready_store()
    result = _result()
    quarantine = _quarantine()
    assert store.record_result(result, (quarantine,)) == result
    assert store.record_result(result, (quarantine,)) == result
    with pytest.raises(ValueError, match="different content"):
        store.record_result(_result(cost="1.26"), (quarantine,))
    assert store.batch("batch-result").completed_calls == 1  # type: ignore[union-attr]


def test_quarantine_order_is_deterministic_and_replay_order_is_irrelevant() -> None:
    store = _ready_store()
    result = _result()
    later_id = _quarantine(quarantine_id="quarantine:z")
    earlier_id = _quarantine(quarantine_id="quarantine:a")
    store.record_result(result, (later_id, earlier_id))
    assert [row.quarantine_id for row in store.quarantine_records("call-result")] == [
        "quarantine:a",
        "quarantine:z",
    ]
    assert store.record_result(result, (earlier_id, later_id)) == result


@pytest.mark.parametrize(
    "quarantine",
    [
        _quarantine(detail="contact 212-555-0199"),
        _quarantine(detail="digest=staff.review%252B465%2540example.com"),
        _quarantine(detail=_deeply_encoded("staff.review+465@example.com")),
        _quarantine(location="sources[212-555-0199]"),
        _quarantine(location="sources%255B212-555-0199%255D"),
        _quarantine(source_url="https://arbitrary.example/%32%31%32-555-0199"),
        _quarantine(source_url="https://arbitrary.example/%252532%252531%252532-555-0199"),
        _quarantine(
            source_url=(
                "https://arbitrary.example/?next="
                "https%253A%252F%252Fnested.example%252F212-555-0199"
            )
        ),
    ],
)
def test_plaintext_in_audit_metadata_is_sanitized_and_retained(
    quarantine: RetrievalStoreQuarantineRecord,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _ready_store()
    store.record_result(_result(), (_quarantine(quarantine_id="safe:first"), quarantine))
    assert "212-555-0199" not in caplog.text
    rows = store.quarantine_records("call-result")
    assert len(rows) == 2
    assert "212-555-0199" not in repr(rows)
    assert "staff.review" not in repr(rows)
    assert store.quarantine_count("call-result") == 2


def test_oversized_external_metadata_is_bounded_before_shared_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = retrieval_store_module.redact_contact_details

    def bounded_redactor(value: str, *, replacement: str) -> str:
        assert len(value) <= 4096
        return original(value, replacement=replacement)

    monkeypatch.setattr(retrieval_store_module, "redact_contact_details", bounded_redactor)
    store = _ready_store()
    evidence = RetrievalQuarantineRecord.model_construct(
        rule=QuarantineRule.phone,
        location="x" * 100_000,
        source_url=None,
        detail="digest sha256:" + ("e" * 64),
        retained=False,
        detected_at=_NOW,
    )
    source = AdmissionDecision.model_construct(
        outcome=AdmissionOutcome.quarantined,
        admitted=None,
        quarantines=(evidence,),
        redactions=(),
    )
    row = RetrievalStoreQuarantineRecord.model_construct(
        quarantine_id="oversized:metadata",
        call_id="call-result",
        source=source,
        recorded_at=_NOW + timedelta(seconds=4),
    )

    store.record_result(_result(), (row,))

    [durable] = store.quarantine_records("call-result")
    assert durable.source.quarantines[0].location.startswith("quarantine location redacted")


@pytest.mark.parametrize(
    "quarantine",
    [
        _quarantine(quarantine_id="quarantine:212-555-0199"),
        _quarantine(quarantine_id="staff.review%252B465%2540example.com"),
    ],
)
def test_unsafe_quarantine_identity_is_still_refused_atomically(
    quarantine: RetrievalStoreQuarantineRecord,
) -> None:
    store = _ready_store()
    with pytest.raises(ValueError):
        store.record_result(_result(), (quarantine,))
    assert store.call_result("call-result") is None


def test_construct_bypass_is_sanitized_without_warning_or_plaintext(
    recwarn: pytest.WarningsRecorder,
) -> None:
    store = _ready_store()
    evidence = RetrievalQuarantineRecord.model_construct(
        rule=QuarantineRule.phone,
        location="sources[0]",
        source_url="https://212-555-0199@example.test/profile",
        detail="digest sha256:" + ("e" * 64),
        detected_at=_NOW,
    )
    source = AdmissionDecision.model_construct(
        outcome=AdmissionOutcome.quarantined, admitted=None, quarantines=(evidence,)
    )
    row = RetrievalStoreQuarantineRecord.model_construct(
        quarantine_id="unsafe:constructed",
        call_id="call-result",
        source=source,
        recorded_at=_NOW + timedelta(seconds=4),
    )
    store.record_result(_result(), (row,))
    assert "212-555-0199" not in repr(store.quarantine_records("call-result"))
    assert "212-555-0199" not in "".join(str(item.message) for item in recwarn)
    assert store.call_result("call-result") is not None

    malformed = RetrievalStoreQuarantineRecord.model_construct(
        quarantine_id="unsafe:source",
        call_id="call-result",
        source="contact 212-555-0199",
        recorded_at=_NOW + timedelta(seconds=4),
    )
    with pytest.raises(ValueError) as malformed_error:
        store.record_result(_result(), (malformed,))
    assert "212-555-0199" not in str(malformed_error.value)
    assert "212-555-0199" not in "".join(str(item.message) for item in recwarn)


def test_result_and_quarantine_chronology_are_enforced_atomically() -> None:
    store = _ready_store()
    before_terminal = _NOW + timedelta(seconds=2)
    with pytest.raises(ValueError, match="terminal lifecycle"):
        store.record_result(_result().model_copy(update={"recorded_at": before_terminal}))
    with pytest.raises(ValueError, match="terminal lifecycle"):
        store.record_result(
            _result(), (_quarantine().model_copy(update={"recorded_at": before_terminal}),)
        )
    assert store.call_result("call-result") is None
    assert store.quarantine_records("call-result") == ()


def test_blank_result_and_quarantine_identities_are_rejected_with_parity() -> None:
    store = _ready_store()
    with pytest.raises(ValueError, match="identity"):
        store.record_result(_result().model_copy(update={"result_id": "   "}))
    with pytest.raises(ValueError):
        store.record_result(_result(), (_quarantine().model_copy(update={"quarantine_id": "   "}),))
    assert store.call_result("call-result") is None


def test_completed_result_requires_admitted_artifact_and_coherent_admission() -> None:
    store = _ready_store()
    with pytest.raises(ValueError, match="admitted artifact"):
        store.record_result(_result().model_copy(update={"admitted_artifacts": ()}))
    rejected = _quarantine().model_copy(
        update={
            "source": AdmissionDecision(
                outcome=AdmissionOutcome.rejected,
                quarantines=_quarantine().source.quarantines,
            )
        }
    )
    with pytest.raises(ValueError, match="disposition"):
        store.record_result(_result(), (rejected,))
    assert store.call_result("call-result") is None
    assert store.batch("batch-result").completed_calls == 0  # type: ignore[union-attr]


def test_artifact_roles_and_provider_references_are_integrity_checked() -> None:
    store = _ready_store()
    bad_role = _result().model_copy(
        update={
            "raw_artifacts": (
                RetrievalArtifactReference(
                    artifact_id="wrong", role="admitted", checksum="e" * 64, byte_size=1
                ),
            )
        }
    )
    with pytest.raises(ValueError, match="raw role"):
        store.record_result(bad_role)
    with pytest.raises(ValueError, match="unobserved provider"):
        store.record_result(_result().model_copy(update={"provider_run_id": "other-run"}))
    assert store.call_result("call-result") is None


def test_concurrent_exact_replays_have_one_immutable_winner() -> None:
    store = _ready_store()
    result = _result()
    quarantine = _quarantine()
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(lambda _index: store.record_result(result, (quarantine,)), range(4)))
    assert rows == [result] * 4
    assert len(store.quarantine_records("call-result")) == 1
    assert store.batch("batch-result").completed_calls == 1  # type: ignore[union-attr]


def test_concurrent_conflicting_results_have_one_winner() -> None:
    store = _ready_store()
    candidates = (_result(cost="1.25"), _result(cost="1.26"))

    def append(result: RetrievalCallResult) -> str:
        try:
            store.record_result(result, (_quarantine(),))
            return "committed"
        except ValueError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(append, candidates)) == ["committed", "conflict"]
    assert store.call_result("call-result") in candidates
    assert store.batch("batch-result").completed_calls == 1  # type: ignore[union-attr]


def test_result_models_reject_negative_metrics_and_open_dispositions() -> None:
    with pytest.raises(ValueError):
        RetrievalUsage(computed_cost=Decimal("-0.01"))
    with pytest.raises(ValueError, match="terminal state"):
        RetrievalCallResult(
            result_id="not-terminal",
            call_id="call-result",
            outcome=RetrievalCallStatus.dispatched,
            recorded_at=_NOW,
        )
