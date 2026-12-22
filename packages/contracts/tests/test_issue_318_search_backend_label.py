"""Issue #318 S1 — coverage labels come only from each run's frozen snapshot."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from mip_contracts.education_projection import (
    UNKNOWN_SEARCH_BACKEND,
    ExecutionRoute,
    ProfileEducationOutcome,
    coverage_provenance_line,
    education_coverage,
    panel_search_backend_label,
    search_backend_label,
)
from mip_contracts.enums import FootprintVerdict
from mip_contracts.evaluation import EvaluationExecutionSnapshot, ResolvedRoute
from mip_contracts.ids import HouseholdId, PersonId


def _snapshot(
    *,
    execution: str = "remote",
    backend: str | None = "provider_native",
    search_mode: str | None = None,
    panel_backend: str | None = None,
    panel_enabled: object = False,
    include_r2: bool = True,
) -> EvaluationExecutionSnapshot:
    routes = []
    if include_r2:
        routes.append(
            ResolvedRoute(
                task="research_r2",
                chain=("model-r2",),
                search_backend=backend,
            )
        )
    if panel_backend is not None:
        routes.append(
            ResolvedRoute(
                task="research_r2_panel",
                chain=("model-panel",),
                search_backend=panel_backend,
            )
        )
    codex_cli = {} if search_mode is None else {"search_mode": search_mode}
    envelope = {
        "app": {"research": {"panel_enabled": panel_enabled}},
        "components": {"llm": {"codex_cli": codex_cli}},
    }
    return EvaluationExecutionSnapshot(
        profile="medium",
        execution=execution,  # type: ignore[arg-type]
        routes=tuple(routes),
        config_json=json.dumps(envelope),
        config_hash="0" * 64,
        score_version="v1",
        code_version="v1",
        schema_version="v1",
        cache_generation="generation-1",
    )


def _outcome(
    backend: str,
    *,
    route: ExecutionRoute = ExecutionRoute.remote_medium,
    recognised: bool = True,
    panel_backend: str | None = None,
) -> ProfileEducationOutcome:
    return ProfileEducationOutcome(
        household_id=HouseholdId("hh-318"),
        person_id=PersonId(f"person-{backend}-{route.value}"),
        footprint=FootprintVerdict.thin,
        execution_route=route,
        search_backend=backend,
        search_backend_recognised=recognised,
        panel_search_backend=panel_backend,
    )


def test_label_follows_the_snapshot_route_backend() -> None:
    assert search_backend_label(_snapshot(backend="provider_native")) == (
        "provider_native",
        True,
    )


def test_local_execution_labels_codex_mode_from_the_frozen_llm_block() -> None:
    snapshot = _snapshot(
        execution="local",
        backend="provider_native",
        search_mode="indexed",
    )
    assert search_backend_label(snapshot) == ("codex_web_search_indexed", True)
    assert search_backend_label(_snapshot(execution="local", search_mode="   ")) == (
        UNKNOWN_SEARCH_BACKEND,
        False,
    )


def test_a_snapshot_without_the_field_labels_unknown_and_never_reads_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MIP_LLM_COST_PROFILE", "local")
    monkeypatch.setenv("MIP_LLM_EXECUTION", "local")

    assert search_backend_label(_snapshot(backend=None)) == (UNKNOWN_SEARCH_BACKEND, False)
    assert search_backend_label(_snapshot(include_r2=False)) == (UNKNOWN_SEARCH_BACKEND, False)
    # A local snapshot without its frozen mode stays unknown even though today's model has
    # a `live` default and the process environment requests local execution.
    assert search_backend_label(_snapshot(execution="local", search_mode=None)) == (
        UNKNOWN_SEARCH_BACKEND,
        False,
    )

    module_path = (
        Path(__file__).resolve().parents[1] / "src" / "mip_contracts" / "education_projection.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
    imported = {alias.name for node in imports for alias in node.names}
    imported_modules = {
        node.module for node in imports if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "load_config" not in imported
    assert not any(
        "config_io" in name or "mip_orchestrator" in name for name in imported | imported_modules
    )


def test_an_unrecognised_value_is_kept_verbatim_and_flagged() -> None:
    assert search_backend_label(_snapshot(backend="brave")) == ("brave", False)
    assert search_backend_label(_snapshot(backend="")) == (UNKNOWN_SEARCH_BACKEND, False)
    assert search_backend_label(_snapshot(backend="   ")) == (UNKNOWN_SEARCH_BACKEND, False)


def test_r1_r2_and_r4_snapshot_labels_are_read_separately() -> None:
    snapshot = _snapshot().model_copy(
        update={
            "routes": (
                ResolvedRoute(
                    task="research_r1",
                    chain=("model-r1",),
                    search_backend="gateway_web_plugin",
                ),
                ResolvedRoute(
                    task="research_r2",
                    chain=("model-r2",),
                    search_backend="provider_native",
                ),
                ResolvedRoute(
                    task="research_r4",
                    chain=("model-r4",),
                    search_backend="brave",
                ),
            )
        }
    )
    assert search_backend_label(snapshot, task="research_r1") == (
        "gateway_web_plugin",
        True,
    )
    assert search_backend_label(snapshot) == ("provider_native", True)
    assert search_backend_label(snapshot, task="research_r4") == ("brave", False)


def test_panel_backend_is_reported_only_when_the_frozen_app_config_enabled_it() -> None:
    assert (
        panel_search_backend_label(_snapshot(panel_backend="provider_native", panel_enabled=True))
        == "provider_native"
    )
    assert (
        panel_search_backend_label(_snapshot(panel_backend="provider_native", panel_enabled=False))
        is None
    )
    # Historic JSON is untyped. Only a JSON boolean true proves the panel was enabled.
    assert (
        panel_search_backend_label(_snapshot(panel_backend="provider_native", panel_enabled="true"))
        is None
    )
    assert panel_search_backend_label(_snapshot(panel_enabled=True)) == UNKNOWN_SEARCH_BACKEND
    assert (
        panel_search_backend_label(_snapshot(panel_backend="   ", panel_enabled=True))
        == UNKNOWN_SEARCH_BACKEND
    )


def test_panel_backend_never_replaces_the_r2_label() -> None:
    snapshot = _snapshot(
        backend="gateway_web_plugin",
        panel_backend="provider_native",
        panel_enabled=True,
    )
    assert search_backend_label(snapshot) == ("gateway_web_plugin", True)
    assert panel_search_backend_label(snapshot) == "provider_native"


def test_provenance_line_renders_unknown_and_panel_annotations() -> None:
    coverage = education_coverage(
        [
            _outcome(UNKNOWN_SEARCH_BACKEND, recognised=False),
            _outcome(
                "provider_native",
                panel_backend="anthropic_web_search",
            ),
        ]
    )
    line = coverage_provenance_line(coverage)
    assert "`remote_medium` · `unknown` · 1 profile" in line
    assert "backend metadata missing" in line
    assert "`remote_medium` · `provider_native` · 1 profile" in line
    assert "**panel:** `anthropic_web_search` · 1 profile" in line

    unrecognised = coverage_provenance_line(education_coverage([_outcome("brave")]))
    assert "`brave`" in unrecognised
    assert "unrecognised backend" in unrecognised


def test_profiles_by_backend_sums_to_profiles() -> None:
    coverage = education_coverage(
        [
            _outcome("provider_native"),
            _outcome(UNKNOWN_SEARCH_BACKEND, recognised=False, route=ExecutionRoute.local),
            _outcome("brave", recognised=False, route=ExecutionRoute.remote_low),
        ]
    )
    assert coverage.profiles_by_backend == {
        "provider_native": 1,
        UNKNOWN_SEARCH_BACKEND: 1,
        "brave": 1,
    }
    assert sum(coverage.profiles_by_backend.values()) == coverage.profiles


def test_profile_outcome_recognition_is_derived_from_the_label() -> None:
    unknown = _outcome(UNKNOWN_SEARCH_BACKEND)
    novel = _outcome("brave")
    known = _outcome("provider_native", recognised=False)
    assert unknown.search_backend_recognised is False
    assert novel.search_backend_recognised is False
    assert known.search_backend_recognised is True


def test_r1_r2_and_r4_backend_labels_remain_separate() -> None:
    route_backends = {
        "research_r1": "gateway_web_plugin",
        "research_r2": "provider_native",
        "research_r4": "brave",
    }
    outcome = ProfileEducationOutcome(
        household_id=HouseholdId("hh-318"),
        person_id=PersonId("person-route-backends"),
        footprint=FootprintVerdict.thin,
        execution_route=ExecutionRoute.remote_low,
        search_backend="provider_native",
        route_backends=route_backends,
    )
    assert outcome.search_backend == route_backends["research_r2"]
    assert outcome.route_backends == route_backends


def test_a_profile_outcome_cannot_be_built_without_a_backend_label() -> None:
    with pytest.raises(TypeError, match="search_backend"):
        ProfileEducationOutcome(  # type: ignore[call-arg]
            household_id=HouseholdId("hh-318"),
            person_id=PersonId("person-no-backend"),
            footprint=FootprintVerdict.thin,
            execution_route=ExecutionRoute.remote_low,
        )
