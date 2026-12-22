"""Unit and adversarial tests for mode-specific retrieval capabilities and pricing configuration (Issue #465, Slice C2)."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from mip_contracts.retrieval import (
    BillingUnitKind,
    RetrievalBillingUnit,
    RetrievalMode,
    RetrievalModeCapabilities,
    RetrievalPricingEntry,
    RetrievalPricingTable,
    RetrievalProviderCapabilities,
    RetrievalTier,
    VendorProduct,
)

# ---------------------------------------------------------------------------
# Fixtures: synthetic provider A ("acme") and synthetic provider B ("zeta").
# No real vendor prices — all numbers are synthetic examples.
# ---------------------------------------------------------------------------


def acme_search_capabilities() -> RetrievalModeCapabilities:
    return RetrievalModeCapabilities(
        tier_products={
            RetrievalTier.cheap: VendorProduct(name="acme-basic"),
            RetrievalTier.standard: VendorProduct(name="acme-standard", product="acme-core"),
            RetrievalTier.deep: VendorProduct(name="acme-sourced", product="acme-core"),
        },
        supports_after_date=True,
        per_field_citations=False,
        returns_publish_dates=True,
        supports_structured_output=True,
    )


def acme_research_capabilities() -> RetrievalModeCapabilities:
    return RetrievalModeCapabilities(
        tier_products={
            RetrievalTier.standard: VendorProduct(name="acme-agent-standard"),
            RetrievalTier.deep: VendorProduct(name="acme-agent-max", product="acme-agents"),
        },
        supports_after_date=True,
        per_field_citations=True,
        returns_publish_dates=True,
        supports_structured_output=True,
    )


def zeta_search_capabilities() -> RetrievalModeCapabilities:
    return RetrievalModeCapabilities(
        tier_products={
            RetrievalTier.standard: VendorProduct(name="zeta-web"),
        },
        supports_after_date=False,
        per_field_citations=False,
        returns_publish_dates=False,
        supports_structured_output=False,
    )


# ---------------------------------------------------------------------------
# RetrievalModeCapabilities
# ---------------------------------------------------------------------------


def test_mode_capabilities_declare_mode_specific_feature_flags() -> None:
    search = acme_search_capabilities()
    research = acme_research_capabilities()

    # Search and Research differ per field, with no global feature booleans.
    assert search.tier_products != research.tier_products
    assert search.per_field_citations is False
    assert research.per_field_citations is True
    assert search.tier_products[RetrievalTier.cheap].name == "acme-basic"

    # Any synthetic second provider is representable without model changes.
    zeta = zeta_search_capabilities()
    assert zeta.tier_products[RetrievalTier.standard].name == "zeta-web"
    assert zeta.supports_after_date is False


def test_mode_capabilities_require_non_empty_tier_products() -> None:
    with pytest.raises(ValidationError, match="at least one tier mapping"):
        RetrievalModeCapabilities(
            tier_products={},
            supports_after_date=True,
            per_field_citations=False,
            returns_publish_dates=False,
            supports_structured_output=False,
        )


def test_mode_capabilities_allow_two_tiers_mapping_to_the_same_vendor_product() -> None:
    # Issue #465 settles the Search mapping: BOTH cheap and standard map to "turbo".
    # Two neutral tiers mapping to the same vendor product must validate.
    caps = RetrievalModeCapabilities(
        tier_products={
            RetrievalTier.cheap: VendorProduct(name="turbo"),
            RetrievalTier.standard: VendorProduct(name="turbo"),
        },
        supports_after_date=True,
        per_field_citations=False,
        returns_publish_dates=False,
        supports_structured_output=True,
    )
    assert caps.tier_products[RetrievalTier.cheap].name == "turbo"
    assert caps.tier_products[RetrievalTier.standard].name == "turbo"
    RetrievalModeCapabilities.model_validate_json(caps.model_dump_json())

    # Blank vendor product names are still rejected where the name is defined.
    with pytest.raises(ValidationError, match="vendor product name must be a non-empty string"):
        RetrievalModeCapabilities(
            tier_products={
                RetrievalTier.cheap: VendorProduct(name="   "),
                RetrievalTier.standard: VendorProduct(name="acme-standard"),
            },
            supports_after_date=True,
            per_field_citations=False,
            returns_publish_dates=False,
            supports_structured_output=True,
        )


# ---------------------------------------------------------------------------
# RetrievalProviderCapabilities
# ---------------------------------------------------------------------------


def test_provider_capabilities_require_non_empty_provider_and_modes() -> None:
    with pytest.raises(ValidationError, match="provider name must be a non-empty string"):
        RetrievalProviderCapabilities(
            provider="  ",
            modes={RetrievalMode.search: acme_search_capabilities()},
        )

    with pytest.raises(ValidationError, match="at least one mode entry"):
        RetrievalProviderCapabilities(provider="acme", modes={})


def test_provider_capabilities_json_roundtrip_preserves_mode_specific_behavior() -> None:
    provider = RetrievalProviderCapabilities(
        provider="acme",
        modes={
            RetrievalMode.search: acme_search_capabilities(),
            RetrievalMode.research: acme_research_capabilities(),
        },
    )
    payload = json.loads(provider.model_dump_json())

    # Ordinary JSON keys: enum keys are strings, never Python tuple-key artifacts.
    assert set(payload["modes"].keys()) == {"search", "research"}
    assert set(payload["modes"]["search"]["tier_products"].keys()) == {
        "cheap",
        "standard",
        "deep",
    }
    raw = provider.model_dump_json()
    assert "(" not in raw and ")" not in raw

    # Round-trips without custom caller logic.
    restored = RetrievalProviderCapabilities.model_validate_json(raw)
    assert restored == provider


def test_provider_capabilities_accept_extra_forbidden() -> None:
    with pytest.raises(ValidationError):
        RetrievalProviderCapabilities.model_validate(
            {
                "provider": "acme",
                "modes": {},
                "surprise_global_flag": True,
            }
        )


# ---------------------------------------------------------------------------
# RetrievalPricingEntry / RetrievalBillingUnit
# ---------------------------------------------------------------------------


def test_pricing_entry_accepts_zero_price_and_rejects_negative() -> None:
    unit = RetrievalBillingUnit(kind=BillingUnitKind.requests, name="request")
    assert RetrievalPricingEntry(
        provider="acme",
        mode=RetrievalMode.search,
        tier=RetrievalTier.cheap,
        unit_price=Decimal("0"),
        billing_unit=unit,
    ).unit_price == Decimal("0")

    with pytest.raises(ValidationError, match="unit_price cannot be negative"):
        RetrievalPricingEntry(
            provider="acme",
            mode=RetrievalMode.search,
            tier=RetrievalTier.cheap,
            unit_price=Decimal("-0.0001"),
            billing_unit=unit,
        )


@pytest.mark.parametrize("count", ["-1", "-0.5"])
def test_billing_unit_rejects_negative_count(count: str) -> None:
    with pytest.raises(ValidationError, match="cannot be negative"):
        RetrievalBillingUnit(
            kind=BillingUnitKind.custom,
            name="task-run",
            per_unit_count=Decimal(count),
        )


def test_billing_unit_semantics() -> None:
    assert RetrievalBillingUnit(
        kind=BillingUnitKind.custom, name="task-run", per_unit_count=Decimal("3")
    ).per_unit_count == Decimal("3")
    with pytest.raises(ValidationError, match="billing unit name must be a non-empty string"):
        RetrievalBillingUnit(kind=BillingUnitKind.custom, name="  ")
    with pytest.raises(ValidationError):
        RetrievalBillingUnit(kind="hours", name="hour")  # type: ignore[arg-type]


def test_pricing_entry_requires_non_empty_provider_and_version() -> None:
    with pytest.raises(ValidationError, match="provider must be a non-empty string"):
        RetrievalPricingEntry(
            provider="",
            mode=RetrievalMode.search,
            tier=RetrievalTier.standard,
            unit_price=Decimal("0.005"),
            billing_unit=RetrievalBillingUnit(kind=BillingUnitKind.requests, name="request"),
        )


# ---------------------------------------------------------------------------
# RetrievalPricingTable
# ---------------------------------------------------------------------------


def _rows() -> tuple[RetrievalPricingEntry, ...]:
    return (
        RetrievalPricingEntry(
            provider="acme",
            mode=RetrievalMode.search,
            tier=RetrievalTier.cheap,
            unit_price=Decimal("0.005"),
            billing_unit=RetrievalBillingUnit(kind=BillingUnitKind.requests, name="request"),
        ),
        RetrievalPricingEntry(
            provider="acme",
            mode=RetrievalMode.search,
            tier=RetrievalTier.standard,
            unit_price=Decimal("0.012"),
            billing_unit=RetrievalBillingUnit(
                kind=BillingUnitKind.results, name="result", per_unit_count=Decimal("10")
            ),
        ),
        RetrievalPricingEntry(
            provider="acme",
            mode=RetrievalMode.research,
            tier=RetrievalTier.standard,
            unit_price=Decimal("2.50"),
            billing_unit=RetrievalBillingUnit(kind=BillingUnitKind.custom, name="task-run"),
        ),
    )


def test_pricing_table_builds_versioned_dated_snapshot_with_checksum() -> None:
    table = RetrievalPricingTable(
        pricing_version="acme-2026-08-30",
        effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        rows=_rows(),
    )
    assert table.pricing_config_checksum
    # Same rows -> same checksum; different rows -> different checksum.
    assert table.pricing_config_checksum == RetrievalPricingTable.checksum_for_rows(_rows())
    other = RetrievalPricingTable(
        pricing_version="acme-2026-08-30",
        effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        rows=_rows()[:2],
    )
    assert other.pricing_config_checksum != table.pricing_config_checksum


def test_pricing_table_checksum_verifies_on_roundtrip_and_detects_tampering() -> None:
    table = RetrievalPricingTable(
        pricing_version="acme-2026-08-30",
        effective_at=date(2026, 9, 1),
        rows=_rows(),
    )
    # Round-trip preserves the derived checksum without custom caller logic.
    restored = RetrievalPricingTable.model_validate_json(table.model_dump_json())
    assert restored == table
    assert restored.pricing_config_checksum == table.pricing_config_checksum

    # Tampering with the persisted checksum must fail validation.
    payload = dict(json.loads(table.model_dump_json()))
    payload["pricing_config_checksum"] = "0" * 64
    with pytest.raises(ValidationError, match="pricing_config_checksum mismatch"):
        RetrievalPricingTable.model_validate(payload)


def test_pricing_table_requires_non_empty_version_and_rows() -> None:
    with pytest.raises(ValidationError, match="pricing_version must be a non-empty string"):
        RetrievalPricingTable(
            pricing_version=" ",
            effective_at=date(2026, 9, 1),
            rows=_rows()[:1],
        )

    with pytest.raises(ValidationError, match="at least one pricing entry"):
        RetrievalPricingTable(
            pricing_version="acme-2026-08-30",
            effective_at=date(2026, 9, 1),
            rows=(),
        )


def test_pricing_table_rejects_naive_effective_datetime() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        RetrievalPricingTable(
            pricing_version="acme-2026-08-30",
            effective_at=datetime(2026, 9, 1, 12, 0, 0),  # noqa: DTZ001 - naive, on purpose
            rows=_rows()[:1],
        )


def test_pricing_table_rejects_duplicate_provider_mode_tier_rows() -> None:
    duplicate = RetrievalPricingEntry(
        provider="acme",
        mode=RetrievalMode.search,
        tier=RetrievalTier.cheap,
        unit_price=Decimal("9.99"),
        billing_unit=RetrievalBillingUnit(kind=BillingUnitKind.requests, name="request"),
    )
    with pytest.raises(ValidationError, match="duplicate pricing row"):
        RetrievalPricingTable(
            pricing_version="acme-2026-08-30",
            effective_at=date(2026, 9, 1),
            rows=(*_rows(), duplicate),
        )


def test_pricing_table_json_roundtrip() -> None:
    table = RetrievalPricingTable(
        pricing_version="acme-2026-08-30",
        effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        rows=_rows(),
    )
    payload = json.loads(table.model_dump_json())
    assert payload["rows"][0]["unit_price"] == "0.005"
    assert payload["rows"][0]["mode"] == "search"
    assert payload["effective_at"] == "2026-09-01T00:00:00Z"

    restored = RetrievalPricingTable.model_validate_json(table.model_dump_json())
    assert restored == table


def test_synthetic_second_provider_fits_same_models() -> None:
    # A second synthetic provider needs no model changes: same shapes, own rows.
    zeta_capabilities = RetrievalProviderCapabilities(
        provider="zeta",
        modes={RetrievalMode.search: zeta_search_capabilities()},
    )
    assert (
        zeta_capabilities.modes[RetrievalMode.search].tier_products[RetrievalTier.standard].name
        == "zeta-web"
    )

    zeta_table = RetrievalPricingTable(
        pricing_version="zeta-2026-08-30",
        effective_at=date(2026, 9, 1),
        rows=(
            RetrievalPricingEntry(
                provider="zeta",
                mode=RetrievalMode.search,
                tier=RetrievalTier.standard,
                unit_price=Decimal("0.004"),
                billing_unit=RetrievalBillingUnit(kind=BillingUnitKind.custom, name="zeta-credit"),
            ),
        ),
    )
    assert zeta_capabilities.provider == "zeta"
    assert zeta_capabilities.modes[RetrievalMode.search].supports_after_date is False
    assert zeta_table.pricing_config_checksum == RetrievalPricingTable.checksum_for_rows(
        zeta_table.rows
    )
