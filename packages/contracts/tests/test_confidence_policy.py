from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from mip_contracts.confidence import (
    DEFAULT_UNDATED_POLICY,
    PropositionClass,
    UndatedConfidencePolicy,
    proposition_class_for,
)
from mip_contracts.enums import ClaimCategory
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

MIGRATIONS = (
    Path("packages/store/src/mip_store/migrations/0013_admit_evidence_across_layers.sql"),
    Path("packages/store/src/mip_store/migrations/0018_attributed_note_history.sql"),
)


def test_every_slot_and_category_has_a_proposition_class() -> None:
    assert all(
        proposition_class_for(spec.slot_name) in PropositionClass for spec in DEFAULT_SLOT_INVENTORY
    )
    assert all(proposition_class_for(category) in PropositionClass for category in ClaimCategory)


def test_caps_are_monotone_and_unknowns_are_conservative() -> None:
    caps = DEFAULT_UNDATED_POLICY.caps
    assert caps[PropositionClass.enduring_affiliation] >= caps[PropositionClass.standing_role]
    assert caps[PropositionClass.standing_role] >= caps[PropositionClass.recent_event]
    assert proposition_class_for("unknown-new-slot") is PropositionClass.recent_event


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -math.inf])
def test_policy_rejects_non_finite_caps(invalid: float) -> None:
    caps = dict(DEFAULT_UNDATED_POLICY.caps)
    caps[PropositionClass.standing_role] = invalid
    with pytest.raises(ValueError, match="caps"):
        UndatedConfidencePolicy(caps=caps)


def test_policy_defensively_freezes_supplied_mapping() -> None:
    supplied = dict(DEFAULT_UNDATED_POLICY.caps)
    policy = UndatedConfidencePolicy(caps=supplied)
    supplied[PropositionClass.recent_event] = 0.99
    assert policy.caps[PropositionClass.recent_event] == 0.50
    with pytest.raises(TypeError):
        policy.caps[PropositionClass.recent_event] = 0.4  # type: ignore[index]


def test_migration_slot_rows_equal_the_python_classifier() -> None:
    actual: dict[str, str] = {}
    for migration in MIGRATIONS:
        sql = migration.read_text()
        blocks = re.findall(
            r"INSERT INTO public\.undated_slot_class.*?VALUES(?P<rows>.*?);",
            sql,
            re.S,
        )
        assert blocks
        for block in blocks:
            actual.update(re.findall(r"\('([^']+)', '([^']+)'\)", block))
    expected_names = {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY} | {
        category.value for category in ClaimCategory
    }
    expected = {name: proposition_class_for(name).value for name in expected_names}
    assert actual == expected
