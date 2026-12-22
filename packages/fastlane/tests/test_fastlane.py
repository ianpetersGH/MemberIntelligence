"""Frozen Phase 5.1 acceptance tests for the no-model priority-signal rail."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from mip_contracts.activation import (
    CapabilityKey,
    SourceUseTerms,
)
from mip_contracts.config import AppConfig, DeliveryConfig, EmailConfig
from mip_contracts.domain import Person
from mip_contracts.enums import (
    AnchorKind,
    CapabilityKind,
    CapabilityState,
    CommercialBasis,
    FastlaneProcessingState,
    IdentitySourceKind,
    MatchState,
    PersonKind,
)
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.testing import FakeLLMService, InMemoryStore
from mip_contracts.watch import (
    ANCHOR_INDEX_MAX_AGE_HOURS,
    AnchorIndexRow,
    IncidentLocation,
    RawHit,
)
from mip_delivery import EmailDelivery, RecordingSmtpTransport
from mip_fastlane import (
    ALERT_BANNER,
    FASTLANE_CLAIM_LEASE_SECONDS,
    POLL_INTERVAL_SECONDS,
    SLA_MINUTES,
    FastlaneService,
    _match_incident,
    healthcheck,
)
from mip_fastlane.feeds import (
    RecordedIncidentTransport,
    RSSAtomIncidentPoller,
    UnrecordedIncidentFeedRequest,
)
from mip_gates.assertions import check_alert_render

NOW = datetime(2026, 7, 31, 12, tzinfo=UTC)
HH = HouseholdId("hh-fastlane-synthetic")
PERSON = PersonId("person-fastlane-synthetic")
RECIPIENT = "operator@example.test"
FEED = "https://example.test/incidents.xml"
#: Untrusted feed body text. It once carried a street address to prove the old no-address
#: rule; the rule is gone (ADR-0029, issue #589) and the mechanism it actually exercised —
#: an alert render never copies feed text — is unchanged.
FIXTURE_FEED_TEXT = "Reported near the town hall by a passing motorist"


def _dsn() -> str:
    if value := os.environ.get("MIP_PG_DSN"):
        return value
    pytest.skip("the Phase 5.1 process-dedupe audit requires Postgres")


@dataclass
class StaticPoller:
    hits: list[RawHit]

    def poll(self) -> list[RawHit]:
        return list(self.hits)


def _config() -> AppConfig:
    return AppConfig(
        delivery=DeliveryConfig(
            email=EmailConfig(from_address="mip@example.test", recipient=RECIPIENT),
            alert_recipient_allowlist=(RECIPIENT,),
        )
    )


def _store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(
        HH,
        "Synthetic Household",
        people=[
            Person(
                person_id=PERSON,
                household_id=HH,
                full_name="Jordan Vale",
                kind=PersonKind.member,
                age_band="45-54",
            )
        ],
        municipality="Alderbrook",
    )
    return store


def _index(store: InMemoryStore, *kinds: AnchorKind) -> None:
    values = {
        AnchorKind.name_variant: "jordan vale",
        AnchorKind.employer: "synthetic labs",
        AnchorKind.residence_geo: "alderbrook",
    }
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=PERSON,
                household_id=HH,
                anchor_kind=kind,
                value_normalized=values[kind],
                geo=(40.0, -100.0) if kind is AnchorKind.residence_geo else None,
                confirmed_at=NOW.date(),
            )
            for kind in kinds
        ]
    )


def _hit(title: str, snippet: str = "") -> RawHit:
    return RawHit(
        hit_id="hit-fastlane-synthetic",
        feed_id="fixture",
        url="https://news.example.test/incidents/1",
        title=title,
        body_snippet=snippet,
        published_at=NOW - timedelta(minutes=4),
        fetched_at=NOW,
        incident_location=IncidentLocation(latitude=40.0, longitude=-100.0),
        dedupe_hash=f"hash-{title}-{snippet}",
    )


def _service(
    store: InMemoryStore,
    hits: list[RawHit],
    *,
    llm: FakeLLMService | None = None,
) -> tuple[FastlaneService, EmailDelivery, RecordingSmtpTransport]:
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(
        store,
        transport=transport,
        config=_config().delivery.email,
        alert_recipient_allowlist=(RECIPIENT,),
        clock=lambda: NOW,
    )
    return (
        FastlaneService(
            store=store,
            pollers=[StaticPoller(hits)],
            delivery_factory=lambda: delivery,
            recipient=RECIPIENT,
            alert_gate=check_alert_render,
            config=_config(),
            clock=lambda: NOW,
            llm=llm,
        ),
        delivery,
        transport,
    )


def test_a_two_anchor_incident_match_pushes_an_alert_with_banner_evidence_and_measured_latency() -> (
    None
):
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    service, delivery, transport = _service(store, [_hit("Jordan Vale at Synthetic Labs incident")])

    report = service.run_once()

    assert report.pushed == 1 and report.health.healthy is True
    [receipt] = delivery.receipts
    assert receipt.latency_seconds == 4 * 60
    doc = store.render_doc(receipt.render_id)
    assert ALERT_BANNER in doc.title
    assert doc.event_id == receipt.event_id
    assert doc.person_id == PERSON and doc.household == HH
    assert doc.sections[0].rows[0].source_url == "https://news.example.test/incidents/1"
    assert doc.sections[0].rows[0].source_date == "2026-07-31"
    assert len(transport.sent_messages) == 1
    assert store.delivery_receipt(f"alert:{receipt.event_id}:email") == receipt
    fastlane_writes = [
        row
        for row in store.audit
        if row.object_kind in {"raw_hit", "match", "event", "render"}
        and row.action in {"record", "create_draft"}
    ]
    assert fastlane_writes and {row.actor for row in fastlane_writes} == {"fastlane"}


def test_fastlane_alert_needs_no_separate_permission_state() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    service, delivery, transport = _service(store, [_hit("Jordan Vale at Synthetic Labs incident")])

    report = service.run_once()

    assert report.new_raw_hits == 1
    assert report.pushed == 1
    assert store.raw_hits
    assert store.matches and store.events and store.renders
    assert delivery.receipts and transport.sent_messages


@pytest.mark.parametrize(
    ("operation", "expected_pushes", "expected_state"),
    [
        ("upsert", 1, FastlaneProcessingState.delivered),
        ("deletion", 0, FastlaneProcessingState.unmatched),
    ],
    ids=["legacy-dnt-class-matches", "deletion-tombstone-refused"],
)
def test_legacy_dnt_metadata_does_not_veto_fastlane_but_deletion_does(
    operation: str, expected_pushes: int, expected_state: FastlaneProcessingState
) -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    hit = _hit("Jordan Vale divorce filing").model_copy(
        update={"dnt_class": True, "operation": operation}
    )
    service, delivery, _transport = _service(store, [hit])

    report = service.run_once()

    assert report.pushed == expected_pushes
    assert store.fastlane_processing(hit.dedupe_hash).state is expected_state
    assert len(delivery.receipts) == expected_pushes


def test_confirmed_push_crosses_the_irreversible_boundary() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    hit = _hit("Jordan Vale at Synthetic Labs incident")
    [match] = _match_incident(hit, store.read_anchor_index()[0], NOW, config=_config())
    service, delivery, transport = _service(store, [])

    assert service._push_confirmed(hit, match) is not None
    assert store.events and store.renders
    assert delivery.receipts and transport.sent_messages


def test_stale_tombstoned_fastlane_match_resolves_the_effective_household() -> None:
    store = _store()
    primary_household = HouseholdId("hh-fastlane-effective-primary")
    primary = Person(
        person_id=PersonId("person-fastlane-effective-primary"),
        household_id=primary_household,
        full_name="Alex Effective",
        kind=PersonKind.member,
    )
    store.create_household(
        primary_household, "Primary", people=[primary], municipality="Alderbrook"
    )
    ref = SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id="fastlane-stale-source",
        observed_at=NOW,
        payload_fingerprint="b" * 64,
    )
    store.record_source_ref(PERSON, ref)
    store.repair_merge(
        primary.person_id, PERSON, reason="operator repair", operator="operator", apply=True
    )
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    service, delivery, transport = _service(store, [_hit("Jordan Vale at Synthetic Labs incident")])

    report = service.run_once()

    assert report.new_raw_hits == 1 and report.pushed == 1
    assert store.matches and store.events and store.renders
    assert delivery.receipts and transport.sent_messages


def test_a_single_anchor_incident_match_lands_in_the_operator_bucket_and_never_pushes() -> None:
    store = _store()
    _index(store, AnchorKind.employer)
    service, delivery, transport = _service(store, [_hit("Synthetic Labs incident")])

    report = service.run_once()

    assert report.possible_matches == 1 and report.pushed == 0
    assert len(store.possible_matches()) == 1
    assert delivery.receipts == [] and transport.sent_messages == []


def test_the_alert_path_makes_zero_llm_calls_end_to_end() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    llm = FakeLLMService()
    service, _delivery, _transport = _service(
        store, [_hit("Jordan Vale at Synthetic Labs incident")], llm=llm
    )

    assert service.run_once().pushed == 1
    assert llm.calls == [] and llm.searches == []


def test_a_stale_anchor_index_holds_matching_and_reports_degraded_instead_of_rebuilding() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    assert store.index_stamp is not None
    store.index_stamp = store.index_stamp.model_copy(
        update={"built_at": NOW - timedelta(hours=ANCHOR_INDEX_MAX_AGE_HOURS + 1)}
    )
    service, delivery, _transport = _service(
        store, [_hit("Jordan Vale at Synthetic Labs incident")]
    )

    report = service.run_once()

    assert report.health.healthy is False and "stale" in report.health.detail
    assert store.matches == {} and delivery.receipts == []
    assert len(store.anchor_index) == 2, "fastlane must not invoke watch's index rebuild"


def test_stale_anchor_holds_without_matching_or_rebuilding_inside_fastlane() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    assert store.index_stamp is not None
    original_rows = list(store.anchor_index)
    store.index_stamp = store.index_stamp.model_copy(
        update={"built_at": NOW - timedelta(hours=ANCHOR_INDEX_MAX_AGE_HOURS + 1)}
    )
    service, delivery, transport = _service(store, [_hit("Jordan Vale at Synthetic Labs incident")])
    report = service.run_once()
    assert not report.health.healthy
    assert store.matches == {}
    assert store.anchor_index == original_rows
    assert delivery.receipts == [] and transport.sent_messages == []


def test_priority_member_follower_signal_has_no_llm_and_only_the_allowlisted_club_smtp_recipient() -> (
    None
):
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    llm = FakeLLMService()
    service, _delivery, transport = _service(
        store, [_hit("Jordan Vale at Synthetic Labs incident")], llm=llm
    )
    assert service.run_once().pushed == 1
    assert llm.calls == [] and llm.searches == []
    [message] = transport.sent_messages
    assert message["To"] == RECIPIENT


def test_feed_timing_uses_true_post_match_boundary_and_live_scope() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    hit = _hit("Jordan Vale at Synthetic Labs incident").model_copy(
        update={"upstream_event_id": "event-1", "upstream_revision_id": "revision-1"}
    )
    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(
        store,
        transport=transport,
        config=_config().delivery.email,
        alert_recipient_allowlist=(RECIPIENT,),
        clock=lambda: NOW + timedelta(seconds=5),
    )
    ticks = iter(
        (
            NOW,
            NOW + timedelta(seconds=2),
            NOW + timedelta(seconds=3),
            NOW + timedelta(seconds=4),
        )
    )
    service = FastlaneService(
        store=store,
        pollers=[StaticPoller([hit])],
        delivery_factory=lambda: delivery,
        recipient=RECIPIENT,
        alert_gate=check_alert_render,
        config=_config(),
        clock=lambda: next(ticks),
        timing_scope="live",
    )

    assert service.run_once().pushed == 1
    samples = {row.stage: row for row in store.feed_timing_samples(hit.feed_id)}
    assert set(samples) == {"source_lag", "matching", "smtp_acceptance"}
    assert all(row.scope == "live" for row in samples.values())
    assert samples["source_lag"].started_at == hit.published_at
    assert samples["source_lag"].completed_at == hit.fetched_at
    assert samples["matching"].started_at == hit.fetched_at
    assert samples["matching"].completed_at == NOW + timedelta(seconds=2)
    assert samples["smtp_acceptance"].started_at == NOW + timedelta(seconds=2)
    assert samples["smtp_acceptance"].completed_at == NOW + timedelta(seconds=5)


def test_a_hit_held_for_a_stale_index_is_processed_after_the_next_fresh_rebuild() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    assert store.index_stamp is not None
    store.index_stamp = store.index_stamp.model_copy(
        update={"built_at": NOW - timedelta(hours=ANCHOR_INDEX_MAX_AGE_HOURS + 1)}
    )
    hit = _hit("Jordan Vale at Synthetic Labs incident")
    service, delivery, _transport = _service(store, [hit])

    assert service.run_once().pushed == 0
    assert store.fastlane_processing(hit.dedupe_hash).state is FastlaneProcessingState.pending
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)

    assert service.run_once().pushed == 1
    assert len(delivery.receipts) == 1
    assert store.fastlane_processing(hit.dedupe_hash).state is FastlaneProcessingState.delivered


def test_a_completed_incident_replay_is_a_skip_but_an_incomplete_replay_is_a_retry() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    hit = _hit("Jordan Vale at Synthetic Labs incident")
    # Crash window A: raw ingestion committed before a claim exists.
    assert store.record_raw_hit(hit) is True
    service, delivery, _transport = _service(store, [hit])

    assert service.run_once().pushed == 1
    assert len(delivery.receipts) == 1
    assert service.run_once().skipped_duplicates == 1
    assert len(delivery.receipts) == 1


def test_an_expired_fastlane_claim_recovers_after_an_interrupted_alert_path() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    hit = _hit("Jordan Vale at Synthetic Labs incident")
    failing = FastlaneService(
        store=store,
        pollers=[StaticPoller([hit])],
        delivery_factory=lambda: (_ for _ in ()).throw(RuntimeError("simulated process death")),
        recipient=RECIPIENT,
        alert_gate=check_alert_render,
        config=_config(),
        clock=lambda: NOW,
    )
    with pytest.raises(RuntimeError, match="simulated process death"):
        failing.run_once()
    assert store.fastlane_processing(hit.dedupe_hash).state is FastlaneProcessingState.processing

    transport = RecordingSmtpTransport()
    delivery = EmailDelivery(
        store,
        transport=transport,
        config=_config().delivery.email,
        alert_recipient_allowlist=(RECIPIENT,),
        clock=lambda: NOW + timedelta(seconds=FASTLANE_CLAIM_LEASE_SECONDS + 1),
    )
    recovered = FastlaneService(
        store=store,
        pollers=[StaticPoller([hit])],
        delivery_factory=lambda: delivery,
        recipient=RECIPIENT,
        alert_gate=check_alert_render,
        config=_config(),
        clock=lambda: NOW + timedelta(seconds=FASTLANE_CLAIM_LEASE_SECONDS + 1),
    )
    assert recovered.run_once().pushed == 1
    assert store.fastlane_processing(hit.dedupe_hash).state is FastlaneProcessingState.delivered


def test_a_fresh_index_with_one_expired_anchor_does_not_confirm_a_fastlane_match() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    store.anchor_index[1] = store.anchor_index[1].model_copy(
        update={"confirmed_at": NOW.date() - timedelta(days=181), "stale": False}
    )
    service, delivery, _transport = _service(
        store, [_hit("Jordan Vale at Synthetic Labs incident")]
    )

    assert service.run_once().pushed == 0
    assert len(store.possible_matches()) == 1
    assert delivery.receipts == []


def test_fastlane_config_refuses_a_poll_interval_over_five_minutes() -> None:
    with pytest.raises(ValueError, match="less than or equal to 300"):
        AppConfig(fastlane={"poll_interval_seconds": 301})


def test_an_incident_at_exactly_the_sla_boundary_may_push_but_one_second_late_is_held() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    exact = _hit("Jordan Vale at Synthetic Labs incident exact").model_copy(
        update={"published_at": NOW - timedelta(minutes=SLA_MINUTES)}
    )
    late = _hit("Jordan Vale at Synthetic Labs incident late").model_copy(
        update={"published_at": NOW - timedelta(minutes=SLA_MINUTES, seconds=1)}
    )
    service, delivery, _transport = _service(store, [exact, late])

    report = service.run_once()

    assert report.pushed == 1
    assert len(delivery.receipts) == 1
    assert (
        store.fastlane_processing(late.dedupe_hash).state
        is FastlaneProcessingState.operator_bucketed
    )
    assert "sla_breach" in store.fastlane_health().last_sla_breach_reason


def test_a_future_publication_timestamp_is_rejected_not_clamped_to_zero_latency() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    future = _hit("Jordan Vale at Synthetic Labs incident future").model_copy(
        update={"published_at": NOW + timedelta(minutes=2)}
    )
    service, delivery, _transport = _service(store, [future])

    assert service.run_once().pushed == 0
    assert delivery.receipts == []
    assert "future" in store.fastlane_health().last_sla_breach_reason


def test_the_healthcheck_reports_silent_after_fifteen_minutes() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant)
    store.record_fastlane_heartbeat(at=NOW - timedelta(minutes=SLA_MINUTES + 1))
    assert healthcheck(store, clock=lambda: NOW).healthy is False
    store.record_fastlane_heartbeat(at=NOW - timedelta(minutes=SLA_MINUTES - 1))
    assert healthcheck(store, clock=lambda: NOW).healthy is True


def test_anchor_matching_uses_token_boundaries_not_substrings_for_every_anchor_kind() -> None:
    rows = [
        AnchorIndexRow(
            person_id=PERSON,
            household_id=HH,
            anchor_kind=AnchorKind.name_variant,
            value_normalized="ann",
            confirmed_at=NOW.date(),
        ),
        AnchorIndexRow(
            person_id=PERSON,
            household_id=HH,
            anchor_kind=AnchorKind.residence_geo,
            value_normalized="alderbrook",
            geo=(40.0, -100.0),
            confirmed_at=NOW.date(),
        ),
    ]
    hit = _hit("Annual gala incident")

    [match] = _match_incident(hit, rows, NOW, config=_config())

    assert match.anchors_hit == [AnchorKind.residence_geo]
    assert match.state is not MatchState.confirmed


def test_name_and_employer_without_a_location_association_do_not_auto_push() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.employer)
    hit = _hit("Jordan Vale at Synthetic Labs incident").model_copy(
        update={"incident_location": None}
    )
    service, delivery, _transport = _service(store, [hit])

    report = service.run_once()

    assert report.pushed == 0 and report.possible_matches == 1
    assert delivery.receipts == []


def test_a_two_person_household_receives_one_incident_event_render_and_push() -> None:
    store = _store()
    second = Person(
        person_id=PersonId("person-fastlane-second"),
        household_id=HH,
        full_name="Casey Vale",
        kind=PersonKind.household_member,
    )
    store.people[second.person_id] = second
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=person,
                household_id=HH,
                anchor_kind=kind,
                value_normalized=value,
                geo=(40.0, -100.0) if kind is AnchorKind.residence_geo else None,
                confirmed_at=NOW.date(),
            )
            for person, value in ((PERSON, "jordan vale"), (second.person_id, "casey vale"))
            for kind in (AnchorKind.name_variant, AnchorKind.residence_geo)
        ]
    )
    service, delivery, transport = _service(store, [_hit("Jordan Vale and Casey Vale incident")])

    report = service.run_once()

    assert (
        report.pushed == 1
        and len(store.events) == len(delivery.receipts) == len(transport.sent_messages) == 1
    )


def test_municipality_only_incident_text_does_not_establish_member_location() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    hit = _hit("Jordan Vale incident in Alderbrook").model_copy(update={"incident_location": None})
    service, delivery, _transport = _service(store, [hit])

    assert service.run_once().pushed == 0
    assert len(store.possible_matches()) == 1 and delivery.receipts == []


def test_two_people_in_different_households_remain_independent_alert_candidates() -> None:
    store = _store()
    other_household = HouseholdId("hh-fastlane-other")
    other_person = Person(
        person_id=PersonId("person-fastlane-other"),
        household_id=other_household,
        full_name="Casey Vale",
        kind=PersonKind.member,
    )
    store.create_household(other_household, "Other household", people=[other_person])
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=person,
                household_id=household,
                anchor_kind=kind,
                value_normalized=value,
                geo=(40.0, -100.0) if kind is AnchorKind.residence_geo else None,
                confirmed_at=NOW.date(),
            )
            for person, household, value in (
                (PERSON, HH, "jordan vale"),
                (other_person.person_id, other_household, "casey vale"),
            )
            for kind in (AnchorKind.name_variant, AnchorKind.residence_geo)
        ]
    )
    hit = _hit("Jordan Vale and Casey Vale incident").model_copy(
        update={"upstream_event_id": "event-two", "upstream_revision_id": "revision-one"}
    )
    service, delivery, transport = _service(store, [hit])

    assert service.run_once().pushed == 2
    assert len(store.events) == len(delivery.receipts) == len(transport.sent_messages) == 2
    smtp_samples = [
        row for row in store.feed_timing_samples(hit.feed_id) if row.stage == "smtp_acceptance"
    ]
    assert len(smtp_samples) == 2
    assert len({row.delivery_identity for row in smtp_samples}) == 2


def test_post_send_timing_failure_finishes_claim_and_retry_never_resends() -> None:
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    hit = _hit("Jordan Vale at Synthetic Labs incident").model_copy(
        update={"upstream_event_id": "event-timing", "upstream_revision_id": "revision-timing"}
    )

    class FailingSmtpTimingStore:
        def append_feed_timing_sample(self, sample):  # type: ignore[no-untyped-def]
            if sample.stage == "smtp_acceptance":
                raise RuntimeError("timing writer unavailable after SMTP acceptance")
            return store.append_feed_timing_sample(sample)

    service, delivery, transport = _service(store, [hit])
    service.timing_store = FailingSmtpTimingStore()

    first = service.run_once()
    second = service.run_once()

    assert first.pushed == 1
    assert second.skipped_duplicates == 1
    assert len(delivery.receipts) == len(transport.sent_messages) == 1
    assert store.fastlane_processing(hit.dedupe_hash).state is FastlaneProcessingState.delivered
    assert any(
        row["event_type"] == "timing_persistence_failed_after_delivery"
        and row["error_type"] == "RuntimeError"
        for row in store.health_events
    )


@pytest.mark.postgres
def test_two_fastlane_processes_do_not_push_the_same_incident_twice(
    tmp_path: Path, destructive_postgres_guard
) -> None:
    from fixture_fastlane import INCIDENT_URL, PROCESS_FEED_ID

    from mip_orchestrator.activation import CapabilityFingerprintVersions, reconcile_capability
    from mip_orchestrator.config_io import load_config
    from mip_store import PostgresStore

    dsn = _dsn()
    config = tmp_path / "fastlane-process.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            runtime:
              store: mip_store:open_store
              fastlane_transport: fixture_fastlane:DurableRecordedIncidentTransport
              fastlane_alert_delivery: fixture_fastlane:build_recording_delivery
            activation:
              capabilities:
                - capability: {{kind: incident_feed, instance: {PROCESS_FEED_ID}}}
                  desired_state: active
                - capability: {{kind: new_flow_delivery}}
                  desired_state: active
            fastlane:
              feeds:
                - feed_id: {PROCESS_FEED_ID}
                  url: {INCIDENT_URL}
            delivery:
              email:
                from_address: mip@example.test
                recipient: {RECIPIENT}
              alert_recipient_allowlist: [{RECIPIENT}]
            """
        ).strip()
    )
    app_config, runtime, _ = load_config(config)
    incident = CapabilityKey(
        kind=CapabilityKind.incident_feed,
        instance=PROCESS_FEED_ID,
    )
    delivery = CapabilityKey(kind=CapabilityKind.new_flow_delivery)

    migration_dsn = os.environ.get("MIP_PG_MIGRATE_DSN")
    store = destructive_postgres_guard.migrate(
        dsn,
        migration_dsn,
        lambda: PostgresStore.connect(dsn, migrate=True, migrate_dsn=migration_dsn),
        scope="primary",
    )
    try:
        store._conn.execute("DELETE FROM raw_hit WHERE feed_id = %s", (PROCESS_FEED_ID,))
        store._conn.execute(
            "DELETE FROM render WHERE doc->>'title' = %s",
            (f"{ALERT_BANNER} — Priority Member Follower Signal",),
        )
        store._conn.execute("DELETE FROM anchor_index WHERE person_id = %s", (PERSON,))
        store._conn.execute("DELETE FROM person WHERE person_id = %s", (PERSON,))
        store._conn.execute("DELETE FROM household WHERE household_id = %s", (HH,))
        store.create_household(
            HH,
            "Synthetic Household",
            people=[
                Person(
                    person_id=PERSON,
                    household_id=HH,
                    full_name="Jordan Vale",
                    kind=PersonKind.member,
                    age_band="45-54",
                )
            ],
        )
        _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
        store._conn.execute("SET SESSION AUTHORIZATION activation_operator")
        try:
            now = datetime.now(tz=UTC)
            store.append_source_use_terms(
                SourceUseTerms(
                    capability=incident,
                    terms_ref="test:recording-transport-only",
                    permitted_uses=("incident polling",),
                    commercial_basis=CommercialBasis.none_required,
                    recorded_by="fastlane-process-test",
                    recorded_at=now,
                )
            )
            for capability in (incident, delivery):
                status = reconcile_capability(
                    app_config,
                    store,
                    capability,
                    credentials={"MIP_SMTP_USER": True, "MIP_SMTP_PASSWORD": True},
                    versions=(
                        {
                            delivery: CapabilityFingerprintVersions(
                                phase85_delivery_authorizer=runtime.phase85_delivery_authorizer
                            )
                        }
                        if capability == delivery
                        else None
                    ),
                    now=now,
                    actor="fastlane-process-test",
                )
                assert status.state is CapabilityState.active
        finally:
            store._conn.execute("RESET SESSION AUTHORIZATION")
    finally:
        store.close()
    mip = Path(sys.executable).with_name("mip")
    assert mip.is_file(), f"the installed mip executable is missing beside {sys.executable}"
    env = os.environ.copy()
    tests_dir = str(Path(__file__).parent)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (tests_dir, env.get("PYTHONPATH", "")) if part
    )
    env["MIP_FIXTURE_PUBLISHED_AT"] = datetime.now(tz=UTC).isoformat()
    # Only the configured recording transport consumes this fixture. Scoped authority
    # still inspects the same declared credential names as a production delivery.
    env["MIP_SMTP_USER"] = "recording-fixture"
    env["MIP_SMTP_PASSWORD"] = "recording-fixture"
    env.pop("MIP_ACTIVATION_PG_DSN", None)
    writer_login = f"phase88_timing_process_{uuid4().hex[:10]}"
    writer_password = f"phase88-{uuid4().hex}"
    admin = psycopg.connect(dsn, autocommit=True)
    destructive_postgres_guard.execute(
        admin,
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(writer_login), sql.Literal(writer_password)
        ),
        scope="primary",
        family="create-role",
    )
    admin.execute(sql.SQL("GRANT phase88_timing_writer TO {}").format(sql.Identifier(writer_login)))
    env["MIP_FEED_TIMING_PG_DSN"] = psycopg.conninfo.make_conninfo(
        dsn, user=writer_login, password=writer_password
    )
    command = [str(mip), "--config", str(config), "fastlane", "--once"]
    try:
        first = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
        second = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
        assert first.returncode == 0, first.stdout + first.stderr
        assert second.returncode == 0, second.stdout + second.stderr
        assert "pushed=1" in first.stdout and "skipped=1" in second.stdout
    finally:
        cleanup = PostgresStore.connect(dsn, migrate=False)
        try:
            cleanup._conn.execute("DELETE FROM raw_hit WHERE feed_id = %s", (PROCESS_FEED_ID,))
            cleanup._conn.execute(
                "DELETE FROM render WHERE doc->>'title' = %s",
                (f"{ALERT_BANNER} — Priority Member Follower Signal",),
            )
            cleanup._conn.execute("DELETE FROM anchor_index WHERE person_id = %s", (PERSON,))
            cleanup._conn.execute("DELETE FROM person WHERE person_id = %s", (PERSON,))
            cleanup._conn.execute("DELETE FROM household WHERE household_id = %s", (HH,))
        finally:
            cleanup.close()
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(writer_login)),
            scope="primary",
            family="drop-role",
        )
        admin.close()


def test_an_unrecorded_incident_feed_request_raises() -> None:
    poller = RSSAtomIncidentPoller(
        feed_id="fixture",
        url=FEED,
        transport=RecordedIncidentTransport({}),
        clock=lambda: NOW,
    )
    with pytest.raises(UnrecordedIncidentFeedRequest, match="unrecorded incident-feed request"):
        poller.poll()


def test_rss_incident_adapter_preserves_structured_georss_coordinates() -> None:
    poller = RSSAtomIncidentPoller(
        feed_id="fixture",
        url=FEED,
        transport=RecordedIncidentTransport(
            {
                FEED: """
                <rss xmlns:geo='http://www.w3.org/2003/01/geo/wgs84_pos#'><channel><item>
                  <title>Incident</title><link>https://news.example.test/1</link>
                  <geo:lat>40.0</geo:lat><geo:long>-100.0</geo:long>
                </item></channel></rss>
                """
            }
        ),
        clock=lambda: NOW,
    )

    [hit] = poller.poll()

    assert hit.incident_location is not None
    assert (hit.incident_location.latitude, hit.incident_location.longitude) == (40.0, -100.0)


def test_an_incident_alert_render_never_copies_feed_text() -> None:
    """The alert's evidence line is a fixed sentence plus the anchor classes hit; the feed's
    own title and body are untrusted and never reach a render."""
    store = _store()
    _index(store, AnchorKind.name_variant, AnchorKind.residence_geo)
    service, delivery, _transport = _service(
        store,
        [_hit("Jordan Vale incident in Alderbrook", FIXTURE_FEED_TEXT)],
    )

    assert service.run_once().pushed == 1
    [receipt] = delivery.receipts
    assert (
        FIXTURE_FEED_TEXT.casefold()
        not in store.render_doc(receipt.render_id).model_dump_json().casefold()
    )


def test_the_sla_and_banner_are_fixed() -> None:
    assert SLA_MINUTES == 15
    assert POLL_INTERVAL_SECONDS == 300
    assert ALERT_BANNER == "UNVERIFIED — confirm before contact"
