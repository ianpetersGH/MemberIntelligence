from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    ResearchClaimState,
)
from mip_contracts.ids import ClaimId, RunId
from mip_contracts.research import ResearchClaim
from mip_contracts.slot_semantics import ClaimRemapRecord, RemapBasis, semantic_slot_for


@pytest.mark.parametrize(
    ("slot", "sentence"),
    (
        ("household_has_children", "The profile says they have two children."),
        ("recent_life_milestone", "She was promoted to chief executive."),
        ("second_home_owner", "The biography describes their second home in Alderbrook."),
        ("relocation_signal", "He relocated to Larkspur County in 2024."),
        ("regional_property_tie", "The deed says she purchased property in Alderbrook."),
    ),
)
def test_each_rule_matches_only_its_own_fixture(slot: str, sentence: str) -> None:
    candidates = (
        "household_has_children",
        "recent_life_milestone",
        "second_home_owner",
        "relocation_signal",
        "regional_property_tie",
    )
    actual, rule_id = semantic_slot_for(sentence, candidates)
    assert actual == slot
    assert rule_id.startswith("e27-")


def test_two_matching_rules_produce_no_decision() -> None:
    assert semantic_slot_for(
        "She relocated after being promoted.",
        ["relocation_signal", "recent_life_milestone"],
    ) == (None, "")


def test_replaced_as_cio_is_a_literal_milestone_rule() -> None:
    assert semantic_slot_for(
        "He was replaced as CIO in April.",
        ["recent_life_milestone", "household_has_children"],
    ) == ("recent_life_milestone", "e27-life-milestone")


def test_negated_replaced_as_cio_is_not_a_milestone() -> None:
    assert semantic_slot_for(
        "He was not replaced as CIO in April.",
        ["recent_life_milestone"],
    ) == (None, "")


@pytest.mark.parametrize(
    "sentence",
    (
        "The household has no children.",
        "She does not own property in Alderbrook.",
        "They are considering a vacation home.",
        "He has not moved to Larkspur County.",
        "She isn't looking for a second home.",
        "They possibly purchased property in Alderbrook.",
    ),
)
def test_negated_or_speculative_propositions_do_not_map(sentence: str) -> None:
    assert semantic_slot_for(
        sentence,
        [
            "household_has_children",
            "second_home_owner",
            "relocation_signal",
            "regional_property_tie",
        ],
    ) == (None, "")


@pytest.mark.parametrize(
    "sentence",
    (
        "She works in property management.",
        "She sold her vacation home.",
        "She formerly owned property in Alderbrook.",
        "They no longer own a second home.",
    ),
)
def test_property_mentions_without_current_asserted_ownership_do_not_map(
    sentence: str,
) -> None:
    assert semantic_slot_for(
        sentence,
        ["second_home_owner", "regional_property_tie"],
    ) == (None, "")


RUN_A = RunId("run-a")


def _claim(run_id: RunId = RUN_A) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId("claim-a"),
        run_id=run_id,
        category=ClaimCategory.regional,
        state=ResearchClaimState.CONFIRMED,
        claim="She relocated to Alderbrook.",
        source_url="https://example.org/a",
        source_date=date(2026, 1, 1),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.medium,
    )


def test_remap_id_is_deterministic_and_claim_owner_is_checked() -> None:
    values = {
        "run_id": RunId("run-a"),
        "claim_id": ClaimId("claim-a"),
        "from_disposition": "category_ambiguous_without_slot",
        "to_slot": "relocation_signal",
        "basis": RemapBasis.semantic_rule,
        "rule_id": "e27-relocation",
        "recorded_by": "mapper",
        "recorded_at": datetime(2026, 9, 8, tzinfo=UTC),
    }
    left = ClaimRemapRecord(**values)
    right = ClaimRemapRecord(**values)
    assert left.remap_id == right.remap_id
    left.validate_claim_owner(_claim())
    with pytest.raises(ValueError, match="same run"):
        left.validate_claim_owner(_claim(RunId("run-b")))
