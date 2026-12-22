"""Thin Parallel composition for Search, Task, deadlines, and reconciliation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from mip_contracts.errors import ConfigError
from mip_contracts.retrieval import (
    ProviderRetrievalResult,
    RawArtifactKind,
    RawArtifactPayload,
    RetrievalMode,
    RetrievalPreDispatchFailure,
    RetrievalPricingTable,
    RetrievalProviderCapabilities,
    RetrievalRequest,
)

from ..settings import load_retrieval_secrets
from ._shared import AbsoluteDeadline, Clock, RawCapturePort, Sleeper, SystemClock, SystemSleeper
from .parallel_search import (
    PARALLEL_API_BASE_URL,
    ParallelSearchProvider,
    parallel_search_capabilities,
)
from .parallel_task import (
    ParallelTaskProvider,
    TaskTransport,
    TransportResponse,
    parallel_task_capabilities,
)

PROVIDER_NAME = "parallel"
_TASK_RUN_PATH = "/v1/tasks/runs/{run_id}"
_TASK_CREATE_ENVELOPE = "parallel-task/v1 /v1/tasks/runs"


class HttpxTaskTransport:
    """Production Task transport that exposes status and exact body bytes only."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client()

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> TransportResponse:
        response = self._client.request(
            method,
            url,
            headers=headers,
            json=json_body,
            timeout=timeout_seconds,
        )
        return TransportResponse(status_code=response.status_code, raw_body=response.content)


@dataclass(frozen=True)
class ParallelReconciliationSnapshot:
    """The one non-sensitive field O4 needs from a Task status response."""

    status: str


class ParallelReconciliationTransport:
    """GET-only Task status transport used by ``mip retrieval reconcile``."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        transport: TaskTransport | None = None,
        base_url: str = PARALLEL_API_BASE_URL,
        timeout_seconds: float = 30.0,
    ) -> None:
        base_url = base_url.strip().rstrip("/")
        if not base_url:
            raise ValueError("base_url must be a non-empty string")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._api_key = api_key
        self._transport = transport or HttpxTaskTransport()
        self._base_url = base_url
        self._timeout_seconds = timeout_seconds

    def fetch_run(self, *, provider_run_id: str, mode: Any, tier: Any) -> Any:
        """Read one existing run. This method never sends a create request."""

        run_id = provider_run_id.strip()
        if not run_id:
            raise ConfigError("retrieval reconciliation requires a provider run identifier")
        if mode is not RetrievalMode.research:
            raise ConfigError("only Parallel research runs can be reconciled")
        _ = tier
        response = self._transport.request(
            "GET",
            f"{self._base_url}{_TASK_RUN_PATH.format(run_id=quote(run_id, safe=''))}",
            headers={
                "x-api-key": self._api_key.get_secret_value(),
                "Accept": "application/json",
            },
            json_body=None,
            timeout_seconds=self._timeout_seconds,
        )
        if response.status_code != 200:
            raise ConfigError(
                f"Parallel reconciliation status lookup returned HTTP {response.status_code}"
            )
        try:
            payload = json.loads(response.raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigError(
                "Parallel reconciliation returned an invalid status response"
            ) from exc
        if not isinstance(payload, dict) or payload.get("run_id") != run_id:
            raise ConfigError("Parallel reconciliation status response has the wrong run identity")
        status = payload.get("status")
        if not isinstance(status, str) or not status.strip():
            raise ConfigError("Parallel reconciliation status response has no status")
        return ParallelReconciliationSnapshot(status=status.strip())


def build_reconciliation_transport(
    *,
    api_key: SecretStr | None = None,
    task_transport: TaskTransport | None = None,
    base_url: str = PARALLEL_API_BASE_URL,
    timeout_seconds: float = 30.0,
) -> ParallelReconciliationTransport:
    """Build the configured GET-only reconciliation transport without dispatching."""

    resolved_key = api_key or load_retrieval_secrets().parallel_api_key
    if resolved_key is None or not resolved_key.get_secret_value().strip():
        raise ConfigError("retrieval reconciliation requires the dedicated provider credential")
    return ParallelReconciliationTransport(
        api_key=resolved_key,
        transport=task_transport,
        base_url=base_url,
        timeout_seconds=timeout_seconds,
    )


def recover_parallel_task_run_id(payload: RawArtifactPayload) -> str:
    """Recover the run identity from one authenticated durable create response."""

    if payload.kind is not RawArtifactKind.create or payload.envelope != _TASK_CREATE_ENVELOPE:
        raise ValueError("raw artifact is not a Parallel Task create response")
    try:
        document = json.loads(payload.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Parallel Task create response is not valid JSON") from exc
    run_id = document.get("run_id") if isinstance(document, dict) else None
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("Parallel Task create response has no run identifier")
    return run_id.strip()


def parallel_capabilities() -> RetrievalProviderCapabilities:
    """Compose the disjoint Search and Task mode declarations."""

    search = parallel_search_capabilities()
    task = parallel_task_capabilities()
    if search.provider != PROVIDER_NAME or task.provider != PROVIDER_NAME:
        raise ConfigError("Parallel child capability declarations disagree on provider name")
    overlap = set(search.modes).intersection(task.modes)
    if overlap:
        raise ConfigError(
            f"Parallel child capability modes overlap: {sorted(m.value for m in overlap)}"
        )
    return RetrievalProviderCapabilities(
        provider=PROVIDER_NAME,
        modes={**search.modes, **task.modes},
    )


class ParallelProvider:
    """Route one neutral operation to Search or Task without adding semantics."""

    name: str = PROVIDER_NAME

    def __init__(
        self,
        search: ParallelSearchProvider,
        task: ParallelTaskProvider,
        *,
        clock: Clock,
        default_timeout_seconds: float,
    ) -> None:
        if default_timeout_seconds <= 0:
            raise ValueError("default_timeout_seconds must be positive")
        self._search = search
        self._task = task
        self._clock = clock
        self._default_timeout_seconds = default_timeout_seconds
        self.capabilities = parallel_capabilities()
        if search.capabilities.modes != {
            RetrievalMode.search: self.capabilities.modes[RetrievalMode.search]
        }:
            raise ConfigError("Parallel Search capabilities do not match composed declaration")
        if task.capabilities.modes != {
            RetrievalMode.research: self.capabilities.modes[RetrievalMode.research]
        }:
            raise ConfigError("Parallel Task capabilities do not match composed declaration")

    @property
    def last_provider_run_id(self) -> str | None:
        """The Task run identity already observed, for failure reconciliation only."""

        return self._task.last_provider_run_id

    def _bind_deadline(self, request: RetrievalRequest) -> RetrievalRequest:
        """Replace relative timeout with one absolute bound computed exactly once."""

        budget = AbsoluteDeadline.for_request(
            request,
            clock=self._clock,
            fallback_seconds=self._default_timeout_seconds,
        )
        assert budget.expires_at is not None
        return request.model_copy(update={"deadline": budget.expires_at, "timeout_seconds": None})

    def retrieve(self, request: RetrievalRequest) -> ProviderRetrievalResult:
        bounded = self._bind_deadline(request)
        if request.mode is RetrievalMode.search:
            return self._search.retrieve(bounded)
        if request.mode is RetrievalMode.research:
            return self._task.retrieve(bounded)
        raise RetrievalPreDispatchFailure(
            PROVIDER_NAME, f"mode {request.mode.value!r} is not supported"
        )

    def reconcile(self, request: RetrievalRequest, provider_run_id: str) -> ProviderRetrievalResult:
        """Resume only a known Task run; reconciliation never creates work."""

        if request.mode is not RetrievalMode.research:
            raise RetrievalPreDispatchFailure(
                PROVIDER_NAME, "only research Task runs have a reconcilable run ID"
            )
        return self._task.reconcile(self._bind_deadline(request), provider_run_id)


def build_parallel_provider(
    capabilities: RetrievalProviderCapabilities,
    *,
    api_key: SecretStr,
    pricing: RetrievalPricingTable,
    raw_capture: RawCapturePort | None = None,
    clock: Clock | None = None,
    sleeper: Sleeper | None = None,
    search_transport: httpx.BaseTransport | None = None,
    search_client: httpx.Client | None = None,
    task_transport: TaskTransport | None = None,
    base_url: str = PARALLEL_API_BASE_URL,
    poll_interval_seconds: float = 15.0,
    call_timeout_seconds: float = 900.0,
    max_retry_attempts: int = 2,
    retry_backoff_seconds: float = 1.0,
) -> ParallelProvider:
    """Construct both mode adapters with one clock, retry policy, and capture port."""

    expected = parallel_capabilities()
    if capabilities != expected:
        raise ConfigError("registered Parallel capabilities do not match adapter composition")
    shared_clock = clock or SystemClock()
    shared_sleeper = sleeper or SystemSleeper()
    search = ParallelSearchProvider(
        api_key,
        pricing_table=pricing,
        transport=search_transport,
        client=search_client,
        base_url=base_url,
        raw_capture=raw_capture,
        clock=shared_clock,
        sleeper=shared_sleeper,
        max_retry_attempts=max_retry_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
    )
    task = ParallelTaskProvider(
        parallel_task_capabilities(),
        task_transport or HttpxTaskTransport(),
        api_key=api_key,
        pricing=pricing,
        clock=shared_clock,
        sleeper=shared_sleeper,
        base_url=base_url,
        poll_interval_seconds=poll_interval_seconds,
        max_poll_seconds=call_timeout_seconds,
        max_retry_attempts=max_retry_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
        raw_capture=raw_capture,
    )
    return ParallelProvider(
        search,
        task,
        clock=shared_clock,
        default_timeout_seconds=call_timeout_seconds,
    )


__all__ = [
    "HttpxTaskTransport",
    "ParallelReconciliationSnapshot",
    "ParallelReconciliationTransport",
    "PROVIDER_NAME",
    "ParallelProvider",
    "build_parallel_provider",
    "build_reconciliation_transport",
    "parallel_capabilities",
    "recover_parallel_task_run_id",
]
