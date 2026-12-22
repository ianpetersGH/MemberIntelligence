"""Unit tests for the retrieval scaffold's package boundaries, configuration, and
secret handling (issue #465, slice S1)."""

from __future__ import annotations

import ast
import json
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from mip_contracts.errors import ConfigError
from mip_contracts.ids import Money
from mip_contracts.retrieval import (
    RetrievalMode,
    RetrievalPricingTable,
    RetrievalTier,
    VendorProduct,
)
from mip_retrieval import (
    PARALLEL_API_KEY_ENV_VAR,
    RetrievalConfig,
    RetrievalLimits,
    RetrievalSecrets,
    load_retrieval_secrets,
)
from mip_retrieval.providers import ProviderRegistry, ProviderResultFactory

# ---------------------------------------------------------------------------
# Package import and dependency boundaries
# ---------------------------------------------------------------------------

_SRC = Path(__file__).resolve().parents[1] / "src" / "mip_retrieval"


def _synthetic_parallel_api_key() -> str:
    return "-".join(("synthetic", "parallel", "fixture", "key"))


def _pricing_table(
    *,
    provider: str = "parallel",
    unit_price: str = "0.05",
    per_unit_count: int = 1,
    billing_kind: str = "requests",
) -> RetrievalPricingTable:
    """A minimal valid C2 pricing table for one provider/mode/tier row."""
    from datetime import UTC, datetime

    from mip_contracts.retrieval import BillingUnitKind, RetrievalBillingUnit

    return RetrievalPricingTable(
        pricing_version="test-pricing-v1",
        effective_at=datetime(2026, 9, 1, tzinfo=UTC),
        rows=(
            _row(
                provider=provider,
                unit_price=Money(unit_price),
                billing_unit=RetrievalBillingUnit(
                    kind=BillingUnitKind(billing_kind),
                    name="requests",
                    per_unit_count=Decimal(per_unit_count),
                ),
            ),
        ),
    )


def _row(
    *,
    provider: str,
    unit_price: Money,
    billing_unit: object,
) -> object:
    from mip_contracts.retrieval import RetrievalPricingEntry

    return RetrievalPricingEntry(
        provider=provider,
        mode=RetrievalMode.research,
        tier=RetrievalTier.standard,
        unit_price=unit_price,
        billing_unit=billing_unit,  # type: ignore[arg-type]
    )


_FORBIDDEN_MODULES = (
    "mip_research",
    "mip_store",
    "mip_ingest",
    "mip_orchestrator",
    "mip_llm",
    "mip_enrichment",
    "mip_entry",
    "mip_gates",
    "mip_assembler",
    "mip_scoring",
    "mip_outcomes",
    "mip_delivery",
    "mip_watch",
    "mip_workbench",
    "mip_graph",
    "mip_fastlane",
    "mip_learning",
    "mip_entity_resolution",
    "mip_backtest",
)


def _imported_root_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def test_retrieval_package_imports_only_allowed_dependencies() -> None:
    for path in sorted(_SRC.rglob("*.py")):
        roots = _imported_root_modules(path)
        forbidden = roots & set(_FORBIDDEN_MODULES)
        assert not forbidden, f"{path.name} imports sibling implementation packages: {forbidden}"
        # httpx is allowed (A1/A2 will use it); nothing else third-party beyond
        # pydantic/yaml belongs here — assert the full root set is bounded.
        unexpected = roots - {
            "mip_contracts",
            "httpx",
            *_FORBIDDEN_MODULES,
            "__future__",
            "collections",
            "datetime",
            "os",
            "decimal",
            "pathlib",
            "typing",
            "yaml",
            "pydantic",
            # G2 content admission: pure-stdlib scan support, no I/O surface.
            "dataclasses",
            "hashlib",
            "urllib",
            # A2 Task adapter: JSON encode/decode of provider payloads (stdlib).
            "json",
            # A3 shared retry sleeper (stdlib only).
            "time",
            # G3 validates the durable call identity before provider construction.
            "re",
        }
        assert not unexpected, f"{path.name} imports unexpected roots: {unexpected}"


def test_runtime_dependencies_are_exactly_contracts_and_httpx() -> None:
    pyproject = (_SRC.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    deps_section = pyproject.split("dependencies = [", 1)[1].split("]", 1)[0]
    deps = [line.strip().strip('",') for line in deps_section.strip().splitlines()]
    assert deps == ["mip-contracts", "httpx>=0.27"]


# ---------------------------------------------------------------------------
# Defaults: disabled and network-off
# ---------------------------------------------------------------------------


def test_default_config_is_disabled() -> None:
    config = RetrievalConfig()
    assert config.enabled is False


def test_default_evaluation_posture_is_research_standard() -> None:
    # Issue #465 settles Research/standard as the default evaluation posture;
    # the default must not silently be Search.
    config = RetrievalConfig()
    assert config.default_mode is RetrievalMode.research
    assert config.default_tier is RetrievalTier.standard


def test_disabled_registry_returns_no_providers_and_fails_closed() -> None:
    registry = ProviderRegistry()
    assert registry.provider_names() == ()
    with pytest.raises(ConfigError, match="no retrieval provider registered"):
        registry.provider_for("parallel")
    # Nothing constructed, nothing called, nothing networked.
    assert registry.provider_names() == ()


def test_registry_refuses_duplicate_and_blank_names() -> None:
    registry = ProviderRegistry()
    with pytest.raises(ValueError, match="non-empty"):
        registry.register("  ", _fake_factory, _capabilities())
    registry.register("p", _fake_factory, _capabilities())
    with pytest.raises(ValueError, match="already registered"):
        registry.register("p", _fake_factory, _capabilities())


def test_registry_factory_type_is_explicitly_typed() -> None:
    # The construction contract is a typed callable, not untyped Any: a factory
    # receives the provider's declared capabilities and returns a provider.
    annotation = ProviderResultFactory
    assert annotation is not None
    registry = ProviderRegistry()
    registry.register("typed", _fake_factory, _capabilities())
    provider = registry.provider_for("typed")
    assert provider.retrieve is not None  # constructed via the typed factory


def _fake_factory(capabilities: object) -> object:
    from mip_contracts.retrieval import ProviderRetrievalResult

    class _Provider:
        name = "typed"

        def __init__(self, caps: object) -> None:
            self.capabilities = caps

        def retrieve(self, request: object) -> ProviderRetrievalResult:
            return ProviderRetrievalResult(
                provider_name=self.name,
                status="completed",
                mode=RetrievalMode.search,
                tier=RetrievalTier.standard,
            )

    return _Provider(capabilities)


def _capabilities() -> object:
    from mip_contracts.retrieval import RetrievalModeCapabilities
    from mip_contracts.retrieval import RetrievalProviderCapabilities as _Caps

    return _Caps(
        provider="typed",
        modes={
            RetrievalMode.search: RetrievalModeCapabilities(
                tier_products={RetrievalTier.standard: VendorProduct(name="typed-web")},
                supports_after_date=False,
                per_field_citations=False,
                returns_publish_dates=False,
                supports_structured_output=False,
            )
        },
    )


def test_limits_ceiling_cannot_undercut_repeats() -> None:
    assert RetrievalLimits(repeats=3, call_ceiling=3).call_ceiling == 3
    with pytest.raises(ValidationError, match="call_ceiling cannot be smaller"):
        RetrievalLimits(repeats=4, call_ceiling=2)


def test_ceilings_are_monetary_not_merely_call_counts() -> None:
    # The spend ceilings are Money limits for a call AND a batch; integer
    # call-count ceilings exist additionally but can never substitute.
    limits = RetrievalLimits()
    assert limits.call_ceiling_money == Decimal("5.00")
    assert limits.batch_ceiling_money == Decimal("50.00")
    with pytest.raises(ValidationError, match="finite and greater than zero"):
        RetrievalLimits(call_ceiling_money=Decimal("0"))
    with pytest.raises(ValidationError, match="finite"):
        RetrievalLimits(batch_ceiling_money=Decimal("NaN"))
    with pytest.raises(ValidationError, match="cannot be smaller"):
        RetrievalLimits(call_ceiling_money=Decimal("10.00"), batch_ceiling_money=Decimal("5.00"))


def test_missing_or_unmatched_pricing_fails_closed_never_zero() -> None:
    # No pricing snapshot configured: estimating MUST fail closed, never $0.
    with pytest.raises(ConfigError, match="never estimated as"):
        RetrievalConfig().estimated_batch_cost(4)

    # Pricing configured but no row for the default provider/mode/tier: fail closed.
    other = RetrievalConfig(
        default_provider="unpriced",
        pricing=_pricing_table(provider="parallel"),
    )
    with pytest.raises(ConfigError, match="no pricing row"):
        other.estimated_batch_cost(4)


def test_estimated_cost_respects_the_billing_unit() -> None:
    # requests-kind unit with per_unit_count=3: 7 calls -> ceil(7/3)=3 units.
    config = RetrievalConfig(
        default_provider="parallel",
        pricing=_pricing_table(unit_price="0.10", per_unit_count=3),
    )
    assert config.estimated_batch_cost(7) == Decimal("0.30")
    assert config.estimated_batch_cost(3) == Decimal("0.10")

    # results-kind units cannot be estimated before dispatch: fail closed.
    results_config = RetrievalConfig(
        default_provider="parallel",
        pricing=_pricing_table(billing_kind="results"),
    )
    with pytest.raises(ConfigError, match="before dispatch"):
        results_config.estimated_batch_cost(7)


# ---------------------------------------------------------------------------
# Secrets: exactly one approved key, always redacted
# ---------------------------------------------------------------------------


def test_secret_loading_uses_exactly_the_approved_key() -> None:
    secret = _synthetic_parallel_api_key()
    secrets = load_retrieval_secrets({PARALLEL_API_KEY_ENV_VAR: secret})
    assert secrets.has_parallel_key()
    assert secrets.reveal_parallel_api_key() == secret
    # An alias under any other name is invisible: no fallback lookups exist.
    assert not load_retrieval_secrets({"MIP_RETRIEVAL_OPENROUTER_KEY": "x"}).has_parallel_key()
    assert not load_retrieval_secrets({"PARALLEL_API_KEY": "x"}).has_parallel_key()


def test_secrets_redact_in_repr_dumps_and_errors() -> None:
    secret = _synthetic_parallel_api_key()
    secrets = RetrievalSecrets(parallel_api_key=SecretStr(secret))
    assert secret not in repr(secrets)
    assert secret not in str(secrets)
    dumped = json.loads(secrets.model_dump_json())
    assert dumped["parallel_api_key"] == "**********"
    assert secret not in secrets.model_dump_json()
    assert secret not in json.dumps(secrets.model_dump(mode="python"), default=str)


def test_missing_secret_is_none_and_blank_secret_is_refused() -> None:
    assert load_retrieval_secrets({}).parallel_api_key is None
    with pytest.raises(ConfigError, match="set but empty"):
        load_retrieval_secrets({PARALLEL_API_KEY_ENV_VAR: "   "})


def test_reveal_is_the_single_explicit_unredaction_point() -> None:
    secret = _synthetic_parallel_api_key()
    secrets = RetrievalSecrets(parallel_api_key=SecretStr(secret))
    assert secrets.reveal_parallel_api_key() == secret
    assert RetrievalSecrets().reveal_parallel_api_key() is None


# ---------------------------------------------------------------------------
# Unknown fields are refused; domain lists cannot enter configuration
# ---------------------------------------------------------------------------


def test_unknown_settings_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        RetrievalConfig.model_validate({"enabled": True, "unknown_knob": 1})
    with pytest.raises(ValidationError):
        RetrievalLimits.model_validate({"mystery": "value"})


def test_nonempty_domain_policy_cannot_enter_configuration() -> None:
    # There is no domain field to set; every plausible spelling is an unknown key.
    for key in (
        "blocked_domains",
        "exclude_domains",
        "include_domains",
        "domain_allowlist",
        "domain_blocklist",
        "no_scrape_blocklist",
    ):
        with pytest.raises(ValidationError):
            RetrievalConfig.model_validate({key: ["example.com"]})


# ---------------------------------------------------------------------------
# Orchestrator integration: component config key + entry-point strings
# ---------------------------------------------------------------------------


def test_orchestrator_carries_retrieval_block_without_importing_it() -> None:
    from mip_orchestrator.config_io import COMPONENT_CONFIG_KEYS, split_config

    assert "retrieval" in COMPONENT_CONFIG_KEYS
    document = {
        "retrieval": {"enabled": True, "default_tier": "deep"},
        "runtime": {},
    }
    _app, _runtime, components = split_config(document)
    assert components["retrieval"] == {"enabled": True, "default_tier": "deep"}
    # The orchestrator source tree must not import mip_retrieval anywhere.
    orchestrator_src = Path(mip_orchestrator_source_root())
    for path in sorted(orchestrator_src.rglob("*.py")):
        assert "mip_retrieval" not in _imported_root_modules_string(path)


def mip_orchestrator_source_root() -> str:
    import mip_orchestrator

    return str(Path(mip_orchestrator.__file__).resolve().parent)


def _imported_root_modules_string(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    return roots


def test_runtime_entry_point_names_the_mandatory_service_not_a_raw_provider() -> None:
    # The orchestrator still carries data only (no static import), while the named
    # application entry point now resolves to G3's admitted-only service.
    from mip_orchestrator.config_io import DEFAULT_RETRIEVAL_ENTRYPOINT
    from mip_retrieval.service import ConfiguredRetrievalService

    module_name, attribute = DEFAULT_RETRIEVAL_ENTRYPOINT.split(":")
    assert (module_name, attribute) == (
        "mip_retrieval.service",
        "ConfiguredRetrievalService",
    )
    assert (
        getattr(__import__(module_name, fromlist=[attribute]), attribute)
        is ConfiguredRetrievalService
    )
    assert ".providers" not in DEFAULT_RETRIEVAL_ENTRYPOINT
