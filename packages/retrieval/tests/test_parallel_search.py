"""Focused tests for the Parallel Search adapter (issue #465, slice A1).

All traffic runs through ``httpx.MockTransport`` — no live network, no real
key. Response fixtures mirror the shapes documented in the vendor API
reference (search_id/session_id/results/warnings/usage, the 422 error
envelope) as verified on 2026-08-30; see the PR description for URLs.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from mip_contracts.errors import ConfigError
from mip_contracts.retrieval import (
    BillingUnitKind,
    DateBasis,
    ProviderRetrievalResult,
    RawArtifactKind,
    RawArtifactPayload,
    RetrievalBillingUnit,
    RetrievalMode,
    RetrievalOutcomeUnknown,
    RetrievalPreDispatchFailure,
    RetrievalPricingEntry,
    RetrievalPricingTable,
    RetrievalProtocolError,
    RetrievalProvider,
    RetrievalProviderFailed,
    RetrievalRefused,
    RetrievalRequest,
    RetrievalTier,
    RetrievalTimeout,
    RetrievedSource,
    canonical_schema_checksum,
)
from mip_retrieval.providers.parallel_search import (
    PARALLEL_SEARCH_PATH,
    TIER_TO_SEARCH_MODE,
    ParallelSearchProvider,
)

# --------------------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------------------

_API_KEY = SecretStr("sk-test-parallel-key-NOT-REAL-1234")
_SEARCH_ID = "search_6fd056e976b34e69b17d5db512ae027e"
_SESSION_ID = "session_db78d923b6bb17a256a61cb7e175e1a2"


def _pricing_table(*, unit_price: str = "0.001") -> RetrievalPricingTable:
    """A versioned pricing table fixture; prices are config, never adapter data."""
    unit = RetrievalBillingUnit(kind=BillingUnitKind.requests, name="search_request")
    rows = tuple(
        RetrievalPricingEntry(
            provider="parallel",
            mode=RetrievalMode.search,
            tier=tier,
            unit_price=Decimal(unit_price),
            billing_unit=unit,
        )
        for tier in (RetrievalTier.cheap, RetrievalTier.standard, RetrievalTier.deep)
    )
    return RetrievalPricingTable(
        pricing_version="2026-08-30",
        effective_at=date(2026, 8, 30),
        rows=rows,
    )


class _Recorder:
    """MockTransport handler that records calls and asserts the Search endpoint."""

    def __init__(self, responder) -> None:
        self._responder = responder
        self.calls: list[tuple[str, str]] = []
        self.headers: list[dict[str, str]] = []
        self.bodies: list[dict[str, object]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        self.headers.append({k: v for k, v in request.headers.items()})
        self.bodies.append(json.loads(request.content.decode("utf-8")))
        assert path == PARALLEL_SEARCH_PATH, f"unexpected endpoint called: {path}"
        return self._responder(request)


def _success_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "search_id": _SEARCH_ID,
        "session_id": _SESSION_ID,
        "results": [
            {
                "url": "https://www.example.com/page-1",
                "title": "Sample webpage title",
                "publish_date": "2024-01-15",
                "excerpts": ["Sample excerpt 1", "Sample excerpt 2"],
            },
            {
                "url": "https://www.example.com/page-2",
                "title": "Undated page",
                "publish_date": None,
                "excerpts": [],
            },
        ],
        "warnings": [{"type": "input_validation_warning", "message": "a query was too short"}],
        "usage": [{"name": "sku_search_additional_results", "count": 2}],
    }
    body.update(overrides)
    return body


def _provider(
    responder,
    *,
    pricing_table: RetrievalPricingTable | None = None,
    raw_capture=None,
) -> tuple[ParallelSearchProvider, _Recorder]:
    recorder = _Recorder(responder)
    provider = ParallelSearchProvider(
        _API_KEY,
        pricing_table=pricing_table or _pricing_table(),
        transport=httpx.MockTransport(recorder),
        raw_capture=raw_capture,
    )
    return provider, recorder


def _request(**overrides: object) -> RetrievalRequest:
    fields: dict[str, object] = {
        "objective": "Find recent announcements about the subject.",
        "queries": ("subject announcements", "subject news"),
        "mode": RetrievalMode.search,
        "tier": RetrievalTier.standard,
        "idempotency_key": "stable-request-key-1",
    }
    fields.update(overrides)
    return RetrievalRequest(**fields)  # type: ignore[arg-type]


def _ok(body: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json=body)


# --------------------------------------------------------------------------------------
# Protocol conformance
# --------------------------------------------------------------------------------------


def test_provider_satisfies_retrieval_provider_protocol() -> None:
    provider, _ = _provider(lambda request: _ok(_success_body()))
    assert isinstance(provider, RetrievalProvider)
    assert provider.name == "parallel"


def test_capabilities_declare_search_only_with_settled_tier_mapping() -> None:
    provider, _ = _provider(lambda request: _ok(_success_body()))
    caps = provider.capabilities
    assert caps.provider == "parallel"
    assert set(caps.modes) == {RetrievalMode.search}
    search = caps.modes[RetrievalMode.search]
    assert search.tier_products[RetrievalTier.cheap].name == "turbo"
    assert search.tier_products[RetrievalTier.standard].name == "turbo"
    assert search.tier_products[RetrievalTier.deep].name == "advanced"
    assert search.supports_after_date is True
    assert search.returns_publish_dates is True
    assert search.per_field_citations is False
    assert search.supports_structured_output is False


# --------------------------------------------------------------------------------------
# Request construction
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tier", "expected_mode"),
    [
        (RetrievalTier.cheap, "turbo"),
        (RetrievalTier.standard, "turbo"),
        (RetrievalTier.deep, "advanced"),
    ],
)
def test_all_three_tier_mappings(tier: RetrievalTier, expected_mode: str) -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    provider.retrieve(_request(tier=tier))
    assert recorder.bodies[0]["mode"] == expected_mode
    assert TIER_TO_SEARCH_MODE[tier] == expected_mode


def test_objective_and_all_queries_bundled_in_one_request() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    provider.retrieve(_request())
    body = recorder.bodies[0]
    assert body["objective"] == "Find recent announcements about the subject."
    assert body["search_queries"] == ["subject announcements", "subject news"]
    assert recorder.calls == [("POST", PARALLEL_SEARCH_PATH)]


def test_after_date_sent_in_documented_source_policy_location() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    provider.retrieve(_request(source_policy={"after_date": date(2024, 1, 1)}))
    advanced = recorder.bodies[0]["advanced_settings"]
    assert advanced["source_policy"] == {"after_date": "2024-01-01"}


def test_max_results_sent_in_advanced_settings() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    provider.retrieve(_request(max_results=5))
    assert recorder.bodies[0]["advanced_settings"]["max_results"] == 5


def test_no_advanced_settings_block_without_policy_or_limit() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    provider.retrieve(_request())
    assert "advanced_settings" not in recorder.bodies[0]


def test_total_absence_of_domain_policy_keys() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    provider.retrieve(_request(source_policy={"after_date": date(2024, 6, 1)}))
    raw = json.dumps(recorder.bodies[0])
    for forbidden in ("include_domains", "exclude_domains", "blocked_domains", "allowed_domains"):
        assert forbidden not in raw


def test_x_api_key_auth_and_no_bearer_header() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    provider.retrieve(_request())
    headers = recorder.headers[0]
    assert headers["x-api-key"] == _API_KEY.get_secret_value()
    assert "authorization" not in {k.lower() for k in headers}


# --------------------------------------------------------------------------------------
# Pre-dispatch refusals (no network)
# --------------------------------------------------------------------------------------


def test_research_mode_refused_before_dispatch() -> None:
    calls: list[tuple[str, str]] = []

    def responder(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return _ok(_success_body())

    provider, _ = _provider(responder)
    with pytest.raises(RetrievalPreDispatchFailure):
        provider.retrieve(_request(mode=RetrievalMode.research))
    assert calls == []


def test_structured_output_refused_before_dispatch() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    schema = {"type": "object"}
    with pytest.raises(RetrievalPreDispatchFailure):
        provider.retrieve(
            _request(
                output_schema=schema,
                schema_id="sch-1",
                schema_version="1",
                schema_checksum=canonical_schema_checksum(schema),
            )
        )
    assert recorder.calls == []


def test_passed_deadline_refused_before_dispatch() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    with pytest.raises(RetrievalPreDispatchFailure):
        provider.retrieve(_request(deadline=datetime(2020, 1, 1, tzinfo=UTC)))
    assert recorder.calls == []


# --------------------------------------------------------------------------------------
# Transport error classification (direct adapter defaults to zero A3 retries)
# --------------------------------------------------------------------------------------


def _raise(exc: Exception):
    def responder(request: httpx.Request) -> httpx.Response:
        raise exc

    return responder


def test_connect_error_classifies_as_pre_dispatch_failure() -> None:
    provider, recorder = _provider(_raise(httpx.ConnectError("connection refused")))
    with pytest.raises(RetrievalPreDispatchFailure):
        provider.retrieve(_request())
    assert recorder.calls == [("POST", PARALLEL_SEARCH_PATH)]


def test_timeout_classifies_as_retrieval_timeout() -> None:
    provider, _ = _provider(_raise(httpx.ReadTimeout("timed out")))
    with pytest.raises(RetrievalTimeout):
        provider.retrieve(_request())


def test_mid_flight_transport_error_is_outcome_unknown() -> None:
    provider, _ = _provider(_raise(httpx.ReadError("read failed")))
    with pytest.raises(RetrievalOutcomeUnknown):
        provider.retrieve(_request())


# --------------------------------------------------------------------------------------
# HTTP error classification
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected_type"),
    [
        (400, RetrievalRefused),
        (401, RetrievalRefused),
        (403, RetrievalRefused),
        (429, RetrievalRefused),
        (500, RetrievalProviderFailed),
        (503, RetrievalProviderFailed),
    ],
)
def test_error_status_classification(status: int, expected_type: type[Exception]) -> None:
    provider, _ = _provider(
        lambda request: httpx.Response(
            status,
            json={
                "type": "error",
                "error": {"ref_id": _SEARCH_ID, "message": "Request validation error"},
            },
        )
    )
    with pytest.raises(expected_type) as excinfo:
        provider.retrieve(_request())
    assert excinfo.value.provider_request_id == _SEARCH_ID  # type: ignore[attr-defined]


def test_error_body_ref_id_preserved_without_embedding_body() -> None:
    body = {"type": "error", "error": {"ref_id": _SEARCH_ID, "message": "very long provider body"}}
    provider, _ = _provider(lambda request: httpx.Response(422, json=body))
    with pytest.raises(RetrievalRefused) as excinfo:
        provider.retrieve(_request())
    assert "very long provider body" not in str(excinfo.value)


# --------------------------------------------------------------------------------------
# Protocol violations on success responses
# --------------------------------------------------------------------------------------


def test_malformed_json_raises_protocol_error_without_body() -> None:
    provider, _ = _provider(
        lambda request: httpx.Response(200, content=b"<html>not json at all</html>")
    )
    with pytest.raises(RetrievalProtocolError) as excinfo:
        provider.retrieve(_request())
    assert "not json at all" not in str(excinfo.value)


def test_missing_search_id_raises_protocol_error() -> None:
    body = _success_body()
    del body["search_id"]
    provider, _ = _provider(lambda request: _ok(body))
    with pytest.raises(RetrievalProtocolError, match="search_id"):
        provider.retrieve(_request())


def test_missing_results_raises_protocol_error() -> None:
    body = _success_body()
    del body["results"]
    provider, _ = _provider(lambda request: _ok(body))
    with pytest.raises(RetrievalProtocolError, match="results"):
        provider.retrieve(_request())


def test_malformed_result_url_raises_protocol_error() -> None:
    body = _success_body(results=[{"url": "ftp://not-http.example.com/x", "excerpts": ["e"]}])
    provider, _ = _provider(lambda request: _ok(body))
    with pytest.raises(RetrievalProtocolError, match="structural validation"):
        provider.retrieve(_request())


def test_malformed_publish_date_raises_protocol_error() -> None:
    body = _success_body(
        results=[
            {
                "url": "https://www.example.com/x",
                "excerpts": ["e"],
                "publish_date": "not-a-date",
            }
        ]
    )
    provider, _ = _provider(lambda request: _ok(body))
    with pytest.raises(RetrievalProtocolError, match="publish_date"):
        provider.retrieve(_request())


def test_malformed_excerpts_raise_protocol_error() -> None:
    body = _success_body(
        results=[{"url": "https://www.example.com/x", "excerpts": "a single string"}]
    )
    provider, _ = _provider(lambda request: _ok(body))
    with pytest.raises(RetrievalProtocolError, match="excerpts"):
        provider.retrieve(_request())


def test_non_object_result_entry_raises_protocol_error() -> None:
    body = _success_body(results=["a string, not an object"])
    provider, _ = _provider(lambda request: _ok(body))
    with pytest.raises(RetrievalProtocolError, match="JSON object"):
        provider.retrieve(_request())


def test_malformed_warnings_raise_protocol_error() -> None:
    body = _success_body(warnings=["a string, not a warning object"])
    provider, _ = _provider(lambda request: _ok(body))
    with pytest.raises(RetrievalProtocolError, match="warning"):
        provider.retrieve(_request())


# --------------------------------------------------------------------------------------
# Response mapping
# --------------------------------------------------------------------------------------


def test_dated_and_undated_results_mapped_with_title_and_excerpts() -> None:
    provider, _ = _provider(lambda request: _ok(_success_body()))
    result: ProviderRetrievalResult = provider.retrieve(_request())
    assert result.status == "completed"
    assert result.provider_request_id == _SEARCH_ID
    assert result.mode == RetrievalMode.search
    assert result.tier == RetrievalTier.standard
    first, second = result.sources
    assert isinstance(first, RetrievedSource)
    assert first.url == "https://www.example.com/page-1"
    assert first.title == "Sample webpage title"
    assert first.excerpts == ("Sample excerpt 1", "Sample excerpt 2")
    assert first.published_at == date(2024, 1, 15)
    assert first.date_basis is DateBasis.stated
    assert second.published_at is None
    assert second.date_basis is DateBasis.undated


def test_empty_results_map_to_empty_sources() -> None:
    provider, _ = _provider(lambda request: _ok(_success_body(results=[], warnings=None)))
    result = provider.retrieve(_request())
    assert result.sources == ()
    assert result.warnings == ()


def test_warnings_preserved() -> None:
    provider, _ = _provider(lambda request: _ok(_success_body()))
    result = provider.retrieve(_request())
    assert result.warnings == ("input_validation_warning: a query was too short",)


def test_missing_url_raises_protocol_error() -> None:
    body = _success_body(results=[{"title": "no url here", "excerpts": ["e"]}])
    provider, _ = _provider(lambda request: _ok(body))
    with pytest.raises(RetrievalProtocolError, match="url"):
        provider.retrieve(_request())


# --------------------------------------------------------------------------------------
# Usage and configured pricing
# --------------------------------------------------------------------------------------


def test_multiple_queries_billed_as_one_search_request() -> None:
    provider, _ = _provider(lambda request: _ok(_success_body()))
    result = provider.retrieve(_request(queries=("q one", "q two", "q three")))
    assert result.usage.requests == 1
    assert result.usage.billable_units == 1


def test_computed_cost_comes_from_injected_pricing_table() -> None:
    cheap = _pricing_table(unit_price="0.001")
    expensive = _pricing_table(unit_price="0.009")
    provider_cheap, _ = _provider(lambda request: _ok(_success_body()), pricing_table=cheap)
    provider_expensive, _ = _provider(lambda request: _ok(_success_body()), pricing_table=expensive)
    request = _request(tier=RetrievalTier.deep)
    assert provider_cheap.retrieve(request).usage.computed_cost == Decimal("0.001")
    assert provider_expensive.retrieve(request).usage.computed_cost == Decimal("0.009")


def test_missing_pricing_row_fails_closed() -> None:
    unit = RetrievalBillingUnit(kind=BillingUnitKind.requests, name="search_request")
    empty = RetrievalPricingTable(
        pricing_version="2026-08-30",
        effective_at=date(2026, 8, 30),
        rows=(
            RetrievalPricingEntry(
                provider="other",
                mode=RetrievalMode.search,
                tier=RetrievalTier.standard,
                unit_price=Decimal("0.001"),
                billing_unit=unit,
            ),
        ),
    )
    provider, _ = _provider(lambda request: _ok(_success_body()), pricing_table=empty)
    with pytest.raises(ConfigError, match="no pricing row"):
        provider.retrieve(_request())


def test_provider_reported_cost_stays_unset_without_provider_data() -> None:
    provider, _ = _provider(lambda request: _ok(_success_body()))
    result = provider.retrieve(_request())
    assert result.usage.provider_reported_cost is None


# --------------------------------------------------------------------------------------
# Raw capture and secret hygiene
# --------------------------------------------------------------------------------------


def test_raw_response_available_to_capture_boundary() -> None:
    captured: list[RawArtifactPayload] = []
    body = _success_body()
    provider, _ = _provider(lambda request: _ok(body), raw_capture=captured.append)
    provider.retrieve(_request())
    assert len(captured) == 1
    payload = captured[0]
    assert payload.kind is RawArtifactKind.final
    assert payload.media_type == "application/json"
    assert json.loads(payload.body.decode("utf-8")) == body


def test_raw_error_response_captured_before_raise() -> None:
    captured: list[RawArtifactPayload] = []
    provider, _ = _provider(
        lambda request: httpx.Response(500, json={"oops": True}),
        raw_capture=captured.append,
    )
    with pytest.raises(RetrievalProviderFailed):
        provider.retrieve(_request())
    assert len(captured) == 1
    assert captured[0].kind is RawArtifactKind.error


def test_raw_capture_disabled_leaves_no_callback_errors() -> None:
    provider, _ = _provider(lambda request: _ok(_success_body()), raw_capture=None)
    assert provider.retrieve(_request()).provider_request_id == _SEARCH_ID


def test_api_key_never_appears_in_errors_or_responses() -> None:
    secret = _API_KEY.get_secret_value()
    provider, recorder = _provider(
        lambda request: httpx.Response(401, json={"type": "error", "error": {"message": "bad key"}})
    )
    with pytest.raises(RetrievalRefused) as excinfo:
        provider.retrieve(_request())
    assert secret not in str(excinfo.value)
    assert secret not in repr(excinfo.value)
    # The key was sent in exactly one place: the x-api-key request header.
    assert recorder.headers[0]["x-api-key"] == secret


def test_secret_never_appears_in_protocol_error() -> None:
    secret = _API_KEY.get_secret_value()
    provider, _ = _provider(
        lambda request: httpx.Response(200, content=b"not json"),
    )
    with pytest.raises(RetrievalProtocolError) as excinfo:
        provider.retrieve(_request())
    assert secret not in str(excinfo.value)
    assert secret not in repr(excinfo.value)


def test_no_task_endpoint_ever_called() -> None:
    provider, recorder = _provider(lambda request: _ok(_success_body()))
    provider.retrieve(_request())
    assert all(path == PARALLEL_SEARCH_PATH for _, path in recorder.calls)
    assert all(method == "POST" for method, _ in recorder.calls)
