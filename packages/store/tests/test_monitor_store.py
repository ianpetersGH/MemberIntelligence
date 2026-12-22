"""Postgres acceptance for the current-provider monitor persistence surface."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from mip_contracts.enums import MonitorRoute
from mip_contracts.ids import HouseholdId, RunId
from mip_contracts.testing.conformance.store import (
    check_monitor_cycle_receipts_and_schedule_round_trip,
    check_monitor_subject_ingestion_is_atomic,
)
from mip_contracts.watch import MonitorCycleReceipt


@pytest.mark.postgres
def test_monitor_cycle_and_schedule_round_trip_postgres(pg_store) -> None:
    """Production repository reaches the completion guard and due-query predicate."""
    check_monitor_cycle_receipts_and_schedule_round_trip(lambda: pg_store)


@pytest.mark.postgres
def test_monitor_subject_ingestion_transaction_is_atomic_postgres(pg_store) -> None:
    """The production repository rolls back every monitor crash window as one unit."""
    check_monitor_subject_ingestion_is_atomic(lambda: pg_store)


@pytest.mark.postgres
def test_monitor_subject_checkpoint_survives_sigkill(pg_store, dsn: str) -> None:
    """A committed subject result and its schedule survive an actual process death."""

    household = HouseholdId("hh-monitor-sigkill")
    pg_store.create_household(household, "Monitor SIGKILL")
    started = datetime(2026, 9, 10, 9, tzinfo=UTC)
    cycle = MonitorCycleReceipt(
        cycle_id="monitor-cycle-sigkill",
        feed_id="current-provider-monitor",
        route=MonitorRoute.R4,
        policy_version="incumbent-2026-09",
        capability_state="active",
        started_at=started,
        subjects_due=1,
        subjects_probed=0,
        probes_failed=0,
        observations=0,
        raw_hits_new=0,
        raw_hits_duplicate=0,
        repeats=0,
        refused_subject_binding=0,
        unmatched=0,
        events_ordinary=0,
        events_urgent=0,
    )
    pg_store.record_monitor_cycle(cycle)
    script = r"""
import os, signal, sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from mip_contracts.ids import HouseholdId, RunId
from mip_contracts.watch import MonitorSubjectResultCheckpoint, MonitorSubjectSchedule
from mip_store import PostgresStore

store = PostgresStore.connect(sys.argv[1], migrate=False)
completed = datetime(2026, 9, 10, 9, 1, tzinfo=UTC)
household = HouseholdId("hh-monitor-sigkill")
store.checkpoint_monitor_subject(
    MonitorSubjectResultCheckpoint(
        cycle_id="monitor-cycle-sigkill",
        feed_id="current-provider-monitor",
        household_id=household,
        completed_at=completed,
        probe_succeeded=True,
        observations=1,
        raw_hits_new=1,
        raw_hits_duplicate=0,
        repeats=0,
        refused_subject_binding=0,
        unmatched=0,
        events_ordinary=1,
        events_urgent=0,
        cost=Decimal("0.125000"),
        run_ids=(RunId("run-monitor-sigkill"),),
    ),
    MonitorSubjectSchedule(
        feed_id="current-provider-monitor",
        household_id=household,
        last_probe_at=completed,
        next_due_at=completed + timedelta(days=14),
        consecutive_failures=0,
        last_cycle_id="monitor-cycle-sigkill",
        eligibility="eligible",
        updated_at=completed,
    ),
)
os.kill(os.getpid(), signal.SIGKILL)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, dsn],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "MIP_PG_DSN": dsn},
    )
    stdout, stderr = process.communicate(timeout=20)
    assert process.returncode == -signal.SIGKILL, (process.returncode, stdout, stderr)

    restored = pg_store.monitor_subject_results(cycle.cycle_id)
    assert len(restored) == 1
    assert restored[0].observations == 1
    assert restored[0].cost == Decimal("0.125000")
    assert restored[0].run_ids == (RunId("run-monitor-sigkill"),)
    assert pg_store.monitor_schedule(cycle.feed_id)[0].last_cycle_id == cycle.cycle_id
