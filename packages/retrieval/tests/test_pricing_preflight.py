"""O2 provider-free deterministic pricing tests."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import cast

import pytest

from mip_contracts.errors import ConfigError
from mip_contracts.retrieval import (
    BillingUnitKind,
    RetrievalBillingUnit,
    RetrievalMode,
    RetrievalPricingEntry,
    RetrievalPricingTable,
    RetrievalRequest,
    RetrievalTier,
)
from mip_retrieval.pricing import estimate_sealed_requests
from mip_retrieval.settings import RetrievalConfig, RetrievalLimits


def _request(*, mode: RetrievalMode = RetrievalMode.research) -> RetrievalRequest:
    return RetrievalRequest(
        objective="Evaluate opaque subject",
        queries=("opaque subject background",),
        mode=mode,
        tier=RetrievalTier.standard,
        idempotency_key=f"o2-{mode.value}",
    )


def _config(
    *,
    price: str = "0.40",
    per_unit_count: str = "1",
    kind: BillingUnitKind = BillingUnitKind.requests,
    call_money: str = "1.00",
    batch_money: str = "4.00",
) -> RetrievalConfig:
    return RetrievalConfig(
        enabled=True,
        default_provider="fake",
        limits=RetrievalLimits(
            repeats=2,
            call_ceiling=2,
            batch_call_ceiling=8,
            call_ceiling_money=Decimal(call_money),
            batch_ceiling_money=Decimal(batch_money),
        ),
        pricing=RetrievalPricingTable(
            pricing_version="fake-2026-08-31",
            effective_at=date(2026, 8, 31),
            rows=(
                RetrievalPricingEntry(
                    provider="fake",
                    mode=RetrievalMode.research,
                    tier=RetrievalTier.standard,
                    unit_price=Decimal(price),
                    billing_unit=RetrievalBillingUnit(
                        kind=kind,
                        name="fake request",
                        per_unit_count=Decimal(per_unit_count),
                    ),
                ),
            ),
        ),
    )


def test_prices_every_sealed_repeat_deterministically_without_provider_cost() -> None:
    config = _config(price="0.40", per_unit_count="0.5")
    result = estimate_sealed_requests(config, (_request(), _request()))

    assert result.calls == 2
    assert result.billable_units == 4
    assert result.computed_cost == Decimal("1.60")
    assert result.provider_reported_cost is None
    assert result.pricing_version == "fake-2026-08-31"
    assert result.pricing_checksum == config.pricing.pricing_config_checksum  # type: ignore[union-attr]
    assert [row.computed_cost for row in result.estimates] == [
        Decimal("0.80"),
        Decimal("0.80"),
    ]


def test_bundle_pricing_never_rounds_a_single_call_to_zero() -> None:
    result = estimate_sealed_requests(
        _config(price="10", per_unit_count="1000", call_money="10", batch_money="10"),
        (_request(),),
    )
    assert result.billable_units == 1
    assert result.computed_cost == Decimal("10")


def test_zero_call_plan_fails_closed_before_pricing_arithmetic() -> None:
    with pytest.raises(ConfigError, match="contains no requests"):
        estimate_sealed_requests(_config(), ())


def test_extreme_finite_price_multiplication_fails_as_value_free_config_error() -> None:
    with pytest.raises(ConfigError, match="cost is not representable") as raised:
        estimate_sealed_requests(
            _config(
                price="9E999999",
                per_unit_count="0.5",
                call_money="9E999999",
                batch_money="9E999999",
            ),
            (_request(),),
        )
    assert "9E999999" not in str(raised.value)


def test_extreme_finite_price_aggregation_fails_as_value_free_config_error() -> None:
    with pytest.raises(ConfigError, match="batch cost is not representable") as raised:
        estimate_sealed_requests(
            _config(price="9E999999", call_money="9E999999", batch_money="9E999999"),
            (_request(), _request()),
        )
    assert "9E999999" not in str(raised.value)


class _UnreachableRequest:
    """Fails the test if corrupt configuration reaches request/provider work."""

    @property
    def mode(self) -> RetrievalMode:
        raise AssertionError("corrupt pricing configuration inspected a request")


def _corrupt_decimal_snapshot(field: str, value: Decimal) -> RetrievalConfig:
    config = _config()
    if field in {"call_ceiling_money", "batch_ceiling_money"}:
        return config.model_copy(update={"limits": config.limits.model_copy(update={field: value})})

    pricing = config.pricing
    assert pricing is not None
    row = pricing.rows[0]
    if field == "unit_price":
        row = row.model_copy(update={"unit_price": value})
    else:
        row = row.model_copy(
            update={"billing_unit": row.billing_unit.model_copy(update={"per_unit_count": value})}
        )
    return config.model_copy(update={"pricing": pricing.model_copy(update={"rows": (row,)})})


@pytest.mark.parametrize(
    "value", (Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity"))
)
@pytest.mark.parametrize(
    "field",
    ("call_ceiling_money", "batch_ceiling_money", "unit_price", "per_unit_count"),
)
def test_bypass_constructed_special_decimal_is_rejected_before_request_or_dispatch(
    field: str, value: Decimal
) -> None:
    """Every money/comparison path rejects unsafe Pydantic snapshots uniformly."""

    with pytest.raises(ConfigError) as raised:
        estimate_sealed_requests(
            _corrupt_decimal_snapshot(field, value),
            cast(tuple[RetrievalRequest, ...], (_UnreachableRequest(),)),
        )

    assert type(raised.value) is ConfigError
    assert str(raised.value) == "retrieval pricing configuration is invalid"
    assert str(value) not in str(raised.value)


@pytest.mark.parametrize(
    ("config", "requests", "message"),
    [
        (_config(), (_request(mode=RetrievalMode.search),), "no row"),
        (_config(kind=BillingUnitKind.results), (_request(),), "cannot be estimated"),
        (_config(price="1.01"), (_request(),), "per-call ceiling"),
        (_config(price="0.80", batch_money="1.00"), (_request(), _request()), "batch ceiling"),
    ],
)
def test_missing_mode_unit_and_money_ceilings_fail_closed(
    config: RetrievalConfig,
    requests: tuple[RetrievalRequest, ...],
    message: str,
) -> None:
    with pytest.raises(ConfigError, match=message):
        estimate_sealed_requests(config, requests)


def test_disabled_and_missing_pricing_fail_closed() -> None:
    with pytest.raises(ConfigError, match="disabled"):
        estimate_sealed_requests(_config().model_copy(update={"enabled": False}), (_request(),))
    with pytest.raises(ConfigError, match="snapshot"):
        estimate_sealed_requests(
            RetrievalConfig(enabled=True, default_provider="fake"), (_request(),)
        )
