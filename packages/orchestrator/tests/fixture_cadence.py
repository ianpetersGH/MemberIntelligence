"""Process-safe cadence doubles, selected explicitly by test config."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from mip_contracts.enums import RenderKind, RenderStatus, StageStatus, TaskKind
from mip_contracts.ids import HouseholdId, ModelRef, Money
from mip_contracts.llm import CallLogEntry
from mip_contracts.render import RenderDoc
from mip_contracts.stages import StageResult


def no_queue(store):  # noqa: ANN001, ANN201 - configured duck-typed fixture
    del store
    return []


def killed_test_queue(store):  # noqa: ANN001, ANN201 - configured duck-typed fixture
    return (
        [HouseholdId("hh-cadence-kill")]
        if store.snapshot(HouseholdId("hh-cadence-kill")).people
        else []
    )


def render_digest(period, *, store, **kwargs):  # noqa: ANN001, ANN201
    del kwargs
    title = f"Member Intelligence Digest — {period.start.isoformat()} to {period.end.isoformat()}"
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest, title=title))
    store.transition(render_id, RenderStatus.review_pending, "fixture-gate")
    store.transition(render_id, RenderStatus.review_passed, "fixture-gate")
    store.transition(render_id, RenderStatus.delivered, "fixture-delivery")
    return SimpleNamespace(passed=True, reasons=(), render_id=render_id, path=Path("digest.md"))


def kill_once_then_render(period, *, store, **kwargs):  # noqa: ANN001, ANN201
    marker = store.get("fixture-cadence-killed")
    if marker is None:
        store.set("fixture-cadence-killed", True, "configured test kill after ladder")
        os._exit(86)
    return render_digest(period, store=store, **kwargs)


def check_thresholds(*, store, config):  # noqa: ANN001, ANN201
    del store, config
    return None


def run_sweep(rotation, **kwargs):  # noqa: ANN001, ANN201
    del kwargs
    return list(rotation)


def metered_research(ctx):  # noqa: ANN001, ANN201
    store = ctx.config.settings["store"]
    store.record_call(
        CallLogEntry(
            task=TaskKind.research_r2,
            model=ModelRef("fixture/cadence-research-spend"),
            gateway="fixture",
            tokens_in=100,
            tokens_out=10,
            cost=Decimal("1.25"),
            duration_ms=1,
            at=datetime.now(tz=UTC),
        )
    )
    return StageResult(status=StageStatus.advanced, cost=Money("1.25"))


__all__ = [
    "check_thresholds",
    "kill_once_then_render",
    "killed_test_queue",
    "metered_research",
    "no_queue",
    "render_digest",
    "run_sweep",
]
