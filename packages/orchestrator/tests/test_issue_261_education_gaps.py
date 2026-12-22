"""Issue #261 S2 — pure education gap selection."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from mip_contracts.enums import FootprintVerdict
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import ProfileResearchPosture
from mip_orchestrator.bootstrap_research import build_selection, verify_batch
from mip_orchestrator.education_gaps import (
    education_gap_candidates,
    gap_plan_json,
    plan_education_gap_batch,
)
from mip_orchestrator.education_inventory import MemberEducationInventory, ProfileEducationInventory

NOW = datetime(2026, 9, 9, tzinfo=UTC)
PAYLOAD_VERSIONS = ("12-v2.4", "12-v2.8", "12-v2.9")


def _row(
    profile: str,
    *,
    posture: ProfileResearchPosture = ProfileResearchPosture.confirmed,
    payload: int = 0,
    prompt: str | None = None,
    completed_at: datetime | None = None,
    footprint: FootprintVerdict | None = FootprintVerdict.substantial,
) -> ProfileEducationInventory:
    return ProfileEducationInventory(
        household_id=HouseholdId(f"hh-{profile}"),
        person_id=PersonId(f"person-{profile}"),
        profile_id=ProfileId(profile),
        posture=posture,
        footprint=footprint,
        payload_records=payload,
        category_only_records=0,
        identity_refusals=0,
        latest_r2_prompt_version=prompt,
        latest_r2_completed_at=completed_at,
        latest_r2_gateway=None,
        latest_r2_search_engine=None,
        latest_r2_has_snapshot=False,
        subtypes_present=(),
    )


def _manifest(*profiles: str) -> SimpleNamespace:
    """An approved caller-owned roster snapshot; no store is opened for gap planning."""
    return SimpleNamespace(
        review_status="approved",
        manifest_checksum="a" * 64,
        source_content_checksum="b" * 64,
        households=tuple(
            SimpleNamespace(
                household_id=f"hh-{profile}",
                seasonal_membership=False,
                new_member=False,
                business_owner=False,
                profiles=(
                    SimpleNamespace(
                        source_profile_key=f"source-{profile}",
                        person_id=f"person-{profile}",
                        profile_id=profile,
                        display_name=f"Private {profile}",
                    ),
                ),
            )
            for profile in profiles
        ),
    )


def _candidates(*profiles: str):
    return education_gap_candidates(
        MemberEducationInventory(NOW, "fixture", tuple(_row(profile) for profile in profiles)),
        payload_prompt_versions=PAYLOAD_VERSIONS,
        refresh_days=180,
        as_of=NOW,
    )


def test_candidates_apply_identity_payload_prompt_and_freshness_rules() -> None:
    inventory = MemberEducationInventory(
        as_of=NOW,
        cohort_label="fixture",
        profiles=(
            _row("no-run", footprint=FootprintVerdict.none_found),
            _row("old-prompt", prompt="12-v2.3"),
            _row("stale", prompt="12-v2.8", completed_at=NOW - timedelta(days=181)),
            _row("fresh", prompt="12-v2.8", completed_at=NOW - timedelta(days=1)),
            _row("payload", payload=1, prompt="12-v2.3"),
            _row("ambiguous", posture=ProfileResearchPosture.ambiguous),
        ),
    )

    candidates = education_gap_candidates(
        inventory, payload_prompt_versions=PAYLOAD_VERSIONS, refresh_days=180, as_of=NOW
    )

    assert [(str(row.profile_id), row.reason) for row in candidates] == [
        ("no-run", "no_deep_run"),
        ("old-prompt", "pre_payload_prompt"),
        ("stale", "stale_deep_run"),
    ]
    assert candidates[0].footprint is FootprintVerdict.none_found


def test_gap_plan_is_opaque_and_recomputable() -> None:
    candidates = education_gap_candidates(
        MemberEducationInventory(NOW, "fixture", (_row("one"),)),
        payload_prompt_versions=PAYLOAD_VERSIONS,
        refresh_days=180,
        as_of=NOW,
    )
    document = gap_plan_json(candidates, as_of=NOW)
    assert document["counts_by_reason_and_footprint"] == [
        {"reason": "no_deep_run", "footprint": "substantial", "count": 1}
    ]
    assert set(document["candidates"][0]) == {
        "household_id",
        "profile_id",
        "reason",
        "footprint",
        "posture",
    }


def test_initial_gap_batch_delegates_with_the_initial_planner_signature() -> None:
    """S2's one supported kind seals its bounded candidate IDs without a store read."""
    candidates = _candidates("one", "two")
    manifest = _manifest("one", "two", "not-a-gap")

    batch = plan_education_gap_batch(
        candidates,
        size=2,
        decision_ref="education-gap-review:2026-09-09",
        kind="initial",
        manifest=manifest,
        selection=build_selection(manifest),
        planned_by="operator@example.test",
    )

    assert [str(row.profile_id) for row in batch.profiles] == ["one", "two"]
    assert batch.kind.value == "initial"
    assert verify_batch(batch) is batch


@pytest.mark.parametrize("kind", ("rerun", "fresh_attempt", "unknown"))
def test_gap_batch_rejects_kinds_without_a_compatible_pure_planner(kind: str) -> None:
    with pytest.raises(ValueError, match="only initial is compatible"):
        plan_education_gap_batch(
            _candidates("one"),
            size=1,
            decision_ref="education-gap-review",
            kind=kind,
            manifest=_manifest("one"),
            selection=build_selection(_manifest("one")),
            planned_by="operator@example.test",
        )


@pytest.mark.parametrize("size", (0, True, 11))
def test_gap_batch_rejects_invalid_bounded_sizes(size: int) -> None:
    manifest = _manifest("one")
    with pytest.raises(ValueError, match="size"):
        plan_education_gap_batch(
            _candidates("one"),
            size=size,
            decision_ref="education-gap-review",
            kind="initial",
            manifest=manifest,
            selection=build_selection(manifest),
            planned_by="operator@example.test",
        )


def test_gap_batch_rejects_unavailable_duplicate_or_unselected_candidates() -> None:
    manifest = _manifest("one")
    candidate = _candidates("one")[0]
    with pytest.raises(ValueError, match="exceeds available"):
        plan_education_gap_batch(
            (candidate,),
            size=2,
            decision_ref="education-gap-review",
            kind="initial",
            manifest=manifest,
            selection=build_selection(manifest),
            planned_by="operator@example.test",
        )
    with pytest.raises(ValueError, match="duplicate"):
        plan_education_gap_batch(
            (candidate, candidate),
            size=2,
            decision_ref="education-gap-review",
            kind="initial",
            manifest=manifest,
            selection=build_selection(manifest),
            planned_by="operator@example.test",
        )
    with pytest.raises(ValueError, match="absent"):
        plan_education_gap_batch(
            _candidates("missing"),
            size=1,
            decision_ref="education-gap-review",
            kind="initial",
            manifest=manifest,
            selection=build_selection(manifest),
            planned_by="operator@example.test",
        )


def test_footprint_is_neither_compared_nor_used_as_a_sort_key() -> None:
    tree = ast.parse(
        Path("packages/orchestrator/src/mip_orchestrator/education_gaps.py").read_text()
    )
    forbidden = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and any(
            isinstance(part, ast.Attribute) and part.attr == "footprint" for part in ast.walk(node)
        ):
            forbidden.append(node)
        if (
            isinstance(node, ast.keyword)
            and node.arg == "key"
            and any(
                isinstance(part, ast.Attribute) and part.attr == "footprint"
                for part in ast.walk(node.value)
            )
        ):
            forbidden.append(node)
    assert not forbidden
