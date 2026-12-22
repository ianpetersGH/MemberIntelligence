from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from research_doubles import RecordingGates, seeded_store, serving

from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import FakeBudgetLease
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import mvp_research_config, stages


def _context(store, llm, gates) -> StageContext:
    return StageContext(
        record=store.snapshot(HH_JORDAN),
        stage="research_deep",
        budget=FakeBudgetLease(),
        config=StageConfig(
            name="research_deep",
            settings={
                "store": store,
                "llm": llm,
                "gates": gates,
                "app_config": mvp_research_config(),
            },
        ),
    )


def test_two_compositions_run_research_stages_concurrently_without_shared_state() -> None:
    # Use two independently seeded stores and two gate/LLM pairs. The stage module is
    # deliberately never configured; each call carries its runtime through settings.
    first = seeded_store()
    second = seeded_store()
    first_llm = serving("confirmed_substantial")
    second_llm = serving("confirmed_substantial")
    first_gates = RecordingGates(first)
    second_gates = RecordingGates(second)

    def run(store, llm, gates):
        return stages.research_deep(_context(store, llm, gates))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda args: run(*args),
                ((first, first_llm, first_gates), (second, second_llm, second_gates)),
            )
        )

    assert [result.status.value for result in results] == ["advanced", "advanced"]
    assert len(first.research_runs) == 1
    assert len(second.research_runs) == 1
    assert first_llm.calls and second_llm.calls
    assert first_llm.calls[0][1].seed == second_llm.calls[0][1].seed


def test_no_module_global_dependencies_remain() -> None:
    root = Path(__file__).resolve().parents[1] / "src"
    paths = (
        root / "mip_research" / "stages.py",
        root.parent.parent / "enrichment" / "src" / "mip_enrichment" / "stages.py",
    )
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert not any(
            isinstance(node, ast.Name) and node.id == "_DEPENDENCIES" for node in ast.walk(tree)
        ), path
        assert not any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in {"configure", "reset"}
            for node in tree.body
        ), path
