from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mip_contracts.enums import AgeLabel, MonitorRoute, TimeBasis
from mip_contracts.ids import HouseholdId
from mip_contracts.watch import MonitorObservation
from mip_watch.monitor import time_labels


def _observation(*, published_at: datetime | None, time_basis: TimeBasis) -> MonitorObservation:
    return MonitorObservation(
        feed_id="monitor",
        route=MonitorRoute.R4,
        household_id=HouseholdId("household-monitor"),
        url="https://example.test/story",
        source_title="Story",
        text="Text",
        published_at=published_at,
        time_basis=time_basis,
        first_seen_at=datetime(2026, 9, 10, 12, tzinfo=UTC),
    )


def test_time_labels_same_day_within_week_late_and_unknown_from_first_seen() -> None:
    seen = datetime(2026, 9, 10, 12, tzinfo=UTC)
    assert (
        time_labels(
            _observation(
                published_at=seen - timedelta(hours=1), time_basis=TimeBasis.published_stated
            ),
            late_after_days=7,
        )[1]
        is AgeLabel.same_day
    )
    assert (
        time_labels(
            _observation(
                published_at=seen - timedelta(days=2), time_basis=TimeBasis.published_stated
            ),
            late_after_days=7,
        )[1]
        is AgeLabel.within_week
    )
    assert (
        time_labels(
            _observation(
                published_at=seen - timedelta(days=8), time_basis=TimeBasis.published_stated
            ),
            late_after_days=7,
        )[1]
        is AgeLabel.late
    )
    assert time_labels(
        _observation(published_at=None, time_basis=TimeBasis.first_seen_only), late_after_days=7
    ) == (seen, AgeLabel.time_unknown)


def test_occurred_at_is_source_time_when_known_else_first_seen_never_now() -> None:
    module = Path(__file__).parents[1] / "src/mip_watch/monitor.py"
    tree = ast.parse(module.read_text())
    assert not any(
        isinstance(node, ast.Attribute) and node.attr == "now" for node in ast.walk(tree)
    )
