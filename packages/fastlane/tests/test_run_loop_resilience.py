"""Phase 7.1 regressions for fastlane loop resilience and redacted health."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mip_contracts.testing import InMemoryStore
from mip_fastlane import FastlaneService

NOW = datetime(2026, 8, 4, 12, tzinfo=UTC)
SUBJECT_VALUE = "Jane Subject"
STREET_VALUE = "44 Testing Lane"


class StopLoop(Exception):
    pass


class FailOnceStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    def read_anchor_index(self):
        self.reads += 1
        if self.reads == 1:
            raise RuntimeError(f"transient failure for {SUBJECT_VALUE} at {STREET_VALUE}")
        return super().read_anchor_index()


def _service(store: FailOnceStore, sleeper) -> FastlaneService:
    return FastlaneService(
        store=store,
        delivery_factory=lambda: None,
        recipient="operator@example.test",
        alert_gate=lambda _doc: [],
        clock=lambda: NOW,
        sleeper=sleeper,
    )


def test_run_loop_survives_a_store_error_and_continues() -> None:
    store = FailOnceStore()
    sleeps = 0

    def sleeper(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            raise StopLoop

    with pytest.raises(StopLoop):
        _service(store, sleeper).run_loop()

    assert store.reads >= 2
    assert store.fastlane_health().last_heartbeat_at == NOW


def test_store_error_is_reported_through_health() -> None:
    store = FailOnceStore()

    def stop_after_backoff(_seconds: float) -> None:
        raise StopLoop

    with pytest.raises(StopLoop):
        _service(store, stop_after_backoff).run_loop()

    reason = store.fastlane_health().last_sla_breach_reason
    assert reason == "run_loop_error: RuntimeError"
    assert SUBJECT_VALUE not in reason
    assert STREET_VALUE not in reason
