"""Durable retrieval status and GET-only recovery of existing provider runs.

Successful observations become completed only after content is captured and admitted.
Calls without a recoverable run identity can be explicitly abandoned by an operator.
"""

from __future__ import annotations

import contextlib
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Protocol

from mip_contracts.errors import ConfigError
from mip_contracts.ids import RetrievalBatchId, RetrievalCallEventId, RetrievalCallId
from mip_contracts.retrieval import (
    RetrievalCall,
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallStatus,
    RetrievalEventOutcome,
)


class ReconciliationTransport(Protocol):
    """A GET-only provider look-up for one known, durably identified run."""

    def fetch_run(
        self,
        *,
        provider_run_id: str,
        mode: Any,
        tier: Any,
    ) -> Any:
        """Return the provider's current status payload for one existing run."""
        ...


@dataclass(frozen=True)
class RetrievalBatchStatus:
    """The JSON-safe, redacted projection of one durable batch and its calls."""

    batch_id: str
    manifest_checksum: str
    total_calls: int
    completed_calls: int
    failed_calls: int
    computed_cost: str
    provider_reported_cost: str | None
    calls: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReconciliationOutcome:
    """What one GET-only reconciliation observed, and what the ledger now says."""

    call_id: str
    provider_run_id: str | None
    observed: str
    call_status: str
    event_appended: bool
    result_recorded: bool


def _calls_for_batch(store: Any, batch_id: str) -> tuple[RetrievalCall, ...]:
    """List a batch's calls through the store's own public durable surfaces."""
    direct = getattr(store, "batch_calls", None)
    if callable(direct):
        return tuple(direct(RetrievalBatchId(batch_id)))
    raise ConfigError("retrieval status requires a store that can list its batch calls")


def _provider_run_id(events: Any) -> str | None:
    return next((event.provider_run_id for event in events if event.provider_run_id), None)


def _terminal_status_for(
    observed: str,
) -> tuple[RetrievalEventOutcome, RetrievalCallStatus] | None:
    normalized = observed.strip().lower()
    if normalized in {"queued", "running", "cancelling"}:
        return None
    if normalized in {"completed", "succeeded", "success", "finished"}:
        return RetrievalEventOutcome.ok, RetrievalCallStatus.completed
    if normalized in {"cancelled", "canceled"}:
        return RetrievalEventOutcome.cancelled, RetrievalCallStatus.cancelled
    if normalized in {"action_required", "action-required", "requires_action"}:
        return RetrievalEventOutcome.refused, RetrievalCallStatus.failed
    if normalized == "failed":
        return RetrievalEventOutcome.provider_failed, RetrievalCallStatus.failed
    return None


def build_batch_status(store: Any, batch_id: str) -> RetrievalBatchStatus:
    """Project one batch's durable ledger, redacted; read-only."""
    batch = store.batch(RetrievalBatchId(batch_id))
    if batch is None:
        raise ConfigError("retrieval status batch is unknown to the dedicated store")
    calls: list[dict[str, Any]] = []
    for call in sorted(_calls_for_batch(store, batch_id), key=lambda item: str(item.call_id)):
        events = store.call_events(call.call_id)
        terminal = [event for event in events if event.kind is RetrievalCallEventKind.terminal]
        provider_run_id = _provider_run_id(events)
        calls.append(
            {
                "call_id": str(call.call_id),
                "subject_ref": call.subject_ref,
                "repeat_ordinal": call.repeat_ordinal,
                "status": call.status.value,
                "provider_run_id": provider_run_id,
                "terminal_outcome": (
                    terminal[-1].outcome.value if terminal and terminal[-1].outcome else None
                ),
                "reconcilable": (
                    call.status
                    in (RetrievalCallStatus.outcome_unknown, RetrievalCallStatus.reconciled)
                    and provider_run_id is not None
                ),
                "has_result": store.call_result(call.call_id) is not None,
            }
        )
    return RetrievalBatchStatus(
        batch_id=str(batch.batch_id),
        manifest_checksum=batch.manifest_checksum,
        total_calls=batch.total_calls,
        completed_calls=batch.completed_calls,
        failed_calls=batch.failed_calls,
        computed_cost=str(batch.computed_cost),
        provider_reported_cost=(
            str(batch.provider_reported_cost) if batch.provider_reported_cost is not None else None
        ),
        calls=tuple(calls),
    )


def reconcile_batch(
    store: Any,
    batch_id: str,
    *,
    transport: ReconciliationTransport,
    now: Callable[[], datetime],
    recover_completed: Callable[[RetrievalCall, str], bool] | None = None,
) -> tuple[ReconciliationOutcome, ...]:
    """Observe existing runs and recover completed content without another create."""
    outcomes: list[ReconciliationOutcome] = []
    uncertain = store.calls_requiring_reconciliation(RetrievalBatchId(batch_id))
    for call in sorted(uncertain, key=lambda item: str(item.call_id)):
        events = store.call_events(call.call_id)
        provider_run_id = _provider_run_id(events)
        if provider_run_id is None:
            continue
        prior_reconciliation = next(
            (
                event
                for event in events
                if event.kind is RetrievalCallEventKind.reconciliation and event.outcome is not None
            ),
            None,
        )
        if prior_reconciliation is not None:
            # A crashed predecessor left the observation durable.  Finish the
            # terminal recording; a successful observation still needs content GETs.
            finished = _finish_reconciled_call(
                store=store,
                call=call,
                provider_run_id=provider_run_id,
                event_outcome=prior_reconciliation.outcome,
                after=prior_reconciliation.occurred_at,
                recover_completed=recover_completed,
            )
            final = store.call(call.call_id)
            outcomes.append(
                ReconciliationOutcome(
                    call_id=str(call.call_id),
                    provider_run_id=provider_run_id,
                    observed="recovered-durable-observation",
                    call_status=final.status.value if final is not None else call.status.value,
                    event_appended=False,
                    result_recorded=finished,
                )
            )
            continue
        try:
            payload = transport.fetch_run(
                provider_run_id=provider_run_id, mode=call.request.mode, tier=call.request.tier
            )
        except Exception as error:
            outcomes.append(
                ReconciliationOutcome(
                    call_id=str(call.call_id),
                    provider_run_id=provider_run_id,
                    observed=f"transport-error:{type(error).__name__}",
                    call_status=call.status.value,
                    event_appended=False,
                    result_recorded=False,
                )
            )
            continue
        observed_status = str(
            getattr(payload, "status", "") or getattr(payload, "observed", "") or ""
        )
        terminal = _terminal_status_for(observed_status)
        if terminal is None:
            outcomes.append(
                ReconciliationOutcome(
                    call_id=str(call.call_id),
                    provider_run_id=provider_run_id,
                    observed=observed_status or "unrecognized-status",
                    call_status=call.status.value,
                    event_appended=False,
                    result_recorded=False,
                )
            )
            continue
        event_outcome, _terminal_status = terminal
        when = _strictly_after_call_history(store, str(call.call_id), now())
        appended = False
        result_recorded = False
        failure: str | None = None
        try:
            store.append_call_event(
                RetrievalCallEvent(
                    event_id=RetrievalCallEventId(f"event:{call.call_id}:reconciliation"),
                    call_id=RetrievalCallId(call.call_id),
                    kind=RetrievalCallEventKind.reconciliation,
                    occurred_at=when,
                    provider_run_id=provider_run_id,
                    outcome=event_outcome,
                )
            )
            appended = True
            result_recorded = _finish_reconciled_call(
                store=store,
                call=call,
                provider_run_id=provider_run_id,
                event_outcome=event_outcome,
                after=when,
                recover_completed=recover_completed,
            )
        except ValueError as error:
            # The store refused a write (stale clock, lost race).  Surface the
            # refusal instead of silently claiming success.
            failure = "store-refused"
            appended = False
            result_recorded = False
            _ = error
        final = store.call(call.call_id)
        outcomes.append(
            ReconciliationOutcome(
                call_id=str(call.call_id),
                provider_run_id=provider_run_id,
                observed=observed_status if failure is None else failure,
                call_status=final.status.value if final is not None else call.status.value,
                event_appended=appended,
                result_recorded=result_recorded,
            )
        )
    return tuple(outcomes)


def _record_terminal_from_observation(
    *,
    store: Any,
    call_id: str,
    provider_run_id: str,
    event_outcome: RetrievalEventOutcome,
    terminal_status: RetrievalCallStatus,
    after: datetime,
) -> bool:
    """Append the terminal event + result row for one observed terminal state."""
    from mip_contracts.ids import RetrievalResultId
    from mip_contracts.retrieval import RetrievalCallResult, RetrievalUsage

    terminal_at = _after(after)
    store.finish_call(
        RetrievalCallEvent(
            event_id=RetrievalCallEventId(f"event:{call_id}:terminal"),
            call_id=RetrievalCallId(call_id),
            kind=RetrievalCallEventKind.terminal,
            occurred_at=terminal_at,
            provider_run_id=provider_run_id,
            outcome=event_outcome,
        ),
        RetrievalCallResult(
            result_id=RetrievalResultId(f"result-{call_id}"),
            call_id=RetrievalCallId(call_id),
            outcome=terminal_status,
            usage=RetrievalUsage(),
            raw_artifacts=(),
            admitted_artifacts=(),
            provider_run_id=provider_run_id,
            recorded_at=terminal_at,
        ),
    )
    return True


def _finish_reconciled_call(
    *,
    store: Any,
    call: Any,
    provider_run_id: str,
    event_outcome: RetrievalEventOutcome,
    after: datetime,
    recover_completed: Callable[[RetrievalCall, str], bool] | None = None,
) -> bool:
    """Finish a durable observation, fetching content when the provider succeeded."""
    mapped_status = {
        RetrievalEventOutcome.ok: RetrievalCallStatus.completed,
        RetrievalEventOutcome.provider_failed: RetrievalCallStatus.failed,
        RetrievalEventOutcome.refused: RetrievalCallStatus.failed,
        RetrievalEventOutcome.cancelled: RetrievalCallStatus.cancelled,
        RetrievalEventOutcome.outcome_unknown: RetrievalCallStatus.reconciled,
    }[event_outcome]
    if mapped_status is RetrievalCallStatus.completed:
        if recover_completed is None:
            return False
        try:
            return recover_completed(call, provider_run_id)
        except ConfigError:
            # Let the CLI report actionable configuration failures in plain language.
            raise
        except Exception:
            # Capture/result failures leave the durable observation retryable.
            return False
    with contextlib.suppress(ValueError):
        return _record_terminal_from_observation(
            store=store,
            call_id=str(call.call_id),
            provider_run_id=provider_run_id,
            event_outcome=event_outcome,
            terminal_status=mapped_status,
            after=after,
        )
    return False


def _after(instant: datetime) -> datetime:
    """Return a strictly later instant with one microsecond of headroom."""
    return instant + timedelta(microseconds=1)


def _strictly_after_call_history(store: Any, call_id: str, proposed: datetime) -> datetime:
    """Place reconciliation after the ledger even when its event clock ran ahead."""

    events = store.call_events(RetrievalCallId(call_id))
    if not events or proposed > events[-1].occurred_at:
        return proposed
    return _after(events[-1].occurred_at)


__all__ = [
    "abandon_call",
    "ReconciliationOutcome",
    "ReconciliationTransport",
    "RetrievalBatchStatus",
    "build_batch_status",
    "reconcile_batch",
]


def abandon_call(store: Any, call_id: str, *, now: Callable[[], datetime]) -> None:
    """Cancel one irrecoverable dispatch locally; never resend or cancel remotely."""
    from mip_contracts.ids import RetrievalResultId
    from mip_contracts.retrieval import RetrievalCallResult, RetrievalUsage

    call = store.call(RetrievalCallId(call_id))
    if call is None:
        raise ConfigError("retrieval call is unknown")
    events = store.call_events(call.call_id)
    event_id = RetrievalCallEventId(f"event:{call_id}:abandoned:missing-provider-run-id")
    if (
        call.status is RetrievalCallStatus.cancelled
        and any(event.event_id == event_id for event in events)
        and store.call_result(call.call_id) is not None
    ):
        return
    if call.status not in (RetrievalCallStatus.dispatched, RetrievalCallStatus.outcome_unknown):
        raise ConfigError("only an unresolved dispatch without a provider run ID can be abandoned")
    if _provider_run_id(events) is not None or any(
        event.payload_artifact_id and event.payload_artifact_id.startswith(f"create:{call_id}:")
        for event in events
    ):
        raise ConfigError(
            "retrieval call has a recoverable provider identity; resume and reconcile"
        )
    when = _strictly_after_call_history(store, call_id, now())
    store.finish_call(
        RetrievalCallEvent(
            event_id=event_id,
            call_id=call.call_id,
            kind=RetrievalCallEventKind.terminal,
            occurred_at=when,
            outcome=RetrievalEventOutcome.cancelled,
        ),
        RetrievalCallResult(
            result_id=RetrievalResultId(f"result-{call_id}"),
            call_id=call.call_id,
            outcome=RetrievalCallStatus.cancelled,
            usage=RetrievalUsage(),
            recorded_at=when,
        ),
    )
