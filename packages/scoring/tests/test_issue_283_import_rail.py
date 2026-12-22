"""Closed-surface import proof for Issue #283."""

from __future__ import annotations

import ast
from pathlib import Path


def test_scoring_never_imports_the_profile_or_evidence_layer_into_the_light_score_path() -> None:
    """The scorer stays closed over canonical slots, never repeatable evidence/profiles."""

    source_root = Path(__file__).parents[1] / "src" / "mip_scoring"
    forbidden = {
        "mip_contracts.evidence",
        "mip_contracts.person_profile",
        "mip_contracts.profile_projection",
    }
    violations: list[str] = []
    for path in source_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                violations.extend(
                    f"{path.relative_to(source_root)} imports {alias.name}"
                    for alias in node.names
                    if alias.name in forbidden
                )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module in forbidden:
                    violations.append(f"{path.relative_to(source_root)} imports {module}")
                if module == "mip_contracts" and any(
                    alias.name in {"evidence", "person_profile", "profile_projection"}
                    for alias in node.names
                ):
                    violations.append(
                        f"{path.relative_to(source_root)} imports a closed contracts layer"
                    )

    assert violations == []
