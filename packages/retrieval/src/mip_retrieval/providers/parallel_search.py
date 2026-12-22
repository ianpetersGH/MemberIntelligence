"""Parallel Search adapter (issue #465, slice A1).

Search-only internal provider for the Parallel Search API (``POST /v1/search``,
``x-api-key`` auth). Verified against the live vendor documentation on
2026-08-30:

- https://docs.parallel.ai/search/search-quickstart
- https://docs.parallel.ai/resources/source-policy
- https://docs.parallel.ai/api-reference/search/search (the current ``/v1/search`` reference)
- https://docs.parallel.ai/getting-started/pricing

Behavior frozen here:

- one semantic Search operation per :meth:`ParallelSearchProvider.retrieve`; only
  a proven pre-dispatch connection failure may retry inside the original deadline;
- neutral tiers ``cheap``/``standard`` -> ``turbo`` and ``deep`` -> ``advanced``;
- the objective and every (already deduplicated) query ride in one Search
  request, billed as one base request per the configured pricing row;
- ``after_date`` goes only to ``advanced_settings.source_policy.after_date``;
  no domain include/exclude policy is ever sent;
- ``max_results`` goes to ``advanced_settings.max_results`` (the documented
  location; the API default is 10);
- ``search_id`` is preserved as the provider request ID;
- valid publication dates parse to ``DateBasis.stated``; null/missing dates map
  to ``DateBasis.undated``;
- usage/cost come only from the injected, versioned pricing table — a missing
  pricing row fails closed with :class:`ConfigError`;
- the raw response body is surfaced through ``raw_capture`` as a
  :class:`RawArtifactPayload` (captured before parsing, including on error and
  protocol failures) so G1/G3 can persist it through a ``RawArtifactSink``;
- malformed JSON or structurally invalid success responses raise
  :class:`RetrievalProtocolError` carrying only structural facts — never the
  response body, request headers, or API keys.

Task create/poll/result lives in A2; raw-vault persistence (G1), content admission
(G2), and service composition (G3) remain deliberately out of scope.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import httpx
from pydantic import SecretStr, ValidationError

from mip_contracts.errors import ConfigError
from mip_contracts.retrieval import (
    DateBasis,
    ProviderRetrievalResult,
    RawArtifactKind,
    RawArtifactPayload,
    RetrievalError,
    RetrievalMode,
    RetrievalModeCapabilities,
    RetrievalOutcomeUnknown,
    RetrievalPreDispatchFailure,
    RetrievalPricingTable,
    RetrievalProtocolError,
    RetrievalProviderCapabilities,
    RetrievalProviderFailed,
    RetrievalRefused,
    RetrievalRequest,
    RetrievalTier,
    RetrievalTimeout,
    RetrievalUsage,
    RetrievedSource,
    VendorProduct,
)

from ._shared import (
    AbsoluteDeadline,
    Clock,
    RawCapturePort,
    Sleeper,
    SystemClock,
    SystemSleeper,
    retry_backoff,
)

#: Base URL of the Parallel API (GA ``/v1`` generation, not the legacy ``/v1beta``).
PARALLEL_API_BASE_URL = "https://api.parallel.ai"

#: The single endpoint this adapter talks to. No Task endpoint is ever called.
PARALLEL_SEARCH_PATH = "/v1/search"

#: Neutral-tier -> vendor Search mode mapping (issue #465 settled decision:
#: cheap and standard both map to ``turbo``; deep maps to ``advanced``).
TIER_TO_SEARCH_MODE: dict[RetrievalTier, str] = {
    RetrievalTier.cheap: "turbo",
    RetrievalTier.standard: "turbo",
    RetrievalTier.deep: "advanced",
}

#: Structural envelope tag recorded on captured raw payloads.
_RAW_ENVELOPE = "parallel.search.v1"


def parallel_search_capabilities() -> RetrievalProviderCapabilities:
    """Search-mode half of Parallel's composed capability declaration."""

    return RetrievalProviderCapabilities(
        provider="parallel",
        modes={
            RetrievalMode.search: RetrievalModeCapabilities(
                tier_products={
                    RetrievalTier.cheap: VendorProduct(name="turbo"),
                    RetrievalTier.standard: VendorProduct(name="turbo"),
                    RetrievalTier.deep: VendorProduct(name="advanced"),
                },
                supports_after_date=True,
                per_field_citations=False,
                returns_publish_dates=True,
                supports_structured_output=False,
            ),
        },
    )


class ParallelSearchProvider:
    """One provider operation per :meth:`retrieve`: one Parallel Search POST.

    Satisfies the ``RetrievalProvider`` protocol (``name``/``capabilities``/
    ``retrieve``). The HTTP client is injected — pass ``transport`` (e.g.
    ``httpx.MockTransport``) or a ready ``client``; production passes neither
    and gets a real client. The API key travels only in the ``x-api-key``
    header and is never logged, serialized, or embedded in exceptions.
    """

    name: str = "parallel"

    def __init__(
        self,
        api_key: SecretStr,
        *,
        pricing_table: RetrievalPricingTable,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
        base_url: str = PARALLEL_API_BASE_URL,
        raw_capture: RawCapturePort | None = None,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
        max_retry_attempts: int = 0,
        retry_backoff_seconds: float = 1.0,
    ) -> None:
        if not api_key.get_secret_value().strip():
            raise ValueError("api_key must be a non-empty secret")
        self._api_key = api_key
        self._pricing_table = pricing_table
        self._raw_capture = raw_capture
        self._clock = clock or SystemClock()
        self._sleeper = sleeper or SystemSleeper()
        if max_retry_attempts < 0:
            raise ValueError("max_retry_attempts cannot be negative")
        if retry_backoff_seconds <= 0:
            raise ValueError("retry_backoff_seconds must be positive")
        self._max_retry_attempts = max_retry_attempts
        self._retry_backoff_seconds = retry_backoff_seconds
        self._client = (
            client if client is not None else httpx.Client(base_url=base_url, transport=transport)
        )

    @property
    def capabilities(self) -> RetrievalProviderCapabilities:
        """Behavior per mode: this adapter speaks Search only.

        ``research`` is deliberately absent — a research-mode request is
        refused before dispatch rather than silently degraded.
        """
        return parallel_search_capabilities()

    def retrieve(self, request: RetrievalRequest) -> ProviderRetrievalResult:
        """Dispatch exactly one Search POST and map the response."""
        self._refuse_incompatible_requests(request)
        deadline = AbsoluteDeadline.for_request(request, clock=self._clock)

        payload = self._build_request_payload(request)
        headers = {
            "x-api-key": self._api_key.get_secret_value(),
            "Content-Type": "application/json",
        }

        started_at = self._clock.now()
        response = self._post_with_safe_retry(
            payload=payload,
            headers=headers,
            deadline=deadline,
        )
        duration_ms = max(0, int((self._clock.now() - started_at).total_seconds() * 1000))

        if response.status_code != 200:
            self._capture_raw(response, RawArtifactKind.error)
            raise self._classify_http_error(response)

        self._capture_raw(response, RawArtifactKind.final)
        decoded = self._decode_success_response(response)
        return self._map_success_response(request, decoded, duration_ms)

    # -- pre-dispatch guards -------------------------------------------------

    def _refuse_incompatible_requests(self, request: RetrievalRequest) -> None:
        """Reject requests this Search adapter cannot faithfully serve, pre-network."""
        if request.mode is not RetrievalMode.search:
            raise RetrievalPreDispatchFailure(
                self.name,
                f"mode {request.mode.value!r} is not supported by the Search adapter",
            )
        if request.output_schema is not None:
            raise RetrievalPreDispatchFailure(
                self.name,
                "structured output schemas are not supported by Search; "
                "refusing rather than silently dropping the schema",
            )

    def _post_with_safe_retry(
        self,
        *,
        payload: dict[str, Any],
        headers: dict[str, str],
        deadline: AbsoluteDeadline,
    ) -> httpx.Response:
        """Retry only a proven pre-dispatch connection failure.

        Read/write/protocol failures are ambiguous POST outcomes and are never
        repeated. A retry is permitted only when the original request supplied an
        absolute bound (directly or through ``timeout_seconds``).
        """

        retries = 0
        while True:
            remaining = deadline.require_pre_dispatch(self.name)
            timeout = httpx.Timeout(remaining) if remaining is not None else None
            try:
                return self._client.post(
                    PARALLEL_SEARCH_PATH,
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                )
            except httpx.ConnectError:
                if retries >= self._max_retry_attempts:
                    raise RetrievalPreDispatchFailure(
                        self.name, "connection could not be established"
                    ) from None
                retries += 1
                deadline.sleep_before_pre_dispatch_retry(
                    provider=self.name,
                    sleeper=self._sleeper,
                    requested_seconds=retry_backoff(self._retry_backoff_seconds, retries),
                )
            except httpx.TimeoutException:
                raise RetrievalTimeout(self.name, "search request timed out") from None
            except httpx.HTTPError:
                raise RetrievalOutcomeUnknown(
                    self.name, "search request failed in transit"
                ) from None

    # -- request construction -------------------------------------------------

    def _build_request_payload(self, request: RetrievalRequest) -> dict[str, Any]:
        """The outbound Search body: objective + all queries + mode + policy.

        Only the documented ``after_date`` source-policy field is sent; no
        domain include/exclude keys exist on the neutral contract, and none are
        invented here.
        """
        advanced: dict[str, Any] = {}
        if request.max_results is not None:
            advanced["max_results"] = request.max_results
        if request.source_policy.after_date is not None:
            advanced["source_policy"] = {"after_date": request.source_policy.after_date.isoformat()}

        payload: dict[str, Any] = {
            "objective": request.objective,
            "search_queries": list(request.queries),
            "mode": TIER_TO_SEARCH_MODE[request.tier],
        }
        if advanced:
            payload["advanced_settings"] = advanced
        return payload

    # -- pricing ---------------------------------------------------------------

    def _pricing_row(self, request: RetrievalRequest):
        for row in self._pricing_table.rows:
            if row.provider == self.name and row.mode is request.mode and row.tier is request.tier:
                return row
        raise ConfigError(
            f"no pricing row for provider={self.name!r} mode={request.mode.value!r} "
            f"tier={request.tier.value!r} in pricing version "
            f"{self._pricing_table.pricing_version!r}"
        )

    def _tier_product(self, tier: RetrievalTier):
        for row in self._pricing_table.rows:
            if row.provider == self.name and row.tier is tier:
                return row.billing_unit
        raise ConfigError(
            f"no pricing row for provider={self.name!r} tier={tier.value!r} "
            f"in pricing version {self._pricing_table.pricing_version!r}"
        )

    # -- response mapping ------------------------------------------------------

    def _capture_raw(self, response: httpx.Response, kind: RawArtifactKind) -> None:
        """Surface the untouched response body to the later capture boundary.

        Captured before any parsing so the body survives even when this adapter
        raises; persistence itself stays with G1/G3 via a ``RawArtifactSink``.
        """
        if self._raw_capture is None:
            return
        self._raw_capture(
            RawArtifactPayload(
                kind=kind,
                media_type="application/json",
                envelope=_RAW_ENVELOPE,
                body=response.content,
            )
        )

    def _classify_http_error(self, response: httpx.Response) -> RetrievalError:
        """Map an error status to the neutral error family, body-free.

        The error body is not embedded; a provider ``ref_id`` (when present and
        a plain string) is kept as the provider request ID so the call stays
        reconcilable. Classification only — retry policy is A3's.
        """
        ref_id = self._error_ref_id(response)
        status = response.status_code
        if status in (400, 422):
            exc: RetrievalError = RetrievalRefused(
                self.name, f"search request rejected (HTTP {status})"
            )
        elif status in (401, 403):
            exc = RetrievalRefused(
                self.name, f"authentication/authorization rejected (HTTP {status})"
            )
        elif status == 429:
            exc = RetrievalRefused(self.name, "rate limited (HTTP 429)")
        else:
            exc = RetrievalProviderFailed(self.name, f"search failed (HTTP {status})")
        if ref_id is not None:
            exc.provider_request_id = ref_id  # type: ignore[attr-defined]
        return exc

    @staticmethod
    def _error_ref_id(response: httpx.Response) -> str | None:
        """Extract a provider ref_id without embedding the response body."""
        try:
            decoded = response.json()
        except ValueError:
            return None
        if not isinstance(decoded, dict):
            return None
        error = decoded.get("error")
        if not isinstance(error, dict):
            return None
        ref_id = error.get("ref_id")
        return ref_id if isinstance(ref_id, str) and ref_id.strip() else None

    def _decode_success_response(self, response: httpx.Response) -> dict[str, Any]:
        """Parse a 200 body, raising protocol errors without the body text."""
        try:
            decoded = response.json()
        except ValueError as exc:
            raise RetrievalProtocolError(self.name, "search response is not valid JSON") from exc
        if not isinstance(decoded, dict):
            raise RetrievalProtocolError(self.name, "search response is not a JSON object")
        search_id = decoded.get("search_id")
        if not isinstance(search_id, str) or not search_id.strip():
            raise RetrievalProtocolError(
                self.name, "search response is missing a non-empty search_id"
            )
        if not isinstance(decoded.get("results"), list):
            raise RetrievalProtocolError(self.name, "search response is missing a results array")
        return decoded

    def _map_success_response(
        self,
        request: RetrievalRequest,
        decoded: dict[str, Any],
        duration_ms: int,
    ) -> ProviderRetrievalResult:
        sources = tuple(self._map_source(item) for item in decoded["results"])
        usage = self._map_usage(request)
        return ProviderRetrievalResult(
            provider_name=self.name,
            status="completed",
            mode=request.mode,
            tier=request.tier,
            provider_request_id=decoded["search_id"],
            sources=sources,
            usage=usage,
            duration_ms=duration_ms,
            warnings=self._map_warnings(decoded.get("warnings")),
        )

    def _map_source(self, item: Any) -> RetrievedSource:
        """Map one result; structural violations raise protocol errors."""
        if not isinstance(item, dict):
            raise RetrievalProtocolError(self.name, "search result entry is not a JSON object")
        excerpts = item.get("excerpts")
        if not isinstance(excerpts, list) or any(not isinstance(entry, str) for entry in excerpts):
            raise RetrievalProtocolError(
                self.name, "search result excerpts is not a list of strings"
            )
        published_at = self._parse_publish_date(item)
        try:
            return RetrievedSource(
                url=self._require_str(item, "url"),
                title=item.get("title") or "",
                excerpts=tuple(excerpts),
                published_at=published_at,
                date_basis=DateBasis.stated if published_at is not None else DateBasis.undated,
            )
        except ValidationError as exc:
            raise RetrievalProtocolError(
                self.name, "search result entry failed structural validation"
            ) from exc

    @staticmethod
    def _require_str(item: dict[str, Any], key: str) -> str:
        value = item.get(key)
        if not isinstance(value, str) or not value.strip():
            raise RetrievalProtocolError(
                ParallelSearchProvider.name, f"search result entry is missing a valid {key}"
            )
        return value

    @staticmethod
    def _parse_publish_date(item: dict[str, Any]) -> date | None:
        """Valid publication dates -> date; null/missing -> None (undated).

        A present-but-unparseable date is a structural violation, not an
        undated source: the adapter never silently reclassifies provider data.
        """
        raw = item.get("publish_date")
        if raw is None:
            return None
        if not isinstance(raw, str) or not raw.strip():
            raise RetrievalProtocolError(
                ParallelSearchProvider.name, "search result publish_date is not a date string"
            )
        text = raw.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise RetrievalProtocolError(
                ParallelSearchProvider.name, "search result publish_date is not parseable"
            ) from exc
        if parsed.tzinfo is None:
            raise RetrievalProtocolError(
                ParallelSearchProvider.name, "search result publish_date is missing a timezone"
            )
        return parsed.date()

    def _map_usage(self, request: RetrievalRequest) -> RetrievalUsage:
        """Bill one Search request per the configured (versioned) pricing row.

        All queries ride in one request, so the base billing unit count is 1
        regardless of query count. Provider usage SKUs (e.g. additional-result
        counts) remain visible in the captured raw payload; composing them into
        cost is deferred to A3. Missing pricing fails closed.
        """
        row = self._pricing_row(request)
        billable_units = 1
        computed = row.unit_price * Decimal(billable_units)
        return RetrievalUsage(
            requests=1,
            billable_units=billable_units,
            configured_price=row.unit_price,
            computed_cost=computed,
        )

    @staticmethod
    def _map_warnings(raw: Any) -> tuple[str, ...]:
        if raw is None:
            return ()
        if not isinstance(raw, list):
            raise RetrievalProtocolError(
                ParallelSearchProvider.name, "search warnings field is not a list"
            )
        warnings: list[str] = []
        for entry in raw:
            if not isinstance(entry, dict) or not isinstance(entry.get("message"), str):
                raise RetrievalProtocolError(
                    ParallelSearchProvider.name, "search warning entry is not a valid object"
                )
            kind = entry.get("type")
            warnings.append(
                f"{kind}: {entry['message']}" if isinstance(kind, str) else entry["message"]
            )
        return tuple(warnings)


__all__ = [
    "PARALLEL_API_BASE_URL",
    "PARALLEL_SEARCH_PATH",
    "TIER_TO_SEARCH_MODE",
    "ParallelSearchProvider",
    "parallel_search_capabilities",
]
