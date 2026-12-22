import ast
import json
from pathlib import Path

from mip_orchestrator.route_inventory import build_route_inventory

ROOT = Path(__file__).parents[3]


def test_inventory_is_secret_free():
    with_secret = build_route_inventory(
        ROOT / "config.yaml", environ={"MIP_RETRIEVAL_PARALLEL_API_KEY": "fake-secret"}
    )
    assert "fake-secret" not in json.dumps(with_secret.model_dump(mode="json"))


def test_route_backend_mapping():
    inventory = build_route_inventory(ROOT / "config.yaml", environ={})
    by_profile = {}
    for route in inventory.profiles:
        by_profile.setdefault(route.profile_id, set()).add(route.search_backend)
    assert "gateway_web_plugin" in by_profile["low"]
    assert by_profile["mid"] >= {"provider_native", "unknown"}
    assert "codex_web_search_live" in by_profile["local"]
    assert not any(
        route.credential_state == "credentialed_and_exercised" for route in inventory.profiles
    )


def test_inventory_has_no_provider_imports():
    tree = ast.parse(
        (ROOT / "packages/orchestrator/src/mip_orchestrator/route_inventory.py").read_text()
    )
    names = {
        node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }
    assert not names.intersection({"mip_llm", "mip_retrieval", "mip_research"})
