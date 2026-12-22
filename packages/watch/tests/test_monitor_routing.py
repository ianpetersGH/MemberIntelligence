from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

from mip_contracts.config import WatchMonitorConfig
from mip_contracts.enums import (
    AgeLabel,
    AnchorKind,
    DevelopmentClass,
    EventKind,
    MatchState,
    MonitorRoute,
    TimeBasis,
)
from mip_contracts.ids import HitId, HouseholdId, MatchId, PersonId
from mip_contracts.watch import Match, MonitorObservation
from mip_watch.monitor import route_development, to_raw_hit

HOUSEHOLD = HouseholdId("household-monitor")


def _observation(
    *, household_id: HouseholdId = HOUSEHOLD, text: str = "Casey died."
) -> MonitorObservation:
    return MonitorObservation(
        feed_id="monitor",
        route=MonitorRoute.R4,
        household_id=household_id,
        url="https://example.test/story",
        source_title="Story",
        text=text,
        time_basis=TimeBasis.first_seen_only,
        first_seen_at=datetime(2026, 9, 10, tzinfo=UTC),
    )


def _match(
    *,
    household_id: HouseholdId | None = HOUSEHOLD,
    state: MatchState = MatchState.confirmed,
    anchors_hit: list[AnchorKind] | None = None,
) -> Match:
    return Match(
        match_id=MatchId("match-monitor"),
        hit_id=HitId("hit-monitor"),
        person_id=PersonId("person-monitor"),
        household_id=household_id,
        score=1,
        anchors_hit=anchors_hit or [AnchorKind.name_variant, AnchorKind.employer],
        state=state,
    )


def test_urgent_class_for_incident_and_death_vocabulary_is_awareness_not_incident_kind() -> None:
    observation = _observation()
    decision = route_development(
        observation,
        to_raw_hit(observation),
        _match(),
        prior_events=(),
        config=WatchMonitorConfig(),
    )

    assert decision.event is not None
    assert decision.event.kind is EventKind.awareness
    assert decision.event.evidence["development_class"] == DevelopmentClass.urgent.value
    assert decision.event.evidence["age_label"] == AgeLabel.time_unknown.value


def test_namesake_from_another_households_run_is_refused_by_subject_binding_even_with_two_anchor_matches() -> (
    None
):
    observation = _observation()
    decision = route_development(
        observation,
        to_raw_hit(observation),
        _match(household_id=HouseholdId("another-household")),
        prior_events=(),
        config=WatchMonitorConfig(),
    )

    assert decision.disposition == "refused_subject_binding"
    assert decision.event is None


def test_single_anchor_kind_match_never_becomes_a_monitor_event() -> None:
    observation = _observation()
    decision = route_development(
        observation,
        to_raw_hit(observation),
        _match(anchors_hit=[AnchorKind.name_variant]),
        prior_events=(),
        config=WatchMonitorConfig(),
    )

    assert decision.disposition == "refused_subject_binding"
    assert decision.event is None


def test_monitor_router_applies_no_subject_keyword_veto() -> None:
    observation = _observation(text="Casey announced a divorce after a difficult separation.")
    decision = route_development(
        observation,
        to_raw_hit(observation),
        _match(),
        prior_events=(),
        config=WatchMonitorConfig(),
    )

    assert decision.event is not None
    assert decision.event.kind is EventKind.awareness


def test_monitor_module_imports_no_dnt_vocabulary() -> None:
    module = Path(__file__).parents[1] / "src/mip_watch/monitor.py"
    tree = ast.parse(module.read_text())
    assert all(
        not (isinstance(node, ast.Name) and "dnt" in node.id.casefold()) for node in ast.walk(tree)
    )


def test_syndicated_repeat_with_different_url_records_no_second_event() -> None:
    first = _observation(text="Casey was appointed chief executive of Acme.")
    first_decision = route_development(
        first,
        to_raw_hit(first),
        _match(),
        prior_events=(),
        config=WatchMonitorConfig(),
    )
    assert first_decision.event is not None
    repeat = first.model_copy(update={"url": "https://syndicate.example.test/acme"})
    decision = route_development(
        repeat,
        to_raw_hit(repeat),
        _match(),
        prior_events=(first_decision.event,),
        config=WatchMonitorConfig(),
    )

    assert decision.disposition == "repeats"
    assert decision.event is None


def test_repeat_window_and_similarity_thresholds_are_read_from_config() -> None:
    first = _observation()
    first_decision = route_development(
        first,
        to_raw_hit(first),
        _match(),
        prior_events=(),
        config=WatchMonitorConfig(),
    )
    assert first_decision.event is not None
    later = first.model_copy(update={"first_seen_at": first.first_seen_at.replace(day=18)})

    outside_window = route_development(
        later,
        to_raw_hit(later),
        _match(),
        prior_events=(first_decision.event,),
        config=WatchMonitorConfig(repeat_window_days=7),
    )
    inside_configured_window = route_development(
        later,
        to_raw_hit(later),
        _match(),
        prior_events=(first_decision.event,),
        config=WatchMonitorConfig(repeat_window_days=8),
    )

    assert outside_window.disposition == "event"
    assert inside_configured_window.disposition == "repeats"


def test_monitor_router_emits_only_watch_owned_event_kinds() -> None:
    decisions = [
        route_development(
            _observation(text=text),
            to_raw_hit(_observation(text=text)),
            _match(),
            prior_events=(),
            config=WatchMonitorConfig(),
        )
        for text in ("Casey was appointed.", "Casey announced a separation.", "Casey died.")
    ]

    assert {decision.event.kind for decision in decisions if decision.event is not None} <= {
        EventKind.milestone,
        EventKind.awareness,
    }
