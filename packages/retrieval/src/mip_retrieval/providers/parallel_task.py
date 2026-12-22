"""Parallel Task API adapter (issue #465, slice A2): create / poll / result.

Task-only mapping from A2, standardized by A3 on the shared synchronous capture
port and immutable deadline policy. The thin ``parallel.py`` module owns mode
composition; this module owns create, safe GET polling, result, and reconciliation.

Verified against current official documentation (accessed 2026-08-30):

* Create: ``POST /v1/tasks/runs`` -> 202 with a ``TaskRun`` in status ``queued``
  (docs.parallel.ai/api-reference/tasks/create-task-run). Auth is the ``x-api-key``
  header only (OpenAPI ``securitySchemes.ApiKeyAuth``); no bearer header exists in
  the Task API.
* Status: ``GET /v1/tasks/runs/{run_id}`` -> 200 ``TaskRun``
  (docs.parallel.ai/api-reference/tasks/retrieve-task-run).
* Result: ``GET /v1/tasks/runs/{run_id}/result`` -> 200 ``TaskRunResult``
  (docs.parallel.ai/api-reference/tasks/retrieve-task-run-result).
* Lifecycle (docs.parallel.ai/task-api/guides/execute-task-run plus the OpenAPI
  status enum): ``queued`` | ``action_required`` | ``running`` | ``completed`` |
  ``failed`` | ``cancelling`` | ``cancelled``. ``is_active`` covers exactly
  ``{queued, running, cancelling}``, so ``cancelling`` is nonterminal; the
  simplified lifecycle page documents only queued/running/completed/failed.
* Processors (docs.parallel.ai/task-api/guides/choose-a-processor): the neutral
  tier map for Task is cheap->``lite``, standard->``base``, deep->``pro``. core/
  core2x/ultra*/-fast variants exist but no neutral tier maps to them.
* Source policy (docs.parallel.ai/resources/source-policy and the Task OpenAPI):
  Task accepts ``include_domains``/``exclude_domains`` only; ``after_date`` is a
  Search API field. This adapter therefore never sends any source policy and
  refuses any request carrying ``after_date`` before dispatch.
* Pricing (docs.parallel.ai/getting-started/pricing): Task is billed per run
  (per 1,000) and only completed runs are billed. Prices come from the injected
  :class:`RetrievalPricingTable` — never constants here.
* Correlation metadata: ``TaskRunInput.metadata`` (keys <= 16 chars, values <= 512
  chars/numbers/bools) is the only officially supported place to carry request
  metadata. Parallel documents no create idempotency for Task, so none is assumed;
  the local ``idempotency_key`` travels as correlation metadata only.

Everything vendor-facing is injected: the HTTP transport, clock, sleeper, pricing
snapshot, and API key. The adapter never logs, never stores request headers, and
never embeds the key, header values, or raw bodies in an error message.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Any, Protocol
from urllib.parse import quote

from pydantic import SecretStr

from mip_contracts.errors import ConfigError
from mip_contracts.ids import Money
from mip_contracts.retrieval import (
    BillingUnitKind,
    DateBasis,
    ProviderRetrievalResult,
    RawArtifactKind,
    RawArtifactPayload,
    RetrievalCancelled,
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
    RetrievalRefused,
    RetrievalRequest,
    RetrievalTier,
    RetrievalUsage,
    RetrievedSource,
    VendorProduct,
)

from ._shared import (
    AbsoluteDeadline,
    RawCapturePort,
    retry_backoff,
    retryable_get_status,
)
from ._shared import (
    Clock as TaskClock,
)
from ._shared import (
    Sleeper as TaskSleeper,
)

__all__ = [
    "PROVIDER_NAME",
    "ParallelTaskProvider",
    "TaskClock",
    "TaskSleeper",
    "TaskTransport",
    "TransportResponse",
    "parallel_task_capabilities",
]

PROVIDER_NAME = "parallel"

_CREATE_PATH = "/v1/tasks/runs"
_STATUS_PATH = "/v1/tasks/runs/{run_id}"
_RESULT_PATH = "/v1/tasks/runs/{run_id}/result"

_DEFAULT_MAX_POLL_SECONDS = 900.0
_DEFAULT_POLL_INTERVAL_SECONDS = 15.0

#: Documented TaskRun.status enum, partitioned by this adapter's handling.
_NONTERMINAL_STATUSES = frozenset({"queued", "running", "cancelling"})
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "action_required"})

#: Documented Task API processors for the neutral tiers (docs, accessed 2026-08-30).
_TIER_PROCESSORS: dict[RetrievalTier, str] = {
    RetrievalTier.cheap: "lite",
    RetrievalTier.standard: "base",
    RetrievalTier.deep: "pro",
}

_EXACT_CONFIDENCE = {
    "high": RetrievalConfidence.high,
    "medium": RetrievalConfidence.medium,
    "low": RetrievalConfidence.low,
}

#: Parallel documents metadata keys <= 16 chars and values <= 512 chars.
_METADATA_KEY_MAX = 16
_METADATA_VALUE_MAX = 512

_CORRELATION_METADATA_KEY = "idempotency_key"


def parallel_task_capabilities() -> RetrievalProviderCapabilities:
    """The Task adapter's capability declaration: research mode, three tiers.

    ``after_date`` is a Search API field (source-policy docs, accessed 2026-08-30),
    so Task declares no after-date support. Citations carry url/title/excerpts but
    no publication dates, so ``returns_publish_dates`` is False.
    """
    return RetrievalProviderCapabilities(
        provider=PROVIDER_NAME,
        modes={
            RetrievalMode.research: RetrievalModeCapabilities(
                tier_products={
                    tier: VendorProduct(name=processor, product="task")
                    for tier, processor in _TIER_PROCESSORS.items()
                },
                supports_after_date=False,
                per_field_citations=True,
                returns_publish_dates=False,
                supports_structured_output=True,
            )
        },
    )


@dataclass(frozen=True)
class TransportResponse:
    """One raw HTTP response as the adapter sees it: status plus exact body bytes.

    Response headers are deliberately absent — they are never stored, so they can
    never leak through a captured payload or error.
    """

    status_code: int
    raw_body: bytes


class TaskTransport(Protocol):
    """The injected HTTP port. Implementations must not log headers or bodies."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> TransportResponse: ...


class ParallelTaskProvider:
    """Task-only Parallel client satisfying the C3 ``RetrievalProvider`` protocol.

    One ``retrieve`` call is one semantic Task run: create, bounded polling, and a
    single result fetch. The provider run ID is preserved the instant create
    returns it (public :attr:`last_provider_run_id`, and on every outcome-unknown
    error) so a timeout or crash stays reconcilable. Ambiguous creates are never
    retried. Only idempotent status/result GETs use bounded A3 retry/backoff.
    """

    name: str = PROVIDER_NAME

    def __init__(
        self,
        capabilities: RetrievalProviderCapabilities,
        transport: TaskTransport,
        *,
        api_key: SecretStr,
        pricing: RetrievalPricingTable,
        clock: TaskClock,
        sleeper: TaskSleeper,
        base_url: str = "https://api.parallel.ai",
        poll_interval_seconds: float = _DEFAULT_POLL_INTERVAL_SECONDS,
        max_poll_seconds: float = _DEFAULT_MAX_POLL_SECONDS,
        max_retry_attempts: int = 0,
        retry_backoff_seconds: float = 1.0,
        raw_capture: RawCapturePort | None = None,
    ) -> None:
        if RetrievalMode.research not in capabilities.modes:
            raise ConfigError("Parallel Task capabilities must declare the research mode")
        base_url = base_url.strip().rstrip("/")
        if not base_url:
            raise ValueError("base_url must be a non-empty string")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        if max_poll_seconds <= 0:
            raise ValueError("max_poll_seconds must be positive")
        if max_retry_attempts < 0:
            raise ValueError("max_retry_attempts cannot be negative")
        if retry_backoff_seconds <= 0:
            raise ValueError("retry_backoff_seconds must be positive")
        self.capabilities = capabilities
        self._transport = transport
        self._api_key = api_key
        self._pricing = pricing
        self._clock = clock
        self._sleeper = sleeper
        self._base_url = base_url
        self._poll_interval = poll_interval_seconds
        self._max_poll_seconds = max_poll_seconds
        self._max_retry_attempts = max_retry_attempts
        self._retry_backoff_seconds = retry_backoff_seconds
        self._raw_capture = raw_capture
        self._pricing_row: RetrievalPricingEntry | None = None
        self.last_provider_run_id: str | None = None

    # ------------------------------------------------------------------ public

    def retrieve(self, request: RetrievalRequest) -> ProviderRetrievalResult:
        self._pricing_row = None
        self.last_provider_run_id = None
        self._require_dispatchable(request)

        deadline = AbsoluteDeadline.for_request(
            request,
            clock=self._clock,
            fallback_seconds=self._max_poll_seconds,
        )
        payload = self._build_create_payload(request)
        response = self._send_create(payload, deadline)
        self._capture(RawArtifactKind.create, response, _CREATE_PATH)
        run = self._parse_run(response, what="create response")
        run_id = self._require_run_id(run)
        self.last_provider_run_id = run_id
        return self._complete_known_run(request, run_id, run, response, deadline)

    def reconcile(self, request: RetrievalRequest, provider_run_id: str) -> ProviderRetrievalResult:
        """Resume a known Task run without issuing another create POST."""

        run_id = provider_run_id.strip()
        if not run_id:
            raise RetrievalPreDispatchFailure(PROVIDER_NAME, "provider_run_id is required")
        self._pricing_row = None
        self._require_dispatchable(request)
        deadline = AbsoluteDeadline.for_request(
            request,
            clock=self._clock,
            fallback_seconds=self._max_poll_seconds,
        )
        deadline.require_known_run(PROVIDER_NAME, run_id)
        self.last_provider_run_id = run_id
        response, run = self._read_status(run_id, deadline)
        return self._complete_known_run(request, run_id, run, response, deadline)

    # ------------------------------------------------------- pre-dispatch gate

    def _require_dispatchable(self, request: RetrievalRequest) -> None:
        """Refuse before any dispatch; every path here proves zero network use."""
        if request.mode is not RetrievalMode.research:
            raise RetrievalPreDispatchFailure(
                PROVIDER_NAME,
                f"mode {request.mode.value!r} is not handled by the Task adapter",
            )
        mode_caps = self.capabilities.modes[RetrievalMode.research]
        if request.tier not in mode_caps.tier_products:
            raise RetrievalPreDispatchFailure(
                PROVIDER_NAME,
                f"tier {request.tier.value!r} is not mapped in Task capabilities",
            )
        if request.source_policy.after_date is not None and not mode_caps.supports_after_date:
            raise RetrievalPreDispatchFailure(
                PROVIDER_NAME,
                "after_date is not supported for Task (Search API only per current "
                "source policy docs); refusing to dispatch a constraint that would "
                "not be honored",
            )
        if len(_CORRELATION_METADATA_KEY) > _METADATA_KEY_MAX:
            raise RetrievalPreDispatchFailure(
                PROVIDER_NAME,
                "correlation metadata key exceeds the documented Parallel limit of 16 characters",
            )
        if len(request.idempotency_key) > _METADATA_VALUE_MAX:
            raise RetrievalPreDispatchFailure(
                PROVIDER_NAME,
                "idempotency_key exceeds the documented Parallel metadata value "
                "limit (512 chars); refusing to drop or truncate correlation data",
            )
        row = self._lookup_pricing_row(request.tier)
        if row.billing_unit.kind is not BillingUnitKind.requests:
            raise RetrievalPreDispatchFailure(
                PROVIDER_NAME,
                f"billing unit kind {row.billing_unit.kind.value!r} cannot be "
                "costed honestly for one Task run; refusing to dispatch",
            )
        if row.billing_unit.per_unit_count <= 0:
            raise RetrievalPreDispatchFailure(
                PROVIDER_NAME,
                "pricing row per_unit_count must be positive",
            )
        self._pricing_row = row

    def _lookup_pricing_row(self, tier: RetrievalTier) -> RetrievalPricingEntry:
        for row in self._pricing.rows:
            if (
                row.provider == PROVIDER_NAME
                and row.mode is RetrievalMode.research
                and row.tier is tier
            ):
                return row
        raise RetrievalPreDispatchFailure(
            PROVIDER_NAME,
            f"no pricing row for {PROVIDER_NAME}/research/{tier.value}; refusing to "
            "dispatch without configured pricing (fail closed, never $0)",
        )

    # ---------------------------------------------------------------- dispatch

    def _headers(self) -> dict[str, str]:
        """``x-api-key`` only — the Task API's documented auth scheme. Never logged."""
        return {
            "x-api-key": self._api_key.get_secret_value(),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _build_create_payload(self, request: RetrievalRequest) -> dict[str, Any]:
        """Deterministic Task create body: no domain policy, no unsupported fields.

        ``input`` uses the documented object form so objective and queries travel
        verbatim with no person-research semantics added. The output schema is sent
        only when supplied, in the provider's documented ``task_spec.output_schema``
        JSON shape; the local schema ID/version/checksum stay on the request and are
        never sent.
        """
        payload: dict[str, Any] = {
            "processor": self.capabilities.modes[RetrievalMode.research]
            .tier_products[request.tier]
            .name,
            "input": {"objective": request.objective, "queries": list(request.queries)},
        }
        if request.output_schema is not None:
            payload["task_spec"] = {
                "output_schema": {"type": "json", "json_schema": request.output_schema}
            }
        payload["metadata"] = {_CORRELATION_METADATA_KEY: request.idempotency_key}
        return payload

    def _send_create(
        self, payload: dict[str, Any], deadline: AbsoluteDeadline
    ) -> TransportResponse:
        """Dispatch create. Any ambiguity is outcome-unknown and never retried."""
        url = f"{self._base_url}{_CREATE_PATH}"
        remaining = deadline.require_pre_dispatch(PROVIDER_NAME)
        try:
            response = self._transport.request(
                "POST",
                url,
                headers=self._headers(),
                json_body=payload,
                timeout_seconds=remaining,
            )
        except Exception as exc:
            raise RetrievalOutcomeUnknown(
                PROVIDER_NAME,
                f"create dispatch did not complete: transport error {type(exc).__name__}",
            ) from None
        if response.status_code == 202:
            return response
        self._capture(RawArtifactKind.error, response, _CREATE_PATH)
        if response.status_code in (401, 402, 403, 422, 429):
            # The POST left this process, but the provider returned a known refusal.
            # Never label this pre-dispatch: A3 may safely retry only failures that
            # provably never crossed the transport boundary.
            raise RetrievalRefused(
                PROVIDER_NAME,
                f"create rejected with HTTP {response.status_code}",
            )
        # Anything else (5xx, redirects, ...) may have reached the provider.
        raise RetrievalOutcomeUnknown(
            PROVIDER_NAME,
            f"create returned HTTP {response.status_code}; the run may exist",
        )

    def _send_get_with_retry(
        self,
        *,
        run_id: str,
        path: str,
        label: str,
        deadline: AbsoluteDeadline,
    ) -> TransportResponse:
        """Retry one idempotent GET on known transient outcomes only."""

        url = f"{self._base_url}{path.format(run_id=run_id)}"
        retries = 0
        while True:
            remaining = deadline.require_known_run(PROVIDER_NAME, run_id)
            try:
                response = self._transport.request(
                    "GET",
                    url,
                    headers=self._headers(),
                    json_body=None,
                    timeout_seconds=remaining,
                )
            except Exception:
                if retries >= self._max_retry_attempts:
                    raise RetrievalOutcomeUnknown(
                        PROVIDER_NAME,
                        f"{label} failed after bounded safe retries",
                        provider_run_id=run_id,
                    ) from None
                retries += 1
                deadline.sleep_for_known_run(
                    provider=PROVIDER_NAME,
                    run_id=run_id,
                    sleeper=self._sleeper,
                    requested_seconds=retry_backoff(self._retry_backoff_seconds, retries),
                )
                continue

            if response.status_code == 200:
                return response

            # Provider-error bytes reach the synchronous capture port before
            # classification, whether or not the GET is retried.
            self._capture(
                RawArtifactKind.error,
                response,
                path.format(run_id=run_id),
            )
            if retryable_get_status(response.status_code):
                if retries >= self._max_retry_attempts:
                    raise RetrievalOutcomeUnknown(
                        PROVIDER_NAME,
                        f"{label} returned HTTP {response.status_code} after bounded safe retries",
                        provider_run_id=run_id,
                    )
                retries += 1
                deadline.sleep_for_known_run(
                    provider=PROVIDER_NAME,
                    run_id=run_id,
                    sleeper=self._sleeper,
                    requested_seconds=retry_backoff(self._retry_backoff_seconds, retries),
                )
                continue

            if response.status_code == 404:
                raise RetrievalProviderFailed(
                    PROVIDER_NAME,
                    f"{label} endpoint returned HTTP 404",
                    provider_run_id=run_id,
                )
            if response.status_code in (400, 401, 402, 403, 422):
                raise RetrievalRefused(
                    PROVIDER_NAME,
                    f"{label} rejected with HTTP {response.status_code}",
                    provider_run_id=run_id,
                )
            raise RetrievalOutcomeUnknown(
                PROVIDER_NAME,
                f"{label} returned HTTP {response.status_code}",
                provider_run_id=run_id,
            )

    def _send_status(self, run_id: str, deadline: AbsoluteDeadline) -> TransportResponse:
        return self._send_get_with_retry(
            run_id=run_id,
            path=_STATUS_PATH,
            label="status poll",
            deadline=deadline,
        )

    def _send_result(self, run_id: str, deadline: AbsoluteDeadline) -> TransportResponse:
        return self._send_get_with_retry(
            run_id=run_id,
            path=_RESULT_PATH,
            label="result fetch",
            deadline=deadline,
        )

    # ----------------------------------------------------------------- parsing

    def _capture(self, kind: RawArtifactKind, response: TransportResponse, path: str) -> None:
        """Synchronously deliver exact bytes before any parsing or classification."""

        if self._raw_capture is None:
            return
        self._raw_capture(
            RawArtifactPayload(
                kind=kind,
                media_type="application/json",
                envelope=f"parallel-task/v1 {path}",
                body=response.raw_body,
            )
        )

    def _read_status(
        self, run_id: str, deadline: AbsoluteDeadline
    ) -> tuple[TransportResponse, dict[str, Any]]:
        response = self._send_status(run_id, deadline)
        # A status body can turn out to be terminal or malformed only after decoding.
        # Deliver it synchronously first so neither case can bypass raw capture. The
        # closed C3 kind vocabulary has no poll kind; the endpoint-specific envelope
        # distinguishes ordinary snapshots from HTTP/provider errors for G3's sink.
        self._capture(
            RawArtifactKind.error,
            response,
            _STATUS_PATH.format(run_id=run_id),
        )
        try:
            run = self._parse_run(response, what="status response")
            self._require_matching_run_id(run, run_id, what="status response")
            self._require_status(run)
        except RetrievalProtocolError:
            raise
        return response, run

    def _complete_known_run(
        self,
        request: RetrievalRequest,
        run_id: str,
        run: dict[str, Any],
        response: TransportResponse,
        deadline: AbsoluteDeadline,
    ) -> ProviderRetrievalResult:
        status = self._require_status(run)
        while status != "completed":
            self._terminal_error(status, run_id)
            deadline.sleep_for_known_run(
                provider=PROVIDER_NAME,
                run_id=run_id,
                sleeper=self._sleeper,
                requested_seconds=self._poll_interval,
            )
            response, run = self._read_status(run_id, deadline)
            status = self._require_status(run)

        deadline.require_known_run(PROVIDER_NAME, run_id)
        response = self._send_result(run_id, deadline)
        self._capture(
            RawArtifactKind.final,
            response,
            _RESULT_PATH.format(run_id=run_id),
        )
        result = self._parse_result(response, run_id)
        return self._map_result(request, run_id, run, result)

    def _parse_run(self, response: TransportResponse, *, what: str) -> dict[str, Any]:
        parsed = _decode_json(response, what)
        if not isinstance(parsed, dict):
            raise RetrievalProtocolError(PROVIDER_NAME, f"{what}: expected a JSON object")
        return parsed

    def _require_run_id(self, run: dict[str, Any]) -> str:
        run_id = run.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            raise RetrievalProtocolError(
                PROVIDER_NAME, "create response: run_id is missing or blank"
            )
        return run_id

    def _require_status(self, run: dict[str, Any]) -> str:
        status = run.get("status")
        if not isinstance(status, str) or not status.strip():
            raise RetrievalProtocolError(PROVIDER_NAME, "run object: status is missing or blank")
        return status

    def _require_matching_run_id(
        self, run: dict[str, Any], expected_run_id: str, *, what: str
    ) -> None:
        actual_run_id = run.get("run_id")
        if not isinstance(actual_run_id, str) or not actual_run_id.strip():
            raise RetrievalProtocolError(PROVIDER_NAME, f"{what}: run_id is missing or blank")
        if actual_run_id != expected_run_id:
            raise RetrievalProtocolError(PROVIDER_NAME, f"{what}: run_id does not match request")

    def _terminal_error(
        self,
        status: str,
        run_id: str,
    ) -> None:
        """Map a non-completed status to its terminal error, or None to keep polling.

        Every documented status is handled; an undocumented status is a protocol
        violation, not a guessed state. The status response declaring the terminal
        state is captured verbatim as raw error material.
        """
        if status in _NONTERMINAL_STATUSES:
            return
        if status not in _TERMINAL_STATUSES:
            raise RetrievalProtocolError(PROVIDER_NAME, "run status is not a documented value")
        if status == "failed":
            raise RetrievalProviderFailed(
                PROVIDER_NAME, "run status is failed", provider_run_id=run_id
            )
        if status == "cancelled":
            raise RetrievalCancelled(
                PROVIDER_NAME, "run status is cancelled", provider_run_id=run_id
            )
        # action_required: no structured action field exists in the TaskRun schema,
        # so the refusal carries the status as reason and no action string.
        raise RetrievalRefused(
            PROVIDER_NAME,
            "run status is action_required",
            provider_run_id=run_id,
        )

    def _parse_result(self, response: TransportResponse, run_id: str) -> dict[str, Any]:
        parsed = _decode_json(response, "result response")
        if not isinstance(parsed, dict):
            raise RetrievalProtocolError(PROVIDER_NAME, "result response: expected a JSON object")
        run = parsed.get("run")
        output = parsed.get("output")
        if not isinstance(run, dict) or not isinstance(output, dict):
            raise RetrievalProtocolError(
                PROVIDER_NAME, "result response: expected 'run' and 'output' objects"
            )
        if self._require_status(run) != "completed":
            raise RetrievalProtocolError(
                PROVIDER_NAME, "result response: run status is not completed"
            )
        self._require_matching_run_id(run, run_id, what="result response")
        return parsed

    # ---------------------------------------------------------- result mapping

    def _map_result(
        self,
        request: RetrievalRequest,
        run_id: str,
        run: dict[str, Any],
        result: dict[str, Any],
    ) -> ProviderRetrievalResult:
        output = result["output"]
        output_type = output.get("type")
        basis = output.get("basis", [])
        if not isinstance(basis, list):
            raise RetrievalProtocolError(PROVIDER_NAME, "output.basis: expected a list")

        findings: list[RetrievalFinding] = []
        sources: dict[str, RetrievedSource] = {}
        for entry in basis:
            if not isinstance(entry, dict):
                raise RetrievalProtocolError(PROVIDER_NAME, "basis entry: expected an object")
            field = entry.get("field")
            reasoning = entry.get("reasoning")
            if not isinstance(field, str) or not field.strip():
                raise RetrievalProtocolError(
                    PROVIDER_NAME, "basis entry: field is missing or blank"
                )
            if not isinstance(reasoning, str):
                raise RetrievalProtocolError(PROVIDER_NAME, "basis entry: reasoning is missing")
            citations = entry.get("citations")
            if citations is None:
                citations = []
            if not isinstance(citations, list):
                raise RetrievalProtocolError(
                    PROVIDER_NAME, "basis entry citations: expected a list"
                )
            mapped = [
                _map_citation(citation, f"basis[{field!r}] citation") for citation in citations
            ]
            for source in mapped:
                sources.setdefault(source.url, source)
            findings.append(
                RetrievalFinding(
                    field_path=field.strip(),
                    citations=tuple(mapped),
                    reasoning=reasoning,
                    confidence=_map_confidence(entry.get("confidence")),
                )
            )

        content = output.get("content")
        if output_type == "json":
            if not isinstance(content, dict):
                raise RetrievalProtocolError(
                    PROVIDER_NAME, "json output: content must be an object"
                )
            structured_output: dict[str, Any] | None = content
        elif output_type == "text":
            if not isinstance(content, str):
                raise RetrievalProtocolError(PROVIDER_NAME, "text output: content must be a string")
            # Text outputs carry a single basis entry with field 'output' (docs);
            # the text itself is preserved losslessly under the same key.
            structured_output = {"output": content}
        else:
            raise RetrievalProtocolError(PROVIDER_NAME, "output.type is not json or text")

        return ProviderRetrievalResult(
            provider_name=PROVIDER_NAME,
            status="completed",
            mode=request.mode,
            tier=request.tier,
            provider_run_id=run_id,
            sources=tuple(sources.values()),
            findings=tuple(findings),
            structured_output=structured_output,
            usage=self._build_usage(),
            warnings=_map_warnings(run.get("warnings")),
        )

    def _build_usage(self) -> RetrievalUsage:
        row = self._pricing_row
        if row is None:  # pragma: no cover - guarded by _require_dispatchable
            raise RetrievalProtocolError(PROVIDER_NAME, "pricing row missing at result")
        # Exact Decimal ceiling: one request billed in configured request bundles.
        units = int(
            (Decimal(1) / row.billing_unit.per_unit_count).to_integral_value(rounding=ROUND_CEILING)
        )
        computed = Money(row.unit_price * units)
        return RetrievalUsage(
            requests=1,
            billable_units=units,
            configured_price=row.unit_price,
            computed_cost=computed,
            provider_reported_cost=None,
        )


def _map_confidence(value: Any) -> RetrievalConfidence:
    """Exact documented vocabulary; missing or unrecognized maps to ``unknown``."""
    if isinstance(value, str):
        return _EXACT_CONFIDENCE.get(value, RetrievalConfidence.unknown)
    return RetrievalConfidence.unknown


def _map_citation(citation: Any, what: str) -> RetrievedSource:
    if not isinstance(citation, dict):
        raise RetrievalProtocolError(PROVIDER_NAME, f"{what}: expected an object")
    url = citation.get("url")
    if not isinstance(url, str) or not url.strip():
        raise RetrievalProtocolError(PROVIDER_NAME, f"{what}: url is missing")
    url = quote(url.strip(), safe=":/?#[]@!$&'()*+,;=")
    title = citation.get("title")
    excerpts = citation.get("excerpts")
    if excerpts is None:
        excerpts = []
    if not isinstance(excerpts, list) or any(not isinstance(item, str) for item in excerpts):
        raise RetrievalProtocolError(PROVIDER_NAME, f"{what}: excerpts must be a list of strings")
    if title is not None and not isinstance(title, str):
        raise RetrievalProtocolError(PROVIDER_NAME, f"{what}: title must be a string or null")
    # Task citations carry no publication date (docs, accessed 2026-08-30):
    # every source is explicitly undated, never fabricated.
    return RetrievedSource(
        url=url,
        title=title or "",
        excerpts=tuple(excerpts),
        date_basis=DateBasis.undated,
    )


def _map_warnings(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    warnings: list[str] = []
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("message"), str):
            kind = item.get("type")
            warnings.append(
                f"{kind}: {item['message']}" if isinstance(kind, str) else item["message"]
            )
    return tuple(warnings)


def _decode_json(response: TransportResponse, what: str) -> Any:
    try:
        return json.loads(response.raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RetrievalProtocolError(
            PROVIDER_NAME, f"{what}: body is not valid JSON ({type(exc).__name__})"
        ) from exc
