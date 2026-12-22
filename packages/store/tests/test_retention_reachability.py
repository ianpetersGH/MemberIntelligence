"""Static inventory of the narrow first-party and retrieval disposal call sites."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).parents[3]
SOURCE_ROOTS = tuple(ROOT.glob("packages/*/src"))


def _external_method_callers(method: str) -> set[str]:
    callers: set[str] = set()
    for source_root in SOURCE_ROOTS:
        for path in source_root.rglob("*.py"):
            if "testing" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == method
                ):
                    continue
                # Repository implementations delegate between their own methods using
                # ``self``. This inventory pins externally reachable orchestration calls.
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "self":
                    continue
                callers.add(path.relative_to(ROOT).as_posix())
    return callers


def test_primary_retention_mutation_calls_have_one_orchestrator() -> None:
    owner = {"packages/orchestrator/src/mip_orchestrator/retention.py"}
    assert _external_method_callers("delete") == set()
    assert _external_method_callers("stage_delete") == owner
    assert _external_method_callers("tombstone_vault_references") == owner
    assert _external_method_callers("tombstone_unreferenced_vault_path") == owner
    assert _external_method_callers("apply_expired_raw_hits") == owner


def test_retrieval_retention_mutation_calls_stay_in_its_separate_ingest_path() -> None:
    retention_owner = {"packages/ingest/src/mip_ingest/retrieval_retention.py"}
    assert _external_method_callers("stage_retention_artifact") == retention_owner
    assert _external_method_callers("tombstone_retention_artifact") == retention_owner | {
        "packages/ingest/src/mip_ingest/retrieval_vault.py"
    }
