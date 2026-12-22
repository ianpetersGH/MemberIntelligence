"""Issue #601: narrow replay compatibility for pre-dimension config snapshots."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from mip_contracts.config import AppConfig
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, DIMENSION_OF_SLOT
from mip_orchestrator.composition import _project_pre_601_slot_dimensions


def _legacy_slot(slot: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in slot.items() if key != "dimension"}


def test_pre_601_canonical_snapshot_json_replays_without_rewriting_stored_json() -> None:
    app = AppConfig().model_dump(mode="json")
    app["slot_inventory"] = [_legacy_slot(slot) for slot in app["slot_inventory"]]
    snapshot_json = json.dumps({"app": app}, sort_keys=True, separators=(",", ":"))
    loaded = json.loads(snapshot_json)

    projected = _project_pre_601_slot_dimensions(loaded["app"])
    replay = AppConfig.model_validate(projected)

    assert snapshot_json == json.dumps({"app": app}, sort_keys=True, separators=(",", ":"))
    assert all("dimension" not in slot for slot in loaded["app"]["slot_inventory"])
    assert [slot.slot_name for slot in replay.slot_inventory] == [
        slot.slot_name for slot in DEFAULT_SLOT_INVENTORY
    ]
    assert {slot.slot_name: slot.dimension for slot in replay.slot_inventory} == DIMENSION_OF_SLOT


def test_legacy_known_subset_or_reordering_projects_only_canonical_name_family_pairs() -> None:
    app = AppConfig().model_dump(mode="json")
    selected = [app["slot_inventory"][7], app["slot_inventory"][0]]
    app["slot_inventory"] = [_legacy_slot(slot) for slot in selected]
    replay = AppConfig.model_validate(_project_pre_601_slot_dimensions(app))
    assert [slot.slot_name for slot in replay.slot_inventory] == [
        "regional_property_tie",
        "capacity_band",
    ]
    assert [slot.dimension for slot in replay.slot_inventory] == [
        DIMENSION_OF_SLOT["regional_property_tie"],
        DIMENSION_OF_SLOT["capacity_band"],
    ]


@pytest.mark.parametrize("mutation", ["unknown_name", "unknown_without_family", "changed_family"])
def test_snapshot_projection_refuses_unknown_or_changed_legacy_slots_without_dimension(
    mutation: str,
) -> None:
    slot = _legacy_slot(AppConfig().model_dump(mode="json")["slot_inventory"][0])
    if mutation == "unknown_name":
        slot["slot_name"] = "new_slot_without_dimension"
    elif mutation == "unknown_without_family":
        slot["slot_name"] = "new_slot_without_dimension"
        slot.pop("family")
    else:
        slot["family"] = "engagement"
    with pytest.raises(ValidationError, match="Field required"):
        AppConfig.model_validate(_project_pre_601_slot_dimensions({"slot_inventory": [slot]}))


def test_new_slot_with_an_explicit_dimension_remains_a_valid_live_configuration() -> None:
    slot = AppConfig().model_dump(mode="json")["slot_inventory"][0]
    slot["slot_name"] = "new_explicit_slot"
    replay = AppConfig.model_validate({"slot_inventory": [slot]})
    assert replay.slot_inventory[0].dimension == DEFAULT_SLOT_INVENTORY[0].dimension


def test_snapshot_builder_calls_the_compatibility_projection_at_materialization_boundary() -> None:
    path = Path(__file__).parents[1] / "src" / "mip_orchestrator" / "composition.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    builder = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "build_from_evaluation_snapshot"
    )
    calls = {
        node.func.id
        for node in ast.walk(builder)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "_project_pre_601_slot_dimensions" in calls
