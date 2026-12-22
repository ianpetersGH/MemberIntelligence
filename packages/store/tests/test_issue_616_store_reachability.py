"""Reachability checks for #616 S2's store-only policy wiring."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).parents[3]


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def test_both_fact_append_twins_reach_the_shared_undated_policy() -> None:
    paths = (
        ROOT / "packages/store/src/mip_store/repositories/facts.py",
        ROOT / "packages/contracts/src/mip_contracts/testing/memory_repositories/facts.py",
    )
    for path in paths:
        tree = _tree(path)
        facts_repo = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "FactsRepo"
        )
        append = next(
            node
            for node in facts_repo.body
            if isinstance(node, ast.FunctionDef) and node.name == "append"
        )
        calls = {
            node.func.id
            for node in ast.walk(append)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert "undated_confidence_cap" in calls, f"E22: {path} bypasses the shared policy"


def test_store_implementations_do_not_classify_raw_hits_for_retention() -> None:
    paths = (
        ROOT / "packages/store/src/mip_store/repositories/watch.py",
        ROOT / "packages/store/src/mip_store/__init__.py",
        ROOT / "packages/contracts/src/mip_contracts/testing/memory_repositories/watch.py",
        ROOT / "packages/contracts/src/mip_contracts/testing/memory_store.py",
    )
    callers: list[str] = []
    for path in paths:
        callers.extend(
            f"{path.relative_to(ROOT)}:{node.lineno}"
            for node in ast.walk(_tree(path))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "classified_for_retention"
            )
        )
    assert callers == [], f"W01: store persistence still classifies raw hits: {callers}"
