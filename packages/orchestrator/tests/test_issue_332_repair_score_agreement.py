"""Repair receipts, scoring and dossier assembly share one effective slot view (#332)."""

from __future__ import annotations

import ast
from pathlib import Path

import mip_assembler as assembler_module
from mip_contracts.assessment import HouseholdAssessment
from mip_contracts.domain import Person, ScoreRow
from mip_contracts.enums import CallSite, PersonKind, SlotState, Tier
from mip_contracts.ids import PersonId
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing.conformance.profiles import (
    _MOVE_A,
    MOVE_DISPOSITION,
    MOVE_HH_A,
    MOVE_HH_B,
    MOVE_HH_SPLIT,
    _apply_profile_merge,
    _apply_profile_split,
    _repair_profile,
    _seed_split_with_resolved_evidence,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.bridges import make_result_sink, profile_score_adapter
from mip_scoring import stages as scoring_stages

TIER_RANK = {Tier.watch: 0, Tier.C: 1, Tier.B: 2, Tier.A: 3}


def _slot_projection_signature(projection):
    return {
        slot.slot_name: (
            slot.state,
            slot.contributing_person_id,
            slot.contributing_fact_ref,
            slot.research_contributed,
        )
        for slot in projection.projected_slots
    }


def _score_and_sink(store, household):
    result = scoring_stages.score(
        StageContext(
            record=store.snapshot(household),
            stage="score",
            config=StageConfig(
                name="score",
                semantics="route",
                settings={"store": store, "profile_score_adapter": profile_score_adapter},
            ),
        )
    )
    make_result_sink(store)(household, "score", result)
    return result


def test_score_stage_appends_an_agreeing_next_receipt_after_a_split() -> None:
    store, _profile, _repair, _moved_fact, _mixed = _apply_profile_split(InMemoryStore)
    queue_before = store.queued_candidates()
    runs_before = {
        (household, call_site): store.latest_run(household, call_site)
        for household in (MOVE_HH_A, MOVE_HH_SPLIT)
        for call_site in CallSite
    }

    for household in (MOVE_HH_A, MOVE_HH_SPLIT):
        repair_receipt = store.latest_household_projection(household)
        assert repair_receipt is not None

        result = _score_and_sink(store, household)

        score_receipt = store.latest_household_projection(household)
        assert score_receipt is not None
        assert score_receipt.projection_version == repair_receipt.projection_version + 1
        assert _slot_projection_signature(score_receipt.projection) == _slot_projection_signature(
            repair_receipt.projection
        )
        assert _slot_projection_signature(score_receipt.projection) == _slot_projection_signature(
            type(repair_receipt.projection).model_validate(result.detail["household_projection"])
        )
        row = ScoreRow.model_validate(result.detail["score"])
        assessment = HouseholdAssessment.model_validate(result.detail["assessment"])
        assert row.completeness == score_receipt.projection.completeness
        assert TIER_RANK[row.tier] == score_receipt.projection.tier_rank
        assert row.fit == (assessment.opportunity_point or 0.0)
        assert store.latest_assessment(household) == assessment

    assert store.queued_candidates() == queue_before
    assert {
        (household, call_site): store.latest_run(household, call_site)
        for household in (MOVE_HH_A, MOVE_HH_SPLIT)
        for call_site in CallSite
    } == runs_before


def test_score_stage_zeroes_a_superseded_profile() -> None:
    store, _survivor, _repair, moved_fact = _apply_profile_merge(InMemoryStore)
    repair_receipt = store.latest_household_projection(MOVE_HH_B)
    assert repair_receipt is not None

    result = _score_and_sink(store, MOVE_HH_B)

    score_projection = type(repair_receipt.projection).model_validate(
        result.detail["household_projection"]
    )
    assessment = HouseholdAssessment.model_validate(result.detail["assessment"])
    [retired] = score_projection.profiles
    assert retired.driving_slots == ()
    assert all(
        slot.state is SlotState.UNKNOWN and slot.contributing_fact_ref is None
        for slot in score_projection.projected_slots
    )
    assert all(
        slot.contributing_fact_ref != moved_fact for slot in score_projection.projected_slots
    )
    assert all(
        retired.person_id not in dimension.contributing_person_ids
        for dimension in assessment.dimensions
    )
    score_receipt = store.latest_household_projection(MOVE_HH_B)
    assert score_receipt is not None
    assert score_receipt.projection_version == repair_receipt.projection_version + 1


def test_score_stage_sees_the_restored_successor_fact(monkeypatch) -> None:
    store, _survivor, repair, moved_fact = _apply_profile_merge(InMemoryStore)
    assert repair.restored_slots == ("capacity_band",)
    seen_snapshots = []
    real_engine = scoring_stages.ScoringEngine

    class CapturingEngine:
        def __init__(self, config=None) -> None:
            self._delegate = real_engine(config)

        @property
        def weights(self):
            return self._delegate.weights

        def measurements_for(self, snapshot, *, include_research=True):
            return self._delegate.measurements_for(snapshot, include_research=include_research)

        def assess_household(self, snapshot, *, include_research=True):
            seen_snapshots.append(snapshot)
            return self._delegate.assess_household(snapshot, include_research=include_research)

        def project_assessment(self, snapshot, assessment, *, include_research=True):
            return self._delegate.project_assessment(
                snapshot,
                assessment,
                include_research=include_research,
            )

    monkeypatch.setattr(scoring_stages, "ScoringEngine", CapturingEngine)
    repair_receipt = store.latest_household_projection(MOVE_HH_A)
    assert repair_receipt is not None

    _score_and_sink(store, MOVE_HH_A)

    assert len(seen_snapshots) == 1
    [scoring_snapshot] = seen_snapshots
    restored = next(slot for slot in scoring_snapshot.slots if slot.slot_name == "capacity_band")
    assert restored.fact_ref == moved_fact
    assert moved_fact in {fact.fact_id for fact in scoring_snapshot.facts}
    score_receipt = store.latest_household_projection(MOVE_HH_A)
    assert score_receipt is not None
    assert score_receipt.projection_version == repair_receipt.projection_version + 1
    assert _slot_projection_signature(score_receipt.projection) == _slot_projection_signature(
        repair_receipt.projection
    )


def test_assembler_fallback_and_profile_snapshots_agree_with_the_repair_receipt(
    monkeypatch,
) -> None:
    store, _source, selected, _moved, _mixed = _seed_split_with_resolved_evidence(InMemoryStore)
    second = PersonId("person-332-source-companion")
    store.add_person(
        Person(
            person_id=second,
            household_id=MOVE_HH_A,
            full_name="Source Companion",
            kind=PersonKind.household_member,
        )
    )
    store.instantiate_profile(_repair_profile(MOVE_HH_A, second))
    store.repair_split(
        _MOVE_A,
        [selected],
        reason="two people filed as one",
        operator="reviewer",
        new_person_id=PersonId("person-295-move-split"),
        new_household_id=MOVE_HH_SPLIT,
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )
    repair_receipt = store.latest_household_projection(MOVE_HH_A)
    assert repair_receipt is not None
    captured = []
    real_builder = assembler_module.build_profiled_dossier

    def capture(inputs):
        captured.append(inputs)
        return real_builder(inputs)

    monkeypatch.setattr(assembler_module, "build_profiled_dossier", capture)
    monkeypatch.setattr(store, "latest_household_projection", lambda _household: None)

    assembler_module.assemble_dossier(MOVE_HH_A, store=store)

    [inputs] = captured
    assert _slot_projection_signature(inputs.projection) == _slot_projection_signature(
        repair_receipt.projection
    )
    source_input = next(item for item in inputs.profiles if item.profile.person_id == _MOVE_A)
    capacity = next(
        slot for slot in source_input.snapshot.slots if slot.slot_name == "capacity_band"
    )
    assert capacity.state is SlotState.UNKNOWN
    assert capacity.fact_ref is None


def test_current_consumers_reach_the_effective_read_and_raw_reads_stay_historical() -> None:
    """Live score, render, assembly and remap paths cannot drift back to frozen rows."""

    root = Path(__file__).parents[3]
    allowed = {
        "check_profiles_materialize_the_unchanged_person_scoped_inventory",
        "check_a_repaired_household_can_still_gain_its_first_profile",
        "check_the_pre_profile_owner_still_adopts_their_own_surface",
        "check_profile_lineage_does_not_move_a_profile_or_its_slots",
        "check_a_merge_into_an_unprofiled_survivor_instantiates_a_deterministic_successor",
        "check_a_profile_aware_split_parks_its_successor_and_supersedes_nothing",
        "check_a_superseded_profile_contributes_nothing_to_the_new_projection",
        "check_effective_slots_apply_the_latest_overlay_and_zero_superseded_profiles",
        "check_a_split_source_receipt_reads_departed_slots_as_unknown",
    }
    raw_callers = set()
    effective_callers = set()
    for path in root.glob("packages/*/src/**/*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            attributes = {
                call.func.attr
                for call in ast.walk(node)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            }
            relative = str(path.relative_to(root))
            if "slots_for_profile" in attributes:
                raw_callers.add(node.name)
            if "effective_slots_for_profile" in attributes:
                effective_callers.add((relative, node.name))

    assert raw_callers <= allowed
    assert {
        ("packages/orchestrator/src/mip_orchestrator/bridges.py", "profile_score_adapter"),
        ("packages/orchestrator/src/mip_orchestrator/bridges.py", "render_dossier"),
        ("packages/assembler/src/mip_assembler/__init__.py", "assemble_dossier"),
        ("packages/research/src/mip_research/service.py", "_mapping_plan"),
        ("packages/research/src/mip_research/service.py", "_neutral_profile_slots"),
    } <= effective_callers
