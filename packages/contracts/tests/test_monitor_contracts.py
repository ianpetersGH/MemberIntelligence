from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from mip_contracts.config import WatchFeedConfig, mvp_config
from mip_contracts.enums import AgeLabel, DevelopmentClass, MonitorRoute, TimeBasis
from mip_contracts.research import ResearchSeed
from mip_contracts.watch import (
    MONITOR_EVIDENCE_KEYS,
    MONITOR_URL_SCHEME,
    MonitorCycleReceipt,
    MonitorObservation,
    MonitorProbeFailure,
    MonitorSubject,
)


def _subject() -> MonitorSubject:
    return MonitorSubject(
        household_id="household-1",
        person_id="person-1",
        profile_id="profile-1",
        seed=ResearchSeed("Casey", None, "Alderbrook", "adult", None, ()),
        anchor_kinds=(),
    )


def _receipt(**overrides: object) -> MonitorCycleReceipt:
    values: dict[str, object] = {
        "cycle_id": "cycle-1",
        "feed_id": "current-provider-monitor",
        "route": MonitorRoute.R4,
        "policy_version": "incumbent-2026-09",
        "started_at": datetime(2026, 9, 10, tzinfo=UTC),
        "capability_state": "pending",
        "subjects_due": 1,
        "subjects_probed": 1,
        "probes_failed": 0,
        "observations": 2,
        "raw_hits_new": 1,
        "raw_hits_duplicate": 1,
        "repeats": 0,
        "refused_subject_binding": 0,
        "unmatched": 0,
        "events_ordinary": 1,
        "events_urgent": 0,
        "cost": Decimal("0.75"),
    }
    values.update(overrides)
    return MonitorCycleReceipt(**values)


def test_monitor_enums_are_closed_vocabularies() -> None:
    assert {item.value for item in TimeBasis} == {
        "published_stated",
        "source_dated_day",
        "first_seen_only",
    }
    assert {item.value for item in AgeLabel} == {
        "same_day",
        "within_week",
        "late",
        "time_unknown",
    }
    assert {item.value for item in DevelopmentClass} == {"ordinary", "urgent"}
    assert {item.value for item in MonitorRoute} == {"R4", "RETRIEVAL", "R4_THEN_RETRIEVAL"}
    assert MONITOR_URL_SCHEME == "monitor"
    assert {
        "published_at",
        "first_seen_at",
        "time_basis",
        "age_label",
        "development_class",
        "route",
        "run_id",
        "source_title",
        "source_url",
        "source_date",
    } == MONITOR_EVIDENCE_KEYS


def test_monitor_feed_config_requires_a_known_route() -> None:
    with pytest.raises(ValidationError, match="known MonitorRoute"):
        WatchFeedConfig(
            feed_id="current-provider-monitor",
            url="monitor:UNKNOWN",
            poller_entrypoint="mip_watch.monitor:build_probe",
        )

    with pytest.raises(ValidationError, match="MonitorProbe-producing factory"):
        WatchFeedConfig(feed_id="current-provider-monitor", url="monitor:R4")

    config = mvp_config(
        watch={
            "feeds": [
                {
                    "feed_id": "current-provider-monitor",
                    "url": "monitor:r4",
                    "poller_entrypoint": "mip_watch.monitor:build_probe",
                }
            ]
        }
    )
    assert config.watch.feeds[0].url == "monitor:r4"
    assert config.watch.monitor.max_subjects_per_cycle == 20
    assert config.watch.monitor.late_after_days == 7


def test_monitor_observation_refuses_a_naive_or_future_published_at() -> None:
    first_seen_at = datetime.now(UTC) + timedelta(days=2)
    values = {
        "feed_id": "current-provider-monitor",
        "route": MonitorRoute.R4,
        "household_id": "household-1",
        "url": "https://example.test/source",
        "source_title": "Source",
        "text": "Sourced observation",
        "time_basis": TimeBasis.published_stated,
        "first_seen_at": first_seen_at,
    }
    with pytest.raises(ValidationError, match="timezone-aware"):
        MonitorObservation(**values, published_at=first_seen_at.replace(tzinfo=None))
    with pytest.raises(ValidationError, match="cannot be in the future"):
        MonitorObservation(**values, published_at=first_seen_at - timedelta(days=1))


def test_probe_failure_carries_a_class_and_never_a_message() -> None:
    failure = MonitorProbeFailure(_subject(), "credential_unavailable", retryable=True)

    assert failure.error_class == "credential_unavailable"
    assert failure.retryable is True
    assert not hasattr(failure, "message")
    with pytest.raises(TypeError):
        MonitorProbeFailure(_subject(), "credential_unavailable", True, message="secret")


def test_cycle_receipt_counts_are_non_negative_and_sum_consistently() -> None:
    assert _receipt().raw_hits_new + _receipt().raw_hits_duplicate == _receipt().observations
    with pytest.raises(ValidationError, match="must equal observations"):
        _receipt(raw_hits_duplicate=0)
    with pytest.raises(ValidationError):
        _receipt(repeats=-1)
