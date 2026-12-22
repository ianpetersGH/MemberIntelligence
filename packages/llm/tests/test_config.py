"""Config loading, and the load-time rail the whole component exists to hold (F8.2b).

MVP §3 rail 3: "No model grades itself — config-load assertion; the MVP config pins
``research_r2`` and ``research_review`` to distinct models and refuses to start otherwise."
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from conftest import CONFIG_EXAMPLE, PRODUCER, REVIEWER

from mip_contracts.config import RoutingEntry, RoutingTable
from mip_contracts.enums import TaskKind
from mip_contracts.errors import ConfigError, ReviewPolicyUnqualified
from mip_contracts.ids import ModelRef
from mip_llm import assert_no_self_grading, build_llm_config, load_llm_config
from mip_llm.providers import build_adapters
from mip_llm.settings import LLMConfig, ProviderSecrets, assert_mvp_routing_is_serviceable


def _routing(r2: list[str], review: list[str]) -> list[dict[str, object]]:
    return [
        {"task": "research_r2", "chain": r2},
        {"task": "research_review", "chain": review},
    ]


def _pricing(*models: str) -> dict[str, dict[str, str]]:
    return {model: {"input_per_mtok": "1", "output_per_mtok": "1"} for model in models}


# --------------------------------------------------------------------------------------
# Rail 3 — the named test
# --------------------------------------------------------------------------------------


def test_config_with_an_overlapping_separate_model_policy_refuses_to_start() -> None:
    """The typed error identifies the declared policy that must change."""
    shared = "anthropic/claude-opus-5"
    with pytest.raises(ReviewPolicyUnqualified) as caught:
        build_llm_config({"routing": _routing([shared], [shared])})
    assert shared in str(caught.value)
    assert "research_review" in str(caught.value)


def test_a_reviewer_hiding_further_down_a_producer_chain_is_still_refused() -> None:
    """The overlap is set-wise, not first-element-wise. A reviewer that is merely the
    *fallback* rung of the producer chain still eventually grades its own work."""
    with pytest.raises(ReviewPolicyUnqualified):
        build_llm_config({"routing": _routing([str(PRODUCER), str(REVIEWER)], [str(REVIEWER)])})


def test_distinct_producer_and_reviewer_start_cleanly() -> None:
    config = build_llm_config(
        {
            "routing": _routing([str(PRODUCER)], [str(REVIEWER)]),
            "pricing": _pricing(str(PRODUCER), str(REVIEWER)),
        }
    )
    assert config.chain_for(TaskKind.research_r2) == [PRODUCER]
    assert config.chain_for(TaskKind.research_review) == [REVIEWER]


def test_local_execution_accepts_only_codex_namespaced_gpt_56_models() -> None:
    local = build_llm_config(
        {
            "execution": {"kind": "local"},
            "routing": _routing(
                ["codex/gpt-5.6-sol"],
                ["codex/gpt-5.6-luna"],
            ),
            "pricing": _pricing("codex/gpt-5.6-sol", "codex/gpt-5.6-luna"),
        }
    )
    assert local.execution.kind == "local"

    with pytest.raises(ConfigError, match="currently supports only"):
        build_llm_config(
            {
                "execution": {"kind": "local"},
                "routing": _routing(["openai/gpt-5.6-sol"], ["codex/gpt-5.6-luna"]),
                "pricing": _pricing("openai/gpt-5.6-sol", "codex/gpt-5.6-luna"),
            }
        )


def test_local_execution_cannot_silently_keep_the_remote_gateway_enabled() -> None:
    with pytest.raises(ConfigError, match="cannot enable the remote gateway"):
        build_llm_config(
            {
                "execution": {"kind": "local"},
                "gateway": {"enabled": True},
                "routing": _routing(
                    ["codex/gpt-5.6-sol"],
                    ["codex/gpt-5.6-luna"],
                ),
                "pricing": _pricing("codex/gpt-5.6-sol", "codex/gpt-5.6-luna"),
            }
        )


def test_deprecated_self_grading_alias_raises_the_review_policy_error() -> None:
    table = RoutingTable.model_construct(
        entries=[
            RoutingEntry(task=TaskKind.research_r4, chain=[ModelRef("a/one")]),
            RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("a/one")]),
        ]
    )
    with pytest.raises(ReviewPolicyUnqualified):
        assert_no_self_grading(table)


def test_r3_is_covered_by_the_separate_model_set_rule() -> None:
    table = RoutingTable.model_construct(
        entries=[
            RoutingEntry(task=TaskKind.research_r3, chain=[ModelRef("a/cheap")]),
            RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("a/cheap")]),
        ]
    )
    with pytest.raises(ReviewPolicyUnqualified):
        assert_no_self_grading(table)


# --------------------------------------------------------------------------------------
# The rest of config loading
# --------------------------------------------------------------------------------------


def test_the_shipped_example_config_loads_and_is_not_self_grading() -> None:
    config = load_llm_config(CONFIG_EXAMPLE)
    assert config.chain_for(TaskKind.research_r2)
    assert config.chain_for(TaskKind.research_review)
    assert not set(config.chain_for(TaskKind.research_r2)) & set(
        config.chain_for(TaskKind.research_review)
    )


def test_the_standalone_loader_selects_a_root_cost_profile() -> None:
    root_config = Path(__file__).resolve().parents[3] / "config.yaml"

    mid = load_llm_config(root_config, llm_cost_profile="mid")
    high = load_llm_config(root_config, llm_cost_profile="high")
    low = load_llm_config(root_config, llm_cost_profile="low")

    assert high == mid
    assert mid.chain_for(TaskKind.research_r2) == [
        ModelRef("anthropic/claude-opus-5"),
        ModelRef("google/gemini-2.5-pro"),
    ]
    assert low.chain_for(TaskKind.research_r2) == [
        ModelRef("deepseek/deepseek-v4-flash-0731"),
        ModelRef("openai/gpt-5.6-terra"),
    ]
    luna_reasoning = low.reasoning_for(ModelRef("openai/gpt-5.6-luna"))
    assert luna_reasoning is not None
    assert luna_reasoning.effort == "xhigh"


def test_the_local_subscription_profile_has_its_own_bounded_research_timeout() -> None:
    """Long local searches must not weaken the metered remote request ceiling."""

    root_config = Path(__file__).resolve().parents[3] / "config.yaml"

    local = load_llm_config(root_config, llm_cost_profile="local")
    low = load_llm_config(root_config, llm_cost_profile="low")
    mid = load_llm_config(root_config, llm_cost_profile="mid")
    high = load_llm_config(root_config, llm_cost_profile="high")

    assert local.limits.request_timeout_s == 1800
    assert low.limits.request_timeout_s == 900
    assert mid.limits.request_timeout_s == 900
    assert high.limits.request_timeout_s == 900


def test_the_example_config_pins_model_ids_rather_than_code_doing_it() -> None:
    """Model IDs are config values (MVP §4 step 2). If this ever fails because someone
    inlined a default model into ``LLMConfig``, that is the bug."""
    assert "chain" not in LLMConfig.model_fields
    raw = yaml.safe_load(CONFIG_EXAMPLE.read_text())["llm"]
    models = [m for entry in raw["routing"] for m in entry["chain"]]
    assert models and all("/" in m for m in models)


def test_a_config_missing_an_mvp_task_refuses_to_start() -> None:
    with pytest.raises(ConfigError, match="research_review"):
        build_llm_config({"routing": [{"task": "research_r2", "chain": [str(PRODUCER)]}]})


def test_a_config_with_no_routing_block_refuses_to_start() -> None:
    with pytest.raises(ConfigError, match="nothing to route"):
        build_llm_config({"limits": {"max_schema_retries": 1}})


def test_an_unreachable_vendor_is_caught_at_load_not_mid_run() -> None:
    config = build_llm_config(
        {
            "routing": _routing(["xai/grok-4"], [str(REVIEWER)]),
            "pricing": _pricing("xai/grok-4", str(REVIEWER)),
        }
    )
    with pytest.raises(ConfigError, match="xai"):
        assert_mvp_routing_is_serviceable(config, {"anthropic", "google"})


def test_the_gateway_makes_every_vendor_reachable() -> None:
    config = build_llm_config(
        {
            "routing": _routing(["xai/grok-4"], [str(REVIEWER)]),
            "pricing": _pricing("xai/grok-4", str(REVIEWER)),
            "gateway": {"enabled": True},
        }
    )
    assert_mvp_routing_is_serviceable(config, {"anthropic"})  # no raise


def test_local_routes_require_the_enabled_tls_transport() -> None:
    block = {
        "routing": _routing(["local/fixture-model-id"], [str(REVIEWER)]),
        "pricing": _pricing("local/fixture-model-id", str(REVIEWER)),
    }
    disabled = build_llm_config(block)
    with pytest.raises(ConfigError, match=r"local/\* routing requires local_http.enabled"):
        assert_mvp_routing_is_serviceable(disabled, {"google"})
    disabled_with_gateway = build_llm_config({**block, "gateway": {"enabled": True}})
    with pytest.raises(ConfigError, match=r"local/\* routing requires local_http.enabled"):
        assert_mvp_routing_is_serviceable(disabled_with_gateway, {"google"})

    with pytest.raises(ConfigError, match="base_url"):
        build_llm_config({**block, "local_http": {"enabled": True}})

    with pytest.raises(ConfigError, match="must use https"):
        build_llm_config(
            {
                **block,
                "local_http": {
                    "enabled": True,
                    "base_url": "http://inference.example.test/v1",
                },
            }
        )

    with pytest.raises(ConfigError, match="userinfo") as credential_error:
        build_llm_config(
            {
                **block,
                "local_http": {
                    "enabled": True,
                    "base_url": ("https://fixture-user:fixture-password@inference.example.test/v1"),
                },
            }
        )
    assert "fixture-password" not in str(credential_error.value)

    for unsafe_url, detail in (
        ("https://inference.example.test/v1?token=fixture", "query"),
        ("https://inference.example.test/v1#fixture", "fragment"),
    ):
        with pytest.raises(ConfigError, match=detail):
            build_llm_config(
                {
                    **block,
                    "local_http": {"enabled": True, "base_url": unsafe_url},
                }
            )

    config = build_llm_config(
        {
            **block,
            "local_http": {
                "enabled": True,
                "base_url": "https://inference.example.test/v1",
            },
        }
    )
    assert_mvp_routing_is_serviceable(config, {"google"})


def test_local_http_and_gateway_adapters_can_be_built_together() -> None:
    config = build_llm_config(
        {
            "routing": _routing(["local/fixture-model-id"], [str(REVIEWER)]),
            "pricing": _pricing("local/fixture-model-id", str(REVIEWER)),
            "local_http": {
                "enabled": True,
                "base_url": "https://inference.example.test/v1",
            },
            "gateway": {"enabled": True},
        }
    )
    with pytest.raises(ConfigError, match="MIP_LLM_LOCAL_HTTP_API_KEY"):
        build_adapters(config, ProviderSecrets(gateway_api_key="gateway-fixture"))

    adapters = build_adapters(
        config,
        ProviderSecrets(
            gateway_api_key="gateway-fixture",
            local_http_api_key="local-fixture",
        ),
    )
    assert set(adapters) == {"local", "gateway"}


def test_cost_is_computed_from_config_not_from_a_constant(mvp_config: LLMConfig) -> None:
    cost = mvp_config.cost_of(PRODUCER, tokens_in=1_000_000, tokens_out=100_000, searches=5)
    assert cost == Decimal("5.00") + Decimal("2.50") + Decimal("0.05")


def test_reasoning_settings_are_looked_up_per_model() -> None:
    config = build_llm_config(
        {
            "routing": _routing([str(PRODUCER)], [str(REVIEWER)]),
            "pricing": _pricing(str(PRODUCER), str(REVIEWER)),
            "model_reasoning": {str(REVIEWER): {"effort": "xhigh"}},
        }
    )

    assert config.reasoning_for(REVIEWER).effort == "xhigh"  # type: ignore[union-attr]
    assert config.reasoning_for(PRODUCER) is None


def test_an_unpriced_model_refuses_to_guess(mvp_config: LLMConfig) -> None:
    with pytest.raises(ConfigError, match="no pricing row"):
        mvp_config.cost_of(ModelRef("missing/model"), tokens_in=10_000, tokens_out=1_000)


def test_a_configured_model_requires_a_pricing_row() -> None:
    with pytest.raises(ConfigError, match="configured model.*no pricing row"):
        build_llm_config(
            {
                "routing": _routing([str(PRODUCER)], [str(REVIEWER)]),
                "pricing": {str(PRODUCER): {"input_per_mtok": "5.00"}},
            }
        )


def test_a_routing_table_without_any_pricing_refuses_to_start() -> None:
    with pytest.raises(ConfigError, match="configured model.*no pricing row"):
        build_llm_config({"routing": _routing([str(PRODUCER)], [str(REVIEWER)])})


def test_high_context_pricing_override_is_applied() -> None:
    config = build_llm_config(
        {
            "routing": _routing([str(PRODUCER)], [str(REVIEWER)]),
            "pricing": {
                str(PRODUCER): {
                    "input_per_mtok": "1.25",
                    "output_per_mtok": "10.00",
                    "high_context_threshold_tokens": 200_000,
                    "high_context_input_per_mtok": "2.50",
                    "high_context_output_per_mtok": "15.00",
                },
                str(REVIEWER): {"input_per_mtok": "1.00", "output_per_mtok": "1.00"},
            },
        }
    )
    assert config.cost_of(PRODUCER, tokens_in=200_000, tokens_out=10_000) == Decimal("0.650000")


def test_the_blocklist_is_empty_and_locked_in_llm_config(mvp_config: LLMConfig) -> None:
    """#465 (2026-08-29): Domain exclusion is retired; LLMConfig blocked_domains is empty and locked."""
    from pydantic import ValidationError

    from mip_contracts.config import ComplianceConfig

    assert mvp_config.blocked_domains == ComplianceConfig().no_scrape_blocklist == ()
    with pytest.raises(ValidationError, match="blocked_domains has been retired per #465"):
        LLMConfig.model_validate(
            {
                "routing": mvp_config.routing,
                "pricing": mvp_config.pricing,
                "blocked_domains": ("linkedin.com",),
            }
        )


def test_secrets_never_live_in_the_versioned_config() -> None:
    """``.env`` and ``config.yaml`` are different objects on purpose (Tech §1)."""
    assert not {f for f in LLMConfig.model_fields if "key" in f or "secret" in f}
    assert set(ProviderSecrets.model_fields) == {
        "anthropic_api_key",
        "gemini_api_key",
        "gateway_api_key",
        "local_http_api_key",
    }


def test_only_live_transport_secrets_are_discovered_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MIP_LLM_GATEWAY_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("MIP_LLM_LOCAL_HTTP_API_KEY", raising=False)
    for name in (
        "MIP_LLM_ANTHROPIC_API_KEY",
        "ANTHROPIC_API_KEY",
        "MIP_LLM_GEMINI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.setenv(name, "direct-provider-fixture")
    monkeypatch.setenv("gateway_api_key", "hidden-field-name-fixture")
    monkeypatch.setenv("GATEWAY_API_KEY", "hidden-uppercase-fixture")
    monkeypatch.setenv("local_http_api_key", "hidden-local-field-name-fixture")
    monkeypatch.setenv("LOCAL_HTTP_API_KEY", "hidden-local-uppercase-fixture")
    assert ProviderSecrets.from_environment().reveal("gateway_api_key") is None
    assert ProviderSecrets.from_environment().reveal("local_http_api_key") is None

    monkeypatch.setenv("MIP_LLM_LOCAL_HTTP_API_KEY", "local-fixture")

    monkeypatch.setenv("OPENROUTER_API_KEY", "gateway-fixture")
    assert ProviderSecrets().reveal("gateway_api_key") is None
    secrets = ProviderSecrets.from_environment()
    assert secrets.reveal("anthropic_api_key") is None
    assert secrets.reveal("gemini_api_key") is None
    assert secrets.reveal("gateway_api_key") == "gateway-fixture"
    assert secrets.reveal("local_http_api_key") == "local-fixture"


def test_direct_provider_credentials_can_only_be_passed_explicitly() -> None:
    secrets = ProviderSecrets(anthropic_api_key="sk-ant-explicit", gemini_api_key="gem-explicit")
    assert secrets.reveal("anthropic_api_key") == "sk-ant-explicit"
    assert secrets.reveal("gemini_api_key") == "gem-explicit"


def test_a_secret_does_not_leak_through_repr() -> None:
    secrets = ProviderSecrets(
        anthropic_api_key="sk-ant-do-not-print-me",
        local_http_api_key="local-do-not-print-me",
    )
    assert "do-not-print-me" not in repr(secrets)
