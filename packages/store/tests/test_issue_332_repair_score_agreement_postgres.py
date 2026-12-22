"""Postgres twins for post-repair score and cadence agreement (#332 S4)."""

from __future__ import annotations

import pytest

from mip_contracts.enums import SlotState
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing.conformance.profiles import (
    _MOVE_A,
    MOVE_HH_A,
    MOVE_HH_B,
    MOVE_HH_SPLIT,
    _apply_profile_merge,
    _apply_profile_split,
)
from mip_orchestrator.bridges import make_result_sink, profile_score_adapter
from mip_scoring import stages as scoring_stages

pytestmark = pytest.mark.postgres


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


def test_score_adapter_reads_effective_slots_after_a_split(pg_store) -> None:
    store, _profile, _repair, _moved_fact, _mixed = _apply_profile_split(lambda: pg_store)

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


def test_score_adapter_zeroes_a_superseded_profile(pg_store) -> None:
    store, _survivor, _repair, moved_fact = _apply_profile_merge(lambda: pg_store)
    repair_receipt = store.latest_household_projection(MOVE_HH_B)
    assert repair_receipt is not None

    result = _score_and_sink(store, MOVE_HH_B)

    score_projection = type(repair_receipt.projection).model_validate(
        result.detail["household_projection"]
    )
    [retired] = score_projection.profiles
    assert retired.driving_slots == ()
    assert all(
        slot.state is SlotState.UNKNOWN and slot.contributing_fact_ref is None
        for slot in score_projection.projected_slots
    )
    assert all(
        slot.contributing_fact_ref != moved_fact for slot in score_projection.projected_slots
    )
    score_receipt = store.latest_household_projection(MOVE_HH_B)
    assert score_receipt is not None
    assert score_receipt.projection_version == repair_receipt.projection_version + 1


def test_score_adapter_sees_restored_successor_slots(pg_store) -> None:
    store, _survivor, repair, moved_fact = _apply_profile_merge(lambda: pg_store)
    assert repair.restored_slots == ("capacity_band",)
    repair_receipt = store.latest_household_projection(MOVE_HH_A)
    assert repair_receipt is not None

    result = _score_and_sink(store, MOVE_HH_A)

    score_projection = type(repair_receipt.projection).model_validate(
        result.detail["household_projection"]
    )
    projected = next(
        slot for slot in score_projection.projected_slots if slot.slot_name == "capacity_band"
    )
    assert projected.contributing_person_id == _MOVE_A
    assert projected.contributing_fact_ref == moved_fact
    score_receipt = store.latest_household_projection(MOVE_HH_A)
    assert score_receipt is not None
    assert score_receipt.projection_version == repair_receipt.projection_version + 1
    assert _slot_projection_signature(score_receipt.projection) == _slot_projection_signature(
        repair_receipt.projection
    )
