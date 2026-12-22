"""Durable current-provider monitor cycle and schedule repository."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mip_contracts.timeutil import require_aware
from mip_contracts.watch import (
    MonitorCycleReceipt,
    MonitorSubjectResultCheckpoint,
    MonitorSubjectSchedule,
)

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _cycle_from_row(row: dict[str, Any]) -> MonitorCycleReceipt:
    return MonitorCycleReceipt.model_validate(row)


def _schedule_from_row(row: dict[str, Any]) -> MonitorSubjectSchedule:
    return MonitorSubjectSchedule.model_validate(row)


def _subject_result_from_row(row: dict[str, Any]) -> MonitorSubjectResultCheckpoint:
    return MonitorSubjectResultCheckpoint.model_validate(row)


class MonitorRepo(_PostgresBase):
    """Monitor persistence with a one-way cycle completion transition."""

    def record_monitor_cycle(
        self, receipt: MonitorCycleReceipt, *, actor: str = "watch"
    ) -> MonitorCycleReceipt:
        if receipt.completed_at is not None:
            raise ValueError("record_monitor_cycle requires an incomplete receipt")
        with self._write(actor):
            row = self._fetchone(
                """INSERT INTO public.monitor_cycle (
                       cycle_id, feed_id, route, policy_version, capability_state, started_at,
                       subjects_due, subjects_probed, probes_failed, observations, raw_hits_new,
                       raw_hits_duplicate, repeats, refused_subject_binding, unmatched,
                       events_ordinary, events_urgent, cost, failure_classes, outage, run_ids)
                   VALUES (
                       %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                       %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (cycle_id) DO NOTHING
                   RETURNING *""",
                (
                    receipt.cycle_id,
                    receipt.feed_id,
                    receipt.route.value,
                    receipt.policy_version,
                    receipt.capability_state,
                    receipt.started_at,
                    receipt.subjects_due,
                    receipt.subjects_probed,
                    receipt.probes_failed,
                    receipt.observations,
                    receipt.raw_hits_new,
                    receipt.raw_hits_duplicate,
                    receipt.repeats,
                    receipt.refused_subject_binding,
                    receipt.unmatched,
                    receipt.events_ordinary,
                    receipt.events_urgent,
                    receipt.cost,
                    Jsonb(receipt.failure_classes),
                    receipt.outage,
                    Jsonb([str(run_id) for run_id in receipt.run_ids]),
                ),
            )
            if row is None:
                row = self._fetchone(
                    "SELECT * FROM public.monitor_cycle WHERE cycle_id = %s", (receipt.cycle_id,)
                )
                assert row is not None
        return _cycle_from_row(row)

    def complete_monitor_cycle(
        self, receipt: MonitorCycleReceipt, *, actor: str = "watch"
    ) -> MonitorCycleReceipt:
        if receipt.completed_at is None:
            raise ValueError("complete_monitor_cycle requires a completed receipt")
        with self._write(actor):
            row = self._fetchone(
                """UPDATE public.monitor_cycle
                      SET completed_at=%s, subjects_probed=%s, probes_failed=%s,
                          observations=%s, raw_hits_new=%s, raw_hits_duplicate=%s,
                          repeats=%s, refused_subject_binding=%s, unmatched=%s,
                          events_ordinary=%s, events_urgent=%s, cost=%s,
                          failure_classes=%s, outage=%s, run_ids=%s
                    WHERE cycle_id=%s AND completed_at IS NULL
                  RETURNING *""",
                (
                    receipt.completed_at,
                    receipt.subjects_probed,
                    receipt.probes_failed,
                    receipt.observations,
                    receipt.raw_hits_new,
                    receipt.raw_hits_duplicate,
                    receipt.repeats,
                    receipt.refused_subject_binding,
                    receipt.unmatched,
                    receipt.events_ordinary,
                    receipt.events_urgent,
                    receipt.cost,
                    Jsonb(receipt.failure_classes),
                    receipt.outage,
                    Jsonb([str(run_id) for run_id in receipt.run_ids]),
                    receipt.cycle_id,
                ),
            )
        if row is None:
            raise ValueError("monitor cycle is already complete or does not exist")
        return _cycle_from_row(row)

    def monitor_cycles(self, limit: int) -> tuple[MonitorCycleReceipt, ...]:
        if limit < 0:
            raise ValueError("monitor cycle limit must be non-negative")
        return tuple(
            _cycle_from_row(row)
            for row in self._fetchall(
                """SELECT * FROM public.monitor_cycle
                    ORDER BY started_at DESC, cycle_id DESC LIMIT %s""",
                (limit,),
            )
        )

    def checkpoint_monitor_subject(
        self,
        checkpoint: MonitorSubjectResultCheckpoint,
        schedule: MonitorSubjectSchedule,
        *,
        actor: str = "watch",
    ) -> MonitorSubjectResultCheckpoint:
        if (
            checkpoint.feed_id != schedule.feed_id
            or checkpoint.household_id != schedule.household_id
            or checkpoint.cycle_id != schedule.last_cycle_id
        ):
            raise ValueError("monitor subject checkpoint must match its schedule")
        with self._write(actor):
            cycle = self._fetchone(
                "SELECT feed_id, completed_at FROM public.monitor_cycle WHERE cycle_id=%s",
                (checkpoint.cycle_id,),
            )
            if cycle is None or cycle["completed_at"] is not None:
                raise ValueError("monitor subject checkpoint requires an incomplete cycle")
            if cycle["feed_id"] != checkpoint.feed_id:
                raise ValueError("monitor subject checkpoint feed must match its cycle")
            row = self._fetchone(
                """INSERT INTO public.monitor_subject_result (
                       cycle_id, feed_id, household_id, completed_at, probe_succeeded,
                       observations, raw_hits_new, raw_hits_duplicate, repeats,
                       refused_subject_binding, unmatched, events_ordinary, events_urgent,
                       cost, failure_class, run_ids)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                           %s, %s, %s)
                   ON CONFLICT (cycle_id, household_id) DO NOTHING
                   RETURNING *""",
                (
                    checkpoint.cycle_id,
                    checkpoint.feed_id,
                    str(checkpoint.household_id),
                    checkpoint.completed_at,
                    checkpoint.probe_succeeded,
                    checkpoint.observations,
                    checkpoint.raw_hits_new,
                    checkpoint.raw_hits_duplicate,
                    checkpoint.repeats,
                    checkpoint.refused_subject_binding,
                    checkpoint.unmatched,
                    checkpoint.events_ordinary,
                    checkpoint.events_urgent,
                    checkpoint.cost,
                    checkpoint.failure_class,
                    Jsonb([str(run_id) for run_id in checkpoint.run_ids]),
                ),
            )
            if row is None:
                row = self._fetchone(
                    """SELECT * FROM public.monitor_subject_result
                        WHERE cycle_id=%s AND household_id=%s""",
                    (checkpoint.cycle_id, str(checkpoint.household_id)),
                )
                assert row is not None
                existing = _subject_result_from_row(row)
                if existing != checkpoint:
                    raise ValueError("monitor subject checkpoint is immutable")
                return existing
            self._fetchone(
                """INSERT INTO public.monitor_subject_schedule (
                       feed_id, household_id, last_probe_at, next_due_at, consecutive_failures,
                       backoff_until, last_cycle_id, eligibility, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (feed_id, household_id) DO UPDATE SET
                       last_probe_at=EXCLUDED.last_probe_at, next_due_at=EXCLUDED.next_due_at,
                       consecutive_failures=EXCLUDED.consecutive_failures,
                       backoff_until=EXCLUDED.backoff_until,
                       last_cycle_id=EXCLUDED.last_cycle_id, eligibility=EXCLUDED.eligibility,
                       updated_at=EXCLUDED.updated_at
                   RETURNING *""",
                (
                    schedule.feed_id,
                    str(schedule.household_id),
                    schedule.last_probe_at,
                    schedule.next_due_at,
                    schedule.consecutive_failures,
                    schedule.backoff_until,
                    schedule.last_cycle_id,
                    schedule.eligibility,
                    schedule.updated_at,
                ),
            )
        return _subject_result_from_row(row)

    def monitor_subject_results(self, cycle_id: str) -> tuple[MonitorSubjectResultCheckpoint, ...]:
        return tuple(
            _subject_result_from_row(row)
            for row in self._fetchall(
                """SELECT * FROM public.monitor_subject_result
                    WHERE cycle_id=%s ORDER BY household_id""",
                (cycle_id,),
            )
        )

    def upsert_monitor_schedule(
        self, schedule: MonitorSubjectSchedule, *, actor: str = "watch"
    ) -> MonitorSubjectSchedule:
        with self._write(actor):
            row = self._fetchone(
                """INSERT INTO public.monitor_subject_schedule (
                       feed_id, household_id, last_probe_at, next_due_at, consecutive_failures,
                       backoff_until, last_cycle_id, eligibility, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (feed_id, household_id) DO UPDATE SET
                       last_probe_at=EXCLUDED.last_probe_at, next_due_at=EXCLUDED.next_due_at,
                       consecutive_failures=EXCLUDED.consecutive_failures,
                       backoff_until=EXCLUDED.backoff_until,
                       last_cycle_id=EXCLUDED.last_cycle_id, eligibility=EXCLUDED.eligibility,
                       updated_at=EXCLUDED.updated_at
                   RETURNING *""",
                (
                    schedule.feed_id,
                    str(schedule.household_id),
                    schedule.last_probe_at,
                    schedule.next_due_at,
                    schedule.consecutive_failures,
                    schedule.backoff_until,
                    schedule.last_cycle_id,
                    schedule.eligibility,
                    schedule.updated_at,
                ),
            )
            assert row is not None
        return _schedule_from_row(row)

    def monitor_schedule(self, feed_id: str) -> tuple[MonitorSubjectSchedule, ...]:
        return tuple(
            _schedule_from_row(row)
            for row in self._fetchall(
                """SELECT * FROM public.monitor_subject_schedule
                    WHERE feed_id=%s ORDER BY next_due_at, household_id""",
                (feed_id,),
            )
        )

    def monitor_due(
        self, feed_id: str, now: datetime, limit: int
    ) -> tuple[MonitorSubjectSchedule, ...]:
        if limit < 0:
            raise ValueError("monitor due limit must be non-negative")
        require_aware(now)
        return tuple(
            _schedule_from_row(row)
            for row in self._fetchall(
                """SELECT * FROM public.monitor_subject_schedule
                    WHERE feed_id=%s AND next_due_at <= %s
                      AND (backoff_until IS NULL OR backoff_until <= %s)
                    ORDER BY next_due_at, household_id LIMIT %s""",
                (feed_id, now, now, limit),
            )
        )
