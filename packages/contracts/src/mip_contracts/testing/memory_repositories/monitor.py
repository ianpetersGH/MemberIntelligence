"""In-memory current-provider monitor cycle and schedule repository."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from mip_contracts.timeutil import require_aware
from mip_contracts.watch import (
    MonitorCycleReceipt,
    MonitorSubjectResultCheckpoint,
    MonitorSubjectSchedule,
)

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


class MonitorRepo(_InMemoryBase):
    """Mirror the durable cycle-completion and due-schedule rules."""

    def _monitor_state(self) -> None:
        if hasattr(self, "_monitor_cycles"):
            return
        self._monitor_cycles: dict[str, MonitorCycleReceipt] = {}
        self._monitor_schedules: dict[tuple[str, str], MonitorSubjectSchedule] = {}
        self._monitor_subject_results: dict[tuple[str, str], MonitorSubjectResultCheckpoint] = {}

    def record_monitor_cycle(
        self, receipt: MonitorCycleReceipt, *, actor: str = "watch"
    ) -> MonitorCycleReceipt:
        if receipt.completed_at is not None:
            raise ValueError("record_monitor_cycle requires an incomplete receipt")
        self._monitor_state()
        existing = self._monitor_cycles.get(receipt.cycle_id)
        if existing is not None:
            return existing
        self._monitor_cycles[receipt.cycle_id] = receipt
        self._record_audit(actor, "record", "monitor_cycle", receipt.cycle_id)
        return receipt

    def complete_monitor_cycle(
        self, receipt: MonitorCycleReceipt, *, actor: str = "watch"
    ) -> MonitorCycleReceipt:
        if receipt.completed_at is None:
            raise ValueError("complete_monitor_cycle requires a completed receipt")
        self._monitor_state()
        current = self._monitor_cycles.get(receipt.cycle_id)
        if current is None or current.completed_at is not None:
            raise ValueError("monitor cycle is already complete or does not exist")
        completed = current.model_copy(
            update={
                "completed_at": receipt.completed_at,
                "subjects_probed": receipt.subjects_probed,
                "probes_failed": receipt.probes_failed,
                "observations": receipt.observations,
                "raw_hits_new": receipt.raw_hits_new,
                "raw_hits_duplicate": receipt.raw_hits_duplicate,
                "repeats": receipt.repeats,
                "refused_subject_binding": receipt.refused_subject_binding,
                "unmatched": receipt.unmatched,
                "events_ordinary": receipt.events_ordinary,
                "events_urgent": receipt.events_urgent,
                "cost": receipt.cost,
                "failure_classes": receipt.failure_classes,
                "outage": receipt.outage,
                "run_ids": receipt.run_ids,
            }
        )
        self._monitor_cycles[receipt.cycle_id] = completed
        self._record_audit(actor, "complete", "monitor_cycle", receipt.cycle_id)
        return completed

    def monitor_cycles(self, limit: int) -> tuple[MonitorCycleReceipt, ...]:
        if limit < 0:
            raise ValueError("monitor cycle limit must be non-negative")
        self._monitor_state()
        return tuple(
            sorted(
                self._monitor_cycles.values(),
                key=lambda item: (item.started_at, item.cycle_id),
                reverse=True,
            )[:limit]
        )

    def checkpoint_monitor_subject(
        self,
        checkpoint: MonitorSubjectResultCheckpoint,
        schedule: MonitorSubjectSchedule,
        *,
        actor: str = "watch",
    ) -> MonitorSubjectResultCheckpoint:
        self._monitor_state()
        cycle = self._monitor_cycles.get(checkpoint.cycle_id)
        if cycle is None or cycle.completed_at is not None:
            raise ValueError("monitor subject checkpoint requires an incomplete cycle")
        if cycle.feed_id != checkpoint.feed_id:
            raise ValueError("monitor subject checkpoint feed must match its cycle")
        if schedule.household_id not in self.households:
            raise ValueError("monitor schedule household must exist")
        if (
            checkpoint.feed_id != schedule.feed_id
            or checkpoint.household_id != schedule.household_id
            or checkpoint.cycle_id != schedule.last_cycle_id
        ):
            raise ValueError("monitor subject checkpoint must match its schedule")
        result_key = (checkpoint.cycle_id, str(checkpoint.household_id))
        existing = self._monitor_subject_results.get(result_key)
        if existing is not None:
            if existing != checkpoint:
                raise ValueError("monitor subject checkpoint is immutable")
            return existing
        self._monitor_subject_results[result_key] = checkpoint
        schedule_key = (schedule.feed_id, str(schedule.household_id))
        self._monitor_schedules[schedule_key] = schedule
        self._record_audit(actor, "checkpoint", "monitor_subject_result", checkpoint.cycle_id)
        return checkpoint

    def monitor_subject_results(self, cycle_id: str) -> tuple[MonitorSubjectResultCheckpoint, ...]:
        self._monitor_state()
        return tuple(
            sorted(
                (
                    row
                    for (stored_cycle, _household), row in self._monitor_subject_results.items()
                    if stored_cycle == cycle_id
                ),
                key=lambda item: str(item.household_id),
            )
        )

    def upsert_monitor_schedule(
        self, schedule: MonitorSubjectSchedule, *, actor: str = "watch"
    ) -> MonitorSubjectSchedule:
        self._monitor_state()
        if schedule.household_id not in self.households:
            raise ValueError("monitor schedule household must exist")
        key = (schedule.feed_id, str(schedule.household_id))
        self._monitor_schedules[key] = schedule
        self._record_audit(actor, "upsert", "monitor_subject_schedule", str(schedule.household_id))
        return schedule

    def monitor_schedule(self, feed_id: str) -> tuple[MonitorSubjectSchedule, ...]:
        self._monitor_state()
        return tuple(
            sorted(
                (row for row in self._monitor_schedules.values() if row.feed_id == feed_id),
                key=lambda item: (item.next_due_at, str(item.household_id)),
            )
        )

    def monitor_due(
        self, feed_id: str, now: datetime, limit: int
    ) -> tuple[MonitorSubjectSchedule, ...]:
        if limit < 0:
            raise ValueError("monitor due limit must be non-negative")
        require_aware(now)
        return tuple(
            row
            for row in self.monitor_schedule(feed_id)
            if row.next_due_at <= now and (row.backoff_until is None or row.backoff_until <= now)
        )[:limit]
