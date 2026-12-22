"""Focused A3 tests for composed Parallel lifecycle safety."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from mip_contracts.errors import ConfigError
from mip_contracts.ids import Money
from mip_contracts.retrieval import (
    BillingUnitKind,
    RawArtifactKind,
    RawArtifactPayload,
    RetrievalBillingUnit,
    RetrievalMode,
    RetrievalOutcomeUnknown,
    RetrievalPreDispatchFailure,
    RetrievalPricingEntry,
    RetrievalPricingTable,
    RetrievalProtocolError,
    RetrievalRequest,
    RetrievalTier,
    RetrievalTimeout,
)
from mip_retrieval.providers import build_provider_registry
from mip_retrieval.providers._shared import AbsoluteDeadline
from mip_retrieval.providers.parallel import (
    ParallelProvider,
    build_parallel_provider,
    build_reconciliation_transport,
    parallel_capabilities,
    recover_parallel_task_run_id,
)
from mip_retrieval.providers.parallel_task import TransportResponse
from mip_retrieval.settings import RetrievalConfig, RetrievalLimits, RetrievalSecrets

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "parallel_task"
_RUN_ID = "trun_b8427c94ceeda47f2103fba51866fecc"
_SECRET = "sk-a3-secret-never-render"
_BASE = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)


def _fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def _pricing() -> RetrievalPricingTable:
    unit = RetrievalBillingUnit(
        kind=BillingUnitKind.requests,
        name="operation",
        per_unit_count=Decimal(1),
    )
    rows = tuple(
        RetrievalPricingEntry(
            provider="parallel",
            mode=mode,
            tier=tier,
            unit_price=Money("0.01"),
            billing_unit=unit,
        )
        for mode in RetrievalMode
        for tier in RetrievalTier
    )
    return RetrievalPricingTable(
        pricing_version="a3-tests",
        effective_at=_BASE,
        rows=rows,
    )


def _request(mode: RetrievalMode, **overrides: object) -> RetrievalRequest:
    values: dict[str, object] = {
        "objective": "Find a current public role.",
        "queries": ("Jane Doe role",),
        "mode": mode,
        "tier": RetrievalTier.standard,
        "idempotency_key": "a3-call-1",
        "timeout_seconds": 60.0,
    }
    values.update(overrides)
    return RetrievalRequest(**values)  # type: ignore[arg-type]


@dataclass
class MutableClock:
    current: datetime = _BASE

    def now(self) -> datetime:
        return self.current


@dataclass
class ScriptedClock:
    moments: list[datetime]

    def now(self) -> datetime:
        if len(self.moments) > 1:
            return self.moments.pop(0)
        return self.moments[0]


@dataclass
class AdvancingSleeper:
    clock: MutableClock
    sleeps: list[float] = field(default_factory=list)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock.current += timedelta(seconds=seconds)


@dataclass
class ScriptedTaskTransport:
    outcomes: list[TransportResponse | Exception]
    calls: list[dict[str, object]] = field(default_factory=list)

    def request(
        self,
        method,
        url,
        *,
        headers,
        json_body=None,
        timeout_seconds=None,
    ):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "json_body": json_body,
                "timeout_seconds": timeout_seconds,
            }
        )
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class ScriptedSearch:
    def __init__(self, outcomes: list[httpx.Response | Exception]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _search_success() -> httpx.Response:
    return httpx.Response(200, json={"search_id": "search_a3", "results": []})


def _provider(
    *,
    task: ScriptedTaskTransport,
    search: ScriptedSearch | None = None,
    clock: MutableClock | None = None,
    sleeper: AdvancingSleeper | None = None,
    captures: list | None = None,
    max_retry_attempts: int = 2,
    poll_interval_seconds: float = 1.0,
    retry_backoff_seconds: float = 1.0,
) -> ParallelProvider:
    shared_clock = clock or MutableClock()
    shared_sleeper = sleeper or AdvancingSleeper(shared_clock)
    search_script = search or ScriptedSearch([_search_success()])
    return build_parallel_provider(
        parallel_capabilities(),
        api_key=SecretStr(_SECRET),
        pricing=_pricing(),
        raw_capture=None if captures is None else captures.append,
        clock=shared_clock,
        sleeper=shared_sleeper,
        search_transport=httpx.MockTransport(search_script),
        task_transport=task,
        poll_interval_seconds=poll_interval_seconds,
        call_timeout_seconds=60.0,
        max_retry_attempts=max_retry_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
    )


def test_capabilities_compose_search_and_research_without_cross_mode_flattening() -> None:
    caps = parallel_capabilities()
    assert set(caps.modes) == {RetrievalMode.search, RetrievalMode.research}
    assert caps.modes[RetrievalMode.search].supports_after_date is True
    assert caps.modes[RetrievalMode.search].per_field_citations is False
    assert caps.modes[RetrievalMode.research].supports_after_date is False
    assert caps.modes[RetrievalMode.research].per_field_citations is True


def test_reconciliation_transport_is_get_only_and_uses_the_dedicated_key() -> None:
    task = ScriptedTaskTransport(
        [TransportResponse(200, json.dumps({"run_id": _RUN_ID, "status": "running"}).encode())]
    )
    transport = build_reconciliation_transport(
        api_key=SecretStr(_SECRET),
        task_transport=task,
        base_url="https://parallel.invalid",
    )
    snapshot = transport.fetch_run(
        provider_run_id=_RUN_ID,
        mode=RetrievalMode.research,
        tier=RetrievalTier.standard,
    )
    assert snapshot.status == "running"
    assert len(task.calls) == 1
    assert task.calls[0]["method"] == "GET"
    assert task.calls[0]["json_body"] is None
    assert task.calls[0]["headers"] == {"x-api-key": _SECRET, "Accept": "application/json"}


def test_reconciliation_transport_builder_requires_the_dedicated_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MIP_RETRIEVAL_PARALLEL_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="dedicated provider credential"):
        build_reconciliation_transport()


def test_parallel_task_run_id_is_recovered_only_from_a_create_response() -> None:
    payload = RawArtifactPayload(
        kind=RawArtifactKind.create,
        media_type="application/json",
        envelope="parallel-task/v1 /v1/tasks/runs",
        body=json.dumps({"run_id": _RUN_ID, "status": "queued"}).encode(),
    )
    assert recover_parallel_task_run_id(payload) == _RUN_ID
    with pytest.raises(ValueError, match="not a Parallel Task create response"):
        recover_parallel_task_run_id(payload.model_copy(update={"kind": RawArtifactKind.final}))


def test_composed_provider_routes_both_capabilities() -> None:
    task = ScriptedTaskTransport(
        [
            TransportResponse(202, _fixture("status_completed.json")),
            TransportResponse(200, _fixture("result_completed_json.json")),
        ]
    )
    provider = _provider(task=task)
    assert provider.retrieve(_request(RetrievalMode.search)).provider_request_id == "search_a3"
    assert provider.retrieve(_request(RetrievalMode.research)).provider_run_id == _RUN_ID
    assert [call["method"] for call in task.calls] == ["POST", "GET"]


def test_search_retries_only_proven_connect_failures_inside_original_deadline() -> None:
    clock = MutableClock()
    sleeper = AdvancingSleeper(clock)
    search = ScriptedSearch(
        [
            httpx.ConnectError("first connect failed"),
            httpx.ConnectError("second connect failed"),
            _search_success(),
        ]
    )
    provider = _provider(
        task=ScriptedTaskTransport([]),
        search=search,
        clock=clock,
        sleeper=sleeper,
    )
    result = provider.retrieve(_request(RetrievalMode.search, timeout_seconds=10.0))
    assert result.provider_request_id == "search_a3"
    assert search.calls == 3
    assert sleeper.sleeps == [1.0, 2.0]


def test_first_dispatch_rechecks_live_clock_against_absolute_deadline() -> None:
    request = _request(
        RetrievalMode.search,
        timeout_seconds=None,
        deadline=_BASE + timedelta(seconds=10),
    )
    clock = ScriptedClock([_BASE, _BASE + timedelta(seconds=11)])
    budget = AbsoluteDeadline.for_request(request, clock=clock)
    with pytest.raises(RetrievalPreDispatchFailure, match="deadline exhausted"):
        budget.require_pre_dispatch("parallel")


def test_search_does_not_retry_ambiguous_post_failure() -> None:
    search = ScriptedSearch([httpx.ReadError("response lost"), _search_success()])
    provider = _provider(task=ScriptedTaskTransport([]), search=search)
    with pytest.raises(RetrievalOutcomeUnknown):
        provider.retrieve(_request(RetrievalMode.search))
    assert search.calls == 1


def test_task_create_is_never_retried_when_outcome_is_ambiguous() -> None:
    task = ScriptedTaskTransport([ConnectionError("write outcome unknown")])
    provider = _provider(task=task, max_retry_attempts=5)
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        provider.retrieve(_request(RetrievalMode.research))
    assert excinfo.value.provider_run_id is None
    assert [call["method"] for call in task.calls] == ["POST"]


def test_poll_get_retries_with_backoff_and_captures_each_provider_error() -> None:
    clock = MutableClock()
    sleeper = AdvancingSleeper(clock)
    captures = []
    task = ScriptedTaskTransport(
        [
            TransportResponse(202, _fixture("create_202_queued.json")),
            TransportResponse(503, b'{"error":"temporary"}'),
            ConnectionError("temporary poll transport failure"),
            TransportResponse(200, _fixture("status_completed.json")),
            TransportResponse(200, _fixture("result_completed_json.json")),
        ]
    )
    result = _provider(
        task=task,
        clock=clock,
        sleeper=sleeper,
        captures=captures,
    ).retrieve(_request(RetrievalMode.research))
    assert result.provider_run_id == _RUN_ID
    assert [call["method"] for call in task.calls] == ["POST", "GET", "GET", "GET", "GET"]
    assert sleeper.sleeps == [1.0, 1.0, 2.0]
    assert [payload.kind for payload in captures] == [
        RawArtifactKind.create,
        RawArtifactKind.error,
        RawArtifactKind.error,
        RawArtifactKind.final,
    ]


def test_deadline_exhaustion_stops_poll_retry_and_retains_run_id() -> None:
    clock = MutableClock()
    sleeper = AdvancingSleeper(clock)
    task = ScriptedTaskTransport(
        [
            TransportResponse(202, _fixture("create_202_queued.json")),
            TransportResponse(503, b'{"error":"temporary"}'),
            TransportResponse(200, _fixture("status_completed.json")),
        ]
    )
    provider = _provider(
        task=task,
        clock=clock,
        sleeper=sleeper,
        poll_interval_seconds=0.5,
    )
    with pytest.raises(RetrievalTimeout) as excinfo:
        provider.retrieve(_request(RetrievalMode.research, timeout_seconds=1.5))
    assert excinfo.value.provider_run_id == _RUN_ID
    assert [call["method"] for call in task.calls] == ["POST", "GET"]
    assert sleeper.sleeps == [0.5, 1.0]


def test_poll_retry_count_is_initial_attempt_plus_configured_retries() -> None:
    task = ScriptedTaskTransport(
        [
            TransportResponse(202, _fixture("create_202_queued.json")),
            TransportResponse(503, b'{"error":"one"}'),
            TransportResponse(503, b'{"error":"two"}'),
            TransportResponse(503, b'{"error":"three"}'),
        ]
    )
    provider = _provider(task=task, max_retry_attempts=2)
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        provider.retrieve(_request(RetrievalMode.research))
    assert excinfo.value.provider_run_id == _RUN_ID
    assert [call["method"] for call in task.calls] == ["POST", "GET", "GET", "GET"]


def test_result_get_unknown_outcome_retains_run_id() -> None:
    task = ScriptedTaskTransport(
        [
            TransportResponse(202, _fixture("status_completed.json")),
            ConnectionError("result transport failed"),
        ]
    )
    provider = _provider(task=task, max_retry_attempts=0)
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        provider.retrieve(_request(RetrievalMode.research))
    assert excinfo.value.provider_run_id == _RUN_ID


def test_reconcile_known_run_uses_get_only_and_returns_result() -> None:
    task = ScriptedTaskTransport(
        [
            TransportResponse(200, _fixture("status_completed.json")),
            TransportResponse(200, _fixture("result_completed_json.json")),
        ]
    )
    provider = _provider(task=task)
    result = provider.reconcile(_request(RetrievalMode.research), _RUN_ID)
    assert result.provider_run_id == _RUN_ID
    assert [call["method"] for call in task.calls] == ["GET", "GET"]


def test_reconcile_unknown_get_retains_supplied_run_id_and_never_posts() -> None:
    task = ScriptedTaskTransport([ConnectionError("status transport failed")])
    provider = _provider(task=task, max_retry_attempts=0)
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        provider.reconcile(_request(RetrievalMode.research), _RUN_ID)
    assert excinfo.value.provider_run_id == _RUN_ID
    assert [call["method"] for call in task.calls] == ["GET"]


def test_raw_port_receives_malformed_create_and_search_final_before_parsing() -> None:
    task_captures = []
    task_provider = _provider(
        task=ScriptedTaskTransport([TransportResponse(202, b"not-json")]),
        captures=task_captures,
    )
    with pytest.raises(RetrievalProtocolError):
        task_provider.retrieve(_request(RetrievalMode.research))
    assert [(p.kind, p.body) for p in task_captures] == [(RawArtifactKind.create, b"not-json")]

    search_captures = []
    search_provider = _provider(
        task=ScriptedTaskTransport([]),
        search=ScriptedSearch([httpx.Response(200, content=b"not-json")]),
        captures=search_captures,
    )
    with pytest.raises(RetrievalProtocolError):
        search_provider.retrieve(_request(RetrievalMode.search))
    assert [(p.kind, p.body) for p in search_captures] == [(RawArtifactKind.final, b"not-json")]


def test_status_bytes_reach_raw_port_before_any_status_parsing() -> None:
    class CaptureSentinel(Exception):
        pass

    def capture(payload) -> None:
        if "/v1/tasks/runs/" in payload.envelope:
            raise CaptureSentinel

    clock = MutableClock()
    task = ScriptedTaskTransport(
        [
            TransportResponse(202, _fixture("create_202_queued.json")),
            TransportResponse(200, b"not-json"),
        ]
    )
    provider = build_parallel_provider(
        parallel_capabilities(),
        api_key=SecretStr(_SECRET),
        pricing=_pricing(),
        raw_capture=capture,
        clock=clock,
        sleeper=AdvancingSleeper(clock),
        search_transport=httpx.MockTransport(ScriptedSearch([_search_success()])),
        task_transport=task,
        poll_interval_seconds=1.0,
    )
    with pytest.raises(CaptureSentinel):
        provider.retrieve(_request(RetrievalMode.research))


def test_provider_error_secret_stays_out_of_exception_and_inside_raw_port_only() -> None:
    raw = json.dumps({"error": {"message": _SECRET}}).encode()
    captures = []
    task = ScriptedTaskTransport([TransportResponse(503, raw)])
    provider = _provider(task=task, captures=captures, max_retry_attempts=5)
    with pytest.raises(RetrievalOutcomeUnknown) as excinfo:
        provider.retrieve(_request(RetrievalMode.research))
    rendered = str(excinfo.value) + repr(excinfo.value.args)
    assert _SECRET not in rendered
    assert captures[0].body == raw
    assert len(task.calls) == 1


def test_registry_is_empty_when_disabled_and_wires_composed_provider_when_enabled() -> None:
    disabled = build_provider_registry(RetrievalConfig(), RetrievalSecrets())
    assert disabled.provider_names() == ()

    config = RetrievalConfig(
        enabled=True,
        pricing=_pricing(),
        limits=RetrievalLimits(
            call_timeout_seconds=30.0,
            poll_interval_seconds=1.0,
            max_retry_attempts=1,
        ),
    )
    registry = build_provider_registry(
        config,
        RetrievalSecrets(parallel_api_key=SecretStr(_SECRET)),
        search_transport=httpx.MockTransport(ScriptedSearch([_search_success()])),
        task_transport=ScriptedTaskTransport([]),
        clock=MutableClock(),
        sleeper=AdvancingSleeper(MutableClock()),
    )
    assert registry.provider_names() == ("parallel",)
    provider = registry.provider_for("parallel")
    assert isinstance(provider, ParallelProvider)
    assert set(provider.capabilities.modes) == {RetrievalMode.search, RetrievalMode.research}


def test_enabled_registry_fails_closed_without_secret_or_pricing() -> None:
    with pytest.raises(ConfigError, match="allowlisted API key"):
        build_provider_registry(
            RetrievalConfig(enabled=True, pricing=_pricing()),
            RetrievalSecrets(),
        )
    with pytest.raises(ConfigError, match="versioned pricing"):
        build_provider_registry(
            RetrievalConfig(enabled=True),
            RetrievalSecrets(parallel_api_key=SecretStr(_SECRET)),
        )


def test_reconcile_refuses_search_mode_without_network() -> None:
    task = ScriptedTaskTransport([])
    provider = _provider(task=task)
    with pytest.raises(RetrievalPreDispatchFailure):
        provider.reconcile(_request(RetrievalMode.search), "search_a3")
    assert task.calls == []
