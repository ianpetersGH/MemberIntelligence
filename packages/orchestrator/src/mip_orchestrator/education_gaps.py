"""Pure, bounded education-gap selection for issue #261 S2.

This module consumes S1's inventory only.  It never opens a store, writes evidence, or
decides that a sparse public footprint is a reason to research someone.  In particular,
an unconfirmed identity remains an identity problem, not an education-research target.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, cast

from mip_contracts.bootstrap_research import BootstrapResearchBatch
from mip_contracts.enums import FootprintVerdict
from mip_contracts.ids import HouseholdId, ProfileId
from mip_contracts.person_profile import ProfileResearchPosture

from .education_inventory import MemberEducationInventory
from .entrypoints import load_entrypoint

EducationGapReason = Literal["no_deep_run", "pre_payload_prompt", "stale_deep_run"]
_FOOTPRINT_LABELS: dict[FootprintVerdict | None, str | None] = {
    None: None,
    **{value: value.value for value in FootprintVerdict},
}


@dataclass(frozen=True)
class EducationGapCandidate:
    """One confirmed profile that can usefully receive a fresh education pass."""

    household_id: HouseholdId
    profile_id: ProfileId
    reason: EducationGapReason
    footprint: FootprintVerdict | None
    posture: ProfileResearchPosture

    def to_json(self) -> dict[str, str | None]:
        return {
            "household_id": str(self.household_id),
            "profile_id": str(self.profile_id),
            "reason": self.reason,
            "footprint": _FOOTPRINT_LABELS[self.footprint],
            "posture": self.posture.value,
        }


def education_gap_candidates(
    inventory: MemberEducationInventory,
    *,
    payload_prompt_versions: tuple[str, ...],
    refresh_days: int,
    as_of: datetime,
) -> tuple[EducationGapCandidate, ...]:
    """Return confirmed, payload-free profiles whose latest deep pass cannot help.

    ``payload_prompt_versions`` is an ordered tuple supplied by the prompt package's
    directory listing.  Membership, rather than a lexical version comparison, makes
    ``12-v2.10`` safe.  Footprint is copied to the result solely for later stratification;
    it is deliberately absent from every comparison and ordering decision here.
    """
    if refresh_days < 0:
        raise ValueError("refresh_days must not be negative")
    payload_versions = frozenset(payload_prompt_versions)
    cutoff = as_of - timedelta(days=refresh_days)
    candidates: list[EducationGapCandidate] = []
    for row in inventory.profiles:
        if row.posture is not ProfileResearchPosture.confirmed or row.payload_records:
            continue
        if row.latest_r2_prompt_version is None:
            reason: EducationGapReason = "no_deep_run"
        elif row.latest_r2_prompt_version not in payload_versions:
            reason = "pre_payload_prompt"
        elif row.latest_r2_completed_at is not None and row.latest_r2_completed_at < cutoff:
            reason = "stale_deep_run"
        else:
            continue
        candidates.append(
            EducationGapCandidate(
                household_id=row.household_id,
                profile_id=row.profile_id,
                reason=reason,
                footprint=row.footprint,
                posture=row.posture,
            )
        )
    return tuple(sorted(candidates, key=lambda row: (str(row.household_id), str(row.profile_id))))


_INITIAL_PLANNER_ENTRYPOINT = "mip_orchestrator.bootstrap_research:plan_batch"


def plan_education_gap_batch(
    candidates: tuple[EducationGapCandidate, ...],
    *,
    size: int,
    decision_ref: str,
    kind: str,
    manifest: Any,
    selection: Any,
    planned_by: str,
) -> BootstrapResearchBatch:
    """Seal an initial batch through its existing planner, using only supplied inputs.

    Confirmed education gaps are eligible for the initial planner.  The legacy rerun planner
    instead reads a store and admits only ambiguous/thin profiles with new anchors, so it
    cannot validly plan these candidates.  A fresh-attempt planner is similarly unavailable
    until it lands with an explicit pure input contract.  Refuse either kind here rather than
    calling it with candidate objects that do not match its signature.

    ``manifest`` and ``selection`` are caller-owned snapshots.  They give the existing
    initial planner its required roster provenance without this module opening a store.  The
    only adaptation is marking the bounded candidate IDs in the supplied selection; sealing,
    checksum generation, and all roster validation remain in that planner.
    """
    if kind != "initial":
        raise ValueError(
            f"unsupported education gap batch kind: {kind}; only initial is compatible with "
            "confirmed, payload-free education gaps"
        )
    if not isinstance(size, int) or isinstance(size, bool) or not 1 <= size <= 10:
        raise ValueError("education gap batch size must be between 1 and 10")
    if len(candidates) < size:
        raise ValueError("education gap batch size exceeds available candidates")

    selected_ids = tuple(str(row.profile_id) for row in candidates[:size])
    if len(set(selected_ids)) != len(selected_ids):
        raise ValueError("education gap candidates contain duplicate profiles")

    rows = tuple(selection.candidates)
    selection_ids = {str(row.profile_id) for row in rows}
    missing = set(selected_ids).difference(selection_ids)
    if missing:
        raise ValueError("education gap candidates are absent from the supplied selection")

    selected = frozenset(selected_ids)
    planned_selection = selection.model_copy(
        update={
            "candidates": tuple(
                row.model_copy(
                    update={
                        "selected": str(row.profile_id) in selected,
                        "selection_reason": (
                            "education-gap" if str(row.profile_id) in selected else None
                        ),
                    }
                )
                for row in rows
            )
        }
    )
    planner = load_entrypoint(_INITIAL_PLANNER_ENTRYPOINT)
    return cast(
        BootstrapResearchBatch,
        planner(
            manifest,
            planned_selection,
            planned_by=planned_by,
            decision_ref=decision_ref,
            size=size,
        ),
    )


def gap_plan_json(
    candidates: tuple[EducationGapCandidate, ...], *, as_of: datetime
) -> dict[str, Any]:
    """PII-free, recomputable candidate-plan document for the evidence directory."""
    counts: dict[tuple[str, str | None], int] = {}
    for candidate in candidates:
        key = (candidate.reason, _FOOTPRINT_LABELS[candidate.footprint])
        counts[key] = counts.get(key, 0) + 1
    return {
        "as_of": as_of.isoformat(),
        "candidates": [candidate.to_json() for candidate in candidates],
        "counts_by_reason_and_footprint": [
            {"reason": reason, "footprint": footprint, "count": count}
            for (reason, footprint), count in sorted(counts.items(), key=lambda item: str(item[0]))
        ],
    }


__all__ = [
    "EducationGapCandidate",
    "EducationGapReason",
    "education_gap_candidates",
    "gap_plan_json",
    "plan_education_gap_batch",
]
