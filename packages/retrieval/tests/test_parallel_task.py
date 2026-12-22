"""Parallel Task adapter tests (issue #465, slice A2).

All scenarios run against recorded fixtures via injected transports, clocks, and
sleepers — no live calls anywhere in this suite. Required coverage (slice prompt):
create 202/queued; queued->running->completed; cancelling->cancelled; failed;
action-required; unknown status; malformed create/status/result payloads; missing
run ID; all tier mappings; structured schema shape; no domain policy; unsupported
after-date refusal before dispatch; basis citation fidelity; missing/unknown
confidence; usage and configured pricing; timeout retains run ID; ambiguous create
is not retried; secret-safe errors; raw create/final/error material; no Search
endpoint calls.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import SecretStr

from mip_contracts.errors import ConfigError
from mip_contracts.ids import Money
from mip_contracts.retrieval import (
    BillingUnitKind,
    DateBasis,
    RetrievalBillingUnit,
    RetrievalCancelled,
    RetrievalConfidence,
    RetrievalMode,
    RetrievalModeCapabilities,
    RetrievalOutcomeUnknown,
    RetrievalPreDispatchFailure,
    RetrievalPricingEntry,
    RetrievalPricingTable,
    RetrievalProtocolError,
    RetrievalProviderCapabilities,
    RetrievalProviderFailed,
    RetrievalRefused,
    RetrievalRequest,
    RetrievalTier,
    RetrievalTimeout,
    RetrievalUsage,
    SourcePolicy,
    VendorProduct,
    canonical_schema_checksum,
)
from mip_retrieval.providers.parallel_task import (
    PROVIDER_NAME,
    ParallelTaskProvider,
    TransportResponse,
    parallel_task_capabilities,
)

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "parallel_task"


def _fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def _fixture_json(name: str) -> dict:
    return json.loads(_fixture(name))


# ---------------------------------------------------------------------------
# Injected fakes
# ---------------------------------------------------------------------------


@dataclass
class RecordedTransport:
    """Scripted transport: pops one canned response per request, records calls."""

    responses: list[TransportResponse]
    calls: list[dict] = field(default_factory=list)
    error_on_call: int | None = None

    def request(self, method, url, *, headers, json_body=None, timeout_seconds=None):
        if self.error_on_call is not None and len(self.calls) == self.error_on_call - 1:
            raise ConnectionError("injected transport outage")
        self.calls.append({"method": method, "url": url, "json_body": json_body})
        return self.responses.pop(0)

    def urls(self) -> list[str]:
        return [call["url"] for call in self.calls]


@dataclass
class FakeClock:
    """Returns scripted moments in order, holding the last one forever."""

    moments: list[datetime]

    def now(self) -> datetime:
        if len(self.moments) > 1:
            return self.moments.pop(0)
        return self.moments[0]


@dataclass
class FakeSleeper:
    sleeps: list[float] = field(default_factory=list)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


# ---------------------------------------------------------------------------
# Shared builders
# ---------------------------------------------------------------------------

_RUN_ID = "trun_b8427c94ceeda47f2103fba51866fecc"
_CREATE_QUEUED = "create_202_queued.json"
_RUNNING = "status_running.json"
_COMPLETED = "status_completed.json"
_RESULT_JSON = "result_completed_json.json"
_BASE = datetime(2026, 8, 30, 14, 21, 48, tzinfo=UTC)


def _pricing_row(tier: RetrievalTier, unit_price: str = "0.010") -> RetrievalPricingEntry:
    return RetrievalPricingEntry(
        provider=PROVIDER_NAME,
        mode=RetrievalMode.research,
        tier=tier,
        unit_price=Money(unit_price),
        billing_unit=RetrievalBillingUnit(
            kind=BillingUnitKind.requests, name="task runs", per_unit_count=Decimal(1)
        ),
    )


def _pricing_table(*rows: RetrievalPricingEntry) -> RetrievalPricingTable:
    return RetrievalPricingTable(
        pricing_version="a2-test-pricing-v1",
        effective_at=_BASE,
        rows=tuple(rows),
    )


def _task_pricing() -> RetrievalPricingTable:
    return _pricing_table(
        _pricing_row(RetrievalTier.cheap),
        _pricing_row(RetrievalTier.standard),
        _pricing_row(RetrievalTier.deep),
    )


def _request(**overrides) -> RetrievalRequest:
    values: dict = {
        "objective": "Find the current district role and employer for Jane Doe.",
        "queries": ("Jane Doe Example School District", "Jane Doe Alderbrook"),
        "mode": RetrievalMode.research,
        "tier": RetrievalTier.standard,
        "idempotency_key": "call-123",
        "timeout_seconds": 600.0,
    }
    values.update(overrides)
    return RetrievalRequest(**values)


def _provider(
    transport: RecordedTransport,
    *,
    clock: FakeClock | None = None,
    sleeper: FakeSleeper | None = None,
    pricing: RetrievalPricingTable | None = None,
    raw_capture=None,
    max_retry_attempts: int = 0,
    retry_backoff_seconds: float = 1.0,
) -> ParallelTaskProvider:
    return ParallelTaskProvider(
        parallel_task_capabilities(),
        transport,
        api_key=SecretStr("sk-test-never-log"),
        pricing=pricing if pricing is not None else _task_pricing(),
        clock=clock or FakeClock(moments=[_BASE]),
        sleeper=sleeper or FakeSleeper(),
        raw_capture=raw_capture,
        max_retry_attempts=max_retry_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
    )


def _happy_transport() -> RecordedTransport:
    """create(202 queued) -> status(running) -> status(completed) -> result."""
    return RecordedTransport(
        responses=[
            TransportResponse(202, _fixture(_CREATE_QUEUED)),
            TransportResponse(200, _fixture(_RUNNING)),
            TransportResponse(200, _fixture(_COMPLETED)),
            TransportResponse(200, _fixture(_RESULT_JSON)),
        ]
    )


def _create_only_transport() -> RecordedTransport:
    """A 202 create followed by an expired clock: create verified, no polling."""
    return RecordedTransport(responses=[TransportResponse(202, _fixture(_CREATE_QUEUED))])


def _expired_clock() -> FakeClock:
    return FakeClock(moments=[_BASE, _BASE, _BASE + timedelta(seconds=600)])


def _run(provider: ParallelTaskProvider, request=None):
    return provider.retrieve(request if request is not None else _request())


# ---------------------------------------------------------------------------
# Create behavior
# ---------------------------------------------------------------------------


class TestCreate:
    def test_create_202_queued_run_id_preserved_immediately(self):
        transport = _create_only_transport()
        provider = _provider(transport, clock=_expired_clock())
        with pytest.raises(RetrievalTimeout):
            _run(provider)
        assert provider.last_provider_run_id == _RUN_ID

    def test_create_payload_shape(self):
        transport = _create_only_transport()
        provider = _provider(transport, clock=_expired_clock())
        with pytest.raises(RetrievalTimeout):
            _run(provider)

        create = transport.calls[0]
        assert create["method"] == "POST"
        assert create["url"] == "https://api.parallel.ai/v1/tasks/runs"
        body = create["json_body"]
        assert body["processor"] == "base"
        assert body["input"] == {
            "objective": "Find the current district role and employer for Jane Doe.",
            "queries": ["Jane Doe Example School District", "Jane Doe Alderbrook"],
        }
        # Correlation rides the documented metadata field; nothing else does.
        assert body["metadata"] == {"idempotency_key": "call-123"}
        # No source policy and no after_date may ever be sent.
        assert "source_policy" not in body
        assert "after_date" not in json.dumps(body)

    def test_structured_schema_shape_sent_only_when_supplied(self):
        schema = {
            "type": "object",
            "properties": {"full_name": {"type": "string"}},
            "required": ["full_name"],
        }
        transport = _create_only_transport()
        provider = _provider(transport, clock=_expired_clock())
        checksum = canonical_schema_checksum(schema)
        with pytest.raises(RetrievalTimeout):
            _run(
                provider,
                _request(
                    output_schema=schema,
                    schema_id="person-v1",
                    schema_version="1.0.0",
                    schema_checksum=checksum,
                ),
            )
        body = transport.calls[0]["json_body"]
        assert body["task_spec"] == {"output_schema": {"type": "json", "json_schema": schema}}
        # Local schema bookkeeping never leaks into the provider payload.
        raw = json.dumps(body)
        assert "schema_id" not in raw
        assert "schema_checksum" not in raw
        assert "schema_version" not in raw

    def test_no_schema_sent_when_not_supplied(self):
        transport = _create_only_transport()
        provider = _provider(transport, clock=_expired_clock())
        with pytest.raises(RetrievalTimeout):
            _run(provider)
        assert "task_spec" not in transport.calls[0]["json_body"]

    @pytest.mark.parametrize(
        ("tier", "processor"),
        [
            (RetrievalTier.cheap, "lite"),
            (RetrievalTier.standard, "base"),
            (RetrievalTier.deep, "pro"),
        ],
    )
    def test_all_tier_mappings(self, tier, processor):
        transport = _create_only_transport()
        provider = _provider(transport, clock=_expired_clock())
        with pytest.raises(RetrievalTimeout):
            _run(provider, _request(tier=tier))
        assert transport.calls[0]["json_body"]["processor"] == processor


# ---------------------------------------------------------------------------
# Pre-dispatch refusals
# ---------------------------------------------------------------------------


class TestPreDispatch:
    def test_unsupported_after_date_refused_before_dispatch(self):
        transport = RecordedTransport(responses=[])
        provider = _provider(transport)
        request = _request(source_policy=SourcePolicy(after_date=_BASE.date()))
        with pytest.raises(RetrievalPreDispatchFailure):
            _run(provider, request)
        assert transport.calls == []  # zero network use

    def test_missing_pricing_row_fails_closed_before_dispatch(self):
        transport = RecordedTransport(responses=[])
        provider = _provider(transport, pricing=_pricing_table(_pricing_row(RetrievalTier.cheap)))
        with pytest.raises(RetrievalPreDispatchFailure):
            _run(provider, _request(tier=RetrievalTier.deep))
        assert transport.calls == []

    def test_wrong_mode_refused(self):
        transport = RecordedTransport(responses=[])
        provider = _provider(transport)
        with pytest.raises(RetrievalPreDispatchFailure):
            _run(provider, _request(mode=RetrievalMode.search))
        assert transport.calls == []

    def test_unmapped_tier_refused(self):
        narrowed_modes = {
            RetrievalMode.research: RetrievalModeCapabilities(
                tier_products={
                    RetrievalTier.cheap: VendorProduct(name="lite"),
                    RetrievalTier.standard: VendorProduct(name="base"),
                },
                supports_after_date=False,
                per_field_citations=True,
                returns_publish_dates=False,
                supports_structured_output=True,
            )
        }
        transport = RecordedTransport(responses=[])
        provider = ParallelTaskProvider(
            RetrievalProviderCapabilities(provider=PROVIDER_NAME, modes=narrowed_modes),
            transport,
            api_key=SecretStr("sk-test"),
            pricing=_task_pricing(),
            clock=FakeClock(moments=[_BASE]),
            sleeper=FakeSleeper(),
        )
        with pytest.raises(RetrievalPreDispatchFailure):
            _run(provider, _request(tier=RetrievalTier.deep))
        assert transport.calls == []


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


class TestLifecycle:
    def test_queued_running_completed_maps_result(self):
        transport = _happy_transport()
        sleeper = FakeSleeper()
        provider = _provider(transport, sleeper=sleeper)
        result = _run(provider)

        assert result.provider_name == PROVIDER_NAME
        assert result.status == "completed"
        assert result.mode is RetrievalMode.research
        assert result.tier is RetrievalTier.standard
        assert result.provider_run_id == _RUN_ID
        # create -> status -> status -> result on the documented endpoints.
        assert [call["url"].rsplit("/", 1)[-1] for call in transport.calls] == [
            "runs",
            _RUN_ID,
            _RUN_ID,
            "result",
        ]
        # Each nonterminal snapshot slept the configured interval, never past it.
        assert sleeper.sleeps == [15.0, 15.0]

    def test_polling_is_bounded_by_effective_deadline(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
            ]
        )
        provider = _provider(
            transport,
            clock=FakeClock(
                moments=[_BASE, _BASE, _BASE, _BASE, _BASE, _BASE + timedelta(seconds=301)]
            ),
        )
        with pytest.raises(RetrievalTimeout) as excinfo:
            _run(provider, _request(timeout_seconds=300.0))
        assert excinfo.value.provider_run_id == _RUN_ID
        # One bounded poll happened before the deadline; no runaway loop.
        assert len(transport.calls) == 2

    def test_cancelling_is_nonterminal_then_cancelled(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture("status_cancelling.json")),
                TransportResponse(200, _fixture("status_cancelled.json")),
            ]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalCancelled) as excinfo:
            _run(provider)
        assert excinfo.value.provider_run_id == _RUN_ID
        # cancelling is nonterminal: it polled again instead of terminating early.
        assert len(transport.calls) == 3

    def test_failed_maps_to_provider_failed(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture("status_failed.json")),
            ]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalProviderFailed) as excinfo:
            _run(provider)
        assert "run status is failed" in str(excinfo.value)
        assert "invalid input format" not in str(excinfo.value)
        assert excinfo.value.provider_run_id == _RUN_ID

    def test_action_required_maps_to_refused(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture("status_action_required.json")),
            ]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalRefused) as excinfo:
            _run(provider)
        assert excinfo.value.provider_run_id == _RUN_ID

    def test_unknown_status_maps_to_protocol_error(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture("status_undocumented.json")),
            ]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalProtocolError):
            _run(provider)

    def test_missing_run_id_is_protocol_error_and_never_polls(self):
        transport = RecordedTransport(
            responses=[TransportResponse(202, _fixture("malformed_create_missing_fields.json"))]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalProtocolError):
            _run(provider)
        assert provider.last_provider_run_id is None
        assert len(transport.calls) == 1  # create only; no polling without an ID


# ---------------------------------------------------------------------------
# Malformed payloads
# ---------------------------------------------------------------------------


class TestMalformedPayloads:
    def test_create_body_not_json(self):
        transport = RecordedTransport(responses=[TransportResponse(202, b"not json at all")])
        provider = _provider(transport)
        with pytest.raises(RetrievalProtocolError):
            _run(provider)

    def test_create_body_not_an_object(self):
        transport = RecordedTransport(responses=[TransportResponse(202, b"[1, 2]")])
        provider = _provider(transport)
        with pytest.raises(RetrievalProtocolError):
            _run(provider)

    def test_status_body_not_json(self):
        captured = []
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, b"<html>gateway error</html>"),
            ]
        )
        provider = _provider(transport, raw_capture=captured.append)
        with pytest.raises(RetrievalProtocolError) as excinfo:
            _run(provider)
        assert "status response" in str(excinfo.value)
        assert [capture.kind.value for capture in captured] == ["create", "error"]

    def test_status_run_id_must_match_created_run(self):
        captured = []
        status = _fixture_json(_RUNNING)
        status["run_id"] = "trun_different"
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, json.dumps(status).encode("utf-8")),
            ]
        )
        provider = _provider(transport, raw_capture=captured.append)
        with pytest.raises(RetrievalProtocolError, match="run_id does not match request"):
            _run(provider)
        assert [capture.kind.value for capture in captured] == ["create", "error"]

    def test_status_missing_status_is_captured_before_protocol_error(self):
        captured = []
        status = _fixture_json(_RUNNING)
        del status["status"]
        raw_status = json.dumps(status).encode("utf-8")
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, raw_status),
            ]
        )
        provider = _provider(transport, raw_capture=captured.append)
        with pytest.raises(RetrievalProtocolError, match="status is missing"):
            _run(provider)
        assert [capture.kind.value for capture in captured] == ["create", "error"]
        assert captured[-1].body == raw_status

    def test_result_citation_missing_url(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, _fixture("malformed_result_citation_missing_url.json")),
            ]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalProtocolError):
            _run(provider)

    def test_result_basis_missing_reasoning(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, _fixture("malformed_result_basis_missing_reasoning.json")),
            ]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalProtocolError):
            _run(provider)

    def test_result_run_status_not_completed(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, _fixture("malformed_result_status_not_completed.json")),
            ]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalProtocolError):
            _run(provider)

    def test_result_run_id_must_match_created_run_and_raw_is_captured_first(self):
        captured = []
        result = _fixture_json(_RESULT_JSON)
        result["run"]["run_id"] = "trun_different"
        raw_result = json.dumps(result).encode("utf-8")
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, raw_result),
            ]
        )
        provider = _provider(transport, raw_capture=captured.append)
        with pytest.raises(RetrievalProtocolError, match="run_id does not match request"):
            _run(provider)
        assert [capture.kind.value for capture in captured] == [
            "create",
            "error",
            "error",
            "final",
        ]
        assert captured[-1].body == raw_result

    @pytest.mark.parametrize("field,value", [("title", 42), ("excerpts", ["valid", 42])])
    def test_citation_text_fields_do_not_coerce_invalid_types(self, field, value):
        result = _fixture_json(_RESULT_JSON)
        result["output"]["basis"][0]["citations"][0][field] = value
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, json.dumps(result).encode("utf-8")),
            ]
        )
        with pytest.raises(RetrievalProtocolError):
            _run(_provider(transport))

    @pytest.mark.parametrize("value", ["", {}, False, 0])
    def test_falsey_malformed_citations_are_not_silently_coerced(self, value):
        result = _fixture_json(_RESULT_JSON)
        result["output"]["basis"][0]["citations"] = value
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, json.dumps(result).encode("utf-8")),
            ]
        )
        with pytest.raises(RetrievalProtocolError, match="citations"):
            _run(_provider(transport))

    @pytest.mark.parametrize("value", ["", {}, False, 0])
    def test_falsey_malformed_excerpts_are_not_silently_coerced(self, value):
        result = _fixture_json(_RESULT_JSON)
        result["output"]["basis"][0]["citations"][0]["excerpts"] = value
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, json.dumps(result).encode("utf-8")),
            ]
        )
        with pytest.raises(RetrievalProtocolError, match="excerpts"):
            _run(_provider(transport))


# ---------------------------------------------------------------------------
# Result mapping
# ---------------------------------------------------------------------------


class TestResultMapping:
    def test_basis_citation_fidelity(self):
        result = _run(_provider(_happy_transport()))
        by_field = {f.field_path: f for f in result.findings}
        assert set(by_field) == {
            "full_name",
            "current_employer",
            "past_roles",
            "past_roles.0",
        }

        full_name = by_field["full_name"]
        assert full_name.confidence is RetrievalConfidence.high
        assert full_name.reasoning.startswith("Name matched")
        assert len(full_name.citations) == 1
        citation = full_name.citations[0]
        assert citation.url == "https://example.com/people/jane-doe"
        assert citation.title == "Jane Doe — staff directory"
        assert citation.excerpts == ("Jane Alexandra Doe serves as District Data Coordinator.",)
        assert citation.date_basis is DateBasis.undated
        assert citation.published_at is None

        # Deduped sources: the minutes URL appears once despite two basis entries.
        source_urls = [source.url for source in result.sources]
        assert len(source_urls) == len(set(source_urls))
        assert "https://example.org/minutes/2026" in source_urls

    def test_null_and_missing_confidence_map_to_unknown_or_documented(self):
        result = _run(_provider(_happy_transport()))
        by_field = {f.field_path: f for f in result.findings}
        # confidence: null on the element entry -> safe unknown
        assert by_field["past_roles.0"].confidence is RetrievalConfidence.unknown
        # confidence key absent entirely -> safe unknown
        assert by_field["past_roles"].confidence is RetrievalConfidence.unknown

    def test_unrecognized_confidence_maps_to_unknown(self):
        fixture = _fixture_json(_RESULT_JSON)
        fixture["output"]["basis"][0]["confidence"] = "extremely-certain"
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, json.dumps(fixture).encode("utf-8")),
            ]
        )
        result = _run(_provider(transport))
        assert result.findings[0].confidence is RetrievalConfidence.unknown

    def test_structured_output_mapped_losslessly(self):
        result = _run(_provider(_happy_transport()))
        assert result.structured_output == {
            "full_name": "Jane Alexandra Doe",
            "current_employer": "Northgate Rowing Club",
            "past_roles": [
                {"organization": "Example School District", "title": "District Data Coordinator"}
            ],
        }

    def test_text_output_mapped_with_single_basis_entry(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
                TransportResponse(200, _fixture(_COMPLETED)),
                TransportResponse(200, _fixture("result_completed_text.json")),
            ]
        )
        result = _run(_provider(transport))
        assert result.structured_output == {
            "output": "Jane Doe is the District Data Coordinator at Example School District."
        }
        assert len(result.findings) == 1
        assert result.findings[0].field_path == "output"
        assert result.findings[0].confidence is RetrievalConfidence.medium


# ---------------------------------------------------------------------------
# Usage and pricing
# ---------------------------------------------------------------------------


class TestUsageAndPricing:
    def test_usage_computed_from_configured_pricing(self):
        result = _run(_provider(_happy_transport()))
        usage: RetrievalUsage = result.usage
        assert usage.requests == 1
        assert usage.billable_units == 1
        assert usage.configured_price == Money("0.010")
        assert usage.computed_cost == Money("0.010")
        assert usage.provider_reported_cost is None

    def test_pricing_snapshot_version_pinned(self):
        pricing = _task_pricing()
        result = _run(_provider(_happy_transport(), pricing=pricing))
        assert result.usage.computed_cost == pricing.rows[1].unit_price

    def test_per_unit_count_fractional_price_scales(self):
        row = RetrievalPricingEntry(
            provider=PROVIDER_NAME,
            mode=RetrievalMode.research,
            tier=RetrievalTier.standard,
            unit_price=Money("10.00"),
            billing_unit=RetrievalBillingUnit(
                kind=BillingUnitKind.requests,
                name="task runs",
                per_unit_count=Decimal("0.5"),
            ),
        )
        result = _run(
            _provider(_happy_transport(), pricing=_pricing_table(row)),
            _request(tier=RetrievalTier.standard),
        )
        assert result.usage.billable_units == 2
        assert result.usage.computed_cost == Money("20.00")

    def test_per_thousand_pricing_never_rounds_one_request_to_zero_cost(self):
        row = RetrievalPricingEntry(
            provider=PROVIDER_NAME,
            mode=RetrievalMode.research,
            tier=RetrievalTier.standard,
            unit_price=Money("10.00"),
            billing_unit=RetrievalBillingUnit(
                kind=BillingUnitKind.requests,
                name="task runs",
                per_unit_count=Decimal("1000"),
            ),
        )
        result = _run(_provider(_happy_transport(), pricing=_pricing_table(row)))
        assert result.usage.billable_units == 1
        assert result.usage.computed_cost == Money("10.00")


# ---------------------------------------------------------------------------
# Ambiguity, timeout, retry discipline
# ---------------------------------------------------------------------------


class TestAmbiguityAndRetry:
    def test_reused_provider_clears_stale_run_id_before_ambiguous_create(self):
        transport = _happy_transport()
        provider = _provider(transport)
        assert _run(provider).provider_run_id == _RUN_ID
        transport.error_on_call = len(transport.calls) + 1
        with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
            _run(provider)
        assert excinfo.value.provider_run_id is None
        assert provider.last_provider_run_id is None

    def test_transport_outage_on_create_is_outcome_unknown_and_not_retried(self):
        transport = RecordedTransport(responses=[], error_on_call=1)
        provider = _provider(transport)
        with pytest.raises(RetrievalOutcomeUnknown):
            _run(provider)
        # One attempt only: an ambiguous create is never blindly retried.
        assert transport.calls == []

    def test_create_5xx_is_outcome_unknown_and_not_retried(self):
        transport = RecordedTransport(
            responses=[TransportResponse(503, _fixture("error_401_unauthorized.json"))]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
            _run(provider)
        assert "503" in str(excinfo.value)
        assert len(transport.calls) == 1

    def test_provider_rejections_are_refusals_after_one_dispatch(self):
        for code in (401, 402, 403, 422, 429):
            transport = RecordedTransport(
                responses=[TransportResponse(code, _fixture("error_401_unauthorized.json"))]
            )
            provider = _provider(transport)
            with pytest.raises(RetrievalRefused):
                _run(provider)
            assert len(transport.calls) == 1

    def test_timeout_retains_run_id(self):
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture(_RUNNING)),
            ]
        )
        provider = _provider(
            transport,
            clock=FakeClock(moments=[_BASE, _BASE, _BASE + timedelta(seconds=1200)]),
        )
        with pytest.raises(RetrievalTimeout) as excinfo:
            _run(provider)
        assert excinfo.value.provider_run_id == _RUN_ID
        assert provider.last_provider_run_id == _RUN_ID


# ---------------------------------------------------------------------------
# Secrets and raw material
# ---------------------------------------------------------------------------


class TestSecretSafetyAndRawMaterial:
    def test_errors_never_carry_key_or_headers(self):
        transport = RecordedTransport(
            responses=[TransportResponse(401, _fixture("error_401_unauthorized.json"))]
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalRefused) as excinfo:
            _run(provider)
        rendered = repr(excinfo.value) + str(excinfo.value) + repr(excinfo.value.args)
        assert "sk-test-never-log" not in rendered
        assert "x-api-key" not in rendered

    def test_error_material_from_error_paths_is_captured(self):
        captured = []
        transport = RecordedTransport(
            responses=[TransportResponse(401, _fixture("error_401_unauthorized.json"))]
        )
        provider = _provider(transport, raw_capture=captured.append)
        with pytest.raises(RetrievalRefused):
            _run(provider)
        assert [capture.kind.value for capture in captured] == ["error"]
        body = json.loads(captured[0].body.decode("utf-8"))
        assert body["error"]["message"].startswith("Unauthorized")

    def test_raw_create_final_material_preserved(self):
        captured = []
        transport = _happy_transport()
        provider = _provider(transport, raw_capture=captured.append)
        _run(provider)
        assert [capture.kind.value for capture in captured] == [
            "create",
            "error",
            "error",
            "final",
        ]
        # Bodies are the exact recorded fixture bytes, verbatim.
        assert captured[0].body == _fixture(_CREATE_QUEUED)
        assert captured[-1].body == _fixture(_RESULT_JSON)
        assert captured[0].envelope == "parallel-task/v1 /v1/tasks/runs"
        assert captured[-1].media_type == "application/json"

    def test_raw_error_material_on_terminal_failed_status(self):
        captured = []
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, _fixture("status_failed.json")),
            ]
        )
        provider = _provider(transport, raw_capture=captured.append)
        with pytest.raises(RetrievalProviderFailed):
            _run(provider)
        assert [capture.kind.value for capture in captured] == ["create", "error"]
        assert json.loads(captured[1].body.decode("utf-8"))["status"] == "failed"

    def test_provider_controlled_error_text_never_enters_exception(self):
        captured = []
        secret = "sk-test-never-log"
        failed = _fixture_json("status_failed.json")
        failed["error"] = {
            "message": f"provider echoed {secret}",
            "ref_id": secret,
            "detail": {"unsafe": secret},
        }
        transport = RecordedTransport(
            responses=[
                TransportResponse(202, _fixture(_CREATE_QUEUED)),
                TransportResponse(200, json.dumps(failed).encode("utf-8")),
            ]
        )
        provider = _provider(transport, raw_capture=captured.append)
        with pytest.raises(RetrievalProviderFailed) as excinfo:
            _run(provider)
        message = str(excinfo.value)
        assert message == "parallel failed: run status is failed"
        assert secret not in repr(excinfo.value.args)
        assert secret in captured[-1].body.decode("utf-8")


# ---------------------------------------------------------------------------
# Endpoint discipline
# ---------------------------------------------------------------------------


class TestEndpointDiscipline:
    def test_no_search_endpoint_calls_ever(self):
        transport = _happy_transport()
        provider = _provider(transport)
        _run(provider)
        assert all("/v1/search" not in url for url in transport.urls())

    def test_transport_outage_during_poll_carries_run_id(self):
        transport = RecordedTransport(
            responses=[TransportResponse(202, _fixture(_CREATE_QUEUED))],
            error_on_call=2,
        )
        provider = _provider(transport)
        with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
            _run(provider)
        assert excinfo.value.provider_run_id == _RUN_ID


# ---------------------------------------------------------------------------
# Capability declaration and construction
# ---------------------------------------------------------------------------


class TestCapabilitiesAndConstruction:
    def test_capability_declaration_matches_tier_map(self):
        caps = parallel_task_capabilities()
        assert caps.provider == PROVIDER_NAME
        research = caps.modes[RetrievalMode.research]
        assert set(research.tier_products) == {
            RetrievalTier.cheap,
            RetrievalTier.standard,
            RetrievalTier.deep,
        }
        assert [research.tier_products[t].name for t in research.tier_products] == [
            "lite",
            "base",
            "pro",
        ]
        assert research.supports_after_date is False
        assert research.per_field_citations is True
        assert research.returns_publish_dates is False
        assert research.supports_structured_output is True

    def test_capabilities_without_research_mode_rejected(self):
        search_only = RetrievalProviderCapabilities(
            provider=PROVIDER_NAME,
            modes={
                RetrievalMode.search: RetrievalModeCapabilities(
                    tier_products={RetrievalTier.standard: VendorProduct(name="x")},
                    supports_after_date=False,
                    per_field_citations=False,
                    returns_publish_dates=False,
                    supports_structured_output=False,
                )
            },
        )
        with pytest.raises(ConfigError):
            ParallelTaskProvider(
                search_only,
                RecordedTransport(responses=[]),
                api_key=SecretStr("sk-test"),
                pricing=_task_pricing(),
                clock=FakeClock(moments=[_BASE]),
                sleeper=FakeSleeper(),
            )

    def test_provider_satisfies_retrieval_provider_protocol_shape(self):
        provider = _provider(RecordedTransport(responses=[]))
        assert provider.name == PROVIDER_NAME
        assert callable(provider.retrieve)

    def test_citation_url_with_whitespace_is_safely_encoded(self):
        from mip_retrieval.providers.parallel_task import _map_citation

        raw = {
            "url": "http://example.com/search?query=John Doe&filter=Registered Nurse",
            "title": "Example Search",
            "excerpts": ["excerpt text"],
        }
        source = _map_citation(raw, "test citation")
        assert source.url == "http://example.com/search?query=John%20Doe&filter=Registered%20Nurse"
