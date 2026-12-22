"""The C.8 contract: purity, determinism, stamping, reason codes, and the two absences."""

from __future__ import annotations

import pytest

from mip_contracts.config import AppConfig, ReasonCodeSpec
from mip_contracts.domain import ScoreRow
from mip_contracts.enums import StageStatus
from mip_contracts.errors import ConfigError, NotInMVP
from mip_contracts.scoring import ScoringEngine as ScoringEngineProtocol
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import GOLDEN_SNAPSHOTS
from mip_contracts.testing.conformance import check_scoring_engine_conformance
from mip_scoring import MODEL_VERSION, ReasonCodeRegistry, ScoringEngine, score
from mip_scoring.examples import WORKED_EXAMPLES


@pytest.fixture
def engine() -> ScoringEngine:
    return ScoringEngine()


def test_scoring_conformance(engine: ScoringEngine) -> None:
    check_scoring_engine_conformance(engine)


def test_the_engine_satisfies_the_frozen_protocol(engine: ScoringEngine) -> None:
    assert isinstance(engine, ScoringEngineProtocol)


@pytest.mark.parametrize("key", sorted(WORKED_EXAMPLES))
def test_same_snapshot_in_same_row_out(engine: ScoringEngine, key: str) -> None:
    """Determinism is what lets ``backtest`` replay history through unmodified code."""
    snapshot = WORKED_EXAMPLES[key].snapshot
    first = engine.score_household(snapshot)
    second = ScoringEngine().score_household(snapshot)
    assert first.model_dump() == second.model_dump()


def test_the_engine_reads_no_clock(engine: ScoringEngine) -> None:
    """``computed_at`` is left unset on purpose: stamping "now" inside a pure function
    would make the row a function of wall-clock time and break point-in-time replay."""
    row = engine.score_household(WORKED_EXAMPLES["A"].snapshot)
    assert row.computed_at is None


def test_every_row_is_stamped_with_its_model_version(engine: ScoringEngine) -> None:
    row = engine.score_household(WORKED_EXAMPLES["A"].snapshot)
    assert row.model_version == MODEL_VERSION == engine.model_version
    assert "stub" not in MODEL_VERSION

    bumped = ScoringEngine(model_version="scoring-mvp-0.1.4")
    assert bumped.score_household(WORKED_EXAMPLES["A"].snapshot).model_version != row.model_version


def test_score_batch_matches_scoring_one_at_a_time(engine: ScoringEngine) -> None:
    snapshots = [example.snapshot for example in WORKED_EXAMPLES.values()]
    batched = engine.score_batch(snapshots)
    singly = [engine.score_household(snapshot) for snapshot in snapshots]
    assert [row.model_dump() for row in batched] == [row.model_dump() for row in singly]


def test_the_row_structurally_cannot_recommend_an_action_or_gate_eligibility() -> None:
    """Two absences, both load-bearing: F7.5 and F9.1. ``extra='forbid'`` keeps them true
    at runtime as well as at type-check time."""
    fields = set(ScoreRow.model_fields)
    assert not fields & {
        "recommended_action",
        "next_action",
        "suggested_action",
        "eligibility",
        "eligible",
        "qualified",
    }
    with pytest.raises(Exception):
        ScoreRow(
            household_id="hh-x",  # type: ignore[arg-type]
            fit=1.0,
            evidence_strength=1.0,
            completeness=0.1,
            quadrant="unknown",  # type: ignore[arg-type]
            tier="watch",  # type: ignore[arg-type]
            model_version="x",
            recommended_action="call them",
        )


def test_retrain_is_honest_about_not_existing_yet(engine: ScoringEngine) -> None:
    with pytest.raises(NotInMVP):
        engine.retrain([])


def test_explain_returns_the_rows_own_reasons(engine: ScoringEngine) -> None:
    row = engine.score_household(WORKED_EXAMPLES["A"].snapshot)
    assert engine.explain(row) == list(row.reason_codes)


# --------------------------------------------------------------------------------------
# Reason codes — a hard output (F4.6)
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("key", sorted(WORKED_EXAMPLES))
def test_every_score_decomposes_into_named_registry_reasons(
    engine: ScoringEngine, key: str
) -> None:
    registry = {spec.code: spec.phrase for spec in AppConfig().reason_codes}
    row = engine.score_household(WORKED_EXAMPLES[key].snapshot)
    assert row.reason_codes, "explainability is mandatory — every score carries reasons"
    for reason in row.reason_codes:
        assert reason.code in registry, f"{reason.code} is not in the registry"
        assert reason.phrase == registry[reason.code], (
            "phrases come from config, never from a string literal in the engine"
        )


def test_reason_phrases_follow_the_config(engine: ScoringEngine) -> None:
    retuned = ScoringEngine(
        AppConfig(
            reason_codes=[
                spec.model_copy(update={"phrase": "Money, confirmed"})
                if spec.code == "capacity_confirmed"
                else spec
                for spec in AppConfig().reason_codes
            ]
        )
    )
    row = retuned.score_household(WORKED_EXAMPLES["A"].snapshot)
    phrases = {reason.code: reason.phrase for reason in row.reason_codes}
    assert phrases["capacity_confirmed"] == "Money, confirmed"


def test_default_reason_phrases_are_source_neutral_and_non_prescriptive() -> None:
    registry = {spec.code: spec.phrase for spec in AppConfig().reason_codes}

    assert registry["capacity_confirmed"] == "Capacity signal confirmed"
    assert registry["capacity_below_floor"] == "Capacity score below configured floor"
    assert registry["second_home_derived"] == "Second-home ownership signal confirmed"
    assert registry["archetype_match"] == "Archetype similarity meets configured threshold"
    assert registry["thin_picture"] == "Promising evidence with an incomplete picture"

    rendered = " ".join(registry.values()).lower()
    assert "parcel" not in rendered
    assert "worth spending" not in rendered


def test_an_unregistered_reason_code_is_a_loud_configuration_error() -> None:
    """A silently dropped reason is an unexplained score (fails visible at config load, 17a)."""
    with pytest.raises(ValueError, match="reason code registry is missing emittable code"):
        AppConfig(reason_codes=[ReasonCodeSpec(code="only_one", phrase="Only one")])
    with pytest.raises(ConfigError):
        ReasonCodeRegistry([ReasonCodeSpec(code="only_one", phrase="Only one")]).make("missing")


def test_a_research_run_that_landed_nothing_reads_as_a_gap(engine: ScoringEngine) -> None:
    row = engine.score_household(GOLDEN_SNAPSHOTS["parked_ambiguous"])
    codes = {reason.code for reason in row.reason_codes}
    assert "research_blocked_ambiguous" in codes
    assert "research_absent_run" in codes, "a gap, not a finding (F7.10)"


# --------------------------------------------------------------------------------------
# The ladder rung (C.3)
# --------------------------------------------------------------------------------------


def test_the_score_stage_is_the_configured_entry_point() -> None:
    entrypoints = {stage.name: stage.stage_fn_entrypoint for stage in AppConfig().ladder}
    assert entrypoints["score"] == "mip_scoring.stages:score"


def test_the_score_stage_routes_and_never_cuts() -> None:
    ctx = StageContext(
        record=WORKED_EXAMPLES["A"].snapshot,
        stage="score",
        budget=None,
        config=StageConfig(name="score", semantics="route"),
    )
    result = score(ctx)
    assert result.status is StageStatus.advanced
    assert result.detail["score"]["model_version"] == MODEL_VERSION
