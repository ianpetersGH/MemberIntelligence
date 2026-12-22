"""Phase 7.11 consumer audit for typed capability wiring.

This is deliberately narrower than a ban on ``getattr``. Provider SDK response parsing,
enum normalization, and ordinary optional model fields are legitimate. The audit only
checks the Phase 7.11 consumer write set for store/service capability probes, while the
``inspect.signature`` rule remains repository-wide as required by the v1.1 contract.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONSUMER_FILES = frozenset(
    {
        "packages/research/src/mip_research/service.py",
        "packages/research/src/mip_research/stages.py",
        "packages/research/src/mip_research/connector.py",
        "packages/research/src/mip_research/panel.py",
        "packages/research/src/mip_research/hypotheses.py",
        "packages/enrichment/src/mip_enrichment/light_score.py",
        "packages/enrichment/src/mip_enrichment/service.py",
        "packages/enrichment/src/mip_enrichment/record.py",
        "packages/enrichment/src/mip_enrichment/stages.py",
        "packages/enrichment/src/mip_enrichment/cache.py",
        "packages/entry/src/mip_entry/queue.py",
        "packages/orchestrator/src/mip_orchestrator/run_state.py",
        "packages/orchestrator/src/mip_orchestrator/cadence.py",
        "packages/orchestrator/src/mip_orchestrator/bridges.py",
        "packages/orchestrator/src/mip_orchestrator/evaluation.py",
        "packages/outcomes/src/mip_outcomes/__init__.py",
        "packages/fastlane/src/mip_fastlane/__init__.py",
    }
)

# These are intentionally outside the promoted capability surface:
# - outcomes still supports an older in-memory claim lookup until a typed claim reader lands;
# - bridges' forwarding adapter is a dynamic proxy, not an optional store capability.
CAPABILITY_ALLOWLIST = {
    ("packages/outcomes/src/mip_outcomes/__init__.py", "get_claim"),
    ("packages/outcomes/src/mip_outcomes/__init__.py", "research_runs"),
    ("packages/orchestrator/src/mip_orchestrator/bridges.py", "<dynamic-forward>"),
}


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        owner = _name(node.value)
        return f"{owner}.{node.attr}" if owner else node.attr
    return None


def _is_store_or_service_owner(node: ast.AST) -> bool:
    owner = _name(node)
    if owner is None:
        return False
    return any(
        part in {"store", "_store", "llm", "_llm", "service", "_service"}
        for part in owner.split(".")
    )


def _capability_probe_violations(source: str, *, relative_path: str) -> list[str]:
    tree = ast.parse(source, filename=relative_path)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _name(node.func) != "getattr" or not node.args:
            continue
        owner = node.args[0]
        if not _is_store_or_service_owner(owner):
            continue
        attr = (
            node.args[1].value
            if len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
            else None
        )
        allow_key = (relative_path, attr)
        dynamic_proxy = (
            relative_path == "packages/orchestrator/src/mip_orchestrator/bridges.py"
            and _name(owner) == "self._store"
        )
        if allow_key in CAPABILITY_ALLOWLIST or dynamic_proxy:
            continue
        violations.append(f"{relative_path}:{node.lineno}: capability probe via getattr")
    return violations


def _signature_violations(source: str, *, relative_path: str) -> list[str]:
    if relative_path.startswith("packages/contracts/src/mip_contracts/testing/"):
        return []
    tree = ast.parse(source, filename=relative_path)
    return [
        f"{relative_path}:{node.lineno}: inspect.signature is not allowed"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _name(node.func) == "inspect.signature"
    ]


def _audit_source_tree(root: Path = ROOT) -> list[str]:
    violations: list[str] = []
    for path in sorted((root / "packages").glob("*/src/**/*.py")):
        relative = path.relative_to(root).as_posix()
        source = path.read_text()
        if relative in CONSUMER_FILES:
            violations.extend(_capability_probe_violations(source, relative_path=relative))
        if not relative.startswith("packages/contracts/src/mip_contracts/testing/"):
            violations.extend(_signature_violations(source, relative_path=relative))
    return violations


def test_no_capability_probing_remains() -> None:
    assert _audit_source_tree() == []


def test_audit_rejects_a_planted_store_probe_but_allows_provider_field_parsing() -> None:
    planted = 'def read(store, response):\n    return getattr(store, "optional", None)\n'
    provider = 'def read(response):\n    return getattr(response, "usage", None)\n'

    assert _capability_probe_violations(planted, relative_path=next(iter(CONSUMER_FILES)))
    assert _capability_probe_violations(provider, relative_path=next(iter(CONSUMER_FILES))) == []


def test_audit_rejects_inspect_signature_outside_contract_testing() -> None:
    source = "import inspect\ninspect.signature(lambda: None)\n"
    assert _signature_violations(
        source, relative_path="packages/research/src/mip_research/service.py"
    )
    assert (
        _signature_violations(
            source, relative_path="packages/contracts/src/mip_contracts/testing/fakes.py"
        )
        == []
    )
