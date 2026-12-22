"""Core retrieval contracts (Architecture C.1, Issue #465).

Provider-neutral contract vocabulary for web and research retrieval:
- :class:`RetrievalMode`, :class:`RetrievalTier`, :class:`DateBasis`, :class:`RetrievalConfidence`
- :class:`SourcePolicy` (contains ``after_date`` only; domain include/exclude fields are absent)
- :class:`RetrievalRequest`
- :class:`RetrievedSource`
- :class:`RetrievalFinding`
- :class:`RetrievalUsage`
- :class:`ProviderRetrievalResult` and :class:`AdmittedRetrievalResult`
- per-mode capabilities: :class:`VendorProduct`, :class:`RetrievalModeCapabilities`,
  :class:`RetrievalProviderCapabilities`
- dated/versioned pricing configuration: :class:`BillingUnitKind`,
  :class:`RetrievalBillingUnit`, :class:`RetrievalPricingEntry`, :class:`RetrievalPricingTable`
- retrieval error family under :class:`RetrievalError` (slice C3), distinguishable from
  the LLM error family: pre-dispatch, outcome-unknown, timeout, provider failure,
  cancellation, refusal/action-required, malformed provider protocol
- boundary models: :class:`RawArtifactKind`, :class:`RawArtifactPayload`,
  :class:`RawArtifactReceipt`, :class:`AdmissionOutcome`, :class:`AdmissionDecision`,
  :class:`RetrievalQuarantineRecord`
- protocols composing the mandatory order provider operation → raw capture →
  normalization/admission → admitted result: :class:`RetrievalProvider`,
  :class:`RawArtifactSink`, :class:`ContentAdmission`, :class:`RetrievalService`
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, ContextManager, Iterable, Protocol, runtime_checkable
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from .errors import MipError
from .ids import (
    Money,
    RetrievalBatchId,
    RetrievalCallEventId,
    RetrievalCallId,
    RetrievalQuarantineId,
    RetrievalResultId,
)
from .source_chassis import canonical_json


class RetrievalMode(StrEnum):
    """The mode of retrieval requested from a provider."""

    search = "search"
    research = "research"


class RetrievalTier(StrEnum):
    """Provider-neutral retrieval execution tiers."""

    cheap = "cheap"
    standard = "standard"
    deep = "deep"


class DateBasis(StrEnum):
    """Date basis for a retrieved source's publication date."""

    stated = "stated"
    undated = "undated"


class RetrievalConfidence(StrEnum):
    """Normalized provider-neutral retrieval confidence.

    ``unknown`` is the mandatory safe representation for missing or unrecognized
    provider confidence; adapters must map anything they cannot interpret to it
    and must never invent a confidence tier the provider did not report.
    """

    high = "high"
    medium = "medium"
    low = "low"
    unknown = "unknown"


def normalize_http_url(url: str) -> str:
    """Validate that ``url`` is a valid HTTP(S) URL and normalize scheme, host, and default ports."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    trimmed = url.strip()
    if not trimmed:
        raise ValueError("URL cannot be empty")

    if any(c.isspace() for c in trimmed):
        raise ValueError(f"Invalid URL {trimmed!r}: contains whitespace")

    parts = urlsplit(trimmed)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Invalid URL scheme {parts.scheme!r}: must be 'http' or 'https'")

    if not parts.netloc or not parts.hostname:
        raise ValueError(f"Invalid URL {trimmed!r}: missing hostname")

    if parts.username or parts.password:
        raise ValueError("URL must not contain user credentials")

    hostname = parts.hostname.lower()
    port = parts.port

    host_str = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname

    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443) or port is None:
        netloc = host_str
    else:
        netloc = f"{host_str}:{port}"

    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))


def canonical_schema_json(schema: dict[str, Any]) -> str:
    """Produce deterministic canonical JSON representation for an output schema."""
    return json.dumps(schema, sort_keys=True, separators=(",", ":"))


def canonical_schema_checksum(schema: dict[str, Any]) -> str:
    """Compute the SHA-256 hex digest of the canonical JSON representation of a schema."""
    canonical = canonical_schema_json(schema)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class SourcePolicy(BaseModel):
    """Outbound source policy for retrieval requests.

    Contains ``after_date`` only. Domain include/exclude fields are deliberately absent (issue #465).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    after_date: date | None = None


class RetrievedSource(BaseModel):
    """A single source returned by a retrieval provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    title: str = ""
    excerpts: tuple[str, ...] = ()
    published_at: date | None = None
    date_basis: DateBasis

    @field_validator("url", mode="before")
    @classmethod
    def _validate_url(cls, v: Any) -> str:
        return normalize_http_url(v)

    @field_validator("excerpts", mode="before")
    @classmethod
    def _validate_excerpts(cls, v: Any) -> tuple[str, ...]:
        if isinstance(v, (list, tuple)):
            return tuple(str(x) for x in v if str(x).strip())
        if isinstance(v, str):
            trimmed = v.strip()
            return (trimmed,) if trimmed else ()
        return ()

    @model_validator(mode="after")
    def _validate_date_basis(self) -> RetrievedSource:
        if self.date_basis is DateBasis.stated:
            if self.published_at is None:
                raise ValueError("published_at is required when date_basis is 'stated'")
        elif self.date_basis is DateBasis.undated and self.published_at is not None:
            raise ValueError("published_at must be None when date_basis is 'undated'")
        return self


class RetrievalFinding(BaseModel):
    """A structured finding extracted from retrieval sources.

    ``citations`` preserves the per-field citation material a provider returns:
    each citation is a full :class:`RetrievedSource` (validated URL plus title,
    excerpts, and publication date where the provider supplies them). Bare URL
    strings are accepted as a convenience and coerce to a URL-only citation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_path: str
    citations: tuple[RetrievedSource, ...] = ()
    reasoning: str = ""
    confidence: RetrievalConfidence

    @field_validator("field_path", mode="before")
    @classmethod
    def _validate_field_path(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("field_path must be a non-empty string")
        return v.strip()

    @field_validator("citations", mode="before")
    @classmethod
    def _validate_citations(cls, v: Any) -> tuple[RetrievedSource, ...]:
        if isinstance(v, str):
            v = (v,)
        if not isinstance(v, (list, tuple)):
            raise ValueError(
                "citations must be a sequence of RetrievedSource values or URL strings"
            )
        citations: list[RetrievedSource] = []
        for item in v:
            if isinstance(item, RetrievedSource):
                citations.append(item)
            elif isinstance(item, BaseModel) and not isinstance(item, RetrievedSource):
                raise ValueError("citations entries must be RetrievedSource values or URL strings")
            elif isinstance(item, str):
                citations.append(
                    RetrievedSource(url=normalize_http_url(item), date_basis=DateBasis.undated)
                )
            elif isinstance(item, dict):
                citations.append(RetrievedSource.model_validate(item))
            else:
                raise ValueError("citations entries must be RetrievedSource values or URL strings")
        return tuple(citations)


def effective_deadline(
    request: RetrievalRequest,
    *,
    now: datetime,
) -> datetime | None:
    """The binding deadline for ``request`` when both bounds are set: earliest wins.

    Precedence rule (blocking check #8): ``timeout_seconds`` and an absolute
    ``deadline`` may coexist; the binding limit is the earlier of ``now +
    timeout_seconds`` and ``deadline``. ``now`` must be timezone-aware, matching
    the request's own deadline validation. Returns ``None`` when neither bound is
    set.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    timeout_bound = (
        now + timedelta(seconds=request.timeout_seconds)
        if request.timeout_seconds is not None
        else None
    )
    bounds = [b for b in (timeout_bound, request.deadline) if b is not None]
    if not bounds:
        return None
    return min(bounds)


class RetrievalUsage(BaseModel):
    """Usage and cost metrics for a retrieval call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requests: int = Field(default=1, ge=0)
    billable_units: int = Field(default=0, ge=0)
    configured_price: Money | None = None
    computed_cost: Money = Field(default_factory=lambda: Money(0))
    provider_reported_cost: Money | None = None

    @model_validator(mode="after")
    def _validate_costs(self) -> RetrievalUsage:
        if self.configured_price is not None and self.configured_price < Decimal(0):
            raise ValueError("configured_price cannot be negative")
        if self.computed_cost < Decimal(0):
            raise ValueError("computed_cost cannot be negative")
        if self.provider_reported_cost is not None and self.provider_reported_cost < Decimal(0):
            raise ValueError("provider_reported_cost cannot be negative")
        return self


class RetrievalRequest(BaseModel):
    """Inbound request to the retrieval subsystem."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    objective: str
    queries: tuple[str, ...]
    mode: RetrievalMode
    tier: RetrievalTier = RetrievalTier.standard
    output_schema: dict[str, Any] | None = None
    schema_id: str | None = None
    schema_version: str | None = None
    schema_checksum: str | None = None
    source_policy: SourcePolicy = Field(default_factory=SourcePolicy)
    max_results: int | None = Field(default=None, ge=1)
    timeout_seconds: float | None = Field(default=None, gt=0)
    deadline: datetime | None = None
    idempotency_key: str

    @field_validator("deadline", mode="before")
    @classmethod
    def _validate_deadline(cls, v: Any) -> Any:
        """Absolute deadlines must be timezone-aware (blocking check #8)."""
        if v is None:
            return None
        if isinstance(v, datetime):
            if v.tzinfo is None:
                raise ValueError("deadline datetime must be timezone-aware")
            return v
        if isinstance(v, str):
            trimmed = v.strip()
            if not trimmed:
                raise ValueError("deadline cannot be empty")
            parsed = datetime.fromisoformat(trimmed.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("deadline datetime must be timezone-aware")
            return parsed
        raise ValueError("deadline must be a timezone-aware datetime")

    @field_validator("objective", mode="before")
    @classmethod
    def _validate_objective(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("objective must be a non-empty string")
        return v.strip()

    @field_validator("idempotency_key", mode="before")
    @classmethod
    def _validate_idempotency_key(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        return v.strip()

    @field_validator("queries", mode="before")
    @classmethod
    def _validate_queries(cls, v: Any) -> tuple[str, ...]:
        if not isinstance(v, (list, tuple)):
            if isinstance(v, str):
                v = [v]
            else:
                raise ValueError("queries must be a sequence of non-empty strings")
        seen: set[str] = set()
        deduped: list[str] = []
        for item in v:
            if not isinstance(item, str):
                raise ValueError("each query must be a string")
            trimmed = item.strip()
            if not trimmed:
                raise ValueError("query cannot be empty or whitespace-only")
            if trimmed not in seen:
                seen.add(trimmed)
                deduped.append(trimmed)
        if not deduped:
            raise ValueError("queries must contain at least one non-empty query")
        return tuple(deduped)

    @model_validator(mode="after")
    def _validate_schema(self) -> RetrievalRequest:
        if self.output_schema is None:
            if (
                self.schema_id is not None
                or self.schema_version is not None
                or self.schema_checksum is not None
            ):
                raise ValueError(
                    "schema_id, schema_version, and schema_checksum must be None when output_schema is not provided"
                )
        else:
            if not isinstance(self.output_schema, dict) or not self.output_schema:
                raise ValueError("output_schema must be a non-empty dictionary")
            if not self.schema_id or not self.schema_id.strip():
                raise ValueError(
                    "schema_id is required and cannot be empty when output_schema is provided"
                )
            if not self.schema_version or not self.schema_version.strip():
                raise ValueError(
                    "schema_version is required and cannot be empty when output_schema is provided"
                )
            if not self.schema_checksum or not self.schema_checksum.strip():
                raise ValueError("schema_checksum is required when output_schema is provided")
            expected_checksum = canonical_schema_checksum(self.output_schema)
            if self.schema_checksum != expected_checksum:
                raise ValueError(
                    f"schema_checksum mismatch: expected {expected_checksum!r}, got {self.schema_checksum!r}"
                )
        return self


def retrieval_request_checksum(request: RetrievalRequest) -> str:
    """Checksum the canonical serialized request shared by planning and durable intent."""
    if not isinstance(request, RetrievalRequest):
        raise TypeError("request must be a RetrievalRequest")
    document = canonical_json(request.model_dump(mode="json"))
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def _pricing_rows_checksum(rows: tuple[RetrievalPricingEntry, ...]) -> str:
    """Canonical JSON checksum over pricing rows, independent of row order."""
    dumps = sorted(row.model_dump_json() for row in rows)
    return hashlib.sha256("\n".join(dumps).encode("utf-8")).hexdigest()


class VendorProduct(BaseModel):
    """A vendor's concrete product a neutral tier maps to.

    ``name`` is the vendor's product name (e.g. a Parallel search mode) and ``product`` an
    optional vendor product family. Both are plain strings so any synthetic second provider
    is representable without changing these definitions.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    product: str | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("vendor product name must be a non-empty string")
        return v.strip()


class RetrievalModeCapabilities(BaseModel):
    """What one provider offers for one :class:`RetrievalMode`.

    Capabilities describe provider behavior only. They contain no prices and never
    disable local content admission.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tier_products: dict[RetrievalTier, VendorProduct]
    supports_after_date: bool
    per_field_citations: bool
    returns_publish_dates: bool
    supports_structured_output: bool

    @field_validator("tier_products")
    @classmethod
    def _validate_tier_products(
        cls, v: dict[RetrievalTier, VendorProduct]
    ) -> dict[RetrievalTier, VendorProduct]:
        if not v:
            raise ValueError("tier_products must contain at least one tier mapping")
        # Two neutral tiers MAY map to the same vendor product (issue #465 settled
        # Search mapping: both cheap and standard map to "turbo"). Tier keys are
        # already unique by dict construction; no product-name uniqueness is imposed.
        return v


class RetrievalProviderCapabilities(BaseModel):
    """Provider capability declaration keyed strictly by mode.

    Behavior that differs between modes (tier mappings, after-date support, citations,
    publish dates, structured output) lives per mode here — never in global booleans.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    modes: dict[RetrievalMode, RetrievalModeCapabilities]

    @field_validator("provider", mode="before")
    @classmethod
    def _validate_provider(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("provider name must be a non-empty string")
        return v.strip()

    @field_validator("modes")
    @classmethod
    def _validate_modes(
        cls, v: dict[RetrievalMode, RetrievalModeCapabilities]
    ) -> dict[RetrievalMode, RetrievalModeCapabilities]:
        if not v:
            raise ValueError("modes must contain at least one mode entry")
        return v


class BillingUnitKind(StrEnum):
    """Closed vocabulary of billing-unit semantics for dry-run cost calculations."""

    requests = "requests"
    results = "results"
    custom = "custom"


class RetrievalBillingUnit(BaseModel):
    """The billing unit a price is denominated in, with any fixed count."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: BillingUnitKind
    name: str
    per_unit_count: Decimal = Field(default=Decimal(1))

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("billing unit name must be a non-empty string")
        return v.strip()

    @field_validator("per_unit_count")
    @classmethod
    def _validate_per_unit_count(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("per_unit_count must be a finite number")
        if v < 0:
            raise ValueError("per_unit_count cannot be negative")
        return v


class RetrievalPricingEntry(BaseModel):
    """One dated, versioned price row for a provider/mode/tier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    mode: RetrievalMode
    tier: RetrievalTier
    unit_price: Money
    billing_unit: RetrievalBillingUnit

    @field_validator("provider", mode="before")
    @classmethod
    def _validate_provider(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("provider must be a non-empty string")
        return v.strip()

    @field_validator("unit_price")
    @classmethod
    def _validate_unit_price(cls, v: Money) -> Money:
        if not v.is_finite():
            raise ValueError("unit_price must be a finite number")
        if v < 0:
            raise ValueError("unit_price cannot be negative")
        return v


class RetrievalPricingTable(BaseModel):
    """A dated, versioned snapshot of retrieval prices.

    ``pricing_config_checksum`` is the SHA-256 of the canonical JSON of ``rows``; it is
    recomputed on construction (so callers never pass it) and verified on every
    deserialization, so later execution can persist the exact pricing snapshot used.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    pricing_version: str
    effective_at: datetime | date
    rows: tuple[RetrievalPricingEntry, ...]
    pricing_config_checksum: str = ""

    @field_validator("pricing_version", mode="before")
    @classmethod
    def _validate_pricing_version(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("pricing_version must be a non-empty string")
        return v.strip()

    @field_validator("effective_at", mode="before")
    @classmethod
    def _validate_effective_at(cls, v: Any) -> Any:
        # Normalize before union coercion so a date string never becomes a naive datetime
        # (which dict-lax validation would otherwise coerce and then reject).
        if isinstance(v, datetime):
            if v.tzinfo is None:
                raise ValueError("effective_at datetime must be timezone-aware")
            return v
        if isinstance(v, date):
            return v
        if isinstance(v, str):
            trimmed = v.strip()
            if not trimmed:
                raise ValueError("effective_at cannot be empty")
            if "T" not in trimmed and " " not in trimmed:
                try:
                    return date.fromisoformat(trimmed)
                except ValueError as exc:
                    raise ValueError(f"invalid effective_at date {trimmed!r}") from exc
            parsed = datetime.fromisoformat(trimmed.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("effective_at datetime must be timezone-aware")
            return parsed
        raise ValueError("effective_at must be a date or timezone-aware datetime")

    @field_validator("rows")
    @classmethod
    def _validate_rows(
        cls, v: tuple[RetrievalPricingEntry, ...]
    ) -> tuple[RetrievalPricingEntry, ...]:
        if not v:
            raise ValueError("rows must contain at least one pricing entry")
        seen: set[tuple[str, RetrievalMode, RetrievalTier]] = set()
        for row in v:
            key = (row.provider, row.mode, row.tier)
            if key in seen:
                raise ValueError(
                    f"duplicate pricing row for provider {row.provider!r}, {row.tier.value} tier in {row.mode.value} mode"
                )
            seen.add(key)
        return v

    @model_validator(mode="after")
    def _validate_checksum(self) -> RetrievalPricingTable:
        expected = _pricing_rows_checksum(self.rows)
        if not self.pricing_config_checksum:
            # Derive on construction. Frozen model, so bypass the frozen setter for the
            # derived value only; returning self keeps __init__ semantics intact.
            object.__setattr__(self, "pricing_config_checksum", expected)
        elif self.pricing_config_checksum != expected:
            raise ValueError(
                f"pricing_config_checksum mismatch: expected {expected!r}, "
                f"got {self.pricing_config_checksum!r}"
            )
        return self

    @classmethod
    def checksum_for_rows(cls, rows: Iterable[RetrievalPricingEntry]) -> str:
        """The pricing snapshot checksum for ``rows`` without building a table."""
        return _pricing_rows_checksum(tuple(rows))


class ProviderRetrievalResult(BaseModel):
    """Raw provider result payload before local content admission.

    ``mode``/``tier`` record the neutral request vocabulary the result answers, so
    the mandatory raw-capture boundary can persist exactly what was dispatched and
    reconciliation can reconstruct the call without re-deriving it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_name: str
    status: str
    mode: RetrievalMode
    tier: RetrievalTier
    provider_request_id: str | None = None
    provider_run_id: str | None = None
    sources: tuple[RetrievedSource, ...] = ()
    findings: tuple[RetrievalFinding, ...] = ()
    structured_output: dict[str, Any] | None = None
    usage: RetrievalUsage = Field(default_factory=RetrievalUsage)
    duration_ms: int | None = Field(default=None, ge=0)
    warnings: tuple[str, ...] = ()

    @field_validator("provider_name", mode="before")
    @classmethod
    def _validate_provider_name(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("provider_name must be a non-empty string")
        return v.strip()

    @field_validator("status", mode="before")
    @classmethod
    def _validate_status(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("status must be a non-empty string")
        return v.strip()


class AdmittedRetrievalResult(BaseModel):
    """Provider-neutral retrieval result admitted for caller use."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sources: tuple[RetrievedSource, ...] = ()
    findings: tuple[RetrievalFinding, ...] = ()
    structured_output: dict[str, Any] | None = None
    usage: RetrievalUsage = Field(default_factory=RetrievalUsage)
    duration_ms: int | None = Field(default=None, ge=0)
    warnings: tuple[str, ...] = ()


# --------------------------------------------------------------------------------------
# Retrieval errors (slice C3, issue #465)
#
# A retrieval-specific family under MipError. Deliberately NOT subclasses of the LLM
# family: similar names describe different dispatch semantics (a research Task run is
# create/poll/fetch, not one HTTP call), and collapsing them would make a shared retry
# rule lie about which failures are safe to repeat.
# --------------------------------------------------------------------------------------


class RetrievalError(MipError):
    """Root of the retrieval error family."""


class RetrievalPreDispatchFailure(RetrievalError):
    """Proven: the provider operation never left this process.

    Safe to retry within the deadline — no remote state can exist.
    """

    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(f"{provider} pre-dispatch failure: {reason}")
        self.provider = provider
        self.reason = reason


class RetrievalOutcomeUnknown(RetrievalError):
    """An ambiguous dispatch: the provider may or may not have started work.

    Automatic retry could double-spend. Reconcile out of band via the known remote
    identifier; ``provider_run_id`` is set as soon as the provider exposed one.
    """

    def __init__(
        self,
        provider: str,
        reason: str,
        *,
        provider_run_id: str | None = None,
        provider_request_id: str | None = None,
    ) -> None:
        super().__init__(f"{provider} outcome unknown: {reason}")
        self.provider = provider
        self.reason = reason
        self.provider_run_id = provider_run_id
        self.provider_request_id = provider_request_id


class RetrievalTimeout(RetrievalOutcomeUnknown):
    """The deadline passed with no terminal provider status.

    Treated as outcome-unknown, never as a clean failure: if a remote run ID is known
    the call stays reconcilable instead of silently re-spending.
    """


class RetrievalProviderFailed(RetrievalError):
    """The provider declared a terminal failure for the operation.

    ``detail`` carries only safe provider-reported diagnostics — never request
    headers, credentials, or unredacted provider bodies.
    """

    def __init__(
        self,
        provider: str,
        detail: str,
        *,
        provider_run_id: str | None = None,
        provider_request_id: str | None = None,
    ) -> None:
        super().__init__(f"{provider} failed: {detail}")
        self.provider = provider
        self.detail = detail
        self.provider_run_id = provider_run_id
        self.provider_request_id = provider_request_id


class RetrievalCancelled(RetrievalError):
    """The operation was cancelled — locally or by the provider."""

    def __init__(
        self,
        provider: str,
        reason: str = "cancelled",
        *,
        provider_run_id: str | None = None,
    ) -> None:
        super().__init__(f"{provider} cancelled: {reason}")
        self.provider = provider
        self.reason = reason
        self.provider_run_id = provider_run_id


class RetrievalRefused(RetrievalError):
    """The provider refused the operation or demands action before it can proceed.

    Action-required states surface here with ``action_required`` naming the
    provider-declared action (e.g. a verification step); the string is provider
    vocabulary, not an instruction this system executes.
    """

    def __init__(
        self,
        provider: str,
        reason: str,
        *,
        action_required: str | None = None,
        provider_run_id: str | None = None,
    ) -> None:
        super().__init__(f"{provider} refused: {reason}")
        self.provider = provider
        self.reason = reason
        self.action_required = action_required
        self.provider_run_id = provider_run_id


class RetrievalProtocolError(RetrievalError):
    """The provider's response violates the expected protocol shape.

    ``detail`` carries only structural facts (what was expected, what arrived);
    unredacted provider bodies are never embedded.
    """

    def __init__(self, provider: str, detail: str) -> None:
        super().__init__(f"{provider} protocol error: {detail}")
        self.provider = provider
        self.detail = detail


# --------------------------------------------------------------------------------------
# Raw capture and admission boundary models (slice C3)
# --------------------------------------------------------------------------------------


class RawArtifactKind(StrEnum):
    """Closed vocabulary of provider payloads captured verbatim."""

    create = "create"
    final = "final"
    error = "error"


class RawArtifactPayload(BaseModel):
    """Provider raw material exactly as captured, handed to a :class:`RawArtifactSink`.

    ``envelope`` records the structural shape of the capture (endpoint/decoder
    vocabulary the sink needs to store it correctly); ``body`` is the uninterpreted
    provider payload, which the sink encrypts — this model never claims it is safe.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: RawArtifactKind
    media_type: str
    envelope: str = ""
    body: bytes

    @field_validator("media_type", mode="before")
    @classmethod
    def _validate_media_type(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("media_type must be a non-empty string")
        return v.strip()

    @field_validator("body")
    @classmethod
    def _validate_body(cls, v: bytes) -> bytes:
        if not v:
            raise ValueError("body cannot be empty")
        return v


class RawArtifactReceipt(BaseModel):
    """Immutable receipt for captured raw provider material.

    Carries location/checksum metadata only — never encryption keys. ``checksum`` is
    the SHA-256 of the stored ciphertext, so integrity is verifiable without ever
    holding the key.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str
    checksum: str
    byte_size: int = Field(ge=1)
    created_at: datetime

    @field_validator("artifact_id", mode="before")
    @classmethod
    def _validate_artifact_id(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("artifact_id must be a non-empty string")
        return v.strip()

    @field_validator("checksum", mode="before")
    @classmethod
    def _validate_checksum(cls, v: Any) -> str:
        if not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("checksum must be a SHA-256 hex digest")
        return v

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, v: Any) -> Any:
        if isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("created_at datetime must be timezone-aware")
        return v


class AdmissionOutcome(StrEnum):
    """Closed vocabulary of content-admission decisions."""

    admitted = "admitted"
    rejected = "rejected"
    quarantined = "quarantined"


class AdmissionDisposition(StrEnum):
    """How one admission rule treats matching caller-visible content."""

    retain = "retain"
    redact_token = "redact_token"
    drop_container = "drop_container"


class QuarantineRule(StrEnum):
    """Closed vocabulary of content rules that can quarantine or reject material.

    Content-based and domain-independent by mandate (issue #465): there is no
    hostname/domain value here and none may be added.
    """

    email = "email"
    phone = "phone"
    #: Retired by ADR-0029 (issue #589): street addresses are admissible content and the
    #: shared scanner no longer reports them. Kept so quarantine rows written before the
    #: change still read back; no current execution path emits it.
    street_address = "street_address"


class AdmissionPolicy(BaseModel):
    """Per-rule admission behavior with a rule-independent incomplete-scan fallback.

    Sourced contact material is admissible by default under #616. Callers can still select
    token redaction or container dropping per rule; an incomplete scan always drops the
    smallest schema-valid container because its contents could not be classified.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    email: AdmissionDisposition = AdmissionDisposition.retain
    phone: AdmissionDisposition = AdmissionDisposition.retain
    scan_incomplete: AdmissionDisposition = AdmissionDisposition.drop_container

    @field_validator("scan_incomplete")
    @classmethod
    def _validate_scan_incomplete(cls, v: AdmissionDisposition) -> AdmissionDisposition:
        if v is not AdmissionDisposition.drop_container:
            raise ValueError("scan_incomplete must drop its container")
        return v

    def disposition_for(self, rule: QuarantineRule) -> AdmissionDisposition:
        """Return the current disposition for one active contact rule."""
        if rule is QuarantineRule.email:
            return self.email
        if rule is QuarantineRule.phone:
            return self.phone
        return AdmissionDisposition.drop_container


class RetrievalRedactionRecord(BaseModel):
    """Plaintext-free audit of contact content retained or surgically redacted.

    The historical class name is retained for wire compatibility. ``disposition=retain``
    is informational handling evidence, not a claim that caller-visible text was rewritten.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule: QuarantineRule
    location: str
    count: int = Field(ge=1)
    digest: str
    disposition: AdmissionDisposition = AdmissionDisposition.redact_token
    retained: bool = True

    @field_validator("location", mode="before")
    @classmethod
    def _validate_location(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("location must be a non-empty string")
        return v.strip()

    @field_validator("digest", mode="before")
    @classmethod
    def _validate_digest(cls, v: Any) -> str:
        if not isinstance(v, str) or len(v) != 16 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("digest must be a 16-character SHA-256 prefix")
        return v

    @field_validator("retained")
    @classmethod
    def _validate_retained(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("redaction records describe retained content")
        return v

    @field_validator("disposition")
    @classmethod
    def _validate_disposition(cls, v: AdmissionDisposition) -> AdmissionDisposition:
        if v is AdmissionDisposition.drop_container:
            raise ValueError("redaction records cannot describe dropped containers")
        return v


class RetrievalQuarantineRecord(BaseModel):
    """Redacted evidence for content admission did not pass.

    No prohibited plaintext: ``detail`` records rule, structural path, and a digest /
    redacted description only. ``source_url`` is present only when the URL itself is
    safe (adapters pass a validated :class:`RetrievedSource` URL or omit the field).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule: QuarantineRule
    location: str
    source_url: str | None = None
    detail: str = ""
    retained: bool = False
    detected_at: datetime

    @field_validator("location", mode="before")
    @classmethod
    def _validate_location(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("location must be a non-empty string")
        return v.strip()

    @field_validator("source_url", mode="before")
    @classmethod
    def _validate_source_url(cls, v: Any) -> str | None:
        if v is None:
            return None
        return normalize_http_url(v)

    @field_validator("detected_at", mode="before")
    @classmethod
    def _validate_detected_at(cls, v: Any) -> Any:
        if isinstance(v, datetime):
            if v.tzinfo is None:
                raise ValueError("detected_at datetime must be timezone-aware")
            return v
        if isinstance(v, str):
            trimmed = v.strip()
            if not trimmed:
                raise ValueError("detected_at cannot be empty")
            parsed = datetime.fromisoformat(trimmed.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("detected_at datetime must be timezone-aware")
            return parsed
        raise ValueError("detected_at must be a timezone-aware datetime")


class AdmissionDecision(BaseModel):
    """The outcome of mandatory content admission for one result.

    ``admitted`` carries the sanitized result: present for ``admitted`` (full
    content), present for ``quarantined`` (content after the deterministic
    section/finding drops recorded in ``quarantines``), and ``None`` for
    ``rejected``. This is the unambiguous path from a decision to exactly the
    content a caller may see.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: AdmissionOutcome
    admitted: AdmittedRetrievalResult | None = None
    quarantines: tuple[RetrievalQuarantineRecord, ...] = ()
    redactions: tuple[RetrievalRedactionRecord, ...] = ()

    @model_validator(mode="after")
    def _validate_admitted(self) -> AdmissionDecision:
        if self.outcome is AdmissionOutcome.rejected and self.admitted is not None:
            raise ValueError("a rejected decision cannot carry an admitted result")
        if self.outcome is AdmissionOutcome.admitted and self.admitted is None:
            raise ValueError("an admitted decision must carry the admitted result")
        return self


# --------------------------------------------------------------------------------------
# Retrieval store records (slice C4, issue #465)
#
# The durable model for the dedicated retrieval evaluation store. These records map
# 1:1 onto the issue's minimum durable model (retrieval_batch / retrieval_call /
# retrieval_call_event / retrieval_result / retrieval_quarantine); the Postgres
# implementation (D2/D3) and its migration stream (D1) are separate slices. Records
# carry references and checksums only — never raw provider material, keys, or
# prohibited plaintext.
# --------------------------------------------------------------------------------------


class RetrievalCallEventKind(StrEnum):
    """Closed append-only event vocabulary for one retrieval call.

    A call's history is exactly: an intent, optional polls, optionally a timeout or
    a reconciliation, and at most one terminal event. Nothing else may be appended.
    """

    call_intent = "call_intent"
    dispatch = "dispatch"
    poll = "poll"
    provider_id_observed = "provider_id_observed"
    timeout = "timeout"
    reconciliation = "reconciliation"
    terminal = "terminal"


class RetrievalArtifactRole(StrEnum):
    """Which side of admission a stored artifact belongs to."""

    raw = "raw"
    admitted = "admitted"


class RetrievalArtifactReference(BaseModel):
    """A content-addressed reference to one stored artifact (raw or admitted).

    Location + role + checksum + size only — the retrieval store never holds
    encryption keys, and never re-stores artifact bytes.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str
    role: RetrievalArtifactRole
    checksum: str
    byte_size: int = Field(ge=1)

    @field_validator("artifact_id", mode="before")
    @classmethod
    def _validate_artifact_id(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("artifact_id must be a non-empty string")
        return v.strip()

    @field_validator("checksum", mode="before")
    @classmethod
    def _validate_checksum(cls, v: Any) -> str:
        if not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("checksum must be a SHA-256 hex digest")
        return v


class RetrievalCallStatus(StrEnum):
    """Closed lifecycle of one retrieval call as the store sees it."""

    intent_recorded = "intent_recorded"
    dispatched = "dispatched"
    outcome_unknown = "outcome_unknown"
    reconciled = "reconciled"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class RetrievalExecutionPolicy(BaseModel):
    """Durable, immutable execution authority for one verified cohort and deployment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: str = Field(min_length=1)
    policy_version: int = Field(ge=1, strict=True)
    created_at: datetime
    budget_ceiling_money: Money = Field(gt=0)
    budget_ceiling_calls: int = Field(ge=1, le=9_223_372_036_854_775_807, strict=True)
    cohort_scope_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    cohort_scope_label: str = Field(min_length=1)
    provider_set: tuple[str, ...] = Field(min_length=1)
    config_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    pricing_version: str = Field(min_length=1)
    pricing_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    database_name: str = Field(min_length=1)
    cluster_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    runtime_role: str = Field(min_length=1)
    superseded_by: str | None = None

    @model_validator(mode="after")
    def _validate_authority(self) -> RetrievalExecutionPolicy:
        if self.created_at.tzinfo is None or not self.budget_ceiling_money.is_finite():
            raise ValueError("policy requires an aware timestamp and finite money bound")
        if any(not name.strip() for name in self.provider_set):
            raise ValueError("policy provider names must be non-empty")
        if len(set(self.provider_set)) != len(self.provider_set):
            raise ValueError("policy providers must be unique")
        if self.superseded_by == self.policy_id:
            raise ValueError("policy cannot supersede itself")
        return self


class RetrievalBatch(BaseModel):
    """A sealed retrieval evaluation batch with an optional historical policy binding.

    ``manifest_checksum`` pins the exact sealed manifest the batch was planned from;
    version/checksum pairs pin the configuration, schema, and pricing snapshots used.
    ``requested_ceiling`` preserves historical rows and records the policy's call
    ceiling for new executions; totals and costs fill in as calls complete.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: RetrievalBatchId
    manifest_checksum: str
    config_version: str
    config_checksum: str
    pricing_version: str
    pricing_checksum: str
    schema_version: str
    schema_checksum: str
    requested_ceiling: int = Field(ge=1)
    policy_id: str | None = Field(default=None, min_length=1)
    policy_version: int | None = Field(default=None, ge=1, strict=True)
    created_at: datetime
    sealed_at: datetime | None = None
    total_calls: int = Field(default=0, ge=0)
    completed_calls: int = Field(default=0, ge=0)
    failed_calls: int = Field(default=0, ge=0)
    computed_cost: Money = Field(default_factory=lambda: Money(0))
    provider_reported_cost: Money | None = None

    @field_validator("batch_id", mode="before")
    @classmethod
    def _validate_batch_id(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("batch_id must be a non-empty string")
        return v.strip()

    @field_validator("manifest_checksum", mode="before")
    @classmethod
    def _validate_manifest_checksum(cls, v: Any) -> str:
        if not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("manifest_checksum must be a SHA-256 hex digest")
        return v

    @field_validator("config_version", "schema_version", "pricing_version", mode="before")
    @classmethod
    def _validate_version(cls, v: Any, info: ValidationInfo) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{info.field_name} must be a non-empty string")
        return v.strip()

    @field_validator("config_checksum", "schema_checksum", "pricing_checksum", mode="before")
    @classmethod
    def _validate_snapshot_checksum(cls, v: Any) -> str:
        if not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("snapshot checksum must be a lowercase SHA-256 hex digest")
        return v

    @field_validator("computed_cost", "provider_reported_cost")
    @classmethod
    def _validate_cost(cls, v: Money | None) -> Money | None:
        if v is None:
            return None
        if not v.is_finite():
            raise ValueError("batch cost must be a finite number")
        if v < Decimal(0):
            raise ValueError("batch cost cannot be negative")
        return v

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, v: Any) -> Any:
        if isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("created_at datetime must be timezone-aware")
        return v

    @field_validator("sealed_at", mode="before")
    @classmethod
    def _validate_sealed_at(cls, v: Any) -> Any:
        if v is not None and isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("sealed_at datetime must be timezone-aware")
        return v

    @model_validator(mode="after")
    def _validate_totals(self) -> RetrievalBatch:
        if (self.policy_id is None) != (self.policy_version is None):
            raise ValueError("batch policy ID and version must be bound together")
        if self.completed_calls > self.total_calls:
            raise ValueError("completed_calls cannot exceed total_calls")
        if self.failed_calls > self.total_calls:
            raise ValueError("failed_calls cannot exceed total_calls")
        if self.completed_calls + self.failed_calls > self.total_calls:
            raise ValueError("completed + failed calls cannot exceed total_calls")
        if self.sealed_at is not None and not self.is_sealed():
            raise ValueError("only a sealed batch may carry a sealed_at timestamp")
        return self

    def is_sealed(self) -> bool:
        """A batch is sealed iff its sealing timestamp is set."""
        return self.sealed_at is not None


class RetrievalCallIntent(BaseModel):
    """The stable, append-before-dispatch intent for one provider operation.

    Identity is (batch, subject, repeat ordinal); ``idempotency_key`` pins the exact
    outbound intent so a retried dispatch is recognizable, and ``request_checksum``
    freezes the serialized :class:`RetrievalRequest` this call intends to send.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: RetrievalCallId
    batch_id: RetrievalBatchId
    subject_ref: str
    repeat_ordinal: int = Field(ge=1)
    provider_name: str
    mode: RetrievalMode
    tier: RetrievalTier
    request_checksum: str
    idempotency_key: str
    created_at: datetime

    @field_validator("subject_ref", mode="before")
    @classmethod
    def _validate_subject_ref(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("subject_ref must be a non-empty string")
        return v.strip()

    @field_validator("provider_name", mode="before")
    @classmethod
    def _validate_provider_name(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("provider_name must be a non-empty string")
        return v.strip()

    @field_validator("request_checksum", mode="before")
    @classmethod
    def _validate_request_checksum(cls, v: Any) -> str:
        if not isinstance(v, str) or len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("request_checksum must be a SHA-256 hex digest")
        return v

    @field_validator("idempotency_key", mode="before")
    @classmethod
    def _validate_idempotency_key(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        return v.strip()

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, v: Any) -> Any:
        if isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("created_at datetime must be timezone-aware")
        return v


class RetrievalEventOutcome(StrEnum):
    """Closed vocabulary of terminal/outcome values carried by call events."""

    ok = "ok"
    provider_failed = "provider_failed"
    cancelled = "cancelled"
    refused = "refused"
    outcome_unknown = "outcome_unknown"


class RetrievalCallEvent(BaseModel):
    """One append-only event in a call's durable history.

    Events are immutable once appended: corrections are new events, never edits.
    ``payload_artifact_id`` references a stored raw artifact when the event carries
    provider material; it is never the artifact body. ``outcome`` is set only on
    terminal/timeout/reconciliation events.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: RetrievalCallEventId
    call_id: RetrievalCallId
    kind: RetrievalCallEventKind
    occurred_at: datetime
    provider_run_id: str | None = None
    provider_request_id: str | None = None
    outcome: RetrievalEventOutcome | None = None
    payload_artifact_id: str | None = None

    @field_validator("occurred_at", mode="before")
    @classmethod
    def _validate_occurred_at(cls, v: Any) -> Any:
        if isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("occurred_at datetime must be timezone-aware")
        return v

    @model_validator(mode="after")
    def _validate_kind_outcome(self) -> RetrievalCallEvent:
        terminal_like = (
            RetrievalCallEventKind.terminal,
            RetrievalCallEventKind.timeout,
            RetrievalCallEventKind.reconciliation,
        )
        if self.kind in terminal_like and self.outcome is None:
            raise ValueError(f"{self.kind.value} events must carry a closed outcome")
        if self.kind not in terminal_like and self.outcome is not None:
            raise ValueError(f"{self.kind.value} events must not carry an outcome")
        return self


class RetrievalCall(BaseModel):
    """One retrieval call's stable intent, joined to its batch.

    Uniqueness contract: (batch_id, subject_ref, repeat_ordinal) identifies a call —
    the durable form of the issue's batch/subject/repeat uniqueness constraint.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: RetrievalCallId
    batch_id: RetrievalBatchId
    subject_ref: str
    repeat_ordinal: int = Field(ge=1)
    request: RetrievalRequest
    status: RetrievalCallStatus = RetrievalCallStatus.intent_recorded
    provider_name: str
    created_at: datetime

    @field_validator("subject_ref", mode="before")
    @classmethod
    def _validate_subject_ref(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("subject_ref must be a non-empty string")
        return v.strip()

    @field_validator("provider_name", mode="before")
    @classmethod
    def _validate_provider_name(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("provider_name must be a non-empty string")
        return v.strip()

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, v: Any) -> Any:
        if isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("created_at datetime must be timezone-aware")
        return v


class RetrievalCallResult(BaseModel):
    """The terminal result of one call: usage/costs plus artifact references.

    ``raw_artifacts``/``admitted_artifacts`` carry receipt references and checksums
    (integrity without key custody). ``outcome`` is closed; ``provider_run_id`` is
    preserved for later reconciliation even on failure.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_id: RetrievalResultId
    call_id: RetrievalCallId
    outcome: RetrievalCallStatus
    usage: RetrievalUsage = Field(default_factory=RetrievalUsage)
    raw_artifacts: tuple[RetrievalArtifactReference, ...] = ()
    admitted_artifacts: tuple[RetrievalArtifactReference, ...] = ()
    provider_run_id: str | None = None
    provider_request_id: str | None = None
    recorded_at: datetime

    @field_validator("recorded_at", mode="before")
    @classmethod
    def _validate_recorded_at(cls, v: Any) -> Any:
        if isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("recorded_at datetime must be timezone-aware")
        return v

    @model_validator(mode="after")
    def _validate_terminal(self) -> RetrievalCallResult:
        if self.outcome not in (
            RetrievalCallStatus.completed,
            RetrievalCallStatus.failed,
            RetrievalCallStatus.cancelled,
        ):
            raise ValueError(
                "a terminal result requires a terminal state (completed/failed/cancelled)"
            )
        return self


class RetrievalAdmissionAudit(BaseModel):
    """Metadata-only durable evidence for one admission decision.

    The admitted provider value is intentionally absent.  Its encrypted artifact has
    its own reference in :class:`RetrievalCallResult`; this record retains only the
    true outcome and plaintext-free rule audit needed to explain content handling. Records
    with ``disposition=retain`` describe informational admission, not an actual redaction.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: AdmissionOutcome
    quarantines: tuple[RetrievalQuarantineRecord, ...] = ()
    redactions: tuple[RetrievalRedactionRecord, ...] = ()

    @model_validator(mode="after")
    def _validate_evidence(self) -> RetrievalAdmissionAudit:
        if self.outcome is AdmissionOutcome.admitted:
            if self.quarantines or not self.redactions:
                raise ValueError(
                    "an admitted audit requires redactions and cannot claim quarantine drops"
                )
        elif not self.quarantines:
            raise ValueError("an adverse admission audit requires quarantine evidence")
        return self


class RetrievalStoreQuarantineRecord(BaseModel):
    """One durable, plaintext-free admission audit row.

    Historical adverse rows keep their redacted :class:`AdmissionDecision` source.
    Admitted redaction-only outcomes use :class:`RetrievalAdmissionAudit`, which has
    no field capable of retaining provider content. ``call_id`` links either shape
    to its call.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    quarantine_id: RetrievalQuarantineId
    call_id: RetrievalCallId
    source: AdmissionDecision | RetrievalAdmissionAudit
    recorded_at: datetime

    @field_validator("recorded_at", mode="before")
    @classmethod
    def _validate_recorded_at(cls, v: Any) -> Any:
        if isinstance(v, datetime) and v.tzinfo is None:
            raise ValueError("recorded_at datetime must be timezone-aware")
        return v


# --------------------------------------------------------------------------------------
# Protocols (slice C3): provider operation → raw capture → normalization/admission
# → admitted result. Type signatures depend only on contracts types; no domain
# policy enters any interface, and no concrete provider/sink/filter/service lives here.
# --------------------------------------------------------------------------------------


@runtime_checkable
class RetrievalProvider(Protocol):
    """One provider, one operation per ``retrieve`` call.

    ``capabilities`` describes behavior per mode (never prices, never admission
    policy). ``retrieve`` performs exactly one semantic provider operation; repeats
    and aggregation live above this protocol. Returns the pre-admission
    :class:`ProviderRetrievalResult`. Raises :class:`RetrievalError` subclasses on
    failure — never a bare transport exception.
    """

    name: str
    capabilities: RetrievalProviderCapabilities

    def retrieve(self, request: RetrievalRequest) -> ProviderRetrievalResult: ...


@runtime_checkable
class RawArtifactSink(Protocol):
    """Accepts provider raw material and returns an immutable receipt."""

    def put_raw_artifact(
        self,
        call_id: str,
        payload: RawArtifactPayload,
    ) -> RawArtifactReceipt: ...


@runtime_checkable
class ContentAdmission(Protocol):
    """The content-admission boundary every provider result must pass.

    Decisions are content-based only (phones and emails). Returns a closed
    :class:`AdmissionDecision`; quarantine evidence is redacted at construction and
    never carries prohibited plaintext.
    """

    def admit(self, pre_admission: ProviderRetrievalResult) -> AdmissionDecision: ...


@runtime_checkable
class RetrievalService(Protocol):
    """The public retrieval seam callers program against.

    Returns only an admitted result; admission is unskippable by construction
    (the signature has no admission bypass). Adapter-specific types are absent from
    the signature by design.
    """

    def run(self, request: RetrievalRequest) -> AdmittedRetrievalResult: ...


@runtime_checkable
class RetrievalStore(Protocol):
    """The dedicated retrieval evaluation store's durable lifecycle (slice C4).

    This is a separate store surface on purpose: it must never enlarge the primary
    production ``PostgresStore`` facade (issue #465 - dedicated DSNs, migration
    stream, and vault namespace). Records are the closed C4 models; the Postgres
    implementation is D2/D3's job.

    Lifecycle contract, in order:

    1. ``create_batch`` / ``batch`` / ``batch_calls`` - create and read a sealed-plan
       batch and its calls.
    2. ``append_call_intent`` - stable call intent, appended BEFORE any dispatch.
       Idempotent on (batch_id, subject_ref, repeat_ordinal): re-appending the same
       intent returns the existing call instead of duplicating it.
    3. ``append_call_event`` - dispatch/poll/provider-id/timeout/reconciliation/
       terminal events, append-only and immutable.
    4. ``record_result`` - the terminal result and plaintext-free admission audit,
       recorded together through one explicitly safe call.
    5. ``call`` / ``call_events`` / ``call_result`` / ``admission_audit_records`` -
       inspect a call, its event history, terminal result, and every admission audit.
       ``quarantine_records`` and ``quarantine_count`` retain their adverse-only
       meaning for readers and metrics that consume quarantine disposition.
    6. ``calls_requiring_reconciliation`` - outcome-unknown/timeout calls with a
       known remote ID that may be safely reconciled out of band.

    Immutable history: events, results, and admission audit rows are append-only - a
    correction is a new row, never an update.
    """

    def create_policy(self, policy: RetrievalExecutionPolicy) -> RetrievalExecutionPolicy: ...

    def active_policy(self, policy_id: str) -> RetrievalExecutionPolicy | None: ...

    def policy(self, policy_id: str) -> RetrievalExecutionPolicy | None: ...

    def supersede_policy(self, policy_id: str, superseded_by: str) -> RetrievalExecutionPolicy: ...

    def create_batch(self, batch: RetrievalBatch) -> RetrievalBatch: ...

    def batch(self, batch_id: RetrievalBatchId) -> RetrievalBatch | None: ...

    def batch_calls(self, batch_id: RetrievalBatchId) -> tuple[RetrievalCall, ...]: ...

    def read_only_transaction(self) -> ContextManager[RetrievalStore]: ...

    def append_call_intent(
        self,
        intent: RetrievalCallIntent,
        request: RetrievalRequest,
    ) -> RetrievalCall: ...

    def append_call_event(self, event: RetrievalCallEvent) -> RetrievalCallEvent: ...

    def record_result(
        self,
        result: RetrievalCallResult,
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...] = (),
    ) -> RetrievalCallResult: ...

    def call(self, call_id: RetrievalCallId) -> RetrievalCall | None: ...

    def call_events(self, call_id: RetrievalCallId) -> tuple[RetrievalCallEvent, ...]: ...

    def call_result(self, call_id: RetrievalCallId) -> RetrievalCallResult | None: ...

    def quarantine_records(
        self, call_id: RetrievalCallId
    ) -> tuple[RetrievalStoreQuarantineRecord, ...]: ...

    def quarantine_count(self, call_id: RetrievalCallId) -> int: ...

    def quarantine_total(self) -> int:
        """Count the complete adverse-only population for an owner handoff report."""
        ...

    def admission_audit_records(
        self, call_id: RetrievalCallId
    ) -> tuple[RetrievalStoreQuarantineRecord, ...]: ...

    def calls_requiring_reconciliation(
        self, batch_id: RetrievalBatchId
    ) -> tuple[RetrievalCall, ...]: ...


__all__ = [
    "AdmissionDecision",
    "AdmissionDisposition",
    "AdmissionOutcome",
    "AdmissionPolicy",
    "AdmittedRetrievalResult",
    "BillingUnitKind",
    "ContentAdmission",
    "DateBasis",
    "ProviderRetrievalResult",
    "QuarantineRule",
    "RawArtifactKind",
    "RawArtifactPayload",
    "RawArtifactReceipt",
    "RawArtifactSink",
    "RetrievalArtifactReference",
    "RetrievalArtifactRole",
    "RetrievalBatch",
    "RetrievalBillingUnit",
    "RetrievalCall",
    "RetrievalCallEvent",
    "RetrievalCallEventKind",
    "RetrievalCallIntent",
    "RetrievalCallResult",
    "RetrievalCallStatus",
    "RetrievalCancelled",
    "RetrievalConfidence",
    "RetrievalError",
    "RetrievalEventOutcome",
    "RetrievalFinding",
    "RetrievalMode",
    "RetrievalModeCapabilities",
    "RetrievalOutcomeUnknown",
    "RetrievalPricingEntry",
    "RetrievalPricingTable",
    "RetrievalPreDispatchFailure",
    "RetrievalProvider",
    "RetrievalProviderCapabilities",
    "RetrievalProviderFailed",
    "RetrievalProtocolError",
    "RetrievalQuarantineRecord",
    "RetrievalRedactionRecord",
    "RetrievalAdmissionAudit",
    "RetrievalRefused",
    "RetrievalRequest",
    "RetrievalService",
    "RetrievalStore",
    "RetrievalExecutionPolicy",
    "RetrievalStoreQuarantineRecord",
    "RetrievalTimeout",
    "RetrievalTier",
    "RetrievalUsage",
    "RetrievedSource",
    "SourcePolicy",
    "VendorProduct",
    "canonical_schema_checksum",
    "canonical_schema_json",
    "effective_deadline",
    "normalize_http_url",
    "retrieval_request_checksum",
]
