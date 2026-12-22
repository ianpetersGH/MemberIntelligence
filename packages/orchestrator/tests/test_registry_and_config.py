"""Entry points, the registry, run_state durability, and config splitting.

These are the mechanisms behind "the ladder is config" (Architecture E.4) and behind the
runner's total ignorance of every other component.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from runner_fixtures import HH, CountingStage, make_runner

from mip_contracts.config import MVP_LADDER, AppConfig, StageSpec
from mip_contracts.domain import RunStateRow
from mip_contracts.enums import Completeness, StageStatus
from mip_contracts.errors import ConfigError
from mip_contracts.ids import HouseholdId, Money, RunId
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import connector_conformance
from mip_orchestrator import (
    EntryPointError,
    InMemoryRunStateStore,
    JsonFileRunStateStore,
    StageRegistry,
    ladder,
    ladder_with_estimates,
    load_entrypoint,
    run_id_for,
)
from mip_orchestrator.config_io import (
    DEFAULT_STORE_ENTRYPOINT,
    POSTGRES_STORE_ENTRYPOINT,
    RuntimeConfig,
    split_config,
)
from mip_orchestrator.run_state import completion_row

# --------------------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------------------


def test_an_entry_point_is_module_colon_callable() -> None:
    assert load_entrypoint("mip_orchestrator.stages:assemble").__name__ == "assemble"


@pytest.mark.parametrize(
    "reference",
    ["no_colon", ":assemble", "mip_orchestrator.stages:", "nope.nowhere:thing"],
)
def test_a_bad_entry_point_is_a_config_error_not_an_import_error(reference: str) -> None:
    with pytest.raises(EntryPointError):
        load_entrypoint(reference)


def test_the_mvp_ladder_names_entry_points_for_five_components() -> None:
    assert [stage.name for stage in ladder()] == [
        "assemble",
        "research_deep",
        "features",
        "score",
        "dossier",
    ]
    owners = {stage.stage_fn_entrypoint.split(".")[0] for stage in MVP_LADDER}
    assert owners == {"mip_features", "mip_orchestrator", "mip_research", "mip_scoring"}
    assert MVP_LADDER[-1].stage_fn_entrypoint == "mip_orchestrator.bridges:dossier_stage"


# --------------------------------------------------------------------------------------
# The registry
# --------------------------------------------------------------------------------------


def test_an_override_wins_over_the_import() -> None:
    """This is how every runner test drives the ladder with no component installed."""
    registry = StageRegistry()
    stage = CountingStage("assemble")
    registry.register("mip_orchestrator.stages:assemble", stage)
    assert registry.resolve(MVP_LADDER[0]) is stage


def test_a_missing_stage_defers_and_says_which_entry_point_was_missing() -> None:
    registry = StageRegistry()
    fn = registry.resolve(
        StageSpec(name="research_deep", stage_fn_entrypoint="nope.nowhere:research_deep")
    )
    from mip_contracts.stages import StageConfig, StageContext
    from mip_contracts.testing import GOLDEN_SNAPSHOTS

    result = fn(
        StageContext(
            record=GOLDEN_SNAPSHOTS["fresh_seed"],
            stage="research_deep",
            budget=None,
            config=StageConfig(name="research_deep"),
        )
    )
    assert result.status is StageStatus.deferred, (
        "a stage that never ran is unproven, not cut, and never complete (FR4)"
    )
    assert result.detail["entrypoint"] == "nope.nowhere:research_deep"
    assert "research_deep" in registry.unresolved


def test_strict_mode_refuses_to_start_on_a_missing_stage() -> None:
    registry = StageRegistry(strict=True)
    with pytest.raises(EntryPointError):
        registry.resolve(StageSpec(name="x", stage_fn_entrypoint="nope.nowhere:x"))


def test_strict_runner_checks_missing_later_stages_at_startup() -> None:
    from mip_orchestrator import Runner

    with pytest.raises(EntryPointError, match="nope.nowhere:later"):
        Runner(
            store=InMemoryStore(),
            run_state=InMemoryRunStateStore(),
            registry=StageRegistry(strict=True),
            ladder=[
                StageSpec(name="assemble", stage_fn_entrypoint="mip_orchestrator.stages:assemble"),
                StageSpec(name="later", stage_fn_entrypoint="nope.nowhere:later"),
            ],
        )


def test_a_missing_stage_is_never_recorded_as_complete() -> None:
    """The failure this prevents: a stub marked complete, and the real stage skipped forever."""
    run_state = InMemoryRunStateStore()
    runner = make_runner({"assemble": CountingStage("assemble")}, run_state=run_state)
    runner.ladder = [
        *runner.ladder,
        StageSpec(name="research_deep", stage_fn_entrypoint="nope.nowhere:research_deep"),
    ]
    runner.run_record(HH)
    assert run_state.completed(run_id_for(HH), HH) == {"assemble"}


# --------------------------------------------------------------------------------------
# run_state durability
# --------------------------------------------------------------------------------------


def test_run_state_survives_the_process_that_wrote_it(tmp_path: Path) -> None:
    """``run_state`` is the orchestrator's own table, so its durability need not wait for
    Postgres — which is what makes ``kill -9`` then ``mip run`` a real resume."""
    path = tmp_path / "run_state.json"
    first = JsonFileRunStateStore(path)
    first.record(
        completion_row(run_id_for(HH), HH, "assemble", StageStatus.advanced, Money("0.10"))
    )

    reopened = JsonFileRunStateStore(path)
    assert reopened.completed(run_id_for(HH), HH) == {"assemble"}
    assert json.loads(path.read_text())[0]["stage"] == "assemble"


def test_a_new_runner_reading_the_same_file_skips_completed_stages(tmp_path: Path) -> None:
    stages = {"assemble": CountingStage("assemble"), "score": CountingStage("score")}
    path = tmp_path / "run_state.json"

    make_runner(stages, run_state=JsonFileRunStateStore(path)).run_record(HH)
    make_runner(stages, run_state=JsonFileRunStateStore(path)).run_record(HH)

    assert stages["assemble"].calls == 1
    assert stages["score"].calls == 1


def test_a_truncated_run_state_file_is_an_empty_history_not_a_crash(tmp_path: Path) -> None:
    path = tmp_path / "run_state.json"
    path.write_text("[{not json")
    assert JsonFileRunStateStore(path).rows() == []


def test_only_advanced_counts_as_complete() -> None:
    store = InMemoryRunStateStore()
    for status in StageStatus:
        store.record(completion_row(RunId("r"), HH, status.value, status, Money(0)))
    assert store.completed(RunId("r"), HH) == {"advanced"}


# --------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------


def test_runtime_config_splits_off_the_frozen_app_config() -> None:
    config, runtime, _ = split_config(
        {
            "runtime": {"store": "mip_store:PostgresStore", "strict_stages": True},
            "ladder": [
                {"name": "score", "stage_fn_entrypoint": "mip_scoring.stages:score"},
            ],
        }
    )
    assert isinstance(config, AppConfig)
    assert [s.name for s in config.ladder] == ["score"]
    assert runtime.store == "mip_store:PostgresStore"
    assert runtime.strict_stages is True


def test_the_store_backend_is_config_and_mip_pg_dsn_chooses_postgres() -> None:
    runtime = RuntimeConfig()
    expected_msg = (
        "No database configured. Set MIP_PG_DSN, or set MIP_STORE=memory for a throwaway run."
    )
    with pytest.raises(ConfigError, match=re.escape(expected_msg)):
        runtime.store_entrypoint(env={})
    with pytest.raises(ConfigError, match=re.escape(expected_msg)):
        runtime.store_entrypoint(env={"DATABASE_URL": "postgres:///legacy"})
    assert runtime.store_entrypoint(env={"MIP_STORE": "memory"}) == DEFAULT_STORE_ENTRYPOINT
    assert runtime.store_entrypoint(env={"MIP_PG_DSN": "postgres:///mip"}) == (
        POSTGRES_STORE_ENTRYPOINT
    )
    assert runtime.store_entrypoint(
        env={"MIP_PG_DSN": "postgres:///mip", "MIP_STORE": "memory"}
    ) == (POSTGRES_STORE_ENTRYPOINT)
    explicit = RuntimeConfig(store="mip_contracts.testing.memory_store:InMemoryStore")
    assert explicit.store_entrypoint(env={}) == DEFAULT_STORE_ENTRYPOINT
    assert explicit.store_entrypoint(env={"MIP_PG_DSN": "postgres:///mip"}) == (
        DEFAULT_STORE_ENTRYPOINT
    )


def test_the_metered_stage_gets_one_profile_ladders_base_reservation_from_config() -> None:
    config = AppConfig()
    rungs = ladder_with_estimates(config, RuntimeConfig())
    by_name = {rung.name: rung for rung in rungs}
    assert by_name["research_deep"].budget == config.budgets.profile_research_ceiling
    assert by_name["score"].budget is None, "only the measured-cost stage is metered"


def test_metering_a_second_stage_is_a_config_edit() -> None:
    rungs = ladder_with_estimates(AppConfig(), RuntimeConfig(stage_estimates={"score": "0.05"}))
    by_name = {rung.name: rung for rung in rungs}
    assert by_name["score"].budget == Money("0.05")
    assert by_name["research_deep"].budget is None


def test_a_stage_that_declares_its_own_budget_keeps_it() -> None:
    config = AppConfig(
        ladder=[
            StageSpec(
                name="research_deep",
                stage_fn_entrypoint="mip_research.stages:research_deep",
                budget=Money("2.00"),
            )
        ]
    )
    rungs = ladder_with_estimates(config, RuntimeConfig())
    assert rungs[0].budget == Money("2.00")


def test_the_configured_ladder_replaces_the_default_one() -> None:
    """Reordering, inserting or removing a rung is a config edit and nothing else."""
    config, runtime, _ = split_config(
        {
            "ladder": [
                {"name": "dossier", "stage_fn_entrypoint": "mip_assembler.stages:dossier"},
                {"name": "assemble", "stage_fn_entrypoint": "mip_orchestrator.stages:assemble"},
            ]
        }
    )
    assert [rung.name for rung in ladder_with_estimates(config, runtime)] == [
        "dossier",
        "assemble",
    ]


def test_reading_a_config_file(tmp_path: Path) -> None:
    from mip_orchestrator import load_config

    path = tmp_path / "config.yaml"
    path.write_text("runtime:\n  strict_stages: true\n  out_dir: dossiers\n")
    config, runtime, _ = load_config(path)
    assert runtime.strict_stages is True
    assert runtime.out_dir == "dossiers"
    assert [s.name for s in config.ladder] == [s.name for s in MVP_LADDER]


def test_the_shipped_operator_config_still_parses_and_carries_ladder_v2() -> None:
    """The repo's own ``config.yaml``, loaded for real.

    Until step 2.9 this test asserted the ladder was *untouched* — a boundary marker that
    kept 2.0–2.8 from smuggling the rung in early, so that 2.9's acceptance criterion
    ("the diff is config") stayed checkable. 2.9 has landed, so the marker inverts: the
    Phase 4.4 appends the completeness-panel rung to the seven-rung v2 ladder after its
    parent R2 and deterministic score exist.

    The connector rows arrive one per agent across steps 2.1–2.6, so what is asserted about
    them is an invariant rather than a count: every configured connector loads, and every
    connector that loads has declared its completeness to config. A connector whose
    ``source_id`` is undeclared is the H6 hole — the planner would fall back to the
    connector's own word about whether its silence may mean ABSENT.
    """
    from mip_orchestrator import load_config
    from mip_orchestrator.composition import build_connector_registry

    repo_root = Path(__file__).resolve().parents[3]
    config, runtime, _components = load_config(repo_root / "config.yaml")
    assert config.bench.reserve_usd_per_run == Money("4.40")
    assert config.bench.ceiling_usd_total == Money("20.00")
    assert config.bench.roster == [], "the public config ships no research subjects"
    assert config.bench.ceiling_usd_total >= (
        config.bench.reserve_usd_per_run * len(config.bench.roster) * len(config.bench.tiers)
    ), "the total must admit the complete configured bench matrix"
    assert [spec.name for spec in config.ladder] == [
        "assemble",
        "enrich_free",
        "light_score",
        "research_r1",
        "research_deep",
        "features",
        "score",
        "research_panel",
        "score_final",
        "dossier",
    ]
    assert [spec.name for spec in MVP_LADDER] == [
        "assemble",
        "research_deep",
        "features",
        "score",
        "dossier",
    ], "v2 is an insertion into the MVP ladder, not a replacement of it"

    # Steps 2.1–2.6 each append one connector row and one completeness declaration. Three
    # rules hold however many have landed: the row must build, the connector must pass the
    # suite its author merged against, and the source must declare its completeness — a
    # feed that reached ABSENT by being *omitted* from this list is exactly the
    # negative-evidence accident H6's rail exists to prevent.
    registry = build_connector_registry(runtime)
    assert set(registry) == set(runtime.connectors), "every configured connector loads"
    declared = {feed.source_id for feed in config.feed_completeness}
    for name, connector in registry.items():
        connector_conformance(connector)
        assert connector.source_id in declared, (
            f"{name} is configured but declares no completeness in feed_completeness"
        )
    source_ids = {connector.source_id for connector in registry.values()}
    for feed in config.feed_completeness:
        assert feed.source_id in source_ids, (
            f"{feed.source_id}: a completeness declaration for a source no connector "
            "produces cannot decide ABSENT vs UNKNOWN for anything"
        )

    # Step 2.3: EDGAR is the first source declared complete (Phase 2 §1 H6).
    assert runtime.connectors["sec_edgar"] == "mip_enrichment.connectors.edgar:EdgarConnector"
    edgar = next(feed for feed in config.feed_completeness if feed.source_id == "sec_edgar")
    assert edgar.completeness is Completeness.complete


def test_ladder_v2_semantics_are_the_funnels_and_not_a_uniform_default() -> None:
    """Step 2.9's substance: which rungs may remove a record, stated as config.

    Three claims, and all three are spec rules rather than taste. Stage 1 (the free
    enrich plus the light screen) is the funnel's cut — Functional §3 puts "keep ~20%"
    on that line. Stage 1.5 is explicitly **not** a cut: R1 routes the dollar, and a
    household with no findable footprint is not thereby a worse candidate (FR2, FR8).
    And ``enrich_free`` routes, because enrichment never eliminates a record for being
    hard to enrich (FR4, F3.7) — a record with no applicable slots has no work to run, which
    the stage decides on permission grounds and not on evidence.
    """
    from mip_contracts.enums import StageSemantics
    from mip_orchestrator import load_config

    repo_root = Path(__file__).resolve().parents[3]
    config, _runtime, _components = load_config(repo_root / "config.yaml")
    semantics = {spec.name: spec.semantics for spec in config.ladder}

    assert semantics["light_score"] is StageSemantics.cut
    assert semantics["research_r1"] is StageSemantics.route
    assert semantics["enrich_free"] is StageSemantics.route
    assert semantics["research_deep"] is StageSemantics.route


def test_ladder_v2_names_only_entry_points_that_already_existed() -> None:
    """ "Zero code edits" is checkable, so it is checked.

    Every rung of v2 resolves to a callable that step 2.9 did not write: ``enrich_free``
    and ``light_score`` shipped with 2.0/2.7, ``research_r1`` with 2.8. If this test fails
    on a fresh checkout, the ladder change was not config-only after all.
    """
    from mip_orchestrator import load_config
    from mip_orchestrator.config_io import ladder_with_estimates

    repo_root = Path(__file__).resolve().parents[3]
    config, runtime, _components = load_config(repo_root / "config.yaml")
    assert runtime.strict_stages is True
    registry = StageRegistry(strict=runtime.strict_stages)
    for spec in ladder_with_estimates(config, runtime):
        assert callable(registry.resolve(spec)), spec.name
    assert not registry.unresolved


def test_ladder_v2_meters_every_rung_that_can_spend_and_none_that_cannot() -> None:
    """Per-stage ceilings, as config (F3.3, Phase 2 §3 step 2.9).

    A rung is put under the monthly ceiling by declaring a reservation estimate — that is
    the only thing that makes the runner call ``check_stage`` for it. So the set of metered
    rungs is exactly the set of rungs that can spend money: the research call sites, the
    bounded panel, and the Stage-1 screen. ``enrich_free`` is *deliberately* absent, because a free rung
    cannot breach a ceiling and reserving against one would be theatre.
    """
    from mip_orchestrator import load_config
    from mip_orchestrator.config_io import ladder_with_estimates

    repo_root = Path(__file__).resolve().parents[3]
    config, runtime, _components = load_config(repo_root / "config.yaml")
    budgets = {spec.name: spec.budget for spec in ladder_with_estimates(config, runtime)}

    assert {name for name, budget in budgets.items() if budget} == {
        "light_score",
        "research_r1",
        "research_deep",
        "research_panel",
    }
    assert budgets["enrich_free"] is None
    assert budgets["light_score"] == Money("0.01")
    assert budgets["research_r1"] == Money("0.05")
    assert budgets["research_deep"] == Money("4.50")
    assert budgets["research_panel"] == Money("9.00")
    assert config.budgets.per_record_ceiling == Money("25.00")
    assert config.budgets.per_stage_monthly_ceiling == Money("50.00")


def test_the_fec_connectors_ship_off() -> None:
    """FEC is opt-in, and enabling it takes *two* rows for one feed.

    ``completeness`` is a constant of the source and the waterfall applies it to every field
    that source answers. FEC is complete for federal individual receipts — so its silence
    may resolve ``philanthropic_capacity`` ABSENT (H6's first door) — and is complete for
    nothing at all about a capacity band. One registration could not say both, so config
    carries two source_ids with two declarations, which is where an operator can see the
    asymmetry and downgrade either half.

    Asserted as config, not by import: ``orchestrator`` depends on ``contracts`` and a YAML
    reader and nothing else (E.1). ``enrichment``'s own suite proves the references resolve.
    """
    from mip_orchestrator import load_config

    repo_root = Path(__file__).resolve().parents[3]
    config, runtime, _components = load_config(repo_root / "config.yaml")

    assert not {"fec_individual", "fec_giving_band"} & set(runtime.connectors)
    declared = {feed.source_id for feed in config.feed_completeness}
    assert not {"fec_individual", "fec_giving_band"} & declared


def test_uncommenting_the_fec_rows_turns_it_on(tmp_path: Path) -> None:
    from mip_orchestrator import load_config
    from mip_orchestrator.composition import build_connector_registry

    text = (Path(__file__).resolve().parents[3] / "config.yaml").read_text()
    enabled = tmp_path / "config.yaml"
    enabled.write_text(
        text.replace("    # fec_", "    fec_")
        .replace("  # - source_id: fec_", "  - source_id: fec_")
        .replace("  #   completeness:", "    completeness:")
    )
    config, runtime, _components = load_config(enabled)

    declared = {feed.source_id: feed.completeness for feed in config.feed_completeness}
    assert declared["fec_individual"] is Completeness.complete
    assert declared["fec_giving_band"] is Completeness.unestablished
    assert {"fec_individual", "fec_giving_band"} <= set(build_connector_registry(runtime))


def test_the_irs_990_row_declares_a_source_that_can_never_establish_absence() -> None:
    """Step 2.5, asserted by name rather than left to the invariant above.

    The generic check passes vacuously if this row is ever dropped in a merge — and the row
    is the operator's stated position that 990 silence means "we do not know". Most board
    seats sit inside a filing's Part VII and never reach the API; most people sit on no
    board. Declaring the feed `complete` here would still not open the ABSENT door (the
    connector's own constant is `unestablished` and config downgrades only), which is the
    belt to this row's braces.
    """
    from mip_orchestrator import load_config

    repo_root = Path(__file__).resolve().parents[3]
    config, runtime, _components = load_config(repo_root / "config.yaml")

    assert runtime.connectors["irs_990"] == "mip_enrichment.connectors.irs990:Irs990Connector"
    declared = {feed.source_id: feed.completeness for feed in config.feed_completeness}
    assert declared["irs_990"] is Completeness.unestablished


def test_no_config_file_is_a_valid_configuration() -> None:
    from mip_orchestrator import load_config

    config, runtime, _ = load_config(None)
    assert [s.name for s in config.ladder] == [s.name for s in MVP_LADDER]
    assert runtime.strict_stages is False


def test_composition_discovers_config_yaml_when_no_path_is_given(tmp_path: Path) -> None:
    """The CLI's implicit config is the same file as its explicit ``--config`` path."""
    from mip_orchestrator import build

    (tmp_path / "config.yaml").write_text(
        "runtime:\n  stage_estimates: {}\ntier_bounds:\n  a_min: 61\n"
    )

    implicit = build(root=tmp_path, store=InMemoryStore())
    explicit = build(
        config_path=tmp_path / "config.yaml",
        root=tmp_path,
        store=InMemoryStore(),
    )

    assert implicit.config == explicit.config
    assert implicit.runtime == explicit.runtime
    assert implicit.components == explicit.components
    assert implicit.config_path == tmp_path / "config.yaml"


def test_composition_keeps_built_in_defaults_when_no_config_file_exists(tmp_path: Path) -> None:
    from mip_orchestrator import build

    composition = build(root=tmp_path, store=InMemoryStore())

    assert composition.config_path is None
    assert composition.components == {}


def test_implicit_config_resolution_materializes_the_same_llm_profile_as_explicit_path(
    tmp_path: Path,
) -> None:
    from mip_orchestrator import load_config
    from mip_orchestrator.config_io import resolve_config_path, use_llm_cost_profile

    repo_root = Path(__file__).resolve().parents[3]
    config_path = tmp_path / "config.yaml"
    config_path.write_bytes((repo_root / "config.yaml").read_bytes())

    with use_llm_cost_profile("mid"):
        implicit = load_config(resolve_config_path(None, root=tmp_path))
    explicit = load_config(config_path, llm_cost_profile="mid")

    assert implicit[0] == explicit[0]
    assert implicit[1] == explicit[1]
    assert implicit[2] == explicit[2]


def test_panel_reviewer_overlap_requires_a_qualified_same_model_policy(tmp_path: Path) -> None:
    """Panel roles may share a reviewer only through the declared qualified policy."""
    from mip_orchestrator import load_config

    path = tmp_path / "panel-conflict.yaml"
    path.write_text(
        "routing:\n"
        "  entries:\n"
        "    - task: research_r2_panel\n"
        "      chain: [anthropic/claude-opus-5]\n"
        "    - task: research_review\n"
        "      chain: [anthropic/claude-opus-5]\n"
        "panel:\n"
        "  members: [anthropic/claude-opus-5, google/gemini-2.5-pro]\n"
        "  synthesis_model: anthropic/claude-sonnet-5\n"
        "  ceiling_usd_per_panel: '6.00'\n"
        "  max_per_week: 2\n"
    )

    from mip_contracts.errors import ReviewPolicyUnqualified

    with pytest.raises(ReviewPolicyUnqualified, match="separate_model"):
        load_config(path)

    path.write_text(
        path.read_text()
        + "review:\n"
        + "  policies:\n"
        + "    - task: research_review\n"
        + "      independence: same_model_separate_context\n"
        + "      acceptance_evidence: acceptance:fixture\n"
        + "      adoption_decision: decision:fixture-promote\n"
    )
    config, _runtime, _components = load_config(path)
    assert config.review.policies[0].independence == "same_model_separate_context"


def test_the_shipped_mid_panel_config_has_the_decided_roster_and_bounds() -> None:
    """The mid profile preserves Phase 4.4's operational roster and bounds exactly."""
    from mip_contracts.enums import TaskKind
    from mip_contracts.ids import ModelRef
    from mip_orchestrator import load_config

    repo_root = Path(__file__).resolve().parents[3]
    config, _runtime, components = load_config(repo_root / "config.yaml", llm_cost_profile="mid")
    expected_chain = [
        ModelRef("anthropic/claude-opus-5"),
        ModelRef("google/gemini-2.5-pro"),
        ModelRef("anthropic/claude-sonnet-5"),
    ]

    assert config.panel.members == expected_chain[:2]
    assert config.panel.synthesis_model == expected_chain[2]
    assert config.panel.ceiling_usd_per_panel == Money("9.00")
    assert config.panel.max_per_week == 2
    assert config.routing.chain_for(TaskKind.research_r2_panel) == expected_chain

    llm_panel = next(
        row
        for row in components["llm"]["routing"]
        if row["task"] == TaskKind.research_r2_panel.value
    )
    assert [ModelRef(model) for model in llm_panel["chain"]] == expected_chain


def test_cost_profiles_select_coherent_routes_and_keep_high_equal_to_mid() -> None:
    """One profile owns app routing, panel roles, and the LLM mirror as one unit."""
    from mip_contracts.enums import TaskKind
    from mip_contracts.ids import ModelRef
    from mip_orchestrator import load_config

    repo_root = Path(__file__).resolve().parents[3]
    high, _runtime, high_components = load_config(
        repo_root / "config.yaml", llm_cost_profile="high"
    )
    mid, _runtime, mid_components = load_config(repo_root / "config.yaml", llm_cost_profile="mid")
    low, _runtime, low_components = load_config(repo_root / "config.yaml", llm_cost_profile="low")

    for task in TaskKind:
        assert high.routing.chain_for(task) == mid.routing.chain_for(task)
    assert high.panel == mid.panel
    assert high_components["llm"] == mid_components["llm"]

    deepseek = ModelRef("deepseek/deepseek-v4-flash-0731")
    luna = ModelRef("openai/gpt-5.6-luna")
    terra = ModelRef("openai/gpt-5.6-terra")
    sonnet = ModelRef("anthropic/claude-sonnet-5")
    assert low.routing.chain_for(TaskKind.research_r2) == [deepseek, terra]
    assert low.panel.members == [deepseek, terra]
    assert low.panel.synthesis_model == sonnet
    assert low.routing.chain_for(TaskKind.research_review) == [luna]
    assert low.routing.chain_for(TaskKind.render_review) == [terra]

    low_llm = low_components["llm"]
    assert low_llm["model_reasoning"][str(luna)]["effort"] == "xhigh"
    assert low_llm["model_reasoning"][str(terra)]["effort"] == "xhigh"


def test_high_profile_alias_is_reported_not_silent(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mip_orchestrator.cli as cli
    import mip_orchestrator.config_io as config_io
    from mip_orchestrator import load_config

    repo_root = Path(__file__).resolve().parents[3]
    config_io._reported_llm_cost_aliases.clear()
    caplog.set_level("WARNING", logger="mip_orchestrator.config_io")

    def command(args: object, _out: object) -> int:
        load_config(args.config)  # type: ignore[attr-defined]
        return 0

    monkeypatch.setattr(cli, "cmd_bench", command)
    assert (
        cli.main(["--config", str(repo_root / "config.yaml"), "--llm-cost", "high", "bench"]) == 0
    )

    output = capsys.readouterr().out
    assert "LLM cost profile 'high' resolves to 'mid'" in output
    assert "LLM cost profile 'high' resolves to 'mid'" in caplog.text


def test_the_shipped_config_defaults_to_the_low_cost_profile() -> None:
    from mip_contracts.enums import TaskKind
    from mip_orchestrator import load_config

    repo_root = Path(__file__).resolve().parents[3]
    config, _runtime, _components = load_config(repo_root / "config.yaml")

    assert config.routing.chain_for(TaskKind.research_r2) == [
        "deepseek/deepseek-v4-flash-0731",
        "openai/gpt-5.6-terra",
    ]


def test_cost_profile_can_be_selected_by_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from mip_contracts.enums import TaskKind
    from mip_orchestrator import load_config
    from mip_orchestrator.config_io import LLM_COST_PROFILE_ENV_VAR

    monkeypatch.setenv(LLM_COST_PROFILE_ENV_VAR, "low")
    repo_root = Path(__file__).resolve().parents[3]
    config, _runtime, _components = load_config(repo_root / "config.yaml")

    assert config.routing.chain_for(TaskKind.research_r2) == [
        "deepseek/deepseek-v4-flash-0731",
        "openai/gpt-5.6-terra",
    ]


def test_llm_execution_toggle_selects_local_codex_profile() -> None:
    from mip_contracts.enums import TaskKind
    from mip_orchestrator import load_config
    from mip_orchestrator.config_io import use_llm_execution

    repo_root = Path(__file__).resolve().parents[3]
    with use_llm_execution("local"):
        config, _runtime, components = load_config(repo_root / "config.yaml")

    assert config.routing.chain_for(TaskKind.research_r2) == ["codex/gpt-5.6-sol"]
    assert components["llm"]["execution"]["kind"] == "local"
    assert components["llm"]["gateway"]["enabled"] is False
    assert all(set(row.values()) == {"0"} for row in components["llm"]["pricing"].values())


def test_unknown_cost_profile_is_refused_at_load() -> None:
    from mip_contracts.errors import ConfigError
    from mip_orchestrator import load_config

    repo_root = Path(__file__).resolve().parents[3]
    with pytest.raises(ConfigError, match="unknown LLM cost profile"):
        load_config(repo_root / "config.yaml", llm_cost_profile="economy")


def test_an_unknown_runtime_key_is_refused() -> None:
    with pytest.raises(ValueError):
        split_config({"runtime": {"stoer": "typo"}})


def test_a_component_config_block_rides_along_untouched() -> None:
    """One ``config.yaml`` for the whole system: ``llm:`` is not an ``AppConfig`` field."""
    config, _runtime, components = split_config(
        {"llm": {"routing": []}, "tier_bounds": {"a_min": 70.0}}
    )
    assert config.tier_bounds.a_min == 70.0
    assert components["llm"] == {"routing": []}


# --------------------------------------------------------------------------------------
# The composition root
# --------------------------------------------------------------------------------------


def test_run_state_lives_in_the_store_when_the_store_has_the_table(tmp_path: Path) -> None:
    """``run_state`` is the orchestrator's table; the Postgres store owns its persistence."""
    from mip_orchestrator import build
    from mip_orchestrator.run_state import StoreRunStateStore

    class StoreWithRunState(InMemoryStore):
        def __init__(self) -> None:
            super().__init__()
            self.state_rows: list[RunStateRow] = []

        def record_run_state(self, row: RunStateRow) -> None:
            self.state_rows.append(row)

        def run_state_for(self, run_id: RunId, record_id: HouseholdId) -> list[RunStateRow]:
            return [
                row
                for row in self.state_rows
                if row.run_id == run_id and row.record_id == record_id
            ]

    composition = build(root=tmp_path, store=StoreWithRunState())
    assert isinstance(composition.run_state, StoreRunStateStore)

    composition.run_state.record(
        completion_row(RunId("r"), HH, "assemble", StageStatus.advanced, Money(0))
    )
    assert composition.run_state.completed(RunId("r"), HH) == {"assemble"}


def test_run_state_falls_back_to_a_durable_file_without_a_database(tmp_path: Path) -> None:
    """The fallback is durable, not a pretend one: resumability never depends on Postgres."""
    from mip_orchestrator import JsonFileRunStateStore, build

    composition = build(root=tmp_path, store=InMemoryStore())
    assert isinstance(composition.run_state, JsonFileRunStateStore)
    assert composition.paths.state_dir.exists()


def test_the_composition_root_puts_a_store_on_every_stages_settings(tmp_path: Path) -> None:
    """``StageContext`` carries no store, and a stage may call store APIs (C.3)."""
    from mip_contracts.stages import PRE_RESERVATION_ADMISSION
    from mip_orchestrator import build
    from mip_orchestrator.bridges import SETTING_STORE

    composition = build(root=tmp_path, store=InMemoryStore())
    for spec in composition.ladder:
        assert composition.runner.stage_settings[spec.name][SETTING_STORE] is composition.store
    assert callable(composition.runner.stage_settings["research_deep"][PRE_RESERVATION_ADMISSION])


def test_the_connector_waterfall_is_built_from_config_named_entry_points() -> None:
    """Phase 2 §3: a new connector is one config row. The composition root instantiates
    ``runtime.connectors`` and hands the registry to ``enrich_free`` on its settings, which
    is what keeps the step-2.9 ladder change a config-only diff."""
    from mip_orchestrator.composition import build_connector_registry
    from mip_orchestrator.config_io import RuntimeConfig

    registry = build_connector_registry(
        RuntimeConfig(connectors={"fake": "mip_contracts.testing.fakes:FakeConnector"})
    )
    assert registry["fake"].source_id == "fake_connector"


def test_a_connector_whose_agent_has_not_merged_yet_does_not_stop_the_run() -> None:
    """Six connectors land in parallel; a config naming one early must still start. A
    production config sets ``strict_stages`` and gets the loud failure instead."""
    from mip_orchestrator.composition import build_connector_registry
    from mip_orchestrator.config_io import RuntimeConfig
    from mip_orchestrator.entrypoints import EntryPointError

    lenient = RuntimeConfig(connectors={"future": "mip_nowhere.connectors:Parcel"})
    assert build_connector_registry(lenient) == {}
    with pytest.raises(EntryPointError):
        build_connector_registry(lenient.model_copy(update={"strict_stages": True}))


def test_the_connector_registry_reaches_every_stages_settings(tmp_path: Path) -> None:
    from mip_orchestrator import build
    from mip_orchestrator.bridges import SETTING_CONNECTORS

    composition = build(root=tmp_path, store=InMemoryStore())
    for spec in composition.ladder:
        assert composition.runner.stage_settings[spec.name][SETTING_CONNECTORS] == {}


def test_without_an_llm_block_the_stub_is_wired_and_refuses_loudly(tmp_path: Path) -> None:
    """Not a silent degradation: a run with no LLM must never yield an unresearched dossier."""
    from mip_contracts.enums import TaskKind
    from mip_contracts.errors import NotInMVP
    from mip_orchestrator import build

    composition = build(root=tmp_path, store=InMemoryStore())
    with pytest.raises(NotInMVP):
        composition.llm.complete(TaskKind.research_r2, AppConfig(), AppConfig)


def test_configured_dossier_entry_point_imports_and_is_the_executed_stage() -> None:
    from mip_orchestrator.bridges import dossier_stage
    from mip_orchestrator.config_io import DEFAULT_STAGE_OVERRIDES, load_config

    repo_root = Path(__file__).resolve().parents[3]
    app, runtime, _components = load_config(repo_root / "config.yaml")
    configured = next(spec for spec in app.ladder if spec.name == "dossier")
    executed = next(spec for spec in ladder_with_estimates(app, runtime) if spec.name == "dossier")

    assert load_entrypoint(configured.stage_fn_entrypoint) is dossier_stage
    assert executed.stage_fn_entrypoint == configured.stage_fn_entrypoint
    assert "dossier" not in DEFAULT_STAGE_OVERRIDES


def test_composition_eagerly_builds_the_real_store_backed_entity_resolver(
    tmp_path: Path,
) -> None:
    from mip_entity_resolution import EntityResolver, StoreEntityRecordSource
    from mip_orchestrator import build

    composition = build(root=tmp_path, store=InMemoryStore())

    assert isinstance(composition.entity_resolver, EntityResolver)
    assert isinstance(composition.entity_resolver.source, StoreEntityRecordSource)
    assert composition.entity_resolver.research is not None


def test_composition_builds_the_configured_detector_with_the_same_real_resolver(
    tmp_path: Path,
) -> None:
    from mip_entity_resolution import EntityResolver
    from mip_entry import TerritorialDeedDetector
    from mip_orchestrator import build

    config = tmp_path / "entry.yaml"
    config.write_text(
        "runtime:\n  entry_detectors:\n    - mip_entry.detectors:TerritorialDeedDetector\n"
    )
    composition = build(config_path=config, root=tmp_path, store=InMemoryStore())

    (detector,) = composition.entry_detectors()
    assert isinstance(detector, TerritorialDeedDetector)
    assert isinstance(detector.resolver, EntityResolver)
    assert detector.resolver is composition.entity_resolver


def test_composition_refuses_a_store_without_the_entity_route_reader(tmp_path: Path) -> None:
    from mip_orchestrator import build

    with pytest.raises(ConfigError, match="read_territorial_deeds"):
        build(root=tmp_path, store=object())


# --------------------------------------------------------------------------------------
# prose on ⇒ a reachable render reviewer (Phase 3 §3.1, MVP §6)
# --------------------------------------------------------------------------------------


def prose_document(*routed: str) -> dict[str, object]:
    return {
        "dossier_prose_enabled": True,
        "adversarial_render_review_enabled": True,
        "llm": {
            "routing": [{"task": task, "chain": ["vendor/model"]} for task in routed],
            "pricing": {"vendor/model": {"input_per_mtok": "1", "output_per_mtok": "1"}},
        },
    }


def test_prose_on_with_an_unroutable_reviewer_is_refused_at_load() -> None:
    """``AppConfig`` refuses prose with the review *flag* off. This is the same
    configuration wearing a different hat: the flag is on and nothing routes the reviewer,
    so the gate would be enabled and unreachable, and the failure would surface at the first
    dossier of the run instead of at load."""
    with pytest.raises(ConfigError, match="render_review"):
        split_config(prose_document("dossier_prose"))


def test_prose_on_without_a_producer_chain_is_refused_too() -> None:
    with pytest.raises(ConfigError, match="dossier_prose"):
        split_config(prose_document("render_review"))


def test_prose_on_with_both_chains_routed_loads() -> None:
    config, _runtime, components = split_config(prose_document("dossier_prose", "render_review"))
    assert config.dossier_prose_enabled is True
    assert len(components["llm"]["routing"]) == 2


def test_prose_off_does_not_require_any_llm_routing() -> None:
    """The degrade path is the absence of the feature: a deployment that never turns prose
    on owes the render reviewer nothing."""
    config, _runtime, _components = split_config({})
    assert config.dossier_prose_enabled is False
