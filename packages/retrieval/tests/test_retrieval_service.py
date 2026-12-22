"""G3 mandatory service composition, capture ordering, and reachability tests."""

from __future__ import annotations

import hashlib
import inspect
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from mip_contracts.ids import Money
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionDisposition,
    AdmissionOutcome,
    AdmissionPolicy,
    AdmittedRetrievalResult,
    BillingUnitKind,
    ContentAdmission,
    DateBasis,
    ProviderRetrievalResult,
    QuarantineRule,
    RawArtifactKind,
    RawArtifactPayload,
    RawArtifactReceipt,
    RetrievalArtifactReference,
    RetrievalArtifactRole,
    RetrievalBillingUnit,
    RetrievalConfidence,
    RetrievalFinding,
    RetrievalMode,
    RetrievalModeCapabilities,
    RetrievalOutcomeUnknown,
    RetrievalPreDispatchFailure,
    RetrievalPricingEntry,
    RetrievalPricingTable,
    RetrievalProtocolError,
    RetrievalProviderCapabilities,
    RetrievalProviderFailed,
    RetrievalQuarantineRecord,
    RetrievalRefused,
    RetrievalRequest,
    RetrievalService,
    RetrievalTier,
    RetrievalUsage,
    RetrievedSource,
    VendorProduct,
)
from mip_ingest.retrieval_vault import RetrievalVaultSink
from mip_retrieval.admission import ContentAdmissionFilter
from mip_retrieval.providers.parallel import build_parallel_provider, parallel_capabilities
from mip_retrieval.providers.parallel_task import TransportResponse
from mip_retrieval.service import (
    ConfiguredRetrievalService,
    RawCapturePort,
    RetrievalExecutionRecorder,
)

_NOW = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)
_RAW_SECRET = b'provider-body {"private":"do-not-render"}'
_API_SECRET = "sk-test-never-render"
_TASK_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "parallel_task"


def _redacting_admission() -> ContentAdmissionFilter:
    return ContentAdmissionFilter(
        now=_NOW,
        policy=AdmissionPolicy(
            email=AdmissionDisposition.redact_token,
            phone=AdmissionDisposition.redact_token,
        ),
    )


def _synthetic_idempotency_key() -> str:
    return "-".join(("synthetic", "g3", "idempotency", "fixture"))


def _request(**updates: Any) -> RetrievalRequest:
    values: dict[str, Any] = {
        "objective": "Find a current public role.",
        "queries": ("Jane Doe role",),
        "mode": RetrievalMode.research,
        "tier": RetrievalTier.standard,
        "idempotency_key": _synthetic_idempotency_key(),
        "deadline": _NOW + timedelta(minutes=1),
    }
    values.update(updates)
    return RetrievalRequest(**values)


def _capabilities() -> RetrievalProviderCapabilities:
    return RetrievalProviderCapabilities(
        provider="scripted",
        modes={
            RetrievalMode.research: RetrievalModeCapabilities(
                tier_products={RetrievalTier.standard: VendorProduct(name="scripted-task")},
                supports_after_date=False,
                per_field_citations=True,
                returns_publish_dates=True,
                supports_structured_output=True,
            )
        },
    )


def _pricing() -> RetrievalPricingTable:
    unit = RetrievalBillingUnit(
        kind=BillingUnitKind.requests,
        name="operation",
        per_unit_count=Decimal(1),
    )
    return RetrievalPricingTable(
        pricing_version="g3-tests",
        effective_at=_NOW,
        rows=tuple(
            RetrievalPricingEntry(
                provider="parallel",
                mode=mode,
                tier=tier,
                unit_price=Money("0.01"),
                billing_unit=unit,
            )
            for mode in RetrievalMode
            for tier in RetrievalTier
        ),
    )


def _provider_result(
    *,
    sources: tuple[RetrievedSource, ...] | None = None,
    provider_request_id: str | None = "request-safe-1",
    provider_run_id: str | None = "run-safe-1",
) -> ProviderRetrievalResult:
    return ProviderRetrievalResult(
        provider_name="scripted",
        status="completed",
        mode=RetrievalMode.research,
        tier=RetrievalTier.standard,
        provider_request_id=provider_request_id,
        provider_run_id=provider_run_id,
        sources=sources
        if sources is not None
        else (
            RetrievedSource(
                url="https://arbitrary.example.test/profile",
                title="Public role",
                excerpts=("Chief executive",),
                date_basis=DateBasis.undated,
            ),
        ),
    )


@dataclass
class RecordingSink:
    events: list[str]
    fail_kind: RawArtifactKind | None = None
    bad_receipt: bool = False
    payloads: list[RawArtifactPayload] = field(default_factory=list)

    def put_raw_artifact(self, call_id: str, payload: RawArtifactPayload) -> RawArtifactReceipt:
        self.events.append(f"sink:{payload.kind.value}")
        self.payloads.append(payload)
        if payload.kind is self.fail_kind:
            raise RuntimeError(f"sink leaked {_API_SECRET} {_RAW_SECRET!r}")
        if self.bad_receipt:
            return object()  # type: ignore[return-value]
        return RawArtifactReceipt(
            artifact_id=f"{payload.kind.value}:{call_id}:{len(self.payloads)}",
            checksum=hashlib.sha256(payload.body).hexdigest(),
            byte_size=len(payload.body),
            created_at=_NOW,
        )


@dataclass
class RecordingRecorder:
    events: list[str]
    fail_raw_kind: RawArtifactKind | None = None
    fail_admission: bool = False
    admitted_reference_role: RetrievalArtifactRole | None = RetrievalArtifactRole.admitted
    reference_for_rejected: bool = False
    raw: list[tuple[str, RawArtifactKind, RawArtifactReceipt]] = field(default_factory=list)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    admitted: list[RetrievalArtifactReference] = field(default_factory=list)

    def raw_artifact_captured(
        self,
        *,
        call_id: str,
        kind: RawArtifactKind,
        receipt: RawArtifactReceipt,
    ) -> None:
        self.events.append(f"record:{kind.value}")
        if kind is self.fail_raw_kind:
            raise RuntimeError(f"recorder leaked {_API_SECRET} {_RAW_SECRET!r}")
        self.raw.append((call_id, kind, receipt))

    def admission_decided(
        self,
        *,
        call_id: str,
        provider_name: str,
        provider_request_id: str | None,
        provider_run_id: str | None,
        usage: RetrievalUsage,
        decision: AdmissionDecision,
    ) -> RetrievalArtifactReference | None:
        self.events.append("record:admission")
        if self.fail_admission:
            raise RuntimeError(f"recorder leaked {_API_SECRET} {_RAW_SECRET!r}")
        self.decisions.append(
            {
                "call_id": call_id,
                "provider_name": provider_name,
                "provider_request_id": provider_request_id,
                "provider_run_id": provider_run_id,
                "usage": usage,
                "decision": decision,
            }
        )
        if decision.admitted is None and not self.reference_for_rejected:
            return None
        if self.admitted_reference_role is None:
            return None
        body = (
            decision.admitted.model_dump_json().encode("utf-8")
            if decision.admitted is not None
            else b"invalid-rejected-reference"
        )
        reference = RetrievalArtifactReference(
            artifact_id=f"admitted:{call_id}:{len(self.admitted) + 1}",
            role=self.admitted_reference_role,
            checksum=hashlib.sha256(body).hexdigest(),
            byte_size=len(body),
        )
        self.admitted.append(reference)
        return reference


@dataclass
class AdmissionSentinel:
    events: list[str]
    decision: AdmissionDecision | None = None
    calls: list[ProviderRetrievalResult] = field(default_factory=list)

    def admit(self, pre_admission: ProviderRetrievalResult) -> AdmissionDecision:
        self.events.append("admit")
        self.calls.append(pre_admission)
        if self.decision is not None:
            return self.decision
        return AdmissionDecision(
            outcome=AdmissionOutcome.admitted,
            admitted=AdmittedRetrievalResult(
                sources=pre_admission.sources,
                findings=pre_admission.findings,
                structured_output=pre_admission.structured_output,
                usage=pre_admission.usage,
                duration_ms=pre_admission.duration_ms,
                warnings=pre_admission.warnings,
            ),
        )


class ScriptedProvider:
    name = "scripted"
    capabilities = _capabilities()

    def __init__(
        self,
        capture: RawCapturePort,
        events: list[str],
        *,
        result: ProviderRetrievalResult | object | None = None,
        error: Exception | None = None,
        payloads: tuple[RawArtifactPayload, ...] | None = None,
    ) -> None:
        self._capture = capture
        self._events = events
        self._result = result if result is not None else _provider_result()
        self._error = error
        self._payloads = payloads
        self.calls = 0
        self.last_provider_run_id: str | None = None

    def retrieve(self, request: RetrievalRequest) -> ProviderRetrievalResult:
        self.calls += 1
        self._events.append("provider:dispatch")
        payloads = self._payloads
        if payloads is None:
            payloads = (
                RawArtifactPayload(
                    kind=RawArtifactKind.create,
                    media_type="application/json",
                    envelope="scripted/create",
                    body=b'{"run_id":"run-safe-1","status":"queued"}',
                ),
                RawArtifactPayload(
                    kind=RawArtifactKind.final,
                    media_type="application/json",
                    envelope="scripted/result",
                    body=_RAW_SECRET,
                ),
            )
        for payload in payloads:
            self._capture(payload)
            self._events.append(f"provider:parse:{payload.kind.value}")
            if payload.kind is RawArtifactKind.create:
                self.last_provider_run_id = "run-safe-1"
        if self._error is not None:
            raise self._error
        return self._result  # type: ignore[return-value]


@dataclass
class TaskTransportScript:
    responses: list[TransportResponse | Exception]
    calls: list[tuple[str, str]] = field(default_factory=list)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> TransportResponse:
        self.calls.append((method, url))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class StaticClock:
    def now(self) -> datetime:
        return _NOW


class NoSleep:
    def sleep(self, seconds: float) -> None:
        return None


@dataclass
class Harness:
    service: ConfiguredRetrievalService
    provider: ScriptedProvider
    sink: RecordingSink
    admission: ContentAdmission
    recorder: RecordingRecorder
    events: list[str]


def _harness(
    *,
    result: ProviderRetrievalResult | object | None = None,
    error: Exception | None = None,
    payloads: tuple[RawArtifactPayload, ...] | None = None,
    sink: RecordingSink | None = None,
    admission: ContentAdmission | None = None,
    recorder: RecordingRecorder | None = None,
) -> Harness:
    events: list[str] = []
    actual_sink = sink or RecordingSink(events)
    actual_admission = admission or AdmissionSentinel(events)
    actual_recorder = recorder or RecordingRecorder(events)
    holder: dict[str, ScriptedProvider] = {}

    def factory(capture: RawCapturePort) -> ScriptedProvider:
        provider = ScriptedProvider(
            capture,
            events,
            result=result,
            error=error,
            payloads=payloads,
        )
        holder["provider"] = provider
        return provider

    service = ConfiguredRetrievalService(
        call_id="call-g3-1",
        provider_factory=factory,
        raw_sink=actual_sink,
        admission=actual_admission,
        recorder=actual_recorder,
    )
    return Harness(
        service=service,
        provider=holder["provider"],
        sink=actual_sink,
        admission=actual_admission,
        recorder=actual_recorder,
        events=events,
    )


def _payload(kind: RawArtifactKind, body: bytes = _RAW_SECRET) -> RawArtifactPayload:
    return RawArtifactPayload(
        kind=kind,
        media_type="application/json",
        envelope=f"scripted/{kind.value}",
        body=body,
    )


def _assert_known_ids_and_no_sensitive_body(error: Exception) -> None:
    assert getattr(error, "provider_run_id", None) == "run-safe-1"
    assert getattr(error, "provider_request_id", None) == "request-safe-1"
    rendered = f"{error!s} {error!r}"
    assert _API_SECRET not in rendered
    assert _RAW_SECRET.decode() not in rendered
    assert "jane@example.com" not in rendered


def _task_fixture(name: str) -> bytes:
    return (_TASK_FIXTURES / name).read_bytes()


def _parallel_task_service(
    *,
    transport: TaskTransportScript,
    sink: RecordingSink,
    admission: AdmissionSentinel,
    recorder: RecordingRecorder,
) -> ConfiguredRetrievalService:
    def factory(capture: RawCapturePort):
        return build_parallel_provider(
            parallel_capabilities(),
            api_key=SecretStr(_API_SECRET),
            pricing=_pricing(),
            raw_capture=capture,
            clock=StaticClock(),
            sleeper=NoSleep(),
            task_transport=transport,
            poll_interval_seconds=1.0,
            call_timeout_seconds=60.0,
            max_retry_attempts=0,
        )

    return ConfiguredRetrievalService(
        call_id="call-g3-parallel",
        provider_factory=factory,
        raw_sink=sink,
        admission=admission,
        recorder=recorder,
    )


def test_service_is_the_protocol_and_only_run_is_a_public_operation() -> None:
    harness = _harness()
    assert isinstance(harness.service, RetrievalService)
    public = {
        name
        for name, member in inspect.getmembers(ConfiguredRetrievalService, inspect.isfunction)
        if not name.startswith("_")
    }
    assert public == {"run"}
    run_parameters = inspect.signature(ConfiguredRetrievalService.run).parameters
    assert tuple(run_parameters) == ("self", "request")
    init_parameters = inspect.signature(ConfiguredRetrievalService).parameters
    for required in ("call_id", "provider_factory", "raw_sink", "admission", "recorder"):
        assert init_parameters[required].default is inspect.Parameter.empty
    assert not any("skip" in name or "bypass" in name for name in run_parameters)


def test_every_public_service_entry_reaches_the_admission_sentinel() -> None:
    harness = _harness()
    public = {
        name
        for name, member in inspect.getmembers(ConfiguredRetrievalService, inspect.isfunction)
        if not name.startswith("_")
    }
    for name in sorted(public):
        getattr(harness.service, name)(_request())
    assert isinstance(harness.admission, AdmissionSentinel)
    assert len(harness.admission.calls) == 1


def test_public_application_entrypoint_is_service_not_raw_provider() -> None:
    from mip_orchestrator.config_io import DEFAULT_RETRIEVAL_ENTRYPOINT

    assert DEFAULT_RETRIEVAL_ENTRYPOINT == ("mip_retrieval.service:ConfiguredRetrievalService")
    assert "providers" not in DEFAULT_RETRIEVAL_ENTRYPOINT


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        ({"raw_sink": object()}, "raw_sink"),
        ({"admission": object()}, "admission"),
        ({"recorder": object()}, "recorder"),
        ({"provider_factory": object()}, "provider_factory"),
    ],
)
def test_all_composition_boundaries_are_mandatory_before_provider_construction(
    replacement: dict[str, object], message: str
) -> None:
    events: list[str] = []
    constructed = 0

    def factory(capture: RawCapturePort) -> ScriptedProvider:
        nonlocal constructed
        constructed += 1
        return ScriptedProvider(capture, events)

    kwargs: dict[str, object] = {
        "call_id": "call-g3-boundaries",
        "provider_factory": factory,
        "raw_sink": RecordingSink(events),
        "admission": AdmissionSentinel(events),
        "recorder": RecordingRecorder(events),
    }
    kwargs.update(replacement)
    with pytest.raises(TypeError, match=message):
        ConfiguredRetrievalService(**kwargs)  # type: ignore[arg-type]
    assert constructed == 0


@pytest.mark.parametrize("bad", ["", " ../bad", "a/b", "x" * 129])
def test_invalid_call_identity_fails_before_provider_construction_or_dispatch(bad: str) -> None:
    constructed = 0

    def factory(capture: RawCapturePort) -> ScriptedProvider:
        nonlocal constructed
        constructed += 1
        return ScriptedProvider(capture, [])

    events: list[str] = []
    with pytest.raises(ValueError, match="call_id"):
        ConfiguredRetrievalService(
            call_id=bad,
            provider_factory=factory,
            raw_sink=RecordingSink(events),
            admission=AdmissionSentinel(events),
            recorder=RecordingRecorder(events),
        )
    assert constructed == 0


def test_create_and_final_are_persisted_and_handed_off_before_parse_then_admit() -> None:
    harness = _harness()
    result = harness.service.run(_request())
    assert result.sources[0].title == "Public role"
    assert isinstance(result, AdmittedRetrievalResult)
    assert not hasattr(result, "provider_run_id")
    assert not hasattr(result, "provider_request_id")
    assert harness.provider.calls == 1
    assert harness.events == [
        "provider:dispatch",
        "sink:create",
        "record:create",
        "provider:parse:create",
        "sink:final",
        "record:final",
        "provider:parse:final",
        "admit",
        "record:admission",
    ]
    assert [kind for _, kind, _ in harness.recorder.raw] == [
        RawArtifactKind.create,
        RawArtifactKind.final,
    ]
    assert len(harness.recorder.admitted) == 1
    assert harness.recorder.admitted[0].role is RetrievalArtifactRole.admitted


def test_service_instance_cannot_dispatch_twice_for_one_durable_call_identity() -> None:
    harness = _harness()
    first_request = _request()
    repeat_request = _request()
    assert first_request.idempotency_key == repeat_request.idempotency_key
    assert first_request.idempotency_key == _synthetic_idempotency_key()
    harness.service.run(first_request)
    with pytest.raises(RetrievalPreDispatchFailure, match="already run"):
        harness.service.run(repeat_request)
    assert harness.provider.calls == 1
    assert len(harness.recorder.decisions) == 1


def test_real_parallel_task_flows_create_and_final_through_service_capture() -> None:
    events: list[str] = []
    transport = TaskTransportScript(
        responses=[
            TransportResponse(202, _task_fixture("status_completed.json")),
            TransportResponse(200, _task_fixture("result_completed_json.json")),
        ]
    )
    sink = RecordingSink(events)
    admission = AdmissionSentinel(events)
    recorder = RecordingRecorder(events)
    service = _parallel_task_service(
        transport=transport,
        sink=sink,
        admission=admission,
        recorder=recorder,
    )
    result = service.run(_request())
    assert result.structured_output is not None
    assert [kind for _, kind, _ in recorder.raw] == [
        RawArtifactKind.create,
        RawArtifactKind.final,
    ]
    assert [payload.body for payload in sink.payloads] == [
        _task_fixture("status_completed.json"),
        _task_fixture("result_completed_json.json"),
    ]
    assert [method for method, _ in transport.calls] == ["POST", "GET"]
    assert recorder.decisions[0]["provider_run_id"] is not None


def test_real_parallel_expired_deadline_stays_predispatch_with_no_capture() -> None:
    events: list[str] = []
    transport = TaskTransportScript(responses=[])
    sink = RecordingSink(events)
    recorder = RecordingRecorder(events)
    service = _parallel_task_service(
        transport=transport,
        sink=sink,
        admission=AdmissionSentinel(events),
        recorder=recorder,
    )
    with pytest.raises(RetrievalPreDispatchFailure, match="deadline exhausted"):
        service.run(_request(deadline=_NOW - timedelta(seconds=1)))
    assert not transport.calls
    assert not sink.payloads
    assert not recorder.raw
    assert not recorder.decisions


def test_real_parallel_ambiguous_create_is_not_retried_or_falsely_captured() -> None:
    events: list[str] = []
    transport = TaskTransportScript(
        responses=[ConnectionError(f"ambiguous {_API_SECRET}"), TransportResponse(202, b"unused")]
    )
    sink = RecordingSink(events)
    recorder = RecordingRecorder(events)
    service = _parallel_task_service(
        transport=transport,
        sink=sink,
        admission=AdmissionSentinel(events),
        recorder=recorder,
    )
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        service.run(_request())
    assert len(transport.calls) == 1
    assert excinfo.value.provider_run_id is None
    assert not sink.payloads
    assert not recorder.raw
    assert not recorder.decisions
    rendered = f"{excinfo.value!s} {excinfo.value!r}"
    assert _API_SECRET not in rendered


def test_real_parallel_final_capture_failure_preserves_parsed_create_run_id() -> None:
    events: list[str] = []
    transport = TaskTransportScript(
        responses=[
            TransportResponse(202, _task_fixture("status_completed.json")),
            TransportResponse(200, _task_fixture("result_completed_json.json")),
        ]
    )
    sink = RecordingSink(events, fail_kind=RawArtifactKind.final)
    recorder = RecordingRecorder(events)
    service = _parallel_task_service(
        transport=transport,
        sink=sink,
        admission=AdmissionSentinel(events),
        recorder=recorder,
    )
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        service.run(_request())
    assert excinfo.value.provider_run_id == "trun_b8427c94ceeda47f2103fba51866fecc"
    assert [kind for _, kind, _ in recorder.raw] == [RawArtifactKind.create]
    assert not recorder.decisions
    rendered = f"{excinfo.value!s} {excinfo.value!r}"
    assert _API_SECRET not in rendered
    assert _task_fixture("result_completed_json.json").decode() not in rendered


def test_real_parallel_malformed_final_is_captured_before_protocol_error() -> None:
    events: list[str] = []
    malformed = _task_fixture("malformed_result_basis_missing_reasoning.json")
    transport = TaskTransportScript(
        responses=[
            TransportResponse(202, _task_fixture("status_completed.json")),
            TransportResponse(200, malformed),
        ]
    )
    sink = RecordingSink(events)
    recorder = RecordingRecorder(events)
    service = _parallel_task_service(
        transport=transport,
        sink=sink,
        admission=AdmissionSentinel(events),
        recorder=recorder,
    )
    with pytest.raises(RetrievalProtocolError) as excinfo:
        service.run(_request())
    assert sink.payloads[-1].body == malformed
    assert recorder.raw[-1][1] is RawArtifactKind.final
    assert not recorder.decisions
    rendered = f"{excinfo.value!s} {excinfo.value!r}"
    assert malformed.decode() not in rendered
    assert _API_SECRET not in rendered


def test_real_parallel_create_error_is_captured_before_safe_refusal() -> None:
    events: list[str] = []
    error_body = _task_fixture("error_401_unauthorized.json")
    transport = TaskTransportScript(responses=[TransportResponse(401, error_body)])
    sink = RecordingSink(events)
    recorder = RecordingRecorder(events)
    service = _parallel_task_service(
        transport=transport,
        sink=sink,
        admission=AdmissionSentinel(events),
        recorder=recorder,
    )
    with pytest.raises(RetrievalRefused) as excinfo:
        service.run(_request())
    assert sink.payloads[0].kind is RawArtifactKind.error
    assert sink.payloads[0].body == error_body
    assert recorder.raw[0][1] is RawArtifactKind.error
    assert not recorder.decisions
    rendered = f"{excinfo.value!s} {excinfo.value!r}"
    assert error_body.decode() not in rendered
    assert _API_SECRET not in rendered


def test_error_is_persisted_and_handed_off_before_classification() -> None:
    error = RetrievalProviderFailed(
        "scripted",
        "safe failure",
        provider_run_id="run-safe-1",
        provider_request_id="request-safe-1",
    )
    harness = _harness(error=error, payloads=(_payload(RawArtifactKind.error),))
    harness.provider.last_provider_run_id = "run-safe-1"
    with pytest.raises(RetrievalProviderFailed) as excinfo:
        harness.service.run(_request())
    assert excinfo.value is error
    assert harness.events == [
        "provider:dispatch",
        "sink:error",
        "record:error",
        "provider:parse:error",
    ]
    assert not harness.recorder.decisions


def test_sink_failure_aborts_before_parse_or_admission_and_is_body_free() -> None:
    events: list[str] = []
    sink = RecordingSink(events, fail_kind=RawArtifactKind.create)
    harness = _harness(sink=sink)
    # Rebind helpers to one event list for this explicit injected-sink case.
    harness.sink.events = harness.events
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        harness.service.run(_request())
    rendered = f"{excinfo.value!s} {excinfo.value!r}"
    assert excinfo.value.provider_run_id is None
    assert _API_SECRET not in rendered
    assert _RAW_SECRET.decode() not in rendered
    assert "provider:parse" not in " ".join(harness.events)
    assert not harness.recorder.decisions


def test_final_capture_failure_preserves_already_known_provider_run_id() -> None:
    events: list[str] = []
    sink = RecordingSink(events, fail_kind=RawArtifactKind.final)
    harness = _harness(sink=sink)
    harness.sink.events = harness.events
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        harness.service.run(_request())
    assert excinfo.value.provider_run_id == "run-safe-1"
    assert "provider:parse:final" not in harness.events
    assert not harness.recorder.decisions


@pytest.mark.parametrize("failure", ["bad_receipt", "recorder"])
def test_receipt_or_receipt_handoff_failure_aborts_before_parse(failure: str) -> None:
    events: list[str] = []
    sink = RecordingSink(events, bad_receipt=failure == "bad_receipt")
    recorder = RecordingRecorder(
        events, fail_raw_kind=RawArtifactKind.create if failure == "recorder" else None
    )
    harness = _harness(sink=sink, recorder=recorder)
    harness.sink.events = harness.events
    harness.recorder.events = harness.events
    with pytest.raises(RetrievalOutcomeUnknown):
        harness.service.run(_request())
    assert not any(event.startswith("provider:parse") for event in harness.events)


def test_malformed_parse_happens_only_after_final_bytes_are_durable() -> None:
    error = RetrievalProtocolError("scripted", "malformed final response")
    harness = _harness(error=error, payloads=(_payload(RawArtifactKind.final, b"not-json"),))
    with pytest.raises(RetrievalProtocolError):
        harness.service.run(_request())
    assert harness.events[:3] == ["provider:dispatch", "sink:final", "record:final"]
    assert harness.events[3] == "provider:parse:final"
    assert "admit" not in harness.events


def test_response_derived_error_without_capture_is_reclassified_outcome_unknown() -> None:
    error = RetrievalRefused(
        "scripted",
        "safe refusal",
        provider_run_id="run-safe-1",
    )
    harness = _harness(error=error, payloads=())
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        harness.service.run(_request())
    assert excinfo.value.provider_run_id == "run-safe-1"
    assert not harness.recorder.decisions


def test_predispatch_and_ambiguous_dispatch_errors_remain_exact_and_are_not_retried() -> None:
    for error in (
        RetrievalPreDispatchFailure("scripted", "deadline exhausted before dispatch"),
        RetrievalOutcomeUnknown("scripted", "create response lost"),
    ):
        harness = _harness(error=error, payloads=())
        with pytest.raises(type(error)) as excinfo:
            harness.service.run(_request())
        assert excinfo.value is error
        assert harness.provider.calls == 1
        assert not harness.recorder.raw
        assert not harness.recorder.decisions


def test_timeout_style_outcome_unknown_keeps_remote_id_and_service_does_not_retry() -> None:
    error = RetrievalOutcomeUnknown(
        "scripted",
        "absolute deadline exhausted",
        provider_run_id="run-safe-1",
        provider_request_id="request-safe-1",
    )
    harness = _harness(error=error, payloads=(_payload(RawArtifactKind.error),))
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        harness.service.run(_request())
    assert excinfo.value.provider_run_id == "run-safe-1"
    assert excinfo.value.provider_request_id == "request-safe-1"
    assert harness.provider.calls == 1


def test_success_without_mandatory_final_capture_fails_closed_with_provider_ids() -> None:
    harness = _harness(payloads=(_payload(RawArtifactKind.create),))
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        harness.service.run(_request())
    assert excinfo.value.provider_run_id == "run-safe-1"
    assert excinfo.value.provider_request_id == "request-safe-1"
    assert "admit" not in harness.events


@pytest.mark.parametrize(
    "result",
    [
        ProviderRetrievalResult(
            provider_name="other-provider",
            status="completed",
            mode=RetrievalMode.research,
            tier=RetrievalTier.standard,
        ),
        ProviderRetrievalResult(
            provider_name="scripted",
            status="completed",
            mode=RetrievalMode.search,
            tier=RetrievalTier.standard,
        ),
        ProviderRetrievalResult(
            provider_name="scripted",
            status="completed",
            mode=RetrievalMode.research,
            tier=RetrievalTier.deep,
        ),
    ],
)
def test_mismatched_normalized_identity_cannot_reach_admission(
    result: ProviderRetrievalResult,
) -> None:
    harness = _harness(result=result, payloads=(_payload(RawArtifactKind.final),))
    with pytest.raises(RetrievalProtocolError, match="does not match"):
        harness.service.run(_request())
    assert "admit" not in harness.events
    assert not harness.recorder.decisions


def test_quarantined_decision_returns_only_sanitized_content_and_hands_off_decision() -> None:
    safe = RetrievedSource(
        url="https://deep.subdomain.example.test/public",
        title="Public board member",
        excerpts=("Listed in the annual report",),
        date_basis=DateBasis.undated,
    )
    contaminated = RetrievedSource(
        url="https://another-arbitrary.example.test/contact",
        title="Email jane@example.com",
        date_basis=DateBasis.undated,
    )
    provider_result = _provider_result(sources=(safe, contaminated))
    admission = _redacting_admission()
    harness = _harness(result=provider_result, admission=admission)
    result = harness.service.run(_request())
    assert result.sources == (safe,)
    decision = harness.recorder.decisions[0]["decision"]
    assert decision.outcome is AdmissionOutcome.quarantined
    assert decision.admitted == result
    assert decision.quarantines[0].rule is QuarantineRule.email
    assert "jane@example.com" not in decision.model_dump_json()


@pytest.mark.parametrize(
    "url",
    [
        "https://linkedin.com/in/example",
        "https://zillow.com/homedetails/example",
        "https://broker.example.net/listing",
        "https://login-walled.arbitrary.example.org/profile",
    ],
)
def test_arbitrary_domains_flow_when_content_is_clean(url: str) -> None:
    source = RetrievedSource(
        url=url,
        title="Clean public profile",
        excerpts=("Board chair",),
        date_basis=DateBasis.undated,
    )
    harness = _harness(
        result=_provider_result(sources=(source,)),
        admission=ContentAdmissionFilter(now=_NOW),
    )
    assert harness.service.run(_request()).sources == (source,)


@pytest.mark.parametrize(
    ("title", "rule"),
    [
        ("Contact jane@example.com", QuarantineRule.email),
        ("Call (212) 555-0100", QuarantineRule.phone),
    ],
)
def test_explicit_contact_drop_policy_is_mandatory_at_the_service_boundary(
    title: str, rule: QuarantineRule
) -> None:
    contaminated = RetrievedSource(
        url="https://arbitrary.example.test/profile",
        title=title,
        date_basis=DateBasis.undated,
    )
    harness = _harness(
        result=_provider_result(sources=(contaminated,)),
        admission=ContentAdmissionFilter(
            now=_NOW,
            policy=AdmissionPolicy(**{rule.value: AdmissionDisposition.drop_container}),
        ),
    )
    with pytest.raises(RetrievalRefused) as excinfo:
        harness.service.run(_request())
    decision = harness.recorder.decisions[0]["decision"]
    assert decision.outcome is AdmissionOutcome.rejected
    assert decision.quarantines[0].rule is rule
    rendered = f"{excinfo.value!s} {excinfo.value!r} {decision.model_dump_json()}"
    assert title not in rendered


def test_a_street_address_is_admitted_at_the_service_boundary() -> None:
    """ADR-0029 (issue #589): a street address is content, not a contact detail."""
    source = RetrievedSource(
        url="https://arbitrary.example.test/profile",
        title="Lives at 742 Evergreen Terrace",
        date_basis=DateBasis.undated,
    )
    harness = _harness(
        result=_provider_result(sources=(source,)),
        admission=ContentAdmissionFilter(now=_NOW),
    )
    assert harness.service.run(_request()).sources == (source,)
    decision = harness.recorder.decisions[0]["decision"]
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.quarantines == ()


@pytest.mark.parametrize(
    "url",
    [
        "https://example.test/profile/jane%40example.com",
        "https://example.test/search?q=%28212%29+555-0100",
        "https://example.test/contact/212-555-0100",
    ],
)
def test_explicit_redaction_policy_drops_contact_bearing_url_before_service_return(
    url: str,
) -> None:
    contaminated = RetrievedSource(
        url=url,
        title="Public profile",
        date_basis=DateBasis.undated,
    )
    harness = _harness(
        result=_provider_result(sources=(contaminated,)),
        admission=_redacting_admission(),
    )
    with pytest.raises(RetrievalRefused):
        harness.service.run(_request())
    assert url not in harness.recorder.decisions[0]["decision"].model_dump_json()


def test_contact_plaintext_url_drops_only_the_finding_citation_before_return() -> None:
    url = "https://example.test/profile/jane%40example.com"
    citation = RetrievedSource(url=url, title="Public profile", date_basis=DateBasis.undated)
    finding = RetrievalFinding(
        field_path="identity.status",
        citations=(citation,),
        reasoning="Public source",
        confidence=RetrievalConfidence.high,
    )
    provider_result = _provider_result(sources=()).model_copy(update={"findings": (finding,)})
    harness = _harness(
        result=provider_result,
        admission=_redacting_admission(),
    )
    result = harness.service.run(_request())
    assert len(result.findings) == 1
    assert result.findings[0].citations == ()
    decision = harness.recorder.decisions[0]["decision"]
    assert decision.outcome is AdmissionOutcome.quarantined
    assert url not in decision.model_dump_json()


def test_token_redaction_audit_reaches_recorder_before_admitted_return() -> None:
    source = RetrievedSource(
        url="https://example.test/profile",
        title="Public biography; call 212-555-0100 for the archived office listing",
        date_basis=DateBasis.undated,
    )
    harness = _harness(
        result=_provider_result(sources=(source,)),
        admission=_redacting_admission(),
    )

    result = harness.service.run(_request())
    decision = harness.recorder.decisions[0]["decision"]
    assert decision.outcome is AdmissionOutcome.admitted
    assert decision.admitted == result
    assert "212-555-0100" not in result.sources[0].title
    assert [row.location for row in decision.redactions] == ["sources[0].title"]


def test_configured_service_is_the_only_production_admission_caller() -> None:
    repository = Path(__file__).resolve().parents[3]
    callers = [
        path.relative_to(repository).as_posix()
        for path in (repository / "packages").glob("*/src/**/*.py")
        if "._admission.admit(" in path.read_text(encoding="utf-8")
    ]
    assert callers == ["packages/retrieval/src/mip_retrieval/service.py"]
    assert "decision = self._admission.admit(pre_admission)" in inspect.getsource(
        ConfiguredRetrievalService.run
    )


def test_explicit_redaction_policy_removes_contact_url_from_structured_output() -> None:
    url = "https://example.test/search?contact=jane%40example.com"
    provider_result = _provider_result().model_copy(
        update={"structured_output": {"contact_reference": url}}
    )
    harness = _harness(
        result=provider_result,
        admission=_redacting_admission(),
    )
    admitted = harness.service.run(_request())
    assert admitted.structured_output is None
    decision = harness.recorder.decisions[0]["decision"]
    assert decision.outcome is AdmissionOutcome.quarantined
    assert url not in decision.model_dump_json()


def test_rejected_admission_records_redacted_decision_before_body_free_refusal() -> None:
    prohibited = "jane@example.com"
    usage = RetrievalUsage(
        requests=1,
        billable_units=2,
        configured_price=Money("1.25"),
        computed_cost=Money("2.50"),
        provider_reported_cost=Money("2.40"),
    )
    decision = AdmissionDecision(
        outcome=AdmissionOutcome.rejected,
        quarantines=(
            RetrievalQuarantineRecord(
                rule=QuarantineRule.email,
                location="sources[0].title",
                detail="prohibited email content: digest sha256:0123456789abcdef",
                detected_at=_NOW,
            ),
        ),
    )
    events: list[str] = []
    admission = AdmissionSentinel(events, decision=decision)
    provider_result = _provider_result().model_copy(update={"usage": usage})
    harness = _harness(result=provider_result, admission=admission)
    admission.events = harness.events
    with pytest.raises(RetrievalRefused) as excinfo:
        harness.service.run(_request())
    assert harness.events[-2:] == ["admit", "record:admission"]
    assert harness.recorder.decisions[0]["decision"] is decision
    assert harness.recorder.decisions[0]["usage"] is usage
    assert harness.recorder.decisions[0]["usage"].computed_cost == Money("2.50")
    assert harness.recorder.decisions[0]["usage"].provider_reported_cost == Money("2.40")
    rendered = f"{excinfo.value!s} {excinfo.value!r}"
    assert prohibited not in rendered
    assert _RAW_SECRET.decode() not in rendered


def test_admission_handoff_failure_is_outcome_unknown_with_ids_and_no_leak() -> None:
    events: list[str] = []
    recorder = RecordingRecorder(events, fail_admission=True)
    harness = _harness(recorder=recorder)
    harness.recorder.events = harness.events
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        harness.service.run(_request())
    _assert_known_ids_and_no_sensitive_body(excinfo.value)


@pytest.mark.parametrize(
    "role",
    [None, RetrievalArtifactRole.raw],
)
def test_admitted_content_requires_a_durable_admitted_artifact_reference(
    role: RetrievalArtifactRole | None,
) -> None:
    events: list[str] = []
    recorder = RecordingRecorder(events, admitted_reference_role=role)
    harness = _harness(recorder=recorder)
    harness.recorder.events = harness.events
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        harness.service.run(_request())
    _assert_known_ids_and_no_sensitive_body(excinfo.value)


def test_rejected_decision_cannot_return_an_admitted_reference_and_keeps_ids() -> None:
    decision = AdmissionDecision(
        outcome=AdmissionOutcome.rejected,
        quarantines=(
            RetrievalQuarantineRecord(
                rule=QuarantineRule.email,
                location="sources[0].title",
                detail="prohibited email content: digest sha256:0123456789abcdef",
                detected_at=_NOW,
            ),
        ),
    )
    events: list[str] = []
    recorder = RecordingRecorder(events, reference_for_rejected=True)
    harness = _harness(
        admission=AdmissionSentinel(events, decision=decision),
        recorder=recorder,
    )
    harness.recorder.events = harness.events
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        harness.service.run(_request())
    _assert_known_ids_and_no_sensitive_body(excinfo.value)


def test_invalid_admission_object_cannot_bypass_admitted_only_return() -> None:
    class BadAdmission:
        def admit(self, pre_admission: ProviderRetrievalResult) -> Any:
            return pre_admission

    harness = _harness(admission=BadAdmission())  # type: ignore[arg-type]
    with pytest.raises(RetrievalProtocolError, match="invalid decision") as excinfo:
        harness.service.run(_request())
    _assert_known_ids_and_no_sensitive_body(excinfo.value)
    assert not harness.recorder.decisions


def test_admission_exception_is_redacted_and_cannot_leak_provider_plaintext() -> None:
    class LeakingAdmission:
        def admit(self, pre_admission: ProviderRetrievalResult) -> AdmissionDecision:
            raise RuntimeError(f"{_API_SECRET} {_RAW_SECRET!r} jane@example.com")

    harness = _harness(admission=LeakingAdmission())
    with pytest.raises(RetrievalProtocolError) as excinfo:
        harness.service.run(_request())
    _assert_known_ids_and_no_sensitive_body(excinfo.value)
    assert not harness.recorder.decisions


def test_real_g1_sink_encrypts_service_capture_and_recorder_gets_receipt(
    tmp_path: Path,
) -> None:
    key = Fernet.generate_key()
    sink = RetrievalVaultSink(tmp_path / "retrieval-vault", key=key, now=lambda: _NOW)
    events: list[str] = []
    recorder = RecordingRecorder(events)
    admission = AdmissionSentinel(events)
    holder: dict[str, ScriptedProvider] = {}

    def factory(capture: RawCapturePort) -> ScriptedProvider:
        provider = ScriptedProvider(
            capture,
            events,
            payloads=(_payload(RawArtifactKind.final),),
        )
        holder["provider"] = provider
        return provider

    service = ConfiguredRetrievalService(
        call_id="call-g3-encrypted",
        provider_factory=factory,
        raw_sink=sink,
        admission=admission,
        recorder=recorder,
    )
    service.run(_request())
    artifacts = [path for path in tmp_path.rglob("*.enc") if path.is_file()]
    assert len(artifacts) == 1
    ciphertext = artifacts[0].read_bytes()
    assert _RAW_SECRET not in ciphertext
    assert recorder.raw[0][1] is RawArtifactKind.final
    assert recorder.raw[0][2].checksum == hashlib.sha256(ciphertext).hexdigest()


def test_recorder_protocol_is_runtime_checkable_and_receipt_order_is_stable() -> None:
    harness = _harness(
        payloads=(
            _payload(RawArtifactKind.create, b"create"),
            _payload(RawArtifactKind.error, b"poll"),
            _payload(RawArtifactKind.final, b"final"),
        )
    )
    assert isinstance(harness.recorder, RetrievalExecutionRecorder)
    harness.service.run(_request())
    assert [(call, kind.value) for call, kind, _ in harness.recorder.raw] == [
        ("call-g3-1", "create"),
        ("call-g3-1", "error"),
        ("call-g3-1", "final"),
    ]
    assert harness.recorder.decisions[0]["provider_run_id"] == "run-safe-1"
    assert harness.recorder.decisions[0]["provider_request_id"] == "request-safe-1"
