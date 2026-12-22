"""Phase 7.12 parser/config decomposition contracts."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from mip_contracts.errors import ConfigError
from mip_orchestrator.composition import build
from mip_orchestrator.config_io import split_config


def _profile(*, service_routing: list[dict[str, object]] | None = None) -> dict[str, object]:
    entries = [
        {"task": "research_r2", "chain": ["producer/model"]},
        {"task": "research_review", "chain": ["reviewer/model"]},
    ]
    llm: dict[str, object] = {
        "gateway": {"enabled": True},
        "pricing": {
            "producer/model": {"input_per_mtok": "1", "output_per_mtok": "1"},
            "reviewer/model": {"input_per_mtok": "1", "output_per_mtok": "1"},
        },
    }
    if service_routing is not None:
        llm["routing"] = service_routing
    return {
        "llm_profiles": {
            "default": "mid",
            "profiles": {
                "mid": {
                    "routing": {"entries": entries},
                    "llm": llm,
                }
            },
        }
    }


def test_llm_routing_is_derived_from_routing_entries() -> None:
    _config, _runtime, components = split_config(_profile())

    assert components["llm"]["routing"] == [
        {"task": "research_r2", "chain": ["producer/model"]},
        {"task": "research_review", "chain": ["reviewer/model"]},
    ]


def test_profile_stating_both_routing_blocks_is_rejected() -> None:
    with pytest.raises(ConfigError, match=r"llm\.routing"):
        split_config(_profile(service_routing=[]))


def test_a_bench_only_model_requires_a_pricing_row() -> None:
    document = _profile()
    profile = document["llm_profiles"]["profiles"]["mid"]  # type: ignore[index]
    profile["llm"]["pricing"] = {  # type: ignore[index]
        "producer/model": {"input_per_mtok": "1", "output_per_mtok": "1"},
        "reviewer/model": {"input_per_mtok": "1", "output_per_mtok": "1"},
    }
    document["bench"] = {
        "tiers": [{"name": "unpriced", "chain": ["bench/model"]}],
    }

    with pytest.raises(ConfigError, match=r"pricing row.*bench/model"):
        split_config(document)


def test_missing_reason_code_fails_at_config_load_and_composition(tmp_path: Path) -> None:
    """Reachability: composition and load_config refuse to load when a reason code is missing."""
    config_data = {
        "reason_codes": [{"code": "capacity_confirmed", "phrase": "Capacity signal confirmed"}]
    }
    config_file = tmp_path / "broken_config.yaml"
    config_file.write_text(yaml.safe_dump(config_data), encoding="utf-8")

    with pytest.raises(
        ValidationError, match="reason code registry is missing emittable code.*breadth_gate_capped"
    ):
        build(config_path=config_file)
