from __future__ import annotations

import pytest

from mip_orchestrator.evaluation import (
    TRANSITIONS,
    WorkerEvent,
    WorkerState,
    next_worker_state,
)


@pytest.mark.parametrize(
    ("state", "event", "target"),
    tuple((state, event, target) for (state, event), target in TRANSITIONS.items()),
)
def test_every_declared_transition_is_reachable_by_a_scenario(
    state: WorkerState, event: WorkerEvent, target: WorkerState
) -> None:
    """The table is executable: every declared pair has a deterministic next state."""
    assert next_worker_state(state, event) is target


def test_undeclared_transitions_raise() -> None:
    with pytest.raises(ValueError, match="undeclared evaluation-worker transition"):
        next_worker_state(WorkerState.idle, WorkerEvent.job_completed)
