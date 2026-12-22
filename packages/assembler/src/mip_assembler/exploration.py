"""Phase 8.7 exploration allocation for digest selection (F4.7).

The exploration slice exists because a ranking model that only ever surfaces what it
already scores highly can never find out that it is wrong. The allocator here is
deliberately dull: a bounded share of the ranked capacity, a recorded eligible pool, a
seeded draw over that pool, and a label on every row.

Two properties this module is responsible for and the digest template is not:

* **the denominator is written at selection time.** "Two of the twelve eligible records we
  explored converted" is only a sentence if somebody wrote down the twelve. It cannot be
  reconstructed later, because eligibility moves;
* **exploration never reorders the ranked section.** It takes slots *from* ordinary
  capacity, and its own rows are appended under their own label — a high-strength,
  thin-picture record does not get to jump the queue by being drawn.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence

from mip_contracts.config import AppConfig
from mip_contracts.digest import ScoredRecordView
from mip_contracts.learning import (
    DigestRowLabel,
    DigestRowLabelRow,
    ExplorationExclusion,
    ExplorationExclusionReason,
    ExplorationPlan,
    ExplorationSelection,
    ExplorationSelectionReason,
)

#: Defaults used when no ``AppConfig`` is supplied — the same numbers ``DigestConfig``
#: declares, kept here so ``select`` behaves identically with and without a config.
DEFAULT_EXPLORATION_SHARE = 0.1
DEFAULT_RANKED_CAPACITY = 10
DEFAULT_EXPLORATION_SEED = "mip-exploration-v1"


def _draw_key(seed: str, household: str) -> str:
    return hashlib.sha256(f"{seed}|{household}".encode()).hexdigest()


def exploration_capacity(total_slots: int, share: float) -> int:
    """Slots reserved for exploration. Truncating, so the share never rounds upward."""
    return min(total_slots, int(total_slots * share))


def _exclusion_reason(
    view: ScoredRecordView, *, floor: float, ranked: frozenset[str]
) -> ExplorationExclusionReason | None:
    """The first exploration criterion a record fails, or ``None`` when it is eligible."""
    if str(view.household) in ranked:
        return ExplorationExclusionReason.already_ranked
    if view.assessment is None and view.score.completeness < floor:
        return ExplorationExclusionReason.below_completeness_floor
    if not view.score.exploration_eligible:
        return ExplorationExclusionReason.not_exploration_eligible
    return None


def _unique(views: Iterable[ScoredRecordView]) -> list[ScoredRecordView]:
    seen: dict[str, ScoredRecordView] = {}
    for view in views:
        seen.setdefault(str(view.household), view)
    return list(seen.values())


def allocate_exploration(
    *,
    candidates: Iterable[ScoredRecordView],
    ordinary_ranked: Sequence[ScoredRecordView],
    rated_leads: Sequence[ScoredRecordView],
    promising_thin: Sequence[ScoredRecordView],
    period_ref: str,
    floor: float,
    config: AppConfig | None = None,
) -> tuple[ExplorationPlan, list[ScoredRecordView]]:
    """Build the plan and the exploration rows for one digest run.

    ``ordinary_ranked`` is the ranked net-new section *after* its capacity bound has been
    applied; this function never reorders or extends it.
    """
    digest_config = config.digest if config is not None else None
    share = (
        digest_config.exploration_share if digest_config is not None else DEFAULT_EXPLORATION_SHARE
    )
    total_slots = (
        digest_config.ranked_capacity if digest_config is not None else DEFAULT_RANKED_CAPACITY
    )
    configured_seed = (
        digest_config.exploration_seed if digest_config is not None else DEFAULT_EXPLORATION_SEED
    )
    seed = f"{configured_seed}|{period_ref}"

    capacity = exploration_capacity(total_slots, share)
    ordinary_capacity = total_slots - capacity
    ranked = frozenset(str(view.household) for view in ordinary_ranked)

    pool: list[ScoredRecordView] = []
    excluded: list[ExplorationExclusion] = []
    for view in _unique(candidates):
        reason = _exclusion_reason(view, floor=floor, ranked=ranked)
        if reason is None:
            pool.append(view)
        else:
            excluded.append(ExplorationExclusion(household_ref=str(view.household), reason=reason))

    by_household = {str(view.household): view for view in pool}
    pool_refs = tuple(sorted(by_household))
    if capacity >= len(pool_refs):
        chosen_refs = list(pool_refs)
        reason = ExplorationSelectionReason.whole_pool_admitted
    else:
        # Seeded, total, and independent of the order the pool arrived in: the draw key is
        # a hash of (seed, household), so a rerun of the same digest reproduces the cohort
        # even if upstream returned the households in a different order.
        chosen_refs = sorted(pool_refs, key=lambda ref: (_draw_key(seed, ref), ref))[:capacity]
        chosen_refs.sort()
        reason = ExplorationSelectionReason.seeded_lottery

    selected = tuple(
        ExplorationSelection(household_ref=ref, ordinal=index, reason=reason)
        for index, ref in enumerate(chosen_refs)
    )
    exploration_views = [by_household[ref] for ref in chosen_refs]

    row_labels: list[DigestRowLabelRow] = []
    for section, rows in (
        ("rated_inbound", rated_leads),
        ("net_new", list(ordinary_ranked)),
        ("promising_thin", promising_thin),
    ):
        for ordinal, view in enumerate(rows):
            row_labels.append(
                DigestRowLabelRow(
                    section=section,
                    ordinal=ordinal,
                    household_ref=str(view.household),
                    label=DigestRowLabel.ordinary_ranked,
                )
            )
    for offset, view in enumerate(exploration_views):
        row_labels.append(
            DigestRowLabelRow(
                section="net_new",
                ordinal=len(ordinary_ranked) + offset,
                household_ref=str(view.household),
                label=DigestRowLabel.exploration,
            )
        )

    model_versions = {view.score.model_version for view in ordinary_ranked} | {
        view.score.model_version for view in exploration_views
    }
    model_version = sorted(model_versions)[0] if model_versions else "unscored"

    plan = ExplorationPlan(
        period_ref=period_ref,
        seed=seed,
        model_version=model_version,
        exploration_share=share,
        total_slots=total_slots,
        ordinary_capacity=ordinary_capacity,
        exploration_capacity=capacity,
        pool=pool_refs,
        denominator=len(pool_refs),
        excluded=tuple(sorted(excluded, key=lambda row: (row.household_ref, row.reason.value))),
        selected=selected,
        row_labels=tuple(row_labels),
    )
    return plan, exploration_views


__all__ = [
    "DEFAULT_EXPLORATION_SEED",
    "DEFAULT_EXPLORATION_SHARE",
    "DEFAULT_RANKED_CAPACITY",
    "allocate_exploration",
    "exploration_capacity",
]
