"""Model promotion and rollback primitives for the Phase 8.7 adoption service.

The public production path is :func:`promote_automatically` and
:func:`rollback_automatically`, called by ``AdoptionService`` only after the immutable
candidate, evidence, and decision chain has been verified. The legacy attended helpers
remain available for historical ledger replay tests; the CLI does not call them. Every
production write still carries an exact expected incumbent and the payload it installs.
"""

from __future__ import annotations

from datetime import datetime

from mip_contracts.adoption import AcceptanceDecision, AcceptanceOutcome
from mip_contracts.learning import (
    ActiveModelVersion,
    LearningCandidateVersion,
    ModelPromotionEvent,
    ModelPromotionKind,
    ModelPromotionRefused,
    ModelVersionStore,
    build_model_promotion_event,
    model_payload_checksum,
)

#: Entry points that may never reach promotion. Naming them is the point: "no cadence job
#: may promote a model" is a sentence in the spec, and this is the executable half of it.
FORBIDDEN_CALLER_CONTEXTS: frozenset[str] = frozenset(
    {
        "cli.nightly",
        "cli.weekly",
        "cli.fastlane",
        "cli.evaluation_worker",
        "cadence.nightly",
        "cadence.weekly",
        "cadence.fastlane",
        "scheduler",
    }
)

PROMOTE_CONTEXT = "cli.model.promote"
ROLLBACK_CONTEXT = "cli.model.rollback"
AUTOMATIC_PROMOTE_CONTEXT = "service.adoption.promote"
AUTOMATIC_ROLLBACK_CONTEXT = "service.adoption.rollback"


def _require_attended(caller_context: str, expected: str) -> None:
    if caller_context in FORBIDDEN_CALLER_CONTEXTS:
        raise ModelPromotionRefused(
            f"{caller_context!r} is a cadence path; the legacy helper is an attended operator act"
        )
    if caller_context != expected:
        raise ModelPromotionRefused(
            f"model promotion requires caller context {expected!r}, not {caller_context!r}"
        )


def promote(
    store: ModelVersionStore,
    *,
    candidate: LearningCandidateVersion,
    backtest_before_ref: str,
    backtest_after_ref: str,
    actor: str,
    confirmation: str,
    now: datetime,
    caller_context: str = PROMOTE_CONTEXT,
    shadow_ref: str | None = None,
) -> ModelPromotionEvent:
    """Promote one candidate, naming its evidence and its rollback target."""
    _require_attended(caller_context, PROMOTE_CONTEXT)
    if not (backtest_before_ref and backtest_after_ref):
        raise ModelPromotionRefused("promotion requires a before and an after backtest reference")
    expected = f"promote {candidate.candidate_version_id}"
    if confirmation.strip() != expected:
        raise ModelPromotionRefused(
            f"operator confirmation did not match expected value {expected!r}"
        )
    current: ActiveModelVersion = store.active_model_version()
    if current.version_checksum == candidate.payload_checksum:
        raise ModelPromotionRefused("that version is already live")
    event = build_model_promotion_event(
        sequence=current.sequence + 1,
        kind=ModelPromotionKind.promotion,
        actor=actor,
        confirmation=confirmation.strip(),
        prior_version_checksum=current.version_checksum,
        new_payload=candidate.payload,
        candidate_ref=candidate.content_checksum,
        backtest_before_ref=backtest_before_ref,
        backtest_after_ref=backtest_after_ref,
        shadow_ref=shadow_ref,
        caller_context=PROMOTE_CONTEXT,
        recorded_at=now,
    )
    return store.append_model_promotion(event, expected_current=current.version_checksum)


def rollback(
    store: ModelVersionStore,
    *,
    actor: str,
    confirmation: str,
    now: datetime,
    caller_context: str = ROLLBACK_CONTEXT,
) -> ModelPromotionEvent:
    """Restore the exact version the live one replaced."""
    _require_attended(caller_context, ROLLBACK_CONTEXT)
    events = store.model_promotion_events()
    if not events:
        raise ModelPromotionRefused("nothing has been promoted, so there is nothing to roll back")
    latest = events[-1]
    target_payload = _payload_before(events)
    expected = f"rollback {latest.event_id}"
    if confirmation.strip() != expected:
        raise ModelPromotionRefused(
            f"operator confirmation did not match expected value {expected!r}"
        )
    event = build_model_promotion_event(
        sequence=latest.sequence + 1,
        kind=ModelPromotionKind.rollback,
        actor=actor,
        confirmation=confirmation.strip(),
        prior_version_checksum=latest.new_version_checksum,
        new_payload=target_payload,
        reverts_event_id=latest.event_id,
        caller_context=ROLLBACK_CONTEXT,
        recorded_at=now,
    )
    return store.append_model_promotion(event, expected_current=latest.new_version_checksum)


def promote_automatically(
    store: ModelVersionStore,
    *,
    candidate: LearningCandidateVersion,
    decision: AcceptanceDecision,
    expected_current: str,
    backtest_before_ref: str,
    backtest_after_ref: str,
    actor: str,
    now: datetime,
    shadow_ref: str | None = None,
) -> ModelPromotionEvent:
    """Install a model only from a persisted acceptance decision and expected incumbent."""
    if decision.outcome is not AcceptanceOutcome.promote:
        raise ModelPromotionRefused("automatic promotion requires a promote decision")
    if not (backtest_before_ref and backtest_after_ref):
        raise ModelPromotionRefused("automatic promotion requires immutable comparison references")
    current = store.active_model_version()
    if current.version_checksum != expected_current:
        raise ModelPromotionRefused(
            "the production model version moved: current is "
            f"{current.version_checksum}, not {expected_current}"
        )
    event = build_model_promotion_event(
        sequence=current.sequence + 1,
        kind=ModelPromotionKind.promotion,
        actor=actor,
        confirmation=f"decision:{decision.content_checksum}",
        prior_version_checksum=expected_current,
        new_payload=candidate.payload,
        candidate_ref=candidate.content_checksum,
        backtest_before_ref=backtest_before_ref,
        backtest_after_ref=backtest_after_ref,
        shadow_ref=shadow_ref,
        caller_context=AUTOMATIC_PROMOTE_CONTEXT,
        recorded_at=now,
    )
    return store.append_model_promotion(event, expected_current=expected_current)


def rollback_automatically(
    store: ModelVersionStore,
    *,
    decision: AcceptanceDecision,
    expected_current: str,
    actor: str,
    now: datetime,
) -> ModelPromotionEvent:
    """Restore the exact payload preceding the affected decision's live promotion."""
    events = store.model_promotion_events()
    if not events or events[-1].new_version_checksum != expected_current:
        raise ModelPromotionRefused("the affected model version is no longer live")
    latest = events[-1]
    expected_confirmation = f"decision:{decision.content_checksum}"
    if latest.confirmation != expected_confirmation:
        raise ModelPromotionRefused("the live model was not installed by the supplied decision")
    event = build_model_promotion_event(
        sequence=latest.sequence + 1,
        kind=ModelPromotionKind.rollback,
        actor=actor,
        confirmation=expected_confirmation,
        prior_version_checksum=latest.new_version_checksum,
        new_payload=_payload_before(events),
        reverts_event_id=latest.event_id,
        caller_context=AUTOMATIC_ROLLBACK_CONTEXT,
        recorded_at=now,
    )
    return store.append_model_promotion(event, expected_current=expected_current)


def _payload_before(events: tuple[ModelPromotionEvent, ...]):
    """The payload the latest event replaced, by checksum rather than by re-derivation."""
    from mip_contracts.learning import PRODUCTION_HEURISTIC_PAYLOAD

    latest = events[-1]
    for event in reversed(events[:-1]):
        if model_payload_checksum(event.new_payload) == latest.prior_version_checksum:
            return event.new_payload
    return PRODUCTION_HEURISTIC_PAYLOAD


__all__ = [
    "AUTOMATIC_PROMOTE_CONTEXT",
    "AUTOMATIC_ROLLBACK_CONTEXT",
    "FORBIDDEN_CALLER_CONTEXTS",
    "PROMOTE_CONTEXT",
    "ROLLBACK_CONTEXT",
    "promote",
    "promote_automatically",
    "rollback",
    "rollback_automatically",
]
