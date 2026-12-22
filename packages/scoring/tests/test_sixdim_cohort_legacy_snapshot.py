"""#596 S0 — the frozen cohort's "before": the legacy engine's golden output.

This is the only test in this slice that touches the engine, and it does not change it:
it pins what ``mip_scoring.legacy.ScoringEngine`` (``MODEL_VERSION = "scoring-mvp-0.1.3"``)
computes for every row in :data:`mip_scoring.fixtures.SIXDIM_COHORT` today, so S5's
before/after rank-change report has a "before" the moment the six-dimension engine (S1)
lands. Regenerate the golden file only when the legacy engine itself changes on purpose —
never to make this test pass after a cohort edit that was supposed to be inert.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from mip_contracts.enums import Tier
from mip_scoring.fixtures import COHORT_INTENT, SIXDIM_COHORT
from mip_scoring.legacy import ScoringEngine

GOLDEN_PATH = Path(__file__).parent / "goldens" / "sixdim_cohort_legacy.json"


def _row_to_json(row: Any) -> dict[str, Any]:
    return json.loads(row.model_dump_json())


def _load_golden() -> dict[str, dict[str, Any]]:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def engine() -> ScoringEngine:
    return ScoringEngine()


@pytest.fixture(scope="module")
def golden() -> dict[str, dict[str, Any]]:
    return _load_golden()


def test_cohort_and_golden_name_the_same_rows(golden: dict[str, dict[str, Any]]) -> None:
    assert set(SIXDIM_COHORT) == set(golden), (
        "the golden file must be regenerated after any cohort row is added, removed or renamed"
    )
    assert set(SIXDIM_COHORT) == set(COHORT_INTENT), (
        "every cohort row needs a one-line COHORT_INTENT entry"
    )


@pytest.mark.parametrize("name", sorted(SIXDIM_COHORT))
def test_legacy_engine_reproduces_the_golden_row(
    name: str, engine: ScoringEngine, golden: dict[str, dict[str, Any]]
) -> None:
    """Byte-stable: fixed clock (``fixtures.sixdim_cohort.AT``), a pure engine, no
    randomness anywhere in the call path — so this must reproduce exactly, not
    approximately."""
    row = engine.score_household(SIXDIM_COHORT[name])
    actual = _row_to_json(row)
    expected = golden[name]
    for field in (
        "fit",
        "tier",
        "quadrant",
        "evidence_strength",
        "completeness",
        "capacity_norm",
        "lookalike_norm",
        "social_boost",
        "families_evidenced",
        "referral_route",
        "surfaced_by",
        "model_version",
        "include_research",
        "exploration_eligible",
        "territorial_ceiling_applied",
    ):
        assert actual[field] == expected[field], (
            f"{name}.{field}: {actual[field]!r} != {expected[field]!r}"
        )
    actual_codes = [(code["code"], code["contribution"]) for code in actual["reason_codes"]]
    expected_codes = [(code["code"], code["contribution"]) for code in expected["reason_codes"]]
    assert actual_codes == expected_codes, name


def test_a_capacity_unknown_is_the_regression_baseline(engine: ScoringEngine) -> None:
    """The named regression subject (596 §S0): dropping every resolved capacity-family
    slot on an otherwise-A household must trip the capacity floor under the legacy engine
    — fit 0.0, tier watch — the exact baseline the six-dimension engine must not
    reintroduce under a different name (missing capacity is 'unknown', never a floor
    breach that zeroes the household, in the NEW engine; this test pins what the OLD one
    still does)."""
    full = engine.score_household(SIXDIM_COHORT["A_full"])
    unknown = engine.score_household(SIXDIM_COHORT["A_capacity_unknown"])
    assert full.fit == pytest.approx(96.7152785498903)
    assert full.tier is Tier.A
    assert unknown.fit == 0.0
    assert unknown.tier is Tier.watch


def test_sparse_positive_capacity_only_does_not_reach_a_perfect_score(
    engine: ScoringEngine,
) -> None:
    """One CONFIRMED slot must not manufacture a top-tier household (596 cohort intent)."""
    row = engine.score_household(SIXDIM_COHORT["sparse_positive_capacity_only"])
    assert row.fit < 100.0
    assert row.tier is not Tier.A


def test_cohort_is_not_imported_outside_its_own_package_or_the_s5_script() -> None:
    """Reachability (596 S0 'Tests required'): only ``mip_scoring.fixtures`` itself and
    S5's ``scripts/assessment_rank_report.py`` may import the cohort. S5 has not landed on
    this branch yet, so the allow-list is a placeholder name it can claim without this
    test needing to change.
    """
    repo_root = Path(__file__).parents[3]
    allowed_importers = {
        repo_root / "scripts" / "assessment_rank_report.py",
    }
    fixtures_root = repo_root / "packages" / "scoring" / "src" / "mip_scoring" / "fixtures"
    violations: list[str] = []
    for path in repo_root.rglob("*.py"):
        if ".venv" in path.parts or "/build/" in str(path) or "__pycache__" in path.parts:
            continue
        if fixtures_root in path.parents or path.parent == fixtures_root:
            continue
        if path in allowed_importers:
            continue
        if "/tests/" in str(path) or path.name.startswith("test_"):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module in {
                    "mip_scoring.fixtures",
                    "mip_scoring.fixtures.sixdim_cohort",
                } or module.startswith("mip_scoring.fixtures."):
                    violations.append(f"{path.relative_to(repo_root)} imports {module}")
            elif isinstance(node, ast.Import):
                violations.extend(
                    f"{path.relative_to(repo_root)} imports {alias.name}"
                    for alias in node.names
                    if alias.name.startswith("mip_scoring.fixtures")
                )
    assert violations == [], violations
