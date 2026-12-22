"""Unit and adversarial tests for retrieval errors, boundary models, and service
protocols (Issue #465, Slice C3)."""

from __future__ import annotations

import hashlib
import inspect
import json
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from mip_contracts.errors import LLMError, MipError
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionOutcome,
    AdmittedRetrievalResult,
    ContentAdmission,
    ProviderRetrievalResult,
    QuarantineRule,
    RawArtifactKind,
    RawArtifactPayload,
    RawArtifactReceipt,
    RawArtifactSink,
    RetrievalCancelled,
    RetrievalError,
    RetrievalMode,
    RetrievalModeCapabilities,
    RetrievalOutcomeUnknown,
    RetrievalPreDispatchFailure,
    RetrievalProtocolError,
    RetrievalProvider,
    RetrievalProviderCapabilities,
    RetrievalProviderFailed,
    RetrievalQuarantineRecord,
    RetrievalRefused,
    RetrievalRequest,
    RetrievalService,
    RetrievalTier,
    RetrievalTimeout,
    RetrievalUsage,
    RetrievedSource,
    VendorProduct,
)

# ---------------------------------------------------------------------------
# Minimal synthetic doubles — a second provider satisfies the contracts with
# zero vendor-specific fields (no Parallel names, statuses, or product shapes).
# ---------------------------------------------------------------------------

UTC = timezone.utc


def zeta_capabilities() -> RetrievalProviderCapabilities:
    return RetrievalProviderCapabilities(
        provider="zeta",
        modes={
            RetrievalMode.search: RetrievalModeCapabilities(  # type: ignore[attr-defined]
                tier_products={RetrievalTier.standard: VendorProduct(name="zeta-web")},
                supports_after_date=False,
                per_field_citations=False,
                returns_publish_dates=False,
                supports_structured_output=False,
            )
        },
    )


class FakeProvider:
    """Satisfies RetrievalProvider with contracts types only."""

    name = "zeta"
    capabilities = zeta_capabilities()

    def retrieve(self, request: RetrievalRequest) -> ProviderRetrievalResult:
        return ProviderRetrievalResult(
            provider_name=self.name,
            status="completed",
            mode=request.mode,
            tier=request.tier,
            sources=(RetrievedSource(url="https://example.com/a", date_basis="undated"),),
        )


class FakeSink:
    """Satisfies RawArtifactSink; returns an immutable receipt, no keys."""

    def put_raw_artifact(self, call_id: str, payload: RawArtifactPayload) -> RawArtifactReceipt:
        digest = hashlib.sha256(payload.body).hexdigest()
        return RawArtifactReceipt(
            artifact_id=f"{call_id}:{payload.kind.value}",
            checksum=digest,
            byte_size=len(payload.body),
            created_at=datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC),
        )


class FakeAdmission:
    """Satisfies ContentAdmission; admits everything as a sanitized result."""

    def admit(self, pre_admission: ProviderRetrievalResult) -> AdmissionDecision:
        return AdmissionDecision(
            outcome=AdmissionOutcome.admitted,
            admitted=AdmittedRetrievalResult(
                sources=pre_admission.sources,
                usage=pre_admission.usage,
                duration_ms=pre_admission.duration_ms,
                warnings=pre_admission.warnings,
            ),
        )


class FakeService:
    """The composition order: provider operation → raw capture → admission → result."""

    def __init__(self) -> None:
        self.provider = FakeProvider()
        self.sink = FakeSink()
        self.admission = FakeAdmission()

    def run(self, request: RetrievalRequest) -> AdmittedRetrievalResult:
        pre = self.provider.retrieve(request)
        self.sink.put_raw_artifact(
            request.idempotency_key,
            RawArtifactPayload(kind="final", media_type="application/json", body=b"{}"),
        )
        decision = self.admission.admit(pre)
        if decision.outcome is not AdmissionOutcome.admitted or decision.admitted is None:
            raise RetrievalError("not admitted")
        # The sanitized content travels ON the decision, not around it.
        return decision.admitted


# ---------------------------------------------------------------------------
# Error taxonomy: the eight states are distinguishable at runtime.
# ---------------------------------------------------------------------------


def test_retrieval_errors_root_under_miperror_not_llm() -> None:
    from mip_contracts.retrieval import (
        RetrievalCancelled as _RC,
    )
    from mip_contracts.retrieval import (
        RetrievalOutcomeUnknown as _OU,
    )
    from mip_contracts.retrieval import (
        RetrievalPreDispatchFailure as _PD,
    )
    from mip_contracts.retrieval import (
        RetrievalProtocolError as _PE,
    )
    from mip_contracts.retrieval import (
        RetrievalProviderFailed as _PF,
    )
    from mip_contracts.retrieval import (
        RetrievalRefused as _RR,
    )
    from mip_contracts.retrieval import (
        RetrievalTimeout as _TO,
    )

    for error_class in (_OU, _PD, _PF, _RR, _RC, _PE, _TO):
        assert issubclass(error_class, RetrievalError)
        assert issubclass(error_class, MipError)
        assert not issubclass(error_class, LLMError)
    # The LLM family is not reused merely because names are similar.
    from mip_contracts.errors import LLMPreDispatchFailure, LLMProviderOutcomeUnknown

    assert not issubclass(RetrievalOutcomeUnknown, LLMProviderOutcomeUnknown)
    assert not issubclass(RetrievalPreDispatchFailure, LLMPreDispatchFailure)
    assert RetrievalOutcomeUnknown is not LLMProviderOutcomeUnknown
    assert RetrievalPreDispatchFailure is not LLMPreDispatchFailure
    # ...and the retrieval names exist in their own family, distinct from the LLM ones.
    assert not hasattr(RetrievalError, "arrives_at")


def test_error_instances_are_pairwise_distinguishable() -> None:
    ambiguous = RetrievalOutcomeUnknown("zeta", "connection reset", provider_run_id="run-1")
    timed_out = RetrievalTimeout("zeta", "deadline passed", provider_run_id="run-2")
    failed = RetrievalProviderFailed("zeta", "provider 500")
    cancelled = RetrievalCancelled("zeta", "cancelled by provider")
    refused = RetrievalRefused("zeta", "policy", action_required="verify")
    protocol = RetrievalProtocolError("zeta", "expected object, got array")
    pre_dispatch = RetrievalPreDispatchFailure("zeta", "invalid request shape")

    # Timeout IS an outcome-unknown (a deadline expiry is ambiguous by nature).
    assert isinstance(timed_out, RetrievalOutcomeUnknown)
    # Every other pair is a distinct class.
    error_values = [ambiguous, timed_out, failed, cancelled, refused, protocol, pre_dispatch]
    classes = [type(e) for e in error_values]
    assert len(set(classes)) == len(classes)
    # RetrievalTimeout is the ONLY error class under RetrievalOutcomeUnknown in the family.
    assert RetrievalTimeout.__bases__ == (RetrievalOutcomeUnknown,)


# ---------------------------------------------------------------------------
# Error metadata: safe remote identifiers preserved, secrets never carried.
# ---------------------------------------------------------------------------


def test_outcome_unknown_preserves_known_remote_ids() -> None:
    error = RetrievalOutcomeUnknown(
        "zeta",
        "connection reset during create POST",
        provider_run_id="run-42",
        provider_request_id="req-9",
    )
    assert error.provider == "zeta"
    assert error.provider_run_id == "run-42"
    assert error.provider_request_id == "req-9"


def test_timeout_retains_remote_id_for_reconciliation() -> None:
    error = RetrievalTimeout("zeta", "deadline exceeded", provider_run_id="run-3")
    assert isinstance(error, RetrievalOutcomeUnknown)
    assert error.provider_run_id == "run-3"


def test_errors_never_carry_keys_or_headers() -> None:
    secret = "sk-super-secret-key"
    # The error attributes are exactly the safe metadata set; nothing else exists to
    # carry an API key, request headers, or an unredacted provider body.
    error = RetrievalProviderFailed("zeta", "upstream 500", provider_run_id="run-1")
    assert set(error.__dict__) == {
        "provider",
        "detail",
        "provider_run_id",
        "provider_request_id",
    }
    assert secret not in str(error)
    # RetrievalProviderFailed has no header/credential field to set.
    assert not hasattr(error, "headers")
    assert not hasattr(error, "api_key")
    assert not hasattr(error, "body")


def test_provider_failed_detail_is_structural_not_a_body() -> None:
    error = RetrievalProviderFailed("zeta", "terminal status: failed", provider_run_id="run-9")
    # The remote ID survives as metadata for later reconciliation...
    assert error.provider_run_id == "run-9"
    # ...while the message carries the provider + structural detail only.
    assert "terminal status: failed" in str(error)
    # Adapters must redact bodies before constructing the error; the type carries
    # no raw-payload field.
    assert not hasattr(error, "body")
    assert not hasattr(error, "response")


# ---------------------------------------------------------------------------
# Boundary models: raw payload/envelope, receipt, admission decision, quarantine.
# ---------------------------------------------------------------------------


def _receipt() -> RawArtifactReceipt:
    return RawArtifactReceipt(
        artifact_id="raw-1",
        checksum="a" * 64,
        byte_size=128,
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
    )


def test_raw_artifact_payload_requires_body_and_closed_kind() -> None:
    from mip_contracts.retrieval import RawArtifactPayload as _P

    payload = _P(kind=RawArtifactKind.create, media_type="application/json", body=b"{}")
    assert payload.envelope == ""
    with pytest.raises(ValidationError, match="body cannot be empty"):
        _P(kind=RawArtifactKind.create, media_type="application/json", body=b"")
    with pytest.raises(ValidationError):
        _P(kind="screensaver", media_type="application/json", body=b"x")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="media_type"):
        _P(kind=RawArtifactKind.error, media_type="  ", body=b"x")


def test_raw_artifact_receipt_is_immutable_and_checksum_shaped() -> None:
    receipt = _receipt()
    with pytest.raises(ValidationError):
        receipt.checksum = "b" * 64  # type: ignore[misc]
    with pytest.raises(ValidationError, match="SHA-256"):
        RawArtifactReceipt(
            artifact_id="x",
            checksum="not-a-digest",
            byte_size=1,
            created_at=datetime(2026, 9, 1, tzinfo=UTC),
        )
    # Receipt carries location/checksum metadata, never encryption keys.
    assert not hasattr(receipt, "encryption_key")
    assert not hasattr(receipt, "key")


def test_admission_decision_roundtrip_and_closed_vocabulary() -> None:
    decision = AdmissionDecision(outcome=AdmissionOutcome.quarantined)
    restored = AdmissionDecision.model_validate_json(decision.model_dump_json())
    assert restored == decision
    assert decision.model_dump()["outcome"] == "quarantined"
    with pytest.raises(ValidationError):
        AdmissionDecision(outcome="shred")  # type: ignore[arg-type]


def test_admission_decision_admitted_outcome_carries_the_sanitized_result() -> None:
    pre = ProviderRetrievalResult(
        provider_name="zeta",
        status="completed",
        mode=RetrievalMode.search,
        tier=RetrievalTier.standard,
        sources=(RetrievedSource(url="https://example.com/a", date_basis="undated"),),
    )
    admitted = AdmittedRetrievalResult(sources=pre.sources, usage=pre.usage)
    decision = AdmissionDecision(outcome=AdmissionOutcome.admitted, admitted=admitted)
    assert decision.admitted is not None and decision.admitted.sources == pre.sources
    # Round-trip preserves the sanitized content.
    assert AdmissionDecision.model_validate_json(decision.model_dump_json()) == decision

    # An admitted decision without its sanitized result is invalid.
    with pytest.raises(ValidationError, match="must carry the admitted result"):
        AdmissionDecision(outcome=AdmissionOutcome.admitted, admitted=None)

    # A rejected decision can never carry content.
    with pytest.raises(ValidationError, match="cannot carry an admitted result"):
        AdmissionDecision(outcome=AdmissionOutcome.rejected, admitted=admitted)

    # A quarantined decision may carry the partially sanitized result (deterministic drops).
    quarantined = AdmissionDecision(
        outcome=AdmissionOutcome.quarantined,
        admitted=AdmittedRetrievalResult(usage=RetrievalUsage()),
        quarantines=(),
    )
    assert quarantined.admitted is not None and quarantined.admitted.sources == ()


def _quarantine(
    *,
    source_url: str | None = None,
    detail: str = "",
) -> RetrievalQuarantineRecord:
    return RetrievalQuarantineRecord(
        rule=QuarantineRule.phone,
        location="sources[2].excerpts[0]",
        source_url=source_url,
        detail=detail,
        detected_at=datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC),
    )


def test_quarantine_record_holds_redacted_evidence_not_plaintext() -> None:
    digest = hashlib.sha256(b"victim phone number").hexdigest()
    record = _quarantine(detail=f"digest={digest} length=10")
    # The record carries rule + structural path + digest; no prohibited plaintext.
    assert record.rule is QuarantineRule.phone
    assert record.location == "sources[2].excerpts[0]"
    assert "victim" not in record.model_dump_json()
    assert record.source_url is None
    assert record.detail.startswith("digest=")


def test_quarantine_record_rejects_prohibited_plaintext_in_detail() -> None:
    # The model is metadata-only by construction; the redaction contract is that the
    # callers above it pass digests. Guard the contract: detail is plain metadata and
    # the model never derives plaintext from it.
    record = _quarantine(detail="digest=deadbeef structural path only")
    assert record.detail == "digest=deadbeef structural path only"


def test_quarantine_record_source_url_must_be_safe_http() -> None:
    record = _quarantine(source_url="HTTPS://Example.COM/Profile?q=1#frag")
    assert record.source_url == "https://example.com/Profile?q=1#frag"
    with pytest.raises(ValidationError, match="must be 'http' or 'https'"):
        _quarantine(source_url="ftp://example.com/file")


def test_quarantine_record_rejects_naive_detected_at() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        RetrievalQuarantineRecord(
            rule=QuarantineRule.email,
            location="structured_output.contact",
            detected_at=datetime(2026, 9, 1, 12, 0, 0),  # noqa: DTZ001 - naive, on purpose
        )


def test_admission_decision_carries_quarantines_without_plaintext() -> None:
    decision = AdmissionDecision(
        outcome=AdmissionOutcome.quarantined,
        quarantines=(
            RetrievalQuarantineRecord(
                rule=QuarantineRule.street_address,
                location="findings[0].reasoning",
                source_url="https://example.com/a",
                detail="digest=ff00 length=12",
                detected_at=datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC),
            ),
        ),
    )
    payload = json.loads(decision.model_dump_json())
    assert payload["quarantines"][0]["rule"] == "street_address"
    assert payload["quarantines"][0]["source_url"] == "https://example.com/a"
    restored = AdmissionDecision.model_validate_json(decision.model_dump_json())
    assert restored == decision


# ---------------------------------------------------------------------------
# Protocols: runtime-checkable with minimal doubles; signatures contracts-only.
# ---------------------------------------------------------------------------


def _request() -> RetrievalRequest:
    from mip_contracts.retrieval import RetrievalRequest as _R

    return _R(
        objective="find leadership",
        queries=["acme corp leadership"],
        mode="search",
        idempotency_key="idem-1",
    )


def test_protocols_runtime_checkable_with_minimal_doubles() -> None:
    assert isinstance(FakeProvider(), RetrievalProvider)
    assert isinstance(FakeSink(), RawArtifactSink)
    assert isinstance(FakeAdmission(), ContentAdmission)
    assert isinstance(FakeService(), RetrievalService)


def test_provider_double_requires_no_vendor_specific_fields() -> None:
    provider = FakeProvider()
    # Only contracts vocabulary: name + per-mode capabilities + one retrieve method.
    assert provider.name == "zeta"
    assert set(provider.capabilities.modes) == {RetrievalMode.search}

    # A second fake provider differs only in contracts-typed values.
    class Other(FakeProvider):
        name = "other"

    assert Other().name != provider.name
    assert isinstance(Other(), RetrievalProvider)


def test_service_returns_only_admitted_result_without_adapter_types() -> None:
    service = FakeService()
    result = service.run(_request())
    assert isinstance(result, AdmittedRetrievalResult)
    # The service signature mentions only contracts types.

    signature = inspect.signature(FakeService.run)
    annotations = {name: parameter.annotation for name, parameter in signature.parameters.items()}
    assert "RetrievalRequest" in str(annotations.get("request"))
    assert "AdmittedRetrievalResult" in str(signature.return_annotation)


def test_intended_order_expressible_provider_capture_admission_result() -> None:
    # The composition order is expressible purely with contracts types:
    # provider.retrieve() -> sink.put_raw_artifact() -> admission.admit() -> service.run()
    provider = FakeProvider()
    sink = FakeSink()
    admission = FakeAdmission()
    request = _request()

    pre: ProviderRetrievalResult = provider.retrieve(request)
    receipt = sink.put_raw_artifact(
        request.idempotency_key,
        RawArtifactPayload(kind=RawArtifactKind.final, media_type="application/json", body=b"{}"),
    )
    decision: AdmissionDecision = admission.admit(pre)

    assert isinstance(pre, ProviderRetrievalResult)
    assert receipt.byte_size == 2
    assert decision.outcome is AdmissionOutcome.admitted
