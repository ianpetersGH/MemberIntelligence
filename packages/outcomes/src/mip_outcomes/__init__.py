"""Feedback, Rate, immutable CRM interpretations, folios, and bounded output dials."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mip_contracts.config import AppConfig
from mip_contracts.enums import DialName, Disposition, RenderStatus
from mip_contracts.errors import NotInMVP
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.outcomes import Correction, RejectionGroup

_ARRIVES = "a read-only CRM adapter (post-MVP on-ramp #3)"

DIAL_DEFAULTS: dict[DialName, float | bool] = {
    # ASSUMPTION(Phase 4.6): the mandated digest.py read site makes this a 0..1
    # completeness threshold, rather than the 0..100 fit score used before dials were real.
    DialName.surfacing_bar: 0.20,
    DialName.crm_completeness_established: False,
}

THIN_OUTPUT_RESPONSE = "lower_the_surfacing_bar"


def sync_outcomes(
    *,
    engine: Any | None = None,
    cutoff: datetime | None = None,
    interpreted_at: datetime | None = None,
) -> Any:
    """Run the source-neutral Phase 8.5 path; only an absent live adapter remains disabled."""

    if engine is None:
        raise NotInMVP("outcomes.live_sync", _ARRIVES)
    cutoff = cutoff or datetime.now(tz=UTC)
    return engine.sync(cutoff=cutoff, interpreted_at=interpreted_at or cutoff)


def subscribed_households(store: Any) -> list[HouseholdId]:
    """Every household that has actually appeared in a delivered artefact (F7.1)."""
    return list(store.subscribed_households())


def apply_correction(correction: Correction, *, store: Any) -> str:
    """Apply one weekly-touch-base disposition and append its outreach audit (F7.8)."""
    with store.transaction():
        # Resolve the render first for every disposition so outreach cannot name a phantom.
        doc = store.render_doc(correction.render_id)
        if correction.disposition is Disposition.corrected:
            if correction.claim_ref is None:
                raise ValueError("a corrected disposition requires --claim")
            claim = _claim(store, correction.claim_ref)
            if claim is None or claim.mapped_slot is None:
                raise ValueError(f"claim {correction.claim_ref} is not mapped to a slot")
            run = store.get_run(claim.run_id)
            if run is None:
                raise ValueError(f"claim {correction.claim_ref} has no persisted research run")
            if doc.household is not None and doc.household != run.household_id:
                raise ValueError("claim and render belong to different households")
            snapshot = store.snapshot(run.household_id)
            slot = next(
                (item for item in snapshot.slots if item.slot_name == claim.mapped_slot), None
            )
            if slot is None or slot.fact_ref is None:
                raise ValueError(f"claim {correction.claim_ref} no longer backs a live slot")
            fact = next((item for item in snapshot.facts if item.fact_id == slot.fact_ref), None)
            # ASSUMPTION(Phase 4.6): a stale correction must not vacate a newer fact that
            # superseded the named claim. Require the live fact to come from the claim's run.
            if fact is None or fact.research_run_id != claim.run_id:
                raise ValueError(f"claim {correction.claim_ref} no longer backs a live slot")
            reason = correction.note.strip() or f"operator corrected claim {correction.claim_ref}"
            store.correct(run.household_id, claim.mapped_slot, reason=reason)
        elif correction.disposition in {Disposition.actioned, Disposition.dismissed}:
            store.transition(
                correction.render_id,
                RenderStatus(correction.disposition.value),
                "outcomes",
            )
        return str(store.record_outreach(correction))


def _claim(store: Any, claim_ref: Any) -> Any:
    getter = getattr(store, "get_claim", None)
    if callable(getter):
        return getter(claim_ref)
    for run in getattr(store, "research_runs", {}).values():
        for claim in run.claims:
            if claim.claim_id == claim_ref:
                return claim
    return None


def check_thresholds(*, store: Any, config: AppConfig) -> Any:
    """Lower surfacing_bar one notch after a full thin window; never raise it (F8.7)."""
    settings = config.outcomes
    counts = store.recent_digest_ranked_row_counts(settings.thin_weeks_window)
    current_row = store.get(DialName.surfacing_bar.value)
    current = float(
        current_row.value
        if current_row is not None
        else config.dials.defaults[DialName.surfacing_bar]
    )
    # ASSUMPTION(Phase 4.6): "sustained" requires a complete window; every digest in it
    # must be thin, so one healthy week prevents an automatic dial movement.
    if len(counts) < settings.thin_weeks_window:
        return current_row
    if any(count >= settings.thin_row_floor for count in counts):
        return current_row
    lowered = max(settings.surfacing_bar_min, current - settings.surfacing_bar_notch)
    if lowered >= current:
        return current_row
    reason = (
        f"thin digest output: {sum(counts)} ranked rows across {len(counts)} weeks; "
        f"lowered {current:.3f} to {lowered:.3f} (F8.7)"
    )
    store.set(DialName.surfacing_bar.value, lowered, reason)
    return store.get(DialName.surfacing_bar.value)


def rejection_report(*, store: Any, since: datetime | None = None) -> list[RejectionGroup]:
    grouped: dict[str, list[str]] = {}
    for record in store.rejection_records(since):
        grouped.setdefault(record.reason, []).append(f"{record.depth}:{record.ref}")
    return [
        RejectionGroup(reason=reason, count=len(refs), refs=sorted(refs))
        for reason, refs in sorted(grouped.items())
    ]


def trigger_pretour(household: HouseholdId) -> RenderId | None:
    """The pre-tour trigger needs a CRM tour state to observe (F6.2); there is none yet."""
    return None


__all__ = [
    "DIAL_DEFAULTS",
    "THIN_OUTPUT_RESPONSE",
    "apply_correction",
    "check_thresholds",
    "rejection_report",
    "subscribed_households",
    "sync_outcomes",
    "trigger_pretour",
]

from .phase85 import (  # noqa: E402
    RateOutcomeEngine,
    automatic_pretour_request,
    build_safety_reader,
    link_pretour_render,
    manual_pretour_request,
)

__all__ += [
    "RateOutcomeEngine",
    "automatic_pretour_request",
    "build_safety_reader",
    "link_pretour_render",
    "manual_pretour_request",
]
