"""Every package imports, and every package depends on ``contracts`` and nothing else.

The single-shared-dependency rule (Architecture E.1) is what lets sixteen agents build
simultaneously. It is cheap to state and easy to break by accident, so it is asserted.
"""

from __future__ import annotations

import importlib
import tomllib
from pathlib import Path

import pytest

PACKAGES = [
    "contracts",
    "store",
    "llm",
    "ingest",
    "entry",
    "orchestrator",
    "enrichment",
    "research",
    "retrieval",
    "scoring",
    "graph",
    "entity_resolution",
    "gates",
    "assembler",
    "delivery",
    "watch",
    "fastlane",
    "features",
    "outcomes",
    "backtest",
    "learning",
    "workbench",
]

PACKAGES_DIR = Path(__file__).resolve().parents[2]


def test_the_workspace_has_all_twenty_two_packages() -> None:
    assert len(PACKAGES) == 22
    on_disk = {path.name for path in PACKAGES_DIR.iterdir() if (path / "pyproject.toml").is_file()}
    assert on_disk == set(PACKAGES)


@pytest.mark.parametrize("name", PACKAGES)
def test_package_imports(name: str) -> None:
    module = importlib.import_module(f"mip_{name}")
    assert module.__doc__, f"mip_{name} must say what it is and what depth it is at"


@pytest.mark.parametrize("name", [p for p in PACKAGES if p != "contracts"])
def test_package_depends_on_no_component_but_contracts(name: str) -> None:
    """No component imports another component (Architecture E.1).

    Third-party libraries (psycopg, numpy, ...) are each component's own business;
    the rule this asserts is only that ``mip-contracts`` is the sole *component*
    dependency — no cross-component ``mip-*`` edges, and contracts always present.
    """
    manifest = tomllib.loads((PACKAGES_DIR / name / "pyproject.toml").read_text())
    deps = manifest["project"]["dependencies"]
    mip_deps = [d for d in deps if d.split(">=")[0].split("==")[0].strip().startswith("mip-")]
    assert mip_deps == ["mip-contracts"], (
        f"mip-{name} may depend on mip-contracts and third-party libraries only — "
        "never on another component (Architecture E.1)"
    )


def test_contracts_depends_on_nothing_but_pydantic() -> None:
    manifest = tomllib.loads((PACKAGES_DIR / "contracts" / "pyproject.toml").read_text())
    assert manifest["project"]["dependencies"] == ["pydantic>=2.9"]


def test_contracts_version_is_frozen_at_v1() -> None:
    import mip_contracts

    assert mip_contracts.__version__.startswith("1.")
