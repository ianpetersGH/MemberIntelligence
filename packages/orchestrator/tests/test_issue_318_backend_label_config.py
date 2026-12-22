"""Issue #318 S2 — backend labels follow real frozen configuration snapshots."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from mip_contracts.config import AppConfig
from mip_contracts.enums import EvaluationProfile, LLMExecutionKind
from mip_contracts.evaluation import EvaluationRequest, SeedIdentity, unknown_evaluation_assertions
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.config_io import load_config, use_llm_cost_profile
from mip_orchestrator.evaluation import EvaluationApplicationService
from mip_orchestrator.evaluation_runtime import EvaluationProfileCatalog
from mip_workbench.commands import WorkbenchCommands

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = REPO_ROOT / "config.yaml"
EXPECTED_BACKEND_FOR_PROFILE = {
    "low": "gateway_web_plugin",
    "mid": "provider_native",
    "high": "provider_native",
    "local": "codex_web_search_live",
}


class DurableUnitStore:
    """Enough of the store surface for the real evaluation snapshot builder."""

    def __init__(self) -> None:
        self.inner = InMemoryStore()

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    def record_call(self, _entry: object) -> None:
        pass


def _revision(store: DurableUnitStore):
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("issue 318 config snapshot")
    return commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )


def _snapshot_for(
    path: Path,
    profile_name: str,
    *,
    execution: str | LLMExecutionKind = LLMExecutionKind.remote,
):
    """Use the production preflight path, including its private snapshot builder."""
    selected_profile = (
        EvaluationProfile.low
        if execution == LLMExecutionKind.local
        else {
            "low": EvaluationProfile.low,
            "mid": EvaluationProfile.medium,
            "high": EvaluationProfile.high,
        }[profile_name]
    )
    store = DurableUnitStore()
    revision = _revision(store)
    service = EvaluationApplicationService(
        store=store,
        config=AppConfig(),
        profile_resolver=EvaluationProfileCatalog(path).resolve,
    )
    with use_llm_cost_profile(profile_name):
        # This direct load keeps the test tied to the checked-in config and exercises the
        # same profile selector used by the catalog. The snapshot itself comes from preflight.
        load_config(path)
        return service.preflight(
            EvaluationRequest(
                seed_revision_id=revision.revision_id,
                profile=selected_profile,
                execution=execution,
            )
        ).snapshot


@pytest.mark.parametrize("profile_name", ("low", "mid", "high", "local"))
def test_real_config_profiles_match_snapshot_backend_labels(profile_name: str) -> None:
    execution = LLMExecutionKind.local if profile_name == "local" else LLMExecutionKind.remote
    snapshot = _snapshot_for(CONFIG_PATH, profile_name, execution=execution)

    from mip_contracts.education_projection import panel_search_backend_label, search_backend_label

    assert search_backend_label(snapshot) == (
        EXPECTED_BACKEND_FOR_PROFILE[profile_name],
        True,
    )
    assert panel_search_backend_label(snapshot) is None


def test_enabled_panel_uses_the_frozen_panel_route_separately(tmp_path: Path) -> None:
    configured = CONFIG_PATH.read_text(encoding="utf-8").replace(
        "research:\n", "research:\n  panel_enabled: true\n", 1
    )
    path = tmp_path / "config.yaml"
    path.write_text(configured, encoding="utf-8")

    snapshot = _snapshot_for(path, "low")

    from mip_contracts.education_projection import panel_search_backend_label, search_backend_label

    assert search_backend_label(snapshot) == ("gateway_web_plugin", True)
    assert panel_search_backend_label(snapshot) == "provider_native"


def test_changed_backend_config_only_changes_new_frozen_snapshots(tmp_path: Path) -> None:
    original = _snapshot_for(CONFIG_PATH, "low")
    changed_path = tmp_path / "config.yaml"
    changed_path.write_text(
        CONFIG_PATH.read_text(encoding="utf-8").replace(
            "search_backend: gateway_web_plugin", "search_backend: provider_native"
        ),
        encoding="utf-8",
    )
    changed = _snapshot_for(changed_path, "low")

    from mip_contracts.education_projection import search_backend_label

    assert search_backend_label(original) == ("gateway_web_plugin", True)
    assert search_backend_label(changed) == ("provider_native", True)
    assert search_backend_label(original) == ("gateway_web_plugin", True)


def test_changed_local_search_mode_only_changes_new_frozen_snapshots(tmp_path: Path) -> None:
    original = _snapshot_for(CONFIG_PATH, "local", execution=LLMExecutionKind.local)
    changed_path = tmp_path / "config.yaml"
    changed_path.write_text(
        CONFIG_PATH.read_text(encoding="utf-8").replace(
            "search_mode: live", "search_mode: indexed"
        ),
        encoding="utf-8",
    )
    changed = _snapshot_for(changed_path, "local", execution=LLMExecutionKind.local)

    from mip_contracts.education_projection import search_backend_label

    assert search_backend_label(original) == ("codex_web_search_live", True)
    assert search_backend_label(changed) == ("codex_web_search_indexed", True)
    assert search_backend_label(original) == ("codex_web_search_live", True)


def test_producer_provenance_reachability_and_import_boundary() -> None:
    module_path = REPO_ROOT / "packages/orchestrator/src/mip_orchestrator/education_coverage.py"
    module_source = module_path.read_text(encoding="utf-8")
    assert "config_io" not in module_source
    functions = {
        node.name: ast.get_source_segment(module_source, node) or ""
        for node in ast.walk(ast.parse(module_source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "_provenance_for" in functions
    assert "search_backend_label" in functions["_provenance_for"]
    assert "_provenance_for" in functions["measure_cohort"]
