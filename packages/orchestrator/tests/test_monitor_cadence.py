from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from mip_contracts.activation import CapabilityKey
from mip_contracts.config import AppConfig
from mip_contracts.domain import Person
from mip_contracts.enums import (
    AnchorKind,
    CallSite,
    CapabilityKind,
    IdentityStatus,
    MonitorRoute,
    PersonKind,
    RequirementPredicateKind,
    RunOutcome,
    TimeBasis,
)
from mip_contracts.ids import HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchRunRecord
from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import (
    AnchorIndexRow,
    MonitorObservation,
    MonitorProbeFailure,
    MonitorProbeResult,
    MonitorSubjectSchedule,
)
from mip_orchestrator.monitor import run_monitor_cycle

NOW = datetime(2026, 9, 10, 3, tzinfo=UTC)


class _Context:
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance="current-provider-monitor")

    @contextmanager
    def active_operation(self):
        yield


def _config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "watch": {
                "feeds": [
                    {
                        "feed_id": "current-provider-monitor",
                        "url": "monitor:r4",
                        "poller_entrypoint": (
                            "mip_orchestrator.monitor:CurrentProviderMonitorPoller"
                        ),
                    }
                ],
                "monitor": {
                    "cadence_days": 14,
                    "max_subjects_per_cycle": 20,
                    "route_policy": {
                        "route": "R4",
                        "policy_version": "incumbent-2026-09",
                        "recorded_by": "agent for #93",
                        "evidence_ref": "fixture:monitor-policy",
                    },
                },
            }
        }
    )


def _subject(store: InMemoryStore, suffix: str) -> tuple[HouseholdId, PersonId, ProfileId]:
    household = HouseholdId(f"hh-monitor-{suffix}")
    person = PersonId(f"person-monitor-{suffix}")
    profile = ProfileId(f"profile-monitor-{suffix}")
    store.create_household(
        household,
        f"Avery {suffix} Household",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name=f"Avery {suffix}",
                kind=PersonKind.member,
            )
        ],
    )
    store.instantiate_profile(
        PersonProfile(
            profile_id=profile,
            household_id=household,
            person_id=person,
            display_name=f"Avery {suffix}",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref=f"fixture:{suffix}",
            instantiated_at=NOW - timedelta(days=100),
        )
    )
    store.record_profile_research_posture(
        str(profile), ProfileResearchPosture.confirmed, attempted_at=NOW - timedelta(days=30)
    )
    store.persist(
        ResearchRunRecord(
            run_id=RunId(f"run-monitor-identity-{suffix}"),
            household_id=household,
            profile_id=profile,
            person_id=person,
            call_site=CallSite.R2,
            prompt_version="12-v2.8",
            identity_status=IdentityStatus.CONFIRMED,
            outcome=RunOutcome.completed,
            cache_key=f"monitor-identity-{suffix}",
            started_at=NOW - timedelta(days=30),
            completed_at=NOW - timedelta(days=30),
        )
    )
    return household, person, profile


def _anchors(store: InMemoryStore, subjects: list[tuple[HouseholdId, PersonId, ProfileId]]) -> None:
    store.replace_anchor_index(
        [
            anchor
            for household, person, _profile in subjects
            for anchor in (
                AnchorIndexRow(
                    person_id=person,
                    household_id=household,
                    anchor_kind=AnchorKind.name_variant,
                    value_normalized=f"avery {str(household).removeprefix('hh-monitor-')}",
                    confirmed_at=NOW.date(),
                ),
                AnchorIndexRow(
                    person_id=person,
                    household_id=household,
                    anchor_kind=AnchorKind.employer,
                    value_normalized=f"northstar {str(household).removeprefix('hh-monitor-')}",
                    confirmed_at=NOW.date(),
                ),
            )
        ]
    )


class _Probe:
    def __init__(self, calls: list[str], *, crash_on: str | None = None) -> None:
        self.calls = calls
        self.crash_on = crash_on

    def probe(self, subject, *, now):
        suffix = str(subject.household_id).removeprefix("hh-monitor-")
        self.calls.append(str(subject.household_id))
        if suffix == self.crash_on:
            raise RuntimeError("simulated process death")
        observation = MonitorObservation(
            feed_id="current-provider-monitor",
            route=MonitorRoute.R4,
            household_id=subject.household_id,
            url=f"https://example.test/{suffix}",
            source_title=f"Avery {suffix} appointed at Northstar {suffix}",
            text="Appointment announced",
            published_at=now - timedelta(days=1),
            time_basis=TimeBasis.source_dated_day,
            first_seen_at=now,
        )
        return MonitorProbeResult(
            subject=subject,
            observations=(observation,),
            receipt_refs=(f"run-monitor-{suffix}",),
            cost=Decimal("0.10"),
        )


def _composition(store: InMemoryStore, probe: Any):
    config = _config()
    return SimpleNamespace(
        store=store,
        config=config,
        monitor_probe=lambda route: probe if route is MonitorRoute.R4 else None,
        monitor_route_policy=lambda: config.watch.monitor.route_policy,
    )


def test_monitor_cycle_persists_hits_events_schedule_and_is_a_same_day_noop() -> None:
    store = InMemoryStore()
    subject = _subject(store, "stone")
    _anchors(store, [subject])
    calls: list[str] = []
    composition = _composition(store, _Probe(calls))
    feed = composition.config.watch.feeds[0]

    first = run_monitor_cycle(composition, feed, _Context(), NOW)
    second = run_monitor_cycle(composition, feed, _Context(), NOW + timedelta(hours=4))

    assert first.completed_at == NOW
    assert first.subjects_probed == 1
    assert first.raw_hits_new == 1
    assert first.events_ordinary == 1
    assert calls == ["hh-monitor-stone"]
    assert second.cycle_id == first.cycle_id
    assert len(store.monitor_schedule(feed.feed_id)) == 1
    assert len(store.events_for_digest()) == 1
    assert store.events_for_digest()[0].occurred_at == NOW - timedelta(days=1)
    assert store.events_for_digest()[0].evidence["age_label"] == "within_week"


def test_resume_replays_subject_when_killed_after_durable_raw_hit() -> None:
    """The raw-hit dedupe row must not outlive its routed event and checkpoint."""

    store = InMemoryStore()
    subject = _subject(store, "recovery")
    _anchors(store, [subject])
    calls: list[str] = []
    composition = _composition(store, _Probe(calls))
    feed = composition.config.watch.feeds[0]

    class CrashAfterRawStore:
        def __init__(self, wrapped: InMemoryStore) -> None:
            self.wrapped = wrapped

        def record_raw_hit(self, hit, *, actor="watch"):
            assert self.wrapped.record_raw_hit(hit, actor=actor) is True
            raise RuntimeError("simulated process death after raw-hit commit")

        def __getattr__(self, name: str):
            return getattr(self.wrapped, name)

    composition.store = CrashAfterRawStore(store)
    with pytest.raises(RuntimeError, match="after raw-hit"):
        run_monitor_cycle(composition, feed, _Context(), NOW)

    assert store.raw_hits == {}
    assert store.matches == {}
    assert store.events_for_digest() == []
    assert store.monitor_subject_results(store.monitor_cycles(1)[0].cycle_id) == ()

    composition.store = store
    receipt = run_monitor_cycle(composition, feed, _Context(), NOW + timedelta(hours=1))

    assert receipt.raw_hits_new == 1
    assert receipt.events_ordinary == 1
    assert len(store.events_for_digest()) == 1
    assert len(store.monitor_subject_results(receipt.cycle_id)) == 1
    assert calls == ["hh-monitor-recovery", "hh-monitor-recovery"]


def test_killed_cycle_restores_subject_accounting_and_mixed_success_is_not_outage() -> None:
    store = InMemoryStore()
    subjects = [_subject(store, "alpha"), _subject(store, "beta")]
    _anchors(store, subjects)
    first_calls: list[str] = []
    composition = _composition(store, _Probe(first_calls, crash_on="beta"))
    feed = composition.config.watch.feeds[0]

    with pytest.raises(RuntimeError, match="simulated process death"):
        run_monitor_cycle(composition, feed, _Context(), NOW)
    assert [row.household_id for row in store.monitor_schedule(feed.feed_id)] == [
        HouseholdId("hh-monitor-alpha")
    ]
    assert store.monitor_cycles(1)[0].completed_at is None
    checkpoint = store.monitor_subject_results(store.monitor_cycles(1)[0].cycle_id)[0]
    assert checkpoint.observations == 1
    assert checkpoint.cost == Decimal("0.10")
    assert checkpoint.run_ids == (RunId("run-monitor-alpha"),)

    resume_calls: list[str] = []

    class FailedResumeProbe:
        def probe(self, subject, *, now):
            resume_calls.append(str(subject.household_id))
            raise MonitorProbeFailure(subject, "provider_unavailable", retryable=True)

    composition.monitor_probe = lambda _route: FailedResumeProbe()
    receipt = run_monitor_cycle(composition, feed, _Context(), NOW + timedelta(hours=1))

    assert receipt.completed_at == NOW + timedelta(hours=1)
    assert receipt.subjects_probed == 2
    assert receipt.probes_failed == 1
    assert receipt.observations == 1
    assert receipt.raw_hits_new == 1
    assert receipt.events_ordinary == 1
    assert receipt.cost == Decimal("0.10")
    assert receipt.run_ids == (RunId("run-monitor-alpha"),)
    assert receipt.failure_classes == {"provider_unavailable": 1}
    assert receipt.outage is False
    assert resume_calls == ["hh-monitor-beta"]
    assert len(store.events_for_digest()) == 1
    assert store.health_events == []
    assert store.requirement_observations(_Context.capability)[-1].satisfied is True


def test_monitor_refuses_unconfirmed_or_single_anchor_profiles() -> None:
    store = InMemoryStore()
    confirmed = _subject(store, "confirmed")
    unconfirmed = _subject(store, "unconfirmed")
    store.record_profile_research_posture(
        str(unconfirmed[2]), ProfileResearchPosture.ambiguous, attempted_at=NOW
    )
    store.persist(
        ResearchRunRecord(
            run_id=RunId("run-monitor-identity-unconfirmed-latest"),
            household_id=unconfirmed[0],
            profile_id=unconfirmed[2],
            person_id=unconfirmed[1],
            call_site=CallSite.R1,
            prompt_version="retrieval-v1",
            identity_status=IdentityStatus.AMBIGUOUS,
            outcome=RunOutcome.completed,
            cache_key="monitor-identity-unconfirmed-latest",
            started_at=NOW,
            completed_at=NOW,
            ambiguous_candidates=["namesake"],
        )
    )
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=confirmed[1],
                household_id=confirmed[0],
                anchor_kind=AnchorKind.name_variant,
                value_normalized="avery confirmed",
                confirmed_at=NOW.date(),
            ),
            AnchorIndexRow(
                person_id=unconfirmed[1],
                household_id=unconfirmed[0],
                anchor_kind=AnchorKind.name_variant,
                value_normalized="avery unconfirmed",
                confirmed_at=NOW.date(),
            ),
            AnchorIndexRow(
                person_id=unconfirmed[1],
                household_id=unconfirmed[0],
                anchor_kind=AnchorKind.employer,
                value_normalized="northstar unconfirmed",
                confirmed_at=NOW.date(),
            ),
        ]
    )
    calls: list[str] = []

    receipt = run_monitor_cycle(
        _composition(store, _Probe(calls)), _config().watch.feeds[0], _Context(), NOW
    )

    assert receipt.subjects_due == 0
    assert calls == []


def test_monitor_dispatches_oldest_next_due_before_household_order() -> None:
    store = InMemoryStore()
    subjects = [_subject(store, suffix) for suffix in ("alpha", "beta", "freddie")]
    _anchors(store, subjects)
    for (household, _person, _profile), due_at in zip(
        subjects,
        (NOW - timedelta(hours=1), NOW - timedelta(days=3), NOW - timedelta(days=2)),
        strict=True,
    ):
        store.upsert_monitor_schedule(
            MonitorSubjectSchedule(
                feed_id="current-provider-monitor",
                household_id=household,
                last_probe_at=NOW - timedelta(days=30),
                next_due_at=due_at,
                consecutive_failures=0,
                eligibility="eligible",
                updated_at=NOW - timedelta(days=30),
            )
        )
    calls: list[str] = []
    composition = _composition(store, _Probe(calls))
    composition.config = composition.config.model_copy(
        update={
            "watch": composition.config.watch.model_copy(
                update={
                    "monitor": composition.config.watch.monitor.model_copy(
                        update={"max_subjects_per_cycle": 2}
                    )
                }
            )
        }
    )

    run_monitor_cycle(composition, composition.config.watch.feeds[0], _Context(), NOW)

    assert calls == ["hh-monitor-beta", "hh-monitor-freddie"]


def test_retryable_failure_uses_exponential_schedule_backoff() -> None:
    store = InMemoryStore()
    subject = _subject(store, "backoff")
    _anchors(store, [subject])

    class FailureProbe:
        def probe(self, monitor_subject, *, now):
            raise MonitorProbeFailure(monitor_subject, "provider_unavailable", retryable=True)

    composition = _composition(store, FailureProbe())
    feed = composition.config.watch.feeds[0]
    first = run_monitor_cycle(composition, feed, _Context(), NOW)
    first_schedule = store.monitor_schedule(feed.feed_id)[0]
    assert first.outage is True
    assert first.failure_classes == {"provider_unavailable": 1}
    assert first_schedule.backoff_until == NOW + timedelta(hours=24)
    assert store.health_events[-1] == {
        "component": "watch",
        "event_type": "monitor_probe_failed",
        "source": "current-provider-monitor",
        "error_type": "MonitorProbeFailure",
        "at": NOW,
    }
    first_receipt = store.requirement_observations(_Context.capability)[-1]
    assert first_receipt.predicate is RequirementPredicateKind.execution_receipt_recent
    assert first_receipt.satisfied is False

    run_monitor_cycle(composition, feed, _Context(), NOW + timedelta(days=1))
    second_schedule = store.monitor_schedule(feed.feed_id)[0]
    assert second_schedule.consecutive_failures == 2
    assert second_schedule.backoff_until == NOW + timedelta(days=3)


def test_probe_observation_without_two_matching_anchors_is_raw_only() -> None:
    store = InMemoryStore()
    subject = _subject(store, "binding")
    _anchors(store, [subject])

    class MismatchedProbe:
        def probe(self, monitor_subject, *, now):
            observation = MonitorObservation(
                feed_id="current-provider-monitor",
                route=MonitorRoute.R4,
                household_id=monitor_subject.household_id,
                url="https://example.test/unbound",
                source_title="Unrelated executive appointed",
                text="No subject anchors appear here",
                published_at=now,
                time_basis=TimeBasis.source_dated_day,
                first_seen_at=now,
            )
            return MonitorProbeResult(subject=monitor_subject, observations=(observation,))

    composition = _composition(store, MismatchedProbe())
    receipt = run_monitor_cycle(composition, composition.config.watch.feeds[0], _Context(), NOW)

    assert receipt.raw_hits_new == 1
    assert receipt.refused_subject_binding == 1
    assert store.events_for_digest() == []
