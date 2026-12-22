from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.enums import MonitorRoute, TimeBasis
from mip_contracts.ids import HouseholdId
from mip_contracts.watch import MonitorObservation
from mip_watch.monitor import to_raw_hit


def test_url_scheme_and_trailing_slash_variants_collapse() -> None:
    common = {
        "feed_id": "monitor",
        "household_id": HouseholdId("household-monitor"),
        "source_title": "Appointment",
        "text": "Casey was appointed.",
        "time_basis": TimeBasis.first_seen_only,
        "first_seen_at": datetime(2026, 9, 10, tzinfo=UTC),
    }
    r4 = MonitorObservation(route=MonitorRoute.R4, url="HTTPS://EXAMPLE.TEST:443/story/", **common)
    retrieval = MonitorObservation(
        route=MonitorRoute.RETRIEVAL, url="https://example.test/story", **common
    )

    assert to_raw_hit(r4).dedupe_hash == to_raw_hit(retrieval).dedupe_hash
    assert to_raw_hit(r4).feed_id == "monitor"
