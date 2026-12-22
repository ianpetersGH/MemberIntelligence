"""Deterministic, provider-free pricing for sealed retrieval requests (O2).

This module contains no adapter, transport, service, secret, or registry import.  It
prices the already-sealed provider-neutral requests exclusively from C2's validated,
dated pricing snapshot.  Provider-reported cost is deliberately absent: it is not an
authorization source and cannot replace the configured calculation.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, DecimalException

from mip_contracts.errors import ConfigError
from mip_contracts.ids import Money
from mip_contracts.retrieval import BillingUnitKind, RetrievalRequest

from .settings import RetrievalConfig

_MAX_BIGINT = 9_223_372_036_854_775_807
_INVALID_CONFIG_ERROR = "retrieval pricing configuration is invalid"


def _checked_money(value: Decimal, *, error: str) -> Money:
    """Return an exactly representable finite money value or fail closed.

    ``Money`` is presently a ``Decimal`` alias, but retain the reconstruction here:
    the preflight boundary must be safe if that contract becomes a validating money
    type.  Quantizing to the value's own exponent preserves configured precision while
    still forcing Decimal to prove the result is representable in the active context.
    """

    try:
        decimal_value = Decimal(value)
        if not decimal_value.is_finite():
            raise ValueError("non-finite configured money")
        exponent = decimal_value.as_tuple().exponent
        if not isinstance(exponent, int):
            raise ValueError("non-representable configured money exponent")
        quantum = Decimal(1).scaleb(exponent)
        normalized = decimal_value.quantize(quantum)
        money = Money(normalized)
        if not money.is_finite():
            raise ValueError("non-finite reconstructed money")
    except (DecimalException, TypeError, ValueError) as exc:
        raise ConfigError(error) from exc
    return money


def _checked_product(left: Money, right: Decimal) -> Money:
    """Multiply configured values without leaking Decimal implementation failures."""

    try:
        product = left * right
    except DecimalException as exc:
        raise ConfigError("retrieval configured cost is not representable") from exc
    return _checked_money(product, error="retrieval configured cost is not representable")


def _checked_sum(left: Money, right: Money) -> Money:
    """Add configured values without leaking Decimal implementation failures."""

    try:
        total = left + right
    except DecimalException as exc:
        raise ConfigError("retrieval configured batch cost is not representable") from exc
    return _checked_money(total, error="retrieval configured batch cost is not representable")


def _checked_billable_units(per_unit_count: Decimal) -> int:
    """Calculate one operation's units while containing Decimal failures."""

    try:
        raw_units = (Decimal(1) / per_unit_count).to_integral_value(rounding=ROUND_CEILING)
    except DecimalException as exc:
        raise ConfigError("retrieval billable-unit count is not representable") from exc
    if not raw_units.is_finite() or raw_units <= 0 or raw_units > _MAX_BIGINT:
        raise ConfigError("retrieval billable-unit count exceeds the durable range")
    try:
        return int(raw_units)
    except (OverflowError, ValueError) as exc:
        raise ConfigError("retrieval billable-unit count is not representable") from exc


def _validated_config(config: RetrievalConfig) -> RetrievalConfig:
    """Rebuild an untrusted Pydantic snapshot without exposing rejected values.

    ``model_copy`` and ``model_construct`` can bypass Pydantic field validation.  Do
    not let their Decimal payloads reach money reconstruction or ceiling comparison:
    validation failures include user input in their normal rendering, so this boundary
    intentionally collapses every such failure into one static operator-safe error.
    """

    try:
        snapshot = config.model_dump(mode="python")
        validated = RetrievalConfig.model_validate(snapshot, strict=True)
        if validated != config:
            raise ValueError("pricing snapshot changed during validation")
    except Exception as exc:
        raise ConfigError(_INVALID_CONFIG_ERROR) from exc
    return validated


@dataclass(frozen=True)
class RetrievalPriceEstimate:
    """Exact configured estimate for one sealed operation."""

    request_index: int
    mode: str
    tier: str
    billable_units: int
    configured_unit_price: Money
    computed_cost: Money


@dataclass(frozen=True)
class RetrievalBatchPriceEstimate:
    """The C2 snapshot binding and deterministic aggregate needed by an O3 batch."""

    provider: str
    pricing_version: str
    pricing_checksum: str
    calls: int
    billable_units: int
    computed_cost: Money
    provider_reported_cost: None
    estimates: tuple[RetrievalPriceEstimate, ...]


def estimate_sealed_requests(
    config: RetrievalConfig,
    requests: tuple[RetrievalRequest, ...],
) -> RetrievalBatchPriceEstimate:
    """Price every sealed request independently and enforce configured ceilings.

    A provider operation is billed independently, matching the adapter contracts.
    Consequently a request-bundle price never rounds a single call down to zero.
    Unknown result/custom units cannot be known before dispatch and fail closed.
    """

    if not isinstance(config, RetrievalConfig):
        raise TypeError("retrieval pricing requires RetrievalConfig")
    # Refuse bypass-constructed/corrupted snapshots before arithmetic, comparisons,
    # request inspection, or any future collaborator added to this provider-free seam.
    validated = _validated_config(config)
    if not validated.enabled:
        raise ConfigError("retrieval execution is disabled in configuration")
    if validated.pricing is None:
        raise ConfigError("retrieval pricing snapshot is required")
    if not requests:
        raise ConfigError("sealed retrieval plan contains no requests")
    if len(requests) > _MAX_BIGINT:
        raise ConfigError("retrieval call count exceeds the durable batch range")

    rows = {(row.provider, row.mode, row.tier): row for row in validated.pricing.rows}
    estimates: list[RetrievalPriceEstimate] = []
    total_units = 0
    total_cost = _checked_money(
        Decimal(0), error="retrieval configured batch cost is not representable"
    )
    for index, request in enumerate(requests, start=1):
        row = rows.get((validated.default_provider, request.mode, request.tier))
        if row is None:
            raise ConfigError(
                "retrieval pricing snapshot has no row for a sealed request mode/tier"
            )
        unit = row.billing_unit
        if unit.kind is not BillingUnitKind.requests or unit.per_unit_count <= 0:
            raise ConfigError("retrieval pricing unit cannot be estimated safely before dispatch")
        billable_units = _checked_billable_units(unit.per_unit_count)
        computed_cost = _checked_product(row.unit_price, Decimal(billable_units))
        if computed_cost > validated.limits.call_ceiling_money:
            raise ConfigError("retrieval configured cost exceeds the per-call ceiling")
        if total_units > _MAX_BIGINT - billable_units:
            raise ConfigError("retrieval billable-unit total exceeds the durable range")
        total_units += billable_units
        total_cost = _checked_sum(total_cost, computed_cost)
        if total_cost > validated.limits.batch_ceiling_money:
            raise ConfigError("retrieval configured cost exceeds the total batch ceiling")
        estimates.append(
            RetrievalPriceEstimate(
                request_index=index,
                mode=request.mode.value,
                tier=request.tier.value,
                billable_units=billable_units,
                configured_unit_price=row.unit_price,
                computed_cost=computed_cost,
            )
        )

    return RetrievalBatchPriceEstimate(
        provider=validated.default_provider,
        pricing_version=validated.pricing.pricing_version,
        pricing_checksum=validated.pricing.pricing_config_checksum,
        calls=len(requests),
        billable_units=total_units,
        computed_cost=total_cost,
        provider_reported_cost=None,
        estimates=tuple(estimates),
    )


__all__ = [
    "RetrievalBatchPriceEstimate",
    "RetrievalPriceEstimate",
    "estimate_sealed_requests",
]
